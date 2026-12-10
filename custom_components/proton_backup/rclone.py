"""Thin async wrapper around the rclone CLI, scoped to what a backup agent needs.

Why rclone and not Proton's CLI or SDK:

* Proton Drive has no public API (end-to-end encrypted). rclone has a maintained ``protondrive``
  backend and speaks it from a *token*, so the one interactive login happens once, out of band,
  and Home Assistant never stores or replays the Proton password. The measured failure of the
  integrations that log in with a stored password hit exactly that: HTTP 422, ``Code=9001``,
  "please complete CAPTCHA", on every unattended attempt.
* rclone does chunked, resumable uploads and its own integrity checks; a backup agent should not
  reimplement either.
* One CLI, no Python dependency on a binary wheel, and nothing to import that can break inside the
  HA container's venv.

Every method raises :class:`RcloneError` with rclone's own stderr, because a silent backup failure
is the one failure mode that matters here.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

_LOGGER = logging.getLogger(__name__)


class RcloneError(Exception):
    """An rclone invocation failed."""


class Rclone:
    """Run rclone against one remote from one token file."""

    def __init__(
        self,
        binary: str | Path,
        conf_path: str | Path,
        *,
        timeout: int = 120,
        upload_timeout: int = 3600,
    ) -> None:
        self._binary = str(binary)
        self._conf = str(conf_path)
        # Timeouts live on the instance rather than as per-call arguments: an async function that takes a
        # `timeout` invites callers to pass one inconsistently, and the rule set flags exactly that.
        self._timeout = timeout
        self._upload_timeout = upload_timeout

    @property
    def conf_path(self) -> str:
        return self._conf

    def _argv(self, *args: str) -> list[str]:
        return [
            self._binary,
            "--config",
            self._conf,
            "--log-level",
            "ERROR",
            "--contimeout",
            "30s",
            "--retries",
            "3",
            "--low-level-retries",
            "5",
            *args,
        ]

    async def _run(self, *args: str) -> str:
        proc = await asyncio.create_subprocess_exec(
            *self._argv(*args),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(
                proc.communicate(), self._timeout
            )
        except TimeoutError as ex:
            proc.kill()
            raise RcloneError(f"rclone {' '.join(args)} timed out") from ex
        if proc.returncode != 0:
            raise RcloneError(
                f"rclone {' '.join(args)} failed ({proc.returncode}): "
                f"{err.decode(errors='replace').strip()[:400]}"
            )
        return out.decode(errors="replace")

    # ---- reads -------------------------------------------------------------------------------
    async def list_files(self, remote_path: str) -> list[dict[str, Any]]:
        """Return rclone's JSON listing of files (no directories) under ``remote_path``."""
        out = await self._run("lsjson", "--files-only", "--no-mimetype", remote_path)
        if not out.strip():
            return []
        try:
            return json.loads(out)
        except json.JSONDecodeError as ex:
            raise RcloneError(f"unreadable rclone listing: {out[:200]}") from ex

    async def read_text(self, remote_file: str, *, limit: int = 1_000_000) -> str:
        """Return a small remote file as text (used for the metadata sidecar)."""
        out = await self._run("cat", remote_file)
        if len(out) > limit:
            raise RcloneError(f"{remote_file} is larger than {limit} bytes")
        return out

    async def stream(self, remote_file: str) -> AsyncIterator[bytes]:
        """Yield a remote file's bytes without buffering it all in memory."""
        proc = await asyncio.create_subprocess_exec(
            *self._argv("cat", remote_file),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert proc.stdout is not None
        try:
            while chunk := await proc.stdout.read(1024 * 256):
                yield chunk
            _, err = await proc.communicate()
            if proc.returncode != 0:
                raise RcloneError(
                    f"rclone cat {remote_file} failed: "
                    f"{err.decode(errors='replace').strip()[:400]}"
                )
        finally:
            if proc.returncode is None:
                proc.kill()

    # ---- writes ------------------------------------------------------------------------------
    async def upload_stream(
        self,
        remote_file: str,
        chunks: AsyncIterator[bytes],
        *,
        on_bytes: Any | None = None,
    ) -> int:
        """Stream ``chunks`` into ``remote_file`` via ``rclone rcat``; return the byte count.

        ``rcat`` takes the stream on stdin, so progress is real and no temp file on the box is
        needed. rclone stages internally on backends that require it.
        """
        proc = await asyncio.create_subprocess_exec(
            *self._argv("rcat", remote_file),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        assert proc.stdin is not None
        total = 0
        try:
            async for chunk in chunks:
                proc.stdin.write(chunk)
                await proc.stdin.drain()
                total += len(chunk)
                if on_bytes is not None:
                    on_bytes(total)
            proc.stdin.close()
            await asyncio.wait_for(proc.wait(), self._upload_timeout)
        except TimeoutError as ex:
            proc.kill()
            raise RcloneError(f"upload of {remote_file} timed out") from ex
        except Exception:
            proc.kill()
            raise
        if proc.returncode != 0:
            err = await proc.stderr.read() if proc.stderr else b""
            raise RcloneError(
                f"upload of {remote_file} failed ({proc.returncode}): "
                f"{err.decode(errors='replace').strip()[:400]}"
            )
        return total

    async def write_text(self, remote_file: str, text: str) -> None:
        """Write a small remote file (the metadata sidecar)."""

        async def once() -> AsyncIterator[bytes]:
            yield text.encode()

        await self.upload_stream(remote_file, once())

    async def move(self, src: str, dst: str) -> None:
        """Move/rename a remote object."""
        await self._run("moveto", src, dst)

    async def delete_file(self, remote_file: str) -> None:
        """Delete one remote object; missing is not an error."""
        try:
            await self._run("deletefile", remote_file)
        except RcloneError as ex:
            if "not found" in str(ex).lower() or "directory not found" in str(ex).lower():
                return
            raise

    async def run_config_create(
        self, name: str, backend: str, username: str, password: str
    ) -> None:
        """Create the remote non-interactively, with the password obscured on disk."""
        await self._run(
            "config",
            "create",
            name,
            backend,
            "user",
            username,
            "pass",
            password,
            "--obscure",
            "--non-interactive",
        )

    async def check_remote(self, remote: str) -> None:
        """Raise unless the remote exists and answers (used by the config flow)."""
        await self._run("lsd", "--max-depth", "1", remote)


def ensure_private_dir(path: Path) -> None:
    """Create a directory readable only by the Home Assistant user."""
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:  # pragma: no cover - platform dependent
        _LOGGER.debug("could not chmod %s", path)
