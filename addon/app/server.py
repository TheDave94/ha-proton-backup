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

import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(os.environ.get("PORT", "8099"))
SUPERVISOR = "http://supervisor"
TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")
FOLDER = os.environ.get("FOLDER", "HomeAssistant")
KEEP_AUTOMATIC = int(os.environ.get("KEEP_AUTOMATIC", "7"))
KEEP_OTHER = int(os.environ.get("KEEP_OTHER", "3"))
CLI = os.environ.get("PROTON_DRIVE_BIN", "proton-drive")
DATA = Path(os.environ.get("DATA_DIR", "/data"))

LOGIN: dict[str, object] = {"url": None, "state": "idle", "error": None, "log": []}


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


def proton_files() -> list[dict]:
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
            "name": item.get("name") or str(item.get("path", "")).split("/")[-1],
            "size": item.get("size", 0),
            "modified": item.get("modifiedTime") or item.get("modificationTime") or "",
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
            LOGIN.update({"url": match.group(0), "state": "awaiting-browser"})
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
    files = sorted(proton_files(), key=lambda f: f["modified"], reverse=True)
    auto = [f for f in files if f["name"].startswith("Automatic")]
    other = [f for f in files if not f["name"].startswith("Automatic")]
    doomed = auto[KEEP_AUTOMATIC:] + other[KEEP_OTHER:]
    removed = []
    for item in doomed:
        res = cli(["filesystem", "delete", f"/my-files/{FOLDER}/{item['name']}"], timeout=300)
        if res.returncode == 0:
            removed.append(item["name"])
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

PAGE = """<!doctype html><meta charset=utf-8><title>Proton Drive Backup</title>
<style>
 body{{font:16px system-ui;margin:0;background:#111;color:#eee}}
 main{{max-width:44rem;margin:0 auto;padding:1.5rem}}
 h1{{font-size:1.3rem;font-weight:600}}
 button{{font:inherit;padding:.6rem 1rem;border-radius:.5rem;border:0;background:#6d4aff;color:#fff;cursor:pointer}}
 button.ghost{{background:#2a2a33}}
 .card{{background:#1b1b21;border-radius:.75rem;padding:1rem;margin:1rem 0}}
 .ok{{color:#5bd67f}} .bad{{color:#ff7a7a}} code{{background:#000;padding:.1rem .3rem;border-radius:.25rem}}
 a{{color:#a99bff}} li{{margin:.25rem 0}} .muted{{color:#999;font-size:.9rem}}
</style><main>
<h1>Proton Drive Backup</h1>
<div class=card>
 <p>Sign-in: <b class="{state_class}">{state}</b></p>
 {login_block}
 <p class=muted>Proton has no app passwords for Drive, so this app signs in the way Proton intends:
 through their own CLI and a browser. Your password never reaches Home Assistant or this page.</p>
</div>
<div class=card>
 <p>Pairing code for the Home Assistant integration</p>
 <p><code>{pairing}</code></p>
 <p class=muted>Add the <i>Proton Drive Backup</i> integration in Home Assistant and paste this code. It
 binds Home Assistant to this app so Proton can appear as a backup location, while this app keeps the Proton
 session. It is not your Proton password and can be replaced by deleting <code>/data/api_token</code>.</p>
</div>
<div class=card>
 <p>Backups in Proton: <b>{count}</b></p>
 {file_list}
 <form method=post action="backup"><button>Back up now</button></form>
 <p class=muted>Home Assistant keeps its own schedule; this button is for the first copy and for proof.</p>
</div>
<div class=card>
 <p>Home Assistant backups: <b>{ha_count}</b></p>
 <p class=muted>Restore from Settings &rarr; System &rarr; Backups. This app never deletes a Home Assistant backup.</p>
</div>
{message}
</main>"""


def name_for(item: dict) -> str:
    """URL-safe file name for the per-file links (no quoting games inside the template)."""
    return str(item["name"]).replace(" ", "%20")


def render(message: str = "", base: str = "") -> bytes:
    authed = signed_in()
    files = proton_files() if authed else []
    listing = "".join(
        f"<li><code>{f['name']}</code> <span class=muted>{f['size']} B {f['modified']}</span> "
        f"<a href=\"delete/{name_for(f)}\" onclick=\"return confirm('Remove from Proton only?')\">remove</a></li>"
        for f in files
    )
    login_block = '<form method="post" action="login" id="loginform"><button>Sign in to Proton</button></form>' + SCRIPT
    if LOGIN["state"] == "awaiting-browser" and LOGIN["url"]:
        login_block = (
            "<p>Proton&rsquo;s sign-in page:</p>"
            f"<p><a href=\"{LOGIN['url']}\" target=\"_blank\" rel=\"noopener noreferrer\">"
            f"{LOGIN['url']}</a></p>"
        )
    elif LOGIN["state"] == "exited":
        tail = "\n".join(LOGIN.get("log", []))  # type: ignore[arg-type]
        login_block = (
            "<p class=bad>Proton's sign-in did not confirm. Open the address and approve it, then try again:</p>"
            + (f"<p><a href=\"{LOGIN['url']}\" target=\"_blank\" rel=\"noopener noreferrer\">"
               f"{LOGIN['url']}</a></p>" if LOGIN["url"] else "")
            + (f"<pre>{tail}</pre>" if tail else "")
            + "<form method=\"post\" action=\"login\"><button>Try again</button></form>"
        )
    elif LOGIN["state"] in {"starting", "awaiting-browser"}:
        tail = "\n".join(LOGIN.get("log", []))  # type: ignore[arg-type]
        login_block = (
            "<p class=muted>waiting for Proton&rsquo;s sign-in page&hellip;</p>"
            + (f"<pre>{tail}</pre>" if tail else "")
        )
    return PAGE.format(
        base=base,
        state="signed in" if authed else LOGIN["state"],
        state_class="ok" if authed else "bad",
        login_block="" if authed else login_block,
        pairing=api_token(),
        count=len(files),
        file_list=f"<ul>{listing}</ul>" if listing else "<p class=muted>nothing yet</p>",
        ha_count=len(ha_backups()),
        message=f"<div class=card>{message}</div>" if message else "",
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
                target = DATA / "download" / name
                if target.exists():
                    size = target.stat().st_size
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(size))
                    self.end_headers()
                    with open(target, "rb") as fh:
                        shutil.copyfileobj(fh, self.wfile)
                    return
                res = cli(["filesystem", "download", f"/my-files/{FOLDER}/{name}", str(target)], timeout=7200)
                if res.returncode != 0 or not target.exists():
                    return self._send(404, b'{"error":"not found"}', "application/json")
                size = target.stat().st_size
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(size))
                self.end_headers()
                with open(target, "rb") as fh:
                    shutil.copyfileobj(fh, self.wfile)
                return
        if rel in {"/", "/index.html"}:
            return self._send(200, render(base=base))
        if rel == "/status":
            body = json.dumps({"state": LOGIN["state"], "url": LOGIN["url"]}).encode()
            return self._send(200, body, "application/json")
        if rel == "/health":
            return self._send(200, b'{"ok":true}', "application/json")
        if rel.startswith("/delete/"):
            name = rel.split("/delete/", 1)[1]
            if "/" in name or name.startswith("."):
                return self._send(400, b"bad name")
            # Deleting a copy in Proton only. A Home Assistant backup is never touched from here.
            cli(["filesystem", "delete", f"/my-files/{FOLDER}/{name}"], timeout=300)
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
        remaining = int(self.headers.get("Content-Length") or 0)
        with open(spool, "wb") as fh:
            while remaining > 0:
                chunk = self.rfile.read(min(1024 * 256, remaining))
                if not chunk:
                    break
                fh.write(chunk)
                remaining -= len(chunk)

        if any(f["name"] == name for f in proton_files()):
            cli(["filesystem", "delete", f"/my-files/{FOLDER}/{name}"], timeout=300)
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
        cli(["filesystem", "delete", f"/my-files/{FOLDER}/{name}"], timeout=300)
        return self._send(200, b'{"ok":true}', "application/json")

    def do_POST(self) -> None:
        base, rel = self._route()
        if rel == "/login":
            if LOGIN["state"] not in {"starting", "awaiting-browser"}:
                threading.Thread(target=login_worker, daemon=True).start()
                time.sleep(1.0)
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
                slug = json.loads(payload)["data"]["slug"]
            except (json.JSONDecodeError, KeyError):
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
