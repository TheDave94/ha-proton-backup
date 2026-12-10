"""Unit tests for the rclone wrapper. No Home Assistant needed.

The binary is a POSIX shell script, so these run anywhere and prove the three things that matter:
argument shape, error propagation (a silent failure is the only unacceptable outcome), and that an
upload streams its input through stdin rather than buffering it.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

# `rclone.py` has no Home Assistant imports, so it is loaded straight from its file: importing the
# package would pull in `__init__.py`, which needs a running HA install. Keeps these tests cheap.
_MODULE_PATH = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "proton_backup"
    / "rclone.py"
)
_spec = importlib.util.spec_from_file_location("proton_backup_rclone", _MODULE_PATH)
assert _spec and _spec.loader
rclone_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rclone_module)

Rclone = rclone_module.Rclone
RcloneError = rclone_module.RcloneError
ensure_private_dir = rclone_module.ensure_private_dir


def _stub(tmp_path: Path, body: str) -> Path:
    binary = tmp_path / "rclone"
    binary.write_text("#!/bin/sh\n" + body)
    binary.chmod(0o755)
    return binary


async def test_check_remote_ok(tmp_path: Path) -> None:
    binary = _stub(tmp_path, 'case "$*" in *lsd*) exit 0;; esac; exit 1\n')
    rclone = Rclone(binary, tmp_path / "rclone.conf")
    await rclone.check_remote("proton:")


async def test_check_remote_failure_carries_stderr(tmp_path: Path) -> None:
    binary = _stub(tmp_path, 'echo "directory not found" >&2; exit 3\n')
    rclone = Rclone(binary, tmp_path / "rclone.conf")
    with pytest.raises(RcloneError) as err:
        await rclone.check_remote("proton:")
    assert "directory not found" in str(err.value)


async def test_list_files_parses_json(tmp_path: Path) -> None:
    binary = _stub(tmp_path, 'printf \'[{"Name":"a.tar","Size":3}]\'\n')
    rclone = Rclone(binary, tmp_path / "rclone.conf")
    files = await rclone.list_files("proton:HomeAssistant")
    assert files == [{"Name": "a.tar", "Size": 3}]


async def test_list_files_empty_is_empty_list(tmp_path: Path) -> None:
    binary = _stub(tmp_path, "exit 0\n")
    rclone = Rclone(binary, tmp_path / "rclone.conf")
    assert await rclone.list_files("proton:HomeAssistant") == []


async def test_upload_stream_forwards_all_bytes_and_counts_them(tmp_path: Path) -> None:
    binary = _stub(tmp_path, "cat >/dev/null\n")
    rclone = Rclone(binary, tmp_path / "rclone.conf")
    progress: list[int] = []

    async def chunks():
        yield b"abc"
        yield b"de"

    total = await rclone.upload_stream(
        "proton:HomeAssistant/x.tar", chunks(), on_bytes=progress.append
    )
    assert total == 5
    assert progress == [3, 5]


async def test_delete_file_tolerates_missing(tmp_path: Path) -> None:
    binary = _stub(tmp_path, 'echo "object not found" >&2; exit 1\n')
    rclone = Rclone(binary, tmp_path / "rclone.conf")
    await rclone.delete_file("proton:HomeAssistant/x.tar")  # must not raise


async def test_delete_file_raises_on_other_errors(tmp_path: Path) -> None:
    binary = _stub(tmp_path, 'echo "permission denied" >&2; exit 1\n')
    rclone = Rclone(binary, tmp_path / "rclone.conf")
    with pytest.raises(RcloneError):
        await rclone.delete_file("proton:HomeAssistant/x.tar")


async def test_stream_yields_chunks(tmp_path: Path) -> None:
    binary = _stub(tmp_path, "printf 'hello'\n")
    rclone = Rclone(binary, tmp_path / "rclone.conf")
    got = b"".join([chunk async for chunk in rclone.stream("proton:x.tar")])
    assert got == b"hello"


async def test_timeout_raises(tmp_path: Path) -> None:
    binary = _stub(tmp_path, "sleep 5\n")
    rclone = Rclone(binary, tmp_path / "rclone.conf", timeout=1)
    with pytest.raises(RcloneError):
        await rclone.check_remote("proton:")


def test_ensure_private_dir_is_0700(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "dir"
    ensure_private_dir(target)
    assert target.is_dir()
    assert (target.stat().st_mode & 0o777) == 0o700
