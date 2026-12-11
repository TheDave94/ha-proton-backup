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
  /delete/{name}    removes a copy from Proton only

Nothing in this file deletes anything from Home Assistant. A backup tool that removes backups on its own
is how people lose backups.
"""

from __future__ import annotations

import hashlib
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
CLI = os.environ.get("PROTON_DRIVE_BIN", "proton-drive")
DATA = Path(os.environ.get("DATA_DIR", "/data"))
_LOGGER = logging.getLogger(__name__)

LOGIN: dict[str, object] = {"url": None, "state": "idle", "error": None, "log": [], "at": 0.0}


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
    return [
        {
            "name": _unwrap(item.get("name")) or str(_unwrap(item.get("path", ""))).split("/")[-1],
            "size": _unwrap(item.get("size", 0)),
            "modified": _unwrap(item.get("modifiedTime") or item.get("modificationTime") or ""),
        }
        for item in items
        if not item.get("isFolder")
    ]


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
        LOGIN.update({"state": "error", "error": "proton-drive CLI is missing from the image"})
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
                {"state": "exited", "error": f"sign-in reported success, but the folder did not open: "
                                             f"{check.stderr.strip()[:200]}"}
            )
    else:
        # Exiting zero is not success: the CLI can close without Proton having confirmed anything, and
        # treating that as "done" is how a user is told they are signed in when they are not.
        LOGIN.update({"state": "exited", "error": f"sign-in exited {code} without confirmation"})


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
 a {{ color:var(--brand); }}
 code {{ background:rgba(127,127,127,.15); padding:.1rem .35rem; border-radius:.3rem; font-size:.92em; }}
 pre {{ background:rgba(127,127,127,.12); padding:.75rem; border-radius:.5rem; overflow:auto;
        font-size:.82rem; max-height:12rem; }}
 ul {{ margin:.5rem 0 0; padding-left:1.1rem; }}
 li {{ margin:.3rem 0; }}
 .files li {{ display:flex; justify-content:space-between; gap:1rem; align-items:baseline; }}
 .fn {{ overflow-wrap:anywhere; }}
 .err {{ border-left:3px solid var(--bad); padding-left:.8rem; }}
 footer {{ color:var(--muted); font-size:.82rem; margin-top:1.5rem; }}
</style>
<main>
 <h1>Proton Drive Backup</h1>
 <p class="sub">Keeps copies of your Home Assistant backups in Proton Drive.</p>

 <section class="card">
  <div class="row">
   <div>
    <h2>Proton account</h2>
    <p class="pill"><span class="dot {dot}"></span>{state_word}</p>
    <p class="muted">{state_hint}</p>
   </div>
   {primary_action}
  </div>
  {state_detail}
 </section>

 <section class="card">
  <div class="row">
   <div><h2>Copies in Proton Drive</h2><p class="muted">{folder_path}</p></div>
   {backup_action}
  </div>
  {file_list}
 </section>

 <section class="card">
  <h2>Home Assistant integration</h2>
  <p class="muted">Add <b>Proton Drive Backup</b> in Home Assistant (Marketplace or HACS), then paste this
  code when it asks. That makes Proton a backup location in Home Assistant while this app keeps the Proton
  session.</p>
  <p><code>{pairing}</code></p>
 </section>

 <section class="card">
  <h2>Restoring</h2>
  <p>Restores are done by Home Assistant itself: <b>Settings &rarr; System &rarr; Backups</b>, choose the
  copy, restore. This page never deletes a Home Assistant backup, only copies it has already uploaded.</p>
 </section>

 <footer>Proton Drive Backup {version} &middot; the Proton session is stored on this app's own data
 volume, so Home Assistant never holds your password.</footer>
</main>
</html>"""


def name_for(item: dict) -> str:
    """URL-safe file name for the per-file links."""
    return str(item["name"]).replace(" ", "%20")


def render(message: str = "", base: str = "") -> bytes:
    """One page, four states, and each state says something different.

    The first version used the same wording whether or not you were signed in, which reads as broken to
    someone who has just finished signing in. Every element here is chosen per state: status word, hint,
    action and detail.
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
        state_hint = "Your Proton account is signed in. Copies made here go straight to your Drive."
        primary, detail = "", ""
    elif state in {"starting", "awaiting-browser"}:
        dot, state_word = "wait", "Waiting for Proton"
        state_hint = (
            "A Proton sign-in page is open in another tab. Approve it there; this page updates itself "
            "when Proton confirms."
        )
        primary = ""
        detail = (
            f"<p><a href=\"{LOGIN['url']}\" target=\"_blank\" rel=\"noopener noreferrer\">"
            "Open the sign-in page again</a></p>"
            if LOGIN["url"]
            else "<p class=\"muted\">Asking Proton for a sign-in page&hellip;</p>"
        ) + (f"<pre>{tail}</pre>" if tail else "")
    elif state in {"exited", "error"}:
        dot, state_word = "bad", "Not connected"
        state_hint = "The last sign-in did not finish, so nothing can be uploaded yet."
        primary = "<form method=\"post\" action=\"login\"><button>Try signing in again</button></form>"
        link = (
            f"<p>Sign-in page: <a href=\"{LOGIN['url']}\" target=\"_blank\" "
            f"rel=\"noopener noreferrer\">{LOGIN['url']}</a></p>"
            if LOGIN["url"]
            else ""
        )
        error = str(LOGIN.get("error") or "")
        detail = f"<div class=\"err\">{link}{f'<pre>{error}</pre>' if error else ''}</div>" if (link or error) else ""
    else:
        dot, state_word = "", "Not connected"
        state_hint = (
            "Sign in once. Proton opens its own page for that, so your password never reaches this app or "
            "Home Assistant."
        )
        primary = (
            "<form method=\"post\" action=\"login\" id=\"loginform\">"
            "<button>Sign in to Proton</button></form>" + SCRIPT
        )
        detail = ""

    backup_action = (
        "<form method=\"post\" action=\"backup\"><button>Back up now</button></form>"
        if authed
        else "<button class=\"secondary\" disabled title=\"Sign in first\">Back up now</button>"
    )

    if files:
        listing = "<ul class=\"files\">" + "".join(
            f"<li><span class=\"fn\"><code>{name_for(f)}</code></span>"
            f"<span class=\"muted\">{f['size']} B</span>"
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

    return PAGE.format(
        dot=dot,
        state_word=state_word,
        state_hint=state_hint,
        primary_action=primary,
        state_detail=detail,
        backup_action=backup_action,
        file_list=listing,
        pairing=api_token(),
        folder_path=f"Folder: <code>/my-files/{FOLDER}</code>",
        version=os.environ.get("ADDON_VERSION", "0.1.7"),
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
            if rel == "/v1/list":
                body = json.dumps({"files": proton_files()}).encode()
                return self._send(200, body, "application/json")
            if rel.startswith("/v1/files/"):
                name = rel.split("/v1/files/", 1)[1]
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
        if rel == "/status":
            body = json.dumps({"state": LOGIN["state"], "url": LOGIN["url"]}).encode()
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
            name = rel.split("/download/", 1)[1]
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
            name = rel.split("/delete/", 1)[1]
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
        name = rel.split("/v1/files/", 1)[1]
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
        name = rel.split("/v1/files/", 1)[1]
        cli(["filesystem", "trash", f"/my-files/{FOLDER}/{name}"], timeout=300)
        return self._send(200, b'{"ok":true}', "application/json")

    def do_POST(self) -> None:
        base, rel = self._route()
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
                    detail = "Supervisor is not reachable from this app (no API access or not running under Supervisor)."
                elif status == 403:
                    detail = (
                        "Supervisor refused with 403 Forbidden. The app's hassio_role must be at least "
                        "'backup' for the /backups API; update the app to 0.1.5 or later. Sup"
                    )
                return self._send(200, render(f"Home Assistant refused the backup: {detail}", base=base))
            slug = ""
            try:
                data = json.loads(payload)
                slug = data.get("slug") or (data.get("data") or {}).get("slug") or ""
            except (json.JSONDecodeError, AttributeError):
                pass
            if not slug:
                return self._send(200, render("backup started but no slug came back", base=base))
            archive = DATA / "download" / f"{slug}.tar"
            archive.parent.mkdir(parents=True, exist_ok=True)
            code, blob = supervisor(f"/backups/{slug}/download")
            if code != 200:
                return self._send(200, render(f"download failed: HTTP {code}", base=base))
            archive.write_bytes(blob)
            up = cli(["filesystem", "upload", "--skip-thumbnails", str(archive), f"/my-files/{FOLDER}"], timeout=7200)
            shutil.rmtree(archive.parent, ignore_errors=True)
            if up.returncode != 0:
                return self._send(200, render(f"upload to Proton failed: {up.stderr[:300]}", base=base))
            removed = prune()
            note = f"uploaded {slug}." + (f" pruned: {', '.join(removed)}" if removed else "")
            return self._send(200, render(note, base=base))
        return self._send(404, b"not found")


if __name__ == "__main__":
    DATA.mkdir(parents=True, exist_ok=True)
    api_token()  # created once, kept in /data, shown on the panel for pairing
    print(f"proton-backup app listening on :{PORT}, folder /my-files/{FOLDER}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
