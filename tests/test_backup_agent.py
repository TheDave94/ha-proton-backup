"""The agent's invariants, tested with no Home Assistant install and no network.

There is no Home Assistant on a development machine and the real package is heavy, so the few
symbols `backup.py` imports are stubbed before the module is loaded. What that buys is what this
project must never break, measured without a running HA:

  * the archive is uploaded BEFORE its metadata sidecar is written, so a listing can never advertise
    a backup whose bytes are missing or partial, and a failed upload writes no sidecar at all;
  * a download is matched by backup_id, not by filename guessing, and a missing one raises;
  * the listing tolerates any shape the app sends (``{"name"}``, ``{"Name"}``, a bare string, junk),
    and one unreadable sidecar never hides the backups beside it;
  * delete removes exactly one backup's two objects, so pruning to N leaves the other backups whole.

The app is a fake that records call order, so the ordering assertion is about sequence, not timing.

Both entry points work: ``python3 tests/test_backup_agent.py`` (used by bin/verify.sh) and
``pytest tests``. The stubs are installed once at import and stay in ``sys.modules`` for the whole
process, so this has to stay the only test module that fakes Home Assistant.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import types
from pathlib import Path

MODULE_PATH = (
    Path(__file__).resolve().parents[1] / "custom_components" / "proton_backup" / "backup.py"
)


def _stub_home_assistant() -> None:
    """Install just enough of homeassistant.* for backup.py to import."""
    ha = types.ModuleType("homeassistant")
    components = types.ModuleType("homeassistant.components")
    backup = types.ModuleType("homeassistant.components.backup")
    agent = types.ModuleType("homeassistant.components.backup.agent")
    models = types.ModuleType("homeassistant.components.backup.models")
    util = types.ModuleType("homeassistant.components.backup.util")
    config_entries = types.ModuleType("homeassistant.config_entries")
    core = types.ModuleType("homeassistant.core")
    helpers = types.ModuleType("homeassistant.helpers")
    aiohttp_client = types.ModuleType("homeassistant.helpers.aiohttp_client")

    class BackupAgentError(Exception):
        pass

    class BackupNotFound(BackupAgentError):
        pass

    class BackupAgent:
        domain = ""
        name = ""
        unique_id = ""

    class AgentBackup:
        def __init__(self, backup_id="b1", name="nightly", **kwargs):
            self.backup_id = backup_id
            self.name = name

        def as_dict(self):
            return {"backup_id": self.backup_id, "name": self.name}

        @classmethod
        def from_dict(cls, data):
            return cls(backup_id=data["backup_id"], name=data["name"])

    backup.BackupAgentError = BackupAgentError
    backup.BackupNotFound = BackupNotFound
    agent.BackupAgent = BackupAgent
    models.AgentBackup = AgentBackup
    util.suggested_filename = lambda b: f"{b.name}.tar"
    core.callback = lambda fn: fn
    core.HomeAssistant = object
    config_entries.ConfigEntry = object
    aiohttp_client.async_get_clientsession = lambda hass: None

    for name, mod in {
        "homeassistant": ha,
        "homeassistant.components": components,
        "homeassistant.components.backup": backup,
        "homeassistant.components.backup.agent": agent,
        "homeassistant.components.backup.models": models,
        "homeassistant.components.backup.util": util,
        "homeassistant.config_entries": config_entries,
        "homeassistant.core": core,
        "homeassistant.helpers": helpers,
        "homeassistant.helpers.aiohttp_client": aiohttp_client,
    }.items():
        sys.modules[name] = mod


def _stub_aiohttp() -> None:
    aiohttp = types.ModuleType("aiohttp")
    aiohttp.ClientSession = object
    aiohttp.ClientTimeout = lambda **kwargs: None
    sys.modules["aiohttp"] = aiohttp


def _load_agent():
    for mod in ("custom_components", "custom_components.proton_backup"):
        sys.modules.pop(mod, None)
    pkg = types.ModuleType("custom_components.proton_backup")
    pkg.__path__ = [str(MODULE_PATH.parent)]
    sys.modules["custom_components"] = types.ModuleType("custom_components")
    sys.modules["custom_components"].__path__ = [str(MODULE_PATH.parents[1])]
    sys.modules["custom_components.proton_backup"] = pkg

    spec = importlib.util.spec_from_file_location(
        "custom_components.proton_backup.backup", MODULE_PATH
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


_stub_home_assistant()
_stub_aiohttp()
mod = _load_agent()
SidecarError = mod.SidecarError


class FakeApp:
    """Stands in for the paired app: same five operations, everything in memory."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.files: dict[str, bytes] = {}
        self.fail_upload: Exception | None = None
        self.fail_list: Exception | None = None
        self.listing: list[object] | None = None

    async def list_files(self) -> list[object]:
        if self.fail_list is not None:
            raise self.fail_list
        if self.listing is not None:
            return self.listing
        return [{"name": name} for name in self.files]

    async def download(self, name: str):
        # An async generator, like the real client: the error surfaces on first iteration.
        if name not in self.files:
            raise SidecarError(f"HTTP 404 for {name}")
        yield self.files[name]

    async def upload(self, name: str, chunks, *, on_bytes=None) -> int:
        self.calls.append(f"upload:{name}")
        if self.fail_upload is not None:
            raise self.fail_upload
        data = b""
        async for chunk in chunks:
            data += chunk
            if on_bytes is not None:
                on_bytes(len(data))
        self.files[name] = data
        return len(data)

    async def delete(self, name: str) -> None:
        self.calls.append(f"delete:{name}")
        self.files.pop(name, None)


def _agent(app: FakeApp):
    agent = mod.ProtonBackupAgent.__new__(mod.ProtonBackupAgent)
    agent.hass = None
    agent.entry = types.SimpleNamespace(entry_id="e1", data={})
    agent.name = "Proton Drive (proton:HomeAssistant)"
    agent.unique_id = "e1"
    agent._sidecar = app
    return agent


def _store(app: FakeApp, name: str, backup_id: str, body: bytes = b"xyz") -> None:
    app.files[f"{name}.tar"] = body
    app.files[f"{name}.tar.metadata.json"] = json.dumps(
        {"backup_id": backup_id, "name": name}
    ).encode()


async def test_metadata_is_written_after_the_archive() -> None:
    app = FakeApp()
    agent = _agent(app)

    async def chunks():
        yield b"abc"
        yield b"def"

    async def open_stream():  # HA's contract: a coroutine resolving to an async iterator
        return chunks()

    progress: list[int] = []
    await agent.async_upload_backup(
        open_stream=open_stream,
        backup=mod.AgentBackup(backup_id="b1", name="nightly"),
        on_progress=lambda **kw: progress.append(kw["bytes_uploaded"]),
    )
    assert app.calls == ["upload:nightly.tar", "upload:nightly.tar.metadata.json"], app.calls
    assert progress == [3, 6]
    assert app.files["nightly.tar"] == b"abcdef"


async def test_failed_upload_writes_no_metadata() -> None:
    app = FakeApp()
    app.fail_upload = SidecarError("upload failed: HTTP 500")
    agent = _agent(app)

    async def chunks():
        yield b"abc"

    async def open_stream():
        return chunks()

    try:
        await agent.async_upload_backup(
            open_stream=open_stream,
            backup=mod.AgentBackup(backup_id="b1", name="nightly"),
            on_progress=lambda **kw: None,
        )
    except mod.BackupAgentError:
        pass
    assert app.calls == ["upload:nightly.tar"], app.calls


async def test_failed_upload_raises_backup_agent_error() -> None:
    app = FakeApp()
    app.fail_upload = SidecarError("upload failed: HTTP 500")
    agent = _agent(app)

    async def chunks():
        yield b"abc"

    async def open_stream():
        return chunks()

    try:
        await agent.async_upload_backup(
            open_stream=open_stream,
            backup=mod.AgentBackup(backup_id="b1", name="nightly"),
            on_progress=lambda **kw: None,
        )
    except mod.BackupAgentError as ex:
        assert "HTTP 500" in str(ex)
        return
    raise AssertionError("a failed upload must raise BackupAgentError")


async def test_list_and_get_match_by_backup_id() -> None:
    app = FakeApp()
    _store(app, "nightly", "b1")
    agent = _agent(app)
    listed = await agent.async_list_backups()
    assert [b.backup_id for b in listed] == ["b1"]
    got = await agent.async_get_backup("b1")
    assert got.name == "nightly"
    body = b"".join([chunk async for chunk in agent.async_download_backup("b1")])
    assert body == b"xyz"


async def test_empty_folder_lists_nothing() -> None:
    agent = _agent(FakeApp())
    assert await agent.async_list_backups() == []


async def test_listing_tolerates_entry_shapes() -> None:
    app = FakeApp()
    for name, backup_id in (("a", "b1"), ("b", "b2"), ("c", "b3")):
        _store(app, name, backup_id)
    # The app's own shape, a capitalised key, a bare string, and three entries with no name at all.
    app.listing = [
        {"name": "a.tar"},
        {"name": "a.tar.metadata.json"},
        {"Name": "b.tar"},
        {"Name": "b.tar.metadata.json"},
        "c.tar",
        "c.tar.metadata.json",
        {"uid": "no-name"},
        42,
        None,
    ]
    listed = await _agent(app).async_list_backups()
    assert sorted(b.backup_id for b in listed) == ["b1", "b2", "b3"]


async def test_orphan_sidecar_is_ignored() -> None:
    app = FakeApp()
    app.files["gone.tar.metadata.json"] = json.dumps({"backup_id": "b9", "name": "gone"}).encode()
    assert await _agent(app).async_list_backups() == []


async def test_unreadable_metadata_hides_nothing() -> None:
    app = FakeApp()
    _store(app, "good", "b1")
    app.files["bad.tar"] = b"x"
    app.files["bad.tar.metadata.json"] = b"{not json"
    listed = await _agent(app).async_list_backups()
    assert [b.backup_id for b in listed] == ["b1"]


async def test_listing_failure_is_a_backup_agent_error() -> None:
    app = FakeApp()
    app.fail_list = SidecarError("list failed: HTTP 502")
    try:
        await _agent(app).async_list_backups()
    except mod.BackupAgentError as ex:
        assert "HTTP 502" in str(ex)
        return
    raise AssertionError("a failed listing must raise BackupAgentError")


async def test_delete_removes_both_objects() -> None:
    app = FakeApp()
    _store(app, "nightly", "b1")
    agent = _agent(app)
    await agent.async_delete_backup("b1")
    assert sorted(app.calls) == ["delete:nightly.tar", "delete:nightly.tar.metadata.json"]
    assert app.files == {}


async def test_prune_keeping_one_leaves_the_newest() -> None:
    """Retention is Home Assistant's: it deletes the oldest until N remain, one at a time."""
    app = FakeApp()
    for name, backup_id in (("one", "b1"), ("two", "b2"), ("three", "b3")):
        _store(app, name, backup_id, body=backup_id.encode())
    agent = _agent(app)
    for backup_id in ("b1", "b2"):
        await agent.async_delete_backup(backup_id)
    assert [b.backup_id for b in await agent.async_list_backups()] == ["b3"]
    assert sorted(app.files) == ["three.tar", "three.tar.metadata.json"]
    body = b"".join([chunk async for chunk in agent.async_download_backup("b3")])
    assert body == b"b3"


async def test_missing_backup_raises() -> None:
    agent = _agent(FakeApp())
    try:
        await agent.async_get_backup("nope")
    except mod.BackupNotFound:
        return
    raise AssertionError("expected BackupNotFound")


TESTS = [
    test_metadata_is_written_after_the_archive,
    test_failed_upload_writes_no_metadata,
    test_failed_upload_raises_backup_agent_error,
    test_list_and_get_match_by_backup_id,
    test_empty_folder_lists_nothing,
    test_listing_tolerates_entry_shapes,
    test_orphan_sidecar_is_ignored,
    test_unreadable_metadata_hides_nothing,
    test_listing_failure_is_a_backup_agent_error,
    test_delete_removes_both_objects,
    test_prune_keeping_one_leaves_the_newest,
    test_missing_backup_raises,
]


def main() -> int:
    failures = 0
    for test in TESTS:
        try:
            asyncio.run(test())
            print(f"PASS  {test.__name__}")
        except Exception as exc:
            failures += 1
            print(f"FAIL  {test.__name__}: {exc.__class__.__name__}: {exc}")
    print(f"\n{len(TESTS) - failures}/{len(TESTS)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
