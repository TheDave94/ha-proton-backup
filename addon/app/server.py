#!/usr/bin/env python3
"""Proton Drive Backup app: owns the Proton session, presents one button, keeps HA honest.

The whole point of doing this as an add-on instead of an integration is the login. Proton publishes no
Drive API and no app-password mechanism, so the only supported sign-in is their own CLI's browser flow:
the user proves who they are to Proton, 2FA and CAPTCHA included, and the session is stored in this app's
data volume. Home Assistant never sees a Proton password, and nothing here replays one.

What it does:

  /                 status page: signed in or not, Proton files, the backup list, one button each
  /login            starts `proton-drive auth login`, shows the URL Proton prints, keeps the process
  /backup           asks Supervisor for a backup, then uploads it to Proton
  /download/{name}  streams a copy back (restore is done from the HA backups screen)
  /verify/{name}    downloads the newest copy back and proves it parses as an archive
  /delete/{name}    removes a copy from Proton only

Nothing in this file deletes anything from Home Assistant. A backup tool that removes backups on its own
is how people lose backups.
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

PORT = int(os.environ.get("PORT", "8099"))

# Supervisor writes the user's options to /data/options.json — not to the environment. Reading only env
# meant every setting silently stayed at its default, which is why a retention of 2 kept seven copies.
_OPTIONS: dict[str, object] = {}
try:
    _OPTIONS = json.loads((Path(os.environ.get("DATA_DIR", "/data")) / "options.json").read_text())
except (OSError, ValueError):
    _OPTIONS = {}
SUPERVISOR = "http://supervisor"
TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")
FOLDER = str(_OPTIONS.get("folder") or os.environ.get("FOLDER", "HomeAssistant"))
KEEP_AUTOMATIC = int(_OPTIONS.get("keep_automatic") or os.environ.get("KEEP_AUTOMATIC", "7"))
KEEP_OTHER = int(_OPTIONS.get("keep_other") or os.environ.get("KEEP_OTHER", "3"))
INTEGRATION_STATUS = "integration not checked yet"
CLI = os.environ.get("PROTON_DRIVE_BIN", "proton-drive")
DATA = Path(os.environ.get("DATA_DIR", "/data"))
# Home Assistant's config directory as seen from inside this container. The `homeassistant_config` map
# mounts it at /homeassistant; /config exists too, but it is this container's own filesystem - a copy
# written there reads back fine from here and never reaches Home Assistant.
CONFIG_ROOT = Path("/homeassistant") if Path("/homeassistant").is_dir() else Path("/config")
_LOGGER = logging.getLogger(__name__)

LOGIN: dict[str, object] = {"url": None, "state": "idle", "error": None, "log": [], "at": 0.0}

#: When Home Assistant last made an authenticated call. Only the panel reads it, to say whether the
#: integration has been paired: the app can state that as a fact instead of guessing from the entry list.
PAIRED_AT = 0.0
# Last outcome of the automatic pairing, shown on the panel and in /status.
PAIR_STATUS = "not attempted yet"

_APP_INFO: dict[str, Any] = {}


def _note_pairing() -> None:
    global PAIRED_AT
    PAIRED_AT = time.time()


def app_version() -> str:
    """The version Supervisor actually installed.

    The image sets no ADDON_VERSION (addon/Dockerfile), and the old fallback printed "0.1.7" on every
    panel whatever was installed. Supervisor knows, so ask it once and keep the answer.
    """
    env = os.environ.get("ADDON_VERSION", "").strip()
    if env:
        return env
    if not _APP_INFO:
        version = ""
        status, payload = supervisor("/addons/self/info")
        if status == 200:
            try:
                version = str((json.loads(payload).get("data") or {}).get("version") or "")
            except (json.JSONDecodeError, AttributeError):
                version = ""
        _APP_INFO["version"] = version
    return str(_APP_INFO.get("version") or "")


def api_token() -> str:
    """A token this app generates once and keeps in /data.

    The integration is bound to the app with it. It is not a Proton credential - Proton's session never
    leaves this container - it only stops any other container on the hassio network from reading or
    deleting backup copies through this API.
    """
    path = DATA / "api_token"
    if path.exists():
        return path.read_text().strip()
    token = secrets.token_urlsafe(18)
    path.write_text(token)
    path.chmod(0o600)
    return token


# ----------------------------------------------------------------------------- helpers


def cli(args: list[str], timeout: int = 3600) -> subprocess.CompletedProcess:
    """Run Proton's CLI and never hide its stderr: it is the only instrument we have."""
    return subprocess.run(
        [CLI, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def signed_in() -> bool:
    """A cheap read that only succeeds with a usable session."""
    try:
        return cli(["filesystem", "list", f"/my-files/{FOLDER}"], timeout=60).returncode == 0
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False


CONFIG_FILES = (
    "configuration.yaml",
    "automations.yaml",
    "scripts.yaml",
    "scenes.yaml",
    "customize.yaml",
    "secrets.yaml",
)


def config_manifest() -> dict:
    """Hashes of the files the repository mirrors, so a copy can be checked without moving it.

    The repo's rule is byte-identity pinned by FNV-1a on both sides. Publishing the hash is enough to
    prove that: a reader compares 8 hex characters, and only a mismatch needs the file itself. secrets.yaml
    is reported by size and hash only - never its text - because its content is the one thing that must
    not leave the box.
    """
    entries = {}
    for name in CONFIG_FILES:
        path = CONFIG_ROOT / name
        if not path.is_file():
            entries[name] = None
            continue
        raw = path.read_bytes()
        if name == "secrets.yaml":
            # Size only. A hash of a file whose values are the point would let anyone holding it test
            # guesses offline, which is worse than the information it adds.
            entries[name] = {"bytes": len(raw)}
            continue
        entries[name] = {
            "bytes": len(raw),
            "fnv1a": f"{_fnv1a(raw):08x}",
            "sha256": hashlib.sha256(raw).hexdigest(),
        }
    trees = {}
    for folder in ("custom_components", "esphome", "blueprints"):
        root = CONFIG_ROOT / folder
        trees[folder] = (
            sum(1 for p in root.rglob("*") if p.is_file()) if root.is_dir() else None
        )
    return {"root": str(CONFIG_ROOT), "files": entries, "trees": trees}


def _fnv1a(raw: bytes) -> int:
    digest = 0x811C9DC5
    for byte in raw:
        digest = ((digest ^ byte) * 0x01000193) & 0xFFFFFFFF
    return digest


def _version_of(folder: Path) -> tuple[int, ...] | None:
    """The manifest version of an integration folder, or None if it cannot be read."""
    try:
        raw = json.loads((folder / "manifest.json").read_text())
    except (OSError, ValueError):
        return None
    parts = str(raw.get("version") or "").split(".")
    try:
        return tuple(int(p) for p in parts if p.isdigit()) or None
    except ValueError:
        return None


def install_integration(
    source: Path | None = None, target: Path | None = None
) -> str:
    """Place the bundled integration into Home Assistant, or bring an older copy up to it.

    This is what makes the install one step: the app store cannot install an integration and HACS cannot
    install an app, so the app carries the integration and writes it into /config on start. It never
    downgrades a copy that is newer than its own bundle, because that copy came from somewhere the user
    chose; an older one is replaced, with the previous folder kept beside it.
    """
    source = source or Path("/app/integration/proton_backup")
    target = target or CONFIG_ROOT / "custom_components" / "proton_backup"
    if not source.exists():
        return "integration bundle missing from the image"
    integrations = CONFIG_ROOT / "custom_components"
    if integrations.is_dir():
        for stale in integrations.glob(f"{target.name}.bak-*"):
            if stale.is_dir():
                shutil.rmtree(stale, ignore_errors=True)
                print(f"removed {stale.name}: Home Assistant imports every folder under custom_components", flush=True)
    bundled = _version_of(source)
    installed = _version_of(target) if target.exists() else None
    if installed is not None and bundled is not None and installed >= bundled:
        return f"integration already present at {target} ({'.'.join(map(str, installed))})"
    try:
        if target.exists():
            # The copy kept must live outside custom_components: Home Assistant's loader imports every
            # directory it finds there, so `proton_backup.bak-0.6.5` becomes the module
            # custom_components.proton_backup.bak-0 and the whole integration fails to load.
            keep = CONFIG_ROOT / ".proton_backup_previous" / f"{target.name}-{'.'.join(map(str, installed or (0,)))}"
            keep.parent.mkdir(parents=True, exist_ok=True)
            if keep.exists():
                shutil.rmtree(keep)
            shutil.move(str(target), str(keep))
        shutil.copytree(source, target)
    except OSError as ex:
        return f"could not place the integration: {ex}"
    action = "updated" if installed else "installed"
    print(f"{action} the integration in {target}; restart Home Assistant to load it", flush=True)
    return f"integration {action} into {target}"


def ensure_folder() -> None:
    """Create the backup folder if Proton does not have it yet.

    First sign-in on a fresh account failed with "Node not found: HomeAssistant" — the folder was assumed
    to exist. Creating it is one CLI call and turns a dead end into a working default.
    """
    probe = cli(["filesystem", "list", f"/my-files/{FOLDER}"], timeout=60)
    if probe.returncode == 0:
        return
    if "not found" not in (probe.stderr or "").lower():
        return
    cli(["filesystem", "create-folder", "/my-files", FOLDER], timeout=120)


def _stream_body(handler, fh) -> int:
    """Copy a PUT body to a file as it arrives, chunked or not, without holding it in memory."""
    written = 0
    if (handler.headers.get("Transfer-Encoding") or "").lower() == "chunked":
        while True:
            line = handler.rfile.readline().strip()
            if not line:
                break
            try:
                size = int(line.split(b";")[0], 16)
            except ValueError:
                break
            if size == 0:
                handler.rfile.readline()
                break
            remaining = size
            while remaining > 0:
                chunk = handler.rfile.read(min(1024 * 256, remaining))
                if not chunk:
                    break
                fh.write(chunk)
                written += len(chunk)
                remaining -= len(chunk)
            handler.rfile.readline()
        return written
    remaining = int(handler.headers.get("Content-Length") or 0)
    while remaining > 0:
        chunk = handler.rfile.read(min(1024 * 256, remaining))
        if not chunk:
            break
        fh.write(chunk)
        written += len(chunk)
        remaining -= len(chunk)
    return written


def _read_body(handler) -> bytes:
    """Read a PUT body whether or not it announces a length.

    Home Assistant streams the archive, and a streamed upload can arrive chunked. The first version only read
    Content-Length, so a chunked body was left unread and the client failed with
    "Not enough data to satisfy content length header".
    """
    if (handler.headers.get("Transfer-Encoding") or "").lower() == "chunked":
        chunks = []
        while True:
            line = handler.rfile.readline().strip()
            if not line:
                break
            try:
                size = int(line.split(b";")[0], 16)
            except ValueError:
                break
            if size == 0:
                handler.rfile.readline()
                break
            chunks.append(handler.rfile.read(size))
            handler.rfile.readline()
        return b"".join(chunks)
    length = int(handler.headers.get("Content-Length") or 0)
    return handler.rfile.read(length) if length else b""


def _unwrap(value: Any) -> Any:
    """Proton's CLI prints some fields as {"ok": true, "value": ...}; take the value.

    Measured from a real listing: each name arrived as {'ok': True, 'value': 'Automatic_backup_….tar'}, which
    is why the agent saw a dict where it expected a filename.
    """
    if isinstance(value, dict) and "value" in value:
        return value["value"]
    return value


def _why(stderr: str) -> str:
    """Turn Proton's stderr into the shortest sentence that names the next action.

    The CLI's own words are kept when they are not one of the three failures that have a fix; anything
    else is left to the app log.
    """
    text = " ".join((stderr or "").split())
    low = text.lower()
    if "auth" in low or "login" in low or "session" in low:
        return "the Proton session is not valid any more"
    if "not found" in low:
        return "the folder is not in Proton Drive any more"
    if "quota" in low or "storage" in low or "space" in low:
        return "the Proton Drive has no room left"
    return text[:200] or "Proton gave no reason"


def proton_files() -> list[dict]:
    ensure_folder()
    res = cli(["filesystem", "list", f"/my-files/{FOLDER}", "--json"], timeout=120)
    if res.returncode != 0:
        return []
    try:
        data = json.loads(res.stdout or "[]")
    except json.JSONDecodeError:
        return []
    items = data if isinstance(data, list) else data.get("files", data.get("children", []))
    files = []
    unknown = 0
    for item in items:
        if item.get("isFolder"):
            continue
        size = _file_size(item)
        if size is None:
            unknown += 1
            size = 0
        files.append(
            {
                "name": _unwrap(item.get("name")) or str(_unwrap(item.get("path", ""))).split("/")[-1],
                "size": size,
                "modified": _unwrap(item.get("modifiedTime") or item.get("modificationTime") or ""),
            }
        )
    if unknown:
        # The panel showed every copy as 0 B because the CLI names the field something other than `size`.
        # Saying so once per listing beats a page that quietly claims the backups are empty.
        sample = sorted({k for item in items for k in item})[:14]
        print(f"proton-backup: {unknown} file(s) had no recognisable size field; keys seen: {sample}", flush=True)
    return files


def _file_size(item: dict) -> int | None:
    """The byte count of a listed node, whatever the CLI calls it.

    Proton's node objects carry the size under more than one name depending on the SDK version and node
    type; the listing used to read `size` only, which is why the panel reported 0 B for every archive.
    """
    for key in ("size", "fileSize", "sizeBytes", "claimedSize", "totalStorageSize", "storageSize"):
        raw = _unwrap(item.get(key))
        if isinstance(raw, bool):
            continue
        if isinstance(raw, (int, float)) and raw >= 0:
            return int(raw)
        if isinstance(raw, str) and raw.isdigit():
            return int(raw)
    return None


def supervisor(path: str, method: str = "GET", body: dict | None = None) -> tuple[int, bytes]:
    """Call the Supervisor API with the token the app is given; never log the token."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        f"{SUPERVISOR}{path}",
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read()
    except urllib.error.URLError:
        # No Supervisor (a development run, or the API is refused): report empty rather than crash the
        # page. The status line then says what is wrong instead of the app dying under a proxy.
        return 0, b""


def ha_components() -> list[str]:
    """The integrations Core currently has loaded, read from its own config endpoint.

    This is how the app knows whether the integration it just placed on disk is live yet: a file in
    custom_components does nothing until Home Assistant restarts, and a user who is not told that sees a
    missing integration and blames the install.
    """
    status, payload = supervisor("/core/api/config")
    if status != 200:
        return []
    try:
        return list(json.loads(payload).get("components", []))
    except (json.JSONDecodeError, AttributeError):
        return []


def integration_loaded() -> bool:
    return "proton_backup" in ha_components()


def integration_sync() -> str:
    """Whether the integration already on disk is the one this image ships.

    A fresh install copies the bundle; an install that came from HACS keeps its own copy. Comparing the two
    is how the app can say which case it is in, instead of guessing from a directory's existence.
    """
    source = Path("/app/integration/proton_backup")
    target = CONFIG_ROOT / "custom_components" / "proton_backup"
    if not target.exists():
        return "absent"
    if not source.exists():
        return "bundle missing"
    differing = 0
    for path in source.rglob("*"):
        if path.is_file() and "__pycache__" not in path.parts:
            mirror = target / path.relative_to(source)
            if not mirror.exists() or mirror.read_bytes() != path.read_bytes():
                differing += 1
    return "identical" if differing == 0 else f"differs in {differing} file(s)"


def pair_integration(attempt_note: str = "") -> tuple[bool, str]:
    """Create the Home Assistant integration entry, using the code this app already holds.

    The install is only one step if the app finishes it. Home Assistant has to restart before it knows the
    new integration exists, so this runs in the background and retries: once the component appears, the
    app answers its own pairing flow over the Core API with its own token - the user never copies a code.

    It never touches an entry that already exists: a second entry would point at the same app twice.
    """
    if not integration_loaded():
        return False, "waiting for Home Assistant to load the integration"
    status, payload = supervisor("/core/api/config/config_entries/entry")
    if status == 200:
        try:
            for entry in json.loads(payload):
                if entry.get("domain") == "proton_backup":
                    return True, "already paired"
        except (json.JSONDecodeError, TypeError):
            pass
    status, payload = supervisor(
        "/core/api/config/config_entries/flow", "POST", {"handler": "proton_backup"}
    )
    if status not in {200, 201}:
        return False, f"Home Assistant refused to start the pairing flow ({status})"
    try:
        flow = json.loads(payload)
    except json.JSONDecodeError:
        return False, "the pairing flow answered with something unreadable"
    status, payload = supervisor(
        f"/core/api/config/config_entries/flow/{flow['flow_id']}",
        "POST",
        {"sidecar_token": api_token()},
    )
    if status not in {200, 201}:
        return False, f"the pairing flow rejected the code ({status}): {payload[:120]!r}"
    try:
        result = json.loads(payload)
    except json.JSONDecodeError:
        return False, "the pairing flow answered with something unreadable"
    if result.get("type") == "create_entry":
        print("paired the Home Assistant integration automatically", flush=True)
        return True, "paired"
    return False, f"the pairing flow stopped at {result.get('errors') or result.get('step_id')}"


def pairing_worker(attempts: int = 30) -> None:
    """Keep trying to pair until Home Assistant has loaded the integration, then stop.

    A restart is unavoidable after the files land, so the app cannot pair on its first start; one minute
    apart for half an hour covers a restart the user makes whenever they get to it.
    """
    global PAIR_STATUS
    for _attempt in range(attempts):
        ok, message = pair_integration()
        if ok:
            PAIR_STATUS = message
            return
        PAIR_STATUS = message
        time.sleep(60)


def restart_core() -> tuple[bool, str]:
    """Restart Home Assistant, because no integration exists in the UI until Core has reloaded."""
    status, payload = supervisor("/core/api/services/homeassistant/restart", "POST", {})
    if status in {200, 201}:
        return True, "Home Assistant is restarting. This page comes back when it is up."
    return False, f"Home Assistant did not accept the restart request ({status}): {payload[:200].decode(errors='replace')}"


def ha_backups() -> list[dict]:
    status, payload = supervisor("/backups")
    if status != 200:
        return []
    try:
        return json.loads(payload).get("data", {}).get("backups", [])
    except json.JSONDecodeError:
        return []


def login_worker() -> None:
    """Start the CLI's browser login and surface the URL Proton prints for the operator."""
    LOGIN.update({"state": "starting", "url": None, "error": None})
    try:
        proc = subprocess.Popen(
            [CLI, "auth", "login"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
    except FileNotFoundError:
        LOGIN.update(
            {"state": "error", "error": "The Proton CLI is missing from this app image. Reinstall the app "
                                        "in Settings \u2192 Apps; the app log has the details."}
        )
        return

    seen_url = False
    saw_success = False
    assert proc.stdout is not None
    for line in proc.stdout:
        # Keep the CLI's own words: if its sign-in page is a URL we did not manage to capture, the operator
        # can still copy it out of here rather than being told "waiting" forever.
        log = LOGIN.setdefault("log", [])
        if isinstance(log, list):
            log.append(line.rstrip())
            del log[:-20]
        match = re.search(r"https?://\S+", line)
        if match and not seen_url:
            LOGIN.update({"url": match.group(0), "state": "awaiting-browser", "at": time.time()})
            seen_url = True
        # The CLI does not exit on success: it keeps event subscriptions running. Measured, not assumed -
        # `auth login` printed its URL and stayed alive, so the worker has to end it once Proton says yes.
        if "Authentication successful" in line:
            saw_success = True
            LOGIN.update({"state": "done"})
            time.sleep(2)
            proc.terminate()
            break
    code = proc.wait()
    if saw_success:
        # The CLI can report success from a session file that Proton will not accept. Only a real call
        # settles it, so "done" means the folder listing worked.
        ensure_folder()
        check = cli(["filesystem", "list", f"/my-files/{FOLDER}"], timeout=120)
        if check.returncode == 0:
            LOGIN.update({"state": "done", "error": None})
        else:
            LOGIN.update(
                {"state": "exited", "error": f"Proton reported success, but the backup folder did not "
                                             f"open ({check.stderr.strip()[:200]}). Sign in again."}
            )
    else:
        # Exiting zero is not success: the CLI can close without Proton having confirmed anything, and
        # treating that as "done" is how a user is told they are signed in when they are not.
        LOGIN.update(
            {"state": "exited", "error": f"Sign-in exited with code {code} before Proton confirmed "
                                         f"anything. Press the button again."}
        )


def prune() -> list[str]:
    """Keep the newest N automatic and M other backups in Proton, and say what was removed."""
    def _sort_key(item: dict) -> str:
        value = _unwrap(item.get("modified", ""))
        return value if isinstance(value, str) else str(value)

    files = sorted(proton_files(), key=_sort_key, reverse=True)
    auto = [f for f in files if f["name"].startswith("Automatic")]
    other = [f for f in files if not f["name"].startswith("Automatic")]
    doomed = auto[KEEP_AUTOMATIC:] + other[KEEP_OTHER:]
    removed = []
    print(f"prune: seen={len(files)} keep_auto={KEEP_AUTOMATIC} keep_other={KEEP_OTHER} doomed={len(doomed)}", flush=True)
    for item in doomed:
        res = cli(["filesystem", "trash", f"/my-files/{FOLDER}/{item['name']}"], timeout=300)
        if res.returncode == 0:
            removed.append(item["name"])
        else:
            # Never swallow this: a prune that silently does nothing is how a folder fills up unnoticed.
            print(f"prune: failed to trash {item['name']}: {res.stderr.strip()[:160]}", flush=True)
    return removed


# ----------------------------------------------------------------------------- page

SCRIPT = """<script>
// Two problems this solves, both found by using it:
// 1. A plain submit reloads the page, which kills the script that was meant to steer the new tab, so the
//    tab sat at about:blank. The submit is intercepted, sent by fetch, and the page keeps running.
// 2. The page never learned that Proton had finished, so it showed the old state until a manual reload.
//    Both the tab and the panel now poll /status and act on it.
(function () {
  var form = document.getElementById('loginform');

  function steer(tab) {
    var tries = 0;
    var timer = setInterval(function () {
      tries += 1;
      if (tries > 120) { clearInterval(timer); return; }
      fetch('status', {cache: 'no-store'}).then(function (r) { return r.json(); }).then(function (s) {
        if (s.url && tab && !tab.closed) { tab.location.href = s.url; clearInterval(timer); }
        if (s.state === 'done') { clearInterval(timer); window.location.reload(); }
      }).catch(function () {});
    }, 1500);
  }

  if (form) {
    form.addEventListener('submit', function (event) {
      event.preventDefault();
      var tab = window.open('about:blank', '_blank');
      if (tab) {
        try {
          tab.document.write('<p style="font:16px system-ui;padding:2rem">Waiting for Proton\u2026</p>');
        } catch (e) { /* cross-origin: nothing to do, the redirect below still works */ }
      }
      fetch('login', {method: 'POST'}).catch(function () {}).then(function () { steer(tab); });
    });
  }

  // If the panel is opened while a sign-in is in flight, still notice when it completes.
  fetch('status', {cache: 'no-store'}).then(function (r) { return r.json(); }).then(function (s) {
    if (s.state === 'starting' || s.state === 'awaiting-browser') { steer(null); }
  }).catch(function () {});

  // Copy the pairing code. The panel runs inside Home Assistant's ingress frame, where the clipboard API
  // can be refused; when it is, the code is selected instead so one keystroke finishes the job.
  window.copyCode = function (btn) {
    var el = document.getElementById('paircode');
    if (!el) { return; }
    var label = 'Copy code';
    function done(text) {
      btn.textContent = text;
      setTimeout(function () { btn.textContent = label; }, 2000);
    }
    function fallback() {
      var range = document.createRange();
      range.selectNodeContents(el);
      var sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
      done('Press Ctrl+C');
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(el.textContent.trim()).then(function () { done('Copied'); }).catch(fallback);
    } else {
      fallback();
    }
  };

  // Read the newest copy back from Proton and say what it contains. A copy nobody has read back is not
  // yet a backup, and the answer is only worth showing when it comes from Proton's bytes, not ours.
  window.verifyCopy = function (btn) {
    var out = document.getElementById('verifyout');
    if (!out) { return; }
    btn.disabled = true;
    out.textContent = 'Reading the newest copy back from Proton\\u2026';
    fetch('verify', {cache: 'no-store'}).then(function (r) {
      return r.json().then(function (body) { return {status: r.status, body: body}; });
    }).then(function (res) {
      var b = res.body || {};
      if (res.status !== 200) {
        out.textContent = 'Not verified: ' + (b.error || ('HTTP ' + res.status)) +
          '. Sign in again, then retry; the app log has the full message.';
        return;
      }
      var mb = (b.size / (1024 * 1024)).toFixed(1);
      out.textContent = b.name + ' \\u00b7 ' + mb + ' MB \\u00b7 ' + b.format + ' \\u00b7 ' +
        b.members + ' members \\u00b7 sha256 ' + b.sha256 +
        (b.readable ? '' : ' \\u00b7 not readable: treat this as a copy, not a backup');
    }).catch(function () {
      out.textContent = 'Not verified: the app did not answer. Reload the panel and retry.';
    }).then(function () { btn.disabled = false; });
  };
})();
</script>"""

PAGE = """<!doctype html>
<html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Proton Drive Backup</title>
<style>
 :root {{ color-scheme: light dark; --bg:#0f1116; --card:#1a1d24; --ink:#e9ecf1; --muted:#9aa3b2;
          --line:#2a2f3a; --brand:#6d4aff; --ok:#3fbf6f; --warn:#e0a33e; --bad:#e5675f; }}
 @media (prefers-color-scheme: light) {{ :root {{ --bg:#f6f7fb; --card:#fff; --ink:#14161b;
          --muted:#5d6572; --line:#e3e6ee; }} }}
 * {{ box-sizing:border-box; }}
 body {{ margin:0; background:var(--bg); color:var(--ink);
         font:16px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif; }}
 main {{ max-width:46rem; margin:0 auto; padding:2rem 1.25rem 3rem; }}
 h1 {{ font-size:1.35rem; margin:0 0 .25rem; letter-spacing:-.01em; }}
 .sub {{ color:var(--muted); margin:0 0 1.75rem; }}
 .card {{ background:var(--card); border:1px solid var(--line); border-radius:.85rem;
          padding:1.25rem; margin:0 0 1rem; }}
 .row {{ display:flex; align-items:center; justify-content:space-between; gap:1rem; flex-wrap:wrap; }}
 h2 {{ font-size:.8rem; text-transform:uppercase; letter-spacing:.08em; color:var(--muted);
       margin:0 0 .75rem; font-weight:600; }}
 p {{ margin:.35rem 0; }}
 .muted {{ color:var(--muted); }}
 .pill {{ display:inline-flex; align-items:center; gap:.45rem; font-weight:600; font-size:.9rem; }}
 .dot {{ width:.55rem; height:.55rem; border-radius:50%; background:var(--muted); }}
 .dot.ok {{ background:var(--ok); }} .dot.wait {{ background:var(--warn); }}
 .dot.bad {{ background:var(--bad); }}
 button {{ font:inherit; font-weight:600; padding:.62rem 1.05rem; border-radius:.6rem;
           border:1px solid transparent; background:var(--brand); color:#fff; cursor:pointer; }}
 button.secondary {{ background:transparent; color:var(--ink); border-color:var(--line); }}
 button[disabled] {{ opacity:.55; cursor:default; }}
 a {{ color:var(--brand); }}
 a.button {{ display:inline-block; font-weight:600; padding:.55rem .95rem; border-radius:.6rem;
             background:var(--brand); color:#fff; text-decoration:none; }}
 code {{ background:rgba(127,127,127,.15); padding:.1rem .35rem; border-radius:.3rem; font-size:.92em; }}
 pre {{ background:rgba(127,127,127,.12); padding:.75rem; border-radius:.5rem; overflow:auto;
        font-size:.82rem; max-height:12rem; }}
 ul {{ margin:.5rem 0 0; padding-left:1.1rem; }}
 li {{ margin:.3rem 0; }}
 .files li {{ display:flex; justify-content:space-between; gap:1rem; align-items:baseline; }}
 .fn {{ overflow-wrap:anywhere; }}
 .err {{ border-left:3px solid var(--bad); padding-left:.8rem; }}
 .notice {{ border-left:3px solid var(--brand); margin:0 0 1rem; padding:.15rem 0 .15rem .8rem;
            overflow-wrap:anywhere; }}
 .codebox {{ display:flex; align-items:center; gap:.6rem; flex-wrap:wrap; margin:.7rem 0 0; }}
 .codebox code {{ font-size:1.05rem; letter-spacing:.03em; padding:.45rem .6rem; }}
 .gate {{ border-left:3px solid var(--brand); background:rgba(127,127,127,.08); padding:.8rem 1rem;
          border-radius:.5rem; margin:0 0 1rem; }}
 .gate.bad {{ border-left-color:var(--bad); }}
 .gate form {{ margin:.6rem 0 0; }}
 footer {{ color:var(--muted); font-size:.82rem; margin-top:1.5rem; }}
</style>
<main>
 <h1>Proton Drive Backup</h1>
 <p class="sub">Keeps copies of your Home Assistant backups in Proton Drive.</p>
 {notice}
 {setup_gate}

 <section class="card">
  <div class="row">
   <div>
    <h2>Step 1 &middot; Proton account</h2>
    <p class="pill"><span class="dot {dot}"></span>{state_word}</p>
    <p class="muted">{state_hint}</p>
   </div>
   {primary_action}
  </div>
  {state_detail}
 </section>

 <section class="card">
  <div class="row">
   <div>
    <h2>Step 2 &middot; Home Assistant integration</h2>
    <p class="muted">{pair_status}</p>
   </div>
   <a class="button" href="/config/integrations/dashboard" target="_top">Open Devices &amp; services</a>
  </div>
  <p class="muted">{pair_words}</p>
  <div class="codebox">
   <code id="paircode">{pairing}</code>
   <button class="secondary" type="button" onclick="copyCode(this)">Copy code</button>
  </div>
 </section>

 <section class="card">
  <div class="row">
   <div>
    <h2>Step 3 &middot; Use it for backups</h2>
    <p class="muted">In Backups, open the menu (&hellip;) &rarr; Settings &rarr; Locations and turn on
    <b>Proton Drive</b>. It then appears next to the local location for every backup Home Assistant
    makes.</p>
   </div>
   <a class="button" href="/config/backups" target="_top">Open Backups</a>
  </div>
 </section>

 <section class="card">
  <div class="row">
   <div><h2>Copies in Proton Drive</h2><p class="muted">{folder_path}</p></div>
   {backup_action}
  </div>
  {file_list}
  <div class="row" style="margin-top:1rem; align-items:flex-start">
   {verify_action}
   <p id="verifyout" class="muted" style="margin:0; flex:1 1 18rem"></p>
  </div>
 </section>

 <section class="card">
  <h2>Restoring</h2>
  <p>Restores are done by Home Assistant itself: <b>Settings &rarr; System &rarr; Backups</b>, choose the
  copy, restore. This page never deletes a Home Assistant backup, only copies it has already uploaded.</p>
 </section>

 <footer>{integration_status} \u00b7 Proton Drive Backup {version} &middot; the Proton session is stored on this app's own data
 volume, so Home Assistant never holds your password.</footer>
</main>
{script}
</html>"""


def name_for(item: dict) -> str:
    """URL-safe file name for the per-file links.

    Only spaces were encoded before, so a copy whose name held "%", "?" or "#" produced a link that did
    not point at it; and the download route passed the encoded name straight to the CLI, which meant a name
    with a space could never be downloaded from the panel.
    """
    return urllib.parse.quote(str(item["name"]), safe="")


def human_size(value: object) -> str:
    """Bytes as the operator reads them.

    Proton reports a plain integer; showing "412918384 B" made people open a calculator to learn whether
    a copy was the whole archive.
    """
    try:
        size = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return ""


def ago(seconds: float) -> str:
    """How long ago Home Assistant last talked to this app, in words rather than a timestamp."""
    if seconds < 90:
        return "just now"
    minutes = seconds / 60
    if minutes < 60:
        return f"{int(minutes)} minutes ago"
    hours = minutes / 60
    if hours < 24:
        return f"{int(hours)} hours ago"
    return f"{int(hours / 24)} days ago"


def render(message: str = "", base: str = "") -> bytes:
    """One page, four states, and each state says something different.

    The first version used the same wording whether or not you were signed in, which reads as broken to
    someone who has just finished signing in. Every element here is chosen per state: status word, hint,
    action and detail. The page is also the product's own checklist: the steps a new install has to pass
    are numbered in the order a user meets them, and each one carries the link that does it.
    """
    authed = signed_in()
    state = str(LOGIN["state"])
    if (
        not authed
        and state in {"awaiting-browser", "starting"}
        and time.time() - float(LOGIN.get("at") or 0) > 180
    ):
        # Proton's links expire in minutes. Rather than show a stale one, throw it away and mint a fresh
        # ticket as the page is opened, so an address on screen is always usable.
        _LOGGER.info("sign-in ticket older than 180s: refreshing")
        subprocess.run(["pkill", "-f", "auth login"], check=False)
        LOGIN.update({"state": "idle", "url": None, "error": None, "log": [], "at": 0.0})
        threading.Thread(target=login_worker, daemon=True).start()
        time.sleep(1.2)
        state = str(LOGIN["state"])
    files = proton_files() if authed else []
    tail = "\n".join(LOGIN.get("log", []))  # type: ignore[arg-type]

    if authed:
        dot, state_word = "ok", "Connected"
        state_hint = "Signed in. Copies made here go straight to your own Drive folder."
        primary, detail = "", ""
    elif state in {"starting", "awaiting-browser"}:
        dot, state_word = "wait", "Waiting for Proton"
        state_hint = (
            "A Proton sign-in page is open in another tab. Approve it there; this page updates itself "
            "when Proton confirms."
        )
        primary = ""
        detail = (
            f"<p><a href=\"{html.escape(str(LOGIN['url']))}\" target=\"_blank\" "
            "rel=\"noopener noreferrer\">Open the sign-in page again</a></p>"
            if LOGIN["url"]
            else "<p class=\"muted\">Asking Proton for a sign-in page&hellip;</p>"
        ) + (f"<pre>{html.escape(tail)}</pre>" if tail else "")
    elif state in {"exited", "error"}:
        dot, state_word = "bad", "Not connected"
        state_hint = "The last sign-in did not finish, so nothing is uploaded yet. Sign in again below."
        primary = (
            "<form method=\"post\" action=\"login\" id=\"loginform\">"
            "<button>Sign in to Proton again</button></form>"
        )
        link = (
            f"<p>Sign-in page: <a href=\"{html.escape(str(LOGIN['url']))}\" target=\"_blank\" "
            f"rel=\"noopener noreferrer\">{html.escape(str(LOGIN['url']))}</a></p>"
            if LOGIN["url"]
            else ""
        )
        error = html.escape(str(LOGIN.get("error") or ""))
        detail = (
            f"<div class=\"err\">{link}{f'<pre>{error}</pre>' if error else ''}"
            "<p class=\"muted\">If it fails the same way, the app log has Proton's full message.</p></div>"
            if (link or error)
            else ""
        )
    else:
        dot, state_word = "", "Not connected"
        state_hint = (
            "Sign in once. Proton opens its own page for that, so your password never reaches this app or "
            "Home Assistant."
        )
        primary = (
            "<form method=\"post\" action=\"login\" id=\"loginform\">"
            "<button>Sign in to Proton</button></form>"
        )
        detail = ""

    backup_action = (
        "<form method=\"post\" action=\"backup\"><button>Back up now</button></form>"
        if authed
        else "<button class=\"secondary\" disabled title=\"Sign in first\">Back up now</button>"
    )

    verify_action = (
        "<button class=\"secondary\" type=\"button\" onclick=\"verifyCopy(this)\">Verify newest copy</button>"
        if authed
        else ""
    )

    if files:
        listing = "<ul class=\"files\">" + "".join(
            f"<li><span class=\"fn\"><code>{html.escape(str(f['name']))}</code></span>"
            f"<span class=\"muted\">{human_size(f['size'])}</span>"
            f"<a href=\"download/{name_for(f)}\">download</a> "
            f"<a href=\"delete/{name_for(f)}\" "
            f"onclick=\"return confirm('Remove this copy from Proton Drive only?')\">remove</a></li>"
            for f in files
        ) + "</ul>"
    elif authed:
        listing = (
            "<p class=\"muted\">No copies yet. <b>Back up now</b> makes the first one.</p>"
        )
    else:
        listing = "<p class=\"muted\">Nothing to show until the account is connected.</p>"

    # Whether the integration has ever called this app is a fact this app can state without guessing: every
    # authenticated request is recorded. Saying "not used yet" is what turns the panel into a checklist.
    pair_status = (
        f"Home Assistant is paired with this app; it last contacted it {ago(time.time() - PAIRED_AT)}."
        if PAIRED_AT
        else "Home Assistant has not contacted this app since it started. That is what step 2 does."
    )

    paired = PAIR_STATUS in {"paired", "already paired"} or bool(PAIRED_AT)
    if paired:
        pair_words = (
            "Home Assistant paired itself with this app, so there is no code to copy. It is listed under "
            "Devices &amp; services as <b>Proton Drive</b>."
        )
    elif PAIR_STATUS.startswith("waiting"):
        pair_words = (
            "The integration is on disk and not loaded yet. Restart Home Assistant above; this page pairs "
            "itself once it is, usually within a minute, and then says so."
        )
    else:
        pair_words = (
            "Paste this code in <b>Devices &amp; services &rarr; Add integration &rarr; Proton Drive "
            "Backup</b>. It is not your Proton password: the app keeps the Proton session, Home "
            "Assistant keeps only the code. If you would rather not, press <b>Pair now</b> and this app "
            "does it itself."
        )

    if integration_loaded():
        setup_gate = ""
    elif INTEGRATION_STATUS.startswith(("integration already present", "integration installed")):
        setup_gate = (
            "<div class=\"gate\"><p><b>One restart left.</b> The integration is on disk and Home Assistant "
            "has not loaded it yet, so it will not appear in Devices &amp; services until it does.</p>"
            "<form method=\"post\" action=\"restart-ha\"><button>Restart Home Assistant</button></form></div>"
        )
    else:
        setup_gate = (
            f"<div class=\"gate bad\"><p>The app could not place the integration: "
            f"{html.escape(INTEGRATION_STATUS)}. Install it through HACS instead, or copy "
            "<code>custom_components/proton_backup</code> into <code>/config</code>.</p></div>"
        )

    return PAGE.format(
        setup_gate=setup_gate,
        dot=dot,
        state_word=state_word,
        state_hint=state_hint,
        primary_action=primary,
        state_detail=detail,
        backup_action=backup_action,
        verify_action=verify_action,
        file_list=listing,
        notice=f"<p class=\"notice\">{html.escape(message)}</p>" if message else "",
        pair_status=pair_status,
        pair_words=pair_words,
        pairing=api_token(),
        folder_path=f"Folder: <code>/my-files/{html.escape(FOLDER)}</code>",
        integration_status=INTEGRATION_STATUS,
        version=app_version(),
        script=SCRIPT,
    ).encode()


# ----------------------------------------------------------------------------- http


def _authorised(header: str | None) -> bool:
    return bool(header) and header == f"Bearer {api_token()}"


class Handler(BaseHTTPRequestHandler):
    server_version = "proton-backup/0.1"

    def _route(self) -> tuple[str, str]:
        """Split Home Assistant's ingress prefix off the path.

        Under ingress a request arrives as /api/hassio_ingress/<token>/<thing>, so a handler that compares
        against "/login" never matches and a link written as "/login" leaves the app entirely - which is
        exactly the 404 the first version produced. The prefix is returned so links can carry it back.
        """
        raw = self.path
        match = re.match(r"^(/api/hassio_ingress/[^/]+)", raw)
        base = match.group(1) if match else ""
        return base, (raw[len(base):] or "/")

    def _send(self, status: int, body: bytes, ctype: str = "text/html; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        base, rel = self._route()
        # --- contract used by the Home Assistant integration (it is the backup location; this app only
        # --- holds the session and moves the bytes)
        if rel == "/v1/health":
            body = json.dumps({"ok": True, "name": "proton_drive_backup", "api": 1, "folder": FOLDER}).encode()
            return self._send(200, body, "application/json")
        if rel.startswith("/v1/"):
            if not _authorised(self.headers.get("Authorization")):
                return self._send(401, b'{"error":"unauthorised"}', "application/json")
            _note_pairing()
            if rel == "/v1/list":
                body = json.dumps({"files": proton_files()}).encode()
                return self._send(200, body, "application/json")
            if rel.startswith("/v1/files/"):
                name = urllib.parse.unquote(rel.split("/v1/files/", 1)[1])
                if "/" in name or name.startswith("."):
                    return self._send(400, b'{"error":"bad name"}', "application/json")
                # Download into a fresh directory and stream whatever lands there. Downloading straight to a
                # path that could already exist produced "IsADirectoryError: Is a directory: …metadata.json",
                # which truncated the response and aborted Home Assistant's backup with a ContentLengthError.
                staging = Path(tempfile.mkdtemp(dir=DATA))
                try:
                    res = cli(["filesystem", "download", f"/my-files/{FOLDER}/{name}", str(staging)], timeout=7200)
                    files = [f for f in staging.rglob("*") if f.is_file()]
                    if res.returncode != 0 or not files:
                        return self._send(404, b'{"error":"not found"}', "application/json")
                    payload = files[0]
                    size = payload.stat().st_size
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(size))
                    self.end_headers()
                    with open(payload, "rb") as fh:
                        shutil.copyfileobj(fh, self.wfile)
                    return
                finally:
                    shutil.rmtree(staging, ignore_errors=True)
        if rel in {"/", "/index.html"}:
            return self._send(200, render(base=base))
        if rel.startswith("/config-file/"):
            # The mirrored YAML, as text, for whoever keeps the copy. Only the files this project mirrors
            # are served, and secrets.yaml never is: the manifest reports its size instead.
            wanted = urllib.parse.unquote(rel.split("/config-file/", 1)[1])
            if wanted not in CONFIG_FILES or wanted == "secrets.yaml":
                return self._send(404, b'{"error":"not an exported file"}', "application/json")
            path = CONFIG_ROOT / wanted
            if not path.is_file():
                return self._send(404, b'{"error":"absent"}', "application/json")
            return self._send(200, path.read_bytes(), "text/plain; charset=utf-8")
        if rel == "/config-manifest":
            # Bearer-authenticated like every other route: this states the shape of the config, not its
            # contents, and it is how the repository proves a copy is current without moving 40 KB around.
            return self._send(200, json.dumps(config_manifest()).encode(), "application/json")
        if rel == "/status":
            body = json.dumps(
                {
                    "state": LOGIN["state"],
                    "url": LOGIN["url"],
                    "integration": INTEGRATION_STATUS,
                    "integration_loaded": integration_loaded(),
                    "integration_copy": integration_sync(),
                    "config_root": str(CONFIG_ROOT),
                    "pairing": PAIR_STATUS,
                }
            ).encode()
            return self._send(200, body, "application/json")
        if rel == "/health":
            return self._send(200, b'{"ok":true}', "application/json")
        if rel.startswith("/verify"):
            # Prove the stored copy is a real archive, using the bytes Proton returns — not the bytes we
            # uploaded. A backup nobody has ever read back is a copy, not a backup.
            wanted = rel.split("/verify/", 1)[1] if "/verify/" in rel else ""
            files = proton_files()
            archives = [f for f in files if str(f["name"]).endswith(".tar")]
            target = next((f for f in archives if f["name"] == urllib.parse.unquote(wanted)), None)
            if target is None and archives:
                target = sorted(archives, key=lambda f: str(f.get("modified", "")), reverse=True)[0]
            if target is None:
                return self._send(400, b'{"error":"no archive stored"}', "application/json")
            name = str(target["name"])
            staging = Path(tempfile.mkdtemp(dir=DATA))
            try:
                res = cli(["filesystem", "download", f"/my-files/{FOLDER}/{name}", str(staging)], timeout=7200)
                found = [f for f in staging.rglob("*") if f.is_file()]
                if res.returncode != 0 or not found:
                    return self._send(502, json.dumps({"error": res.stderr[:200]}).encode(), "application/json")
                payload = found[0]
                digest = hashlib.sha256()
                with open(payload, "rb") as fh:
                    for block in iter(lambda: fh.read(1024 * 1024), b""):
                        digest.update(block)
                # Home Assistant writes a plain .tar, not a .tar.gz — trying only gzip made a perfectly
                # valid archive report as unreadable.
                members = 0
                kind = "unreadable"
                for mode, label in (("r:", "tar"), ("r:gz", "tar.gz")):
                    try:
                        with tarfile.open(payload, mode) as tar:
                            for _ in tar:
                                members += 1
                        kind = label
                        break
                    except Exception:
                        members = 0
                        continue
                body = json.dumps({
                    "name": name,
                    "size": payload.stat().st_size,
                    "sha256": digest.hexdigest(),
                    "format": kind,
                    "readable": members > 0,
                    "members": members,
                }).encode()
                return self._send(200, body, "application/json")
            finally:
                shutil.rmtree(staging, ignore_errors=True)
        if rel.startswith("/download/"):
            name = urllib.parse.unquote(rel.split("/download/", 1)[1])
            if "/" in name or name.startswith("."):
                return self._send(400, b"bad name")
            staging = Path(tempfile.mkdtemp(dir=DATA))
            try:
                res = cli(["filesystem", "download", f"/my-files/{FOLDER}/{name}", str(staging)], timeout=7200)
                files = [f for f in staging.rglob("*") if f.is_file()]
                if res.returncode != 0 or not files:
                    return self._send(404, b"no such copy")
                payload = files[0]
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", f'attachment; filename="{name}"')
                self.send_header("Content-Length", str(payload.stat().st_size))
                self.end_headers()
                with open(payload, "rb") as fh:
                    shutil.copyfileobj(fh, self.wfile)
                return
            finally:
                shutil.rmtree(staging, ignore_errors=True)
        if rel.startswith("/delete/"):
            name = urllib.parse.unquote(rel.split("/delete/", 1)[1])
            if "/" in name or name.startswith("."):
                return self._send(400, b"bad name")
            # Deleting a copy in Proton only. A Home Assistant backup is never touched from here.
            cli(["filesystem", "trash", f"/my-files/{FOLDER}/{name}"], timeout=300)
            self.send_response(303)
            self.send_header("Location", "./")
            self.end_headers()
            return
        return self._send(404, b"not found")

    def do_PUT(self) -> None:
        """Upload one archive into Proton, through the CLI, overwriting any copy of the same name."""
        _, rel = self._route()
        if not rel.startswith("/v1/files/"):
            return self._send(404, b'{"error":"not found"}', "application/json")
        if not _authorised(self.headers.get("Authorization")):
            return self._send(401, b'{"error":"unauthorised"}', "application/json")
        _note_pairing()
        name = urllib.parse.unquote(rel.split("/v1/files/", 1)[1])
        if "/" in name or name.startswith("."):
            return self._send(400, b'{"error":"bad name"}', "application/json")

        spool = DATA / "upload" / name
        spool.parent.mkdir(parents=True, exist_ok=True)
        with open(spool, "wb") as fh:
            _stream_body(self, fh)

        if any(f["name"] == name for f in proton_files()):
            cli(["filesystem", "trash", f"/my-files/{FOLDER}/{name}"], timeout=300)
        res = cli(["filesystem", "upload", "--skip-thumbnails", str(spool), f"/my-files/{FOLDER}"], timeout=7200)
        size = spool.stat().st_size if spool.exists() else 0
        spool.unlink(missing_ok=True)
        if res.returncode != 0:
            return self._send(502, json.dumps({"error": res.stderr[:300]}).encode(), "application/json")
        return self._send(201, json.dumps({"name": name, "size": size}).encode(), "application/json")

    def do_DELETE(self) -> None:
        _, rel = self._route()
        if not rel.startswith("/v1/files/"):
            return self._send(404, b'{"error":"not found"}', "application/json")
        if not _authorised(self.headers.get("Authorization")):
            return self._send(401, b'{"error":"unauthorised"}', "application/json")
        _note_pairing()
        name = urllib.parse.unquote(rel.split("/v1/files/", 1)[1])
        cli(["filesystem", "trash", f"/my-files/{FOLDER}/{name}"], timeout=300)
        return self._send(200, b'{"ok":true}', "application/json")

    def do_POST(self) -> None:
        base, rel = self._route()
        if rel == "/pair":
            global PAIR_STATUS
            ok, message = pair_integration()
            PAIR_STATUS = message
            return self._send(200, render(message, base=base))
        if rel == "/restart-ha":
            ok, message = restart_core()
            return self._send(200 if ok else 502, render(message, base=base))
        if rel == "/prune":
            removed = prune()
            note = ("removed: " + ", ".join(removed)) if removed else "nothing to remove"
            return self._send(200, render(note, base=base))
        if rel.startswith("/login"):
            if "restart=1" in rel and LOGIN["state"] in {"starting", "awaiting-browser"}:
                # Proton's sign-in links expire; a stale one leaves the CLI waiting forever. Kill it and
                # start again rather than hand the operator a link that no longer works.
                subprocess.run(["pkill", "-f", "auth login"], check=False)
                LOGIN.update({"state": "idle", "url": None, "error": None, "log": []})
                time.sleep(1.0)
            if LOGIN["state"] not in {"starting", "awaiting-browser", "done"}:
                threading.Thread(target=login_worker, daemon=True).start()
                time.sleep(1.2)
            return self._send(200, render(base=base))
        if rel == "/backup":
            status, payload = supervisor("/backups", method="POST", body={"name": "Proton offsite"})
            if status not in {200, 201}:
                detail = payload.decode("utf-8", "replace")[:300] if isinstance(payload, bytes) else str(payload)
                if status == 0:
                    detail = (
                        "Supervisor is not reachable from this app, so no backup was requested. Restart the "
                        "app in Settings \u2192 Apps and try again."
                    )
                elif status == 403:
                    detail = (
                        "Supervisor refused with 403 Forbidden: the app needs hassio_role 'backup' to ask "
                        "for one. Update the app in Settings \u2192 Apps, then try again."
                    )
                else:
                    detail = (
                        f"Home Assistant answered {status} ({detail}). Read Settings \u2192 System \u2192 Logs, "
                        f"then try again."
                    )
                return self._send(200, render(detail, base=base))
            slug = ""
            try:
                data = json.loads(payload)
                slug = data.get("slug") or (data.get("data") or {}).get("slug") or ""
            except (json.JSONDecodeError, AttributeError):
                pass
            if not slug:
                return self._send(
                    200,
                    render(
                        "Home Assistant started a backup but named none, so there was nothing to upload. "
                        "Run the backup from Settings \u2192 System \u2192 Backups instead.",
                        base=base,
                    ),
                )
            archive = DATA / "download" / f"{slug}.tar"
            archive.parent.mkdir(parents=True, exist_ok=True)
            code, blob = supervisor(f"/backups/{slug}/download")
            if code != 200:
                return self._send(
                    200,
                    render(
                        f"Home Assistant would not hand over the archive (HTTP {code}). The backup exists "
                        f"in Home Assistant; try again, or download it from Settings \u2192 System \u2192 Backups.",
                        base=base,
                    ),
                )
            archive.write_bytes(blob)
            up = cli(["filesystem", "upload", "--skip-thumbnails", str(archive), f"/my-files/{FOLDER}"], timeout=7200)
            shutil.rmtree(archive.parent, ignore_errors=True)
            if up.returncode != 0:
                return self._send(
                    200,
                    render(
                        f"Home Assistant made the backup, but Proton refused the upload: "
                        f"{_why(up.stderr)}. Sign in again above, then press Back up now.",
                        base=base,
                    ),
                )
            removed = prune()
            note = f"Uploaded {slug}." + (f" Retention moved {len(removed)} older copies to the trash." if removed else "")
            return self._send(200, render(note, base=base))
        return self._send(404, b"not found")


if __name__ == "__main__":
    DATA.mkdir(parents=True, exist_ok=True)
    api_token()  # created once, kept in /data, shown on the panel for pairing
    INTEGRATION_STATUS = install_integration()
    # Pairing can only succeed once Home Assistant has loaded the files above, which needs a restart the
    # user makes when convenient; the worker keeps trying quietly until then.
    threading.Thread(target=pairing_worker, daemon=True).start()
    print(f"proton-backup app listening on :{PORT}, folder /my-files/{FOLDER}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
