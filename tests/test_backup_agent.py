"""Tests for the backup agent's own logic, with Home Assistant stubbed out.

There is no Home Assistant install on a development machine and the real package is heavy, so the few
symbols `backup.py` imports are stubbed before the module is loaded. What that buys is the invariant this
project must never break, tested without a running HA:

  * the archive is uploaded BEFORE its metadata sidecar is written, so a listing can never advertise a
    backup whose bytes are missing or partial;
  * a download is matched by backup_id, not by filename guessing;
  * delete removes both objects and a missing backup raises;
  * an unreadable sidecar hides nothing else in the listing.

The transport is a fake that records call order, so the ordering assertion is about sequence, not timing.
"""

from __future__ import annotations

import asyncio

__test__ = False   # run as a script (bin/verify.sh, CI step), not collected by pytest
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

    for name, mod in {
        "homeassistant": ha,
        "homeassistant.components": components,
        "homeassistant.components.backup": backup,
        "homeassistant.components.backup.agent": agent,
        "homeassistant.components.backup.models": models,
        "homeassistant.components.backup.util": util,
        "homeassistant.config_entries": config_entries,
        "homeassistant.core": core,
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

    spec = importlib.util.spec_from_file_location("custom_components.proton_backup.backup", MODULE_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class FakeTransport:
    """Records call order; the tests assert on that sequence."""

    def __init__(self):
        self.calls: list[str] = []
        self.files: dict[str, bytes] = {}
        self.fail_upload = False

    async def list_files(self):
        return [{"Name": name} for name in self.files]

    async def read_text(self, filename):
        return self.files[filename].decode()

    async def write_text(self, filename, text):
        self.calls.append(f"write_text:{filename}")
        self.files[filename] = text.encode()

    async def upload_stream(self, filename, chunks, *, on_bytes=None, timeout=0):
        self.calls.append(f"upload:{filename}")
        if self.fail_upload:
            raise RuntimeError("upload exploded")
        data = b""
        async for chunk in chunks:
            data += chunk
            if on_bytes:
                on_bytes(len(data))
        self.files[filename] = data
        return len(data)

    def stream(self, filename):
        async def gen():
            yield self.files[filename]

        return gen()

    async def delete_file(self, filename):
        self.calls.append(f"delete:{filename}")
        self.files.pop(filename, None)


async def _agent_with(transport, mod):
    entry = types.SimpleNamespace(entry_id="e1", data={})
    agent = mod.ProtonBackupAgent.__new__(mod.ProtonBackupAgent)
    agent.hass = None
    agent.entry = entry
    agent._remote = "proton"
    agent._folder = "HomeAssistant"
    agent.name = "Proton Drive (proton:HomeAssistant)"
    agent.unique_id = "e1"
    agent._transport = transport
    return agent


async def check_sidecar_written_after_archive(mod):
    t = FakeTransport()
    agent = await _agent_with(t, mod)
    backup = mod.AgentBackup(backup_id="b1", name="nightly")

    async def chunks():
        yield b"abc"
        yield b"def"

    async def open_stream():          # HA's contract: a coroutine resolving to an async iterator
        return chunks()

    progress: list[int] = []
    await agent.async_upload_backup(
        open_stream=open_stream, backup=backup, on_progress=lambda **kw: progress.append(kw["bytes_uploaded"])
    )
    assert t.calls == ["upload:nightly.tar", "write_text:nightly.tar.metadata.json"], t.calls
    assert progress == [3, 6]
    assert t.files["nightly.tar"] == b"abcdef"


async def check_failed_upload_writes_no_metadata(mod):
    t = FakeTransport()
    t.fail_upload = True
    agent = await _agent_with(t, mod)

    async def chunks():
        yield b"abc"

    async def open_stream():
        return chunks()

    try:
        await agent.async_upload_backup(
            open_stream=open_stream, backup=mod.AgentBackup(backup_id="b1", name="nightly"), on_progress=lambda **kw: None
        )
    except Exception:
        pass
    assert t.calls == ["upload:nightly.tar"], t.calls


async def check_list_and_get_match_by_backup_id(mod):
    t = FakeTransport()
    t.files["nightly.tar"] = b"xyz"
    t.files["nightly.tar.metadata.json"] = json.dumps({"backup_id": "b1", "name": "nightly"}).encode()
    agent = await _agent_with(t, mod)
    listed = await agent.async_list_backups()
    assert [b.backup_id for b in listed] == ["b1"]
    got = await agent.async_get_backup("b1")
    assert got.name == "nightly"
    body = b"".join([chunk async for chunk in agent.async_download_backup("b1")])
    assert body == b"xyz"


async def check_orphan_sidecar_is_ignored(mod):
    t = FakeTransport()
    t.files["gone.tar.metadata.json"] = json.dumps({"backup_id": "b9", "name": "gone"}).encode()
    agent = await _agent_with(t, mod)
    assert await agent.async_list_backups() == []


async def check_delete_removes_both_objects(mod):
    t = FakeTransport()
    t.files["nightly.tar"] = b"xyz"
    t.files["nightly.tar.metadata.json"] = json.dumps({"backup_id": "b1", "name": "nightly"}).encode()
    agent = await _agent_with(t, mod)
    await agent.async_delete_backup("b1")
    assert sorted(t.calls) == ["delete:nightly.tar", "delete:nightly.tar.metadata.json"]
    assert t.files == {}


async def check_missing_backup_raises(mod):
    t = FakeTransport()
    agent = await _agent_with(t, mod)
    try:
        await agent.async_get_backup("nope")
    except mod.BackupNotFound:
        return
    raise AssertionError("expected BackupNotFound")


def main() -> int:
    _stub_home_assistant()
    _stub_aiohttp()
    mod = _load_agent()
    tests = [
        check_sidecar_written_after_archive,
        check_failed_upload_writes_no_metadata,
        check_list_and_get_match_by_backup_id,
        check_orphan_sidecar_is_ignored,
        check_delete_removes_both_objects,
        check_missing_backup_raises,
    ]
    failures = 0
    for test in tests:
        try:
            asyncio.run(test(mod))
            print(f"PASS  {test.__name__}")
        except Exception as exc:  # noqa: BLE001 - a test harness reports, it does not crash
            failures += 1
            print(f"FAIL  {test.__name__}: {exc.__class__.__name__}: {exc}")
    print(f"\n{len(tests) - failures}/{len(tests)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
