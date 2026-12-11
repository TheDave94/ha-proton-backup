"""The HTTP client for the app, which is where the Proton session lives.

Home Assistant never holds a Proton password: the app signs in through Proton's browser flow and
exposes the four operations a backup agent needs behind one bearer token. This module is the only
place that speaks that protocol.

    GET    /v1/health                -> {"ok": true, "name": "proton_drive_backup", "folder": ...}
    GET    /v1/list                  -> {"files": [{"name": "x.tar", "size": 123, "uid": "..."}]}
    PUT    /v1/files/{name}          body = archive bytes  -> {"name": ..., "size": ...}
    GET    /v1/files/{name}          -> archive bytes
    DELETE /v1/files/{name}          -> {"ok": true}

The contract is implemented by the app (`addon/app/server.py`) and by the Node sidecar in
`sidecar/`; both are in this repository. Measured on the box: list, upload, download, delete and
trash-based retention all work against the app.
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import quote

from aiohttp import ClientSession, ClientTimeout

_LOGGER = logging.getLogger(__name__)

DEFAULT_TIMEOUT = ClientTimeout(total=None, connect=30, sock_read=300)


class SidecarError(Exception):
    """The app refused or failed an operation."""


class Sidecar:
    """One bearer token, one base URL, no state: the app owns all Proton state."""

    def __init__(
        self,
        session: ClientSession,
        base_url: str,
        token: str,
        *,
        timeout: ClientTimeout | None = None,
    ) -> None:
        self._session = session
        self._base = base_url.rstrip("/")
        self._token = token
        self._timeout = timeout or DEFAULT_TIMEOUT

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}

    async def _check(self, resp: Any, what: str) -> None:
        if resp.status >= 400:
            body = (await resp.text())[:300]
            raise SidecarError(f"{what} failed: HTTP {resp.status} {body}")

    async def health(self) -> dict[str, Any]:
        async with self._session.get(
            f"{self._base}/v1/health", headers=self._headers, timeout=self._timeout
        ) as resp:
            await self._check(resp, "health")
            return await resp.json()

    async def list_files(self) -> list[dict[str, Any]]:
        async with self._session.get(
            f"{self._base}/v1/list", headers=self._headers, timeout=self._timeout
        ) as resp:
            await self._check(resp, "list")
            return (await resp.json()).get("files", [])

    async def upload(
        self, name: str, chunks: AsyncIterator[bytes], *, on_bytes: Any | None = None
    ) -> int:
        """Upload an archive, giving the server a length it can trust.

        Home Assistant hands the agent a stream. Sending that stream straight through made the app
        answer with a truncated response ("Not enough data to satisfy content length header"), which
        is a framing problem on a chunked body. Spooling to a temporary file first costs disk and
        removes the whole class: the PUT then carries Content-Length, which both ends agree on.
        """
        total = 0
        with tempfile.NamedTemporaryFile(prefix="proton-upload-", suffix=".tar") as spool:
            async for chunk in chunks:
                spool.write(chunk)
                total += len(chunk)
                if on_bytes is not None:
                    on_bytes(total)
            spool.flush()
            # aiohttp accepts io.IOBase, not the wrapper around it: passing the NamedTemporaryFile
            # itself raised "Only io.IOBase, multidict and (name, file) pairs are allowed" and
            # aborted the upload.
            handle = await asyncio.to_thread(open, spool.name, "rb")
            with handle:
                async with self._session.put(
                    f"{self._base}/v1/files/{quote(name)}",
                    headers=self._headers,
                    data=handle,
                    timeout=self._timeout,
                ) as resp:
                    await self._check(resp, "upload")
        return total

    async def download(self, name: str) -> AsyncIterator[bytes]:
        async with self._session.get(
            f"{self._base}/v1/files/{quote(name)}", headers=self._headers, timeout=self._timeout
        ) as resp:
            await self._check(resp, "download")
            async for chunk in resp.content.iter_chunked(256 * 1024):
                yield chunk

    async def delete(self, name: str) -> None:
        async with self._session.delete(
            f"{self._base}/v1/files/{quote(name)}", headers=self._headers, timeout=self._timeout
        ) as resp:
            if resp.status == 404:
                return
            await self._check(resp, "delete")
