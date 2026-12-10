// Proton Drive sidecar — the only component in this project that talks to Proton.
//
// Architecture: Home Assistant gets a real backup location (its own API), this sidecar owns the Proton
// session, and the session is established by Proton's own CLI through an interactive login. Neither
// rclone's beta reverse-engineered backend nor an unimplementable SDK auth path is on the wire.
//
// Contract (consumed by custom_components/proton_backup/sidecar.py):
//   GET    /health          -> {"ok": true, "folder": ..., "cli": ...}
//   GET    /list            -> {"files": [{"name": "...", "size": 123, "uid": null}]}
//   PUT    /files/{name}    body = archive bytes -> {"name": ..., "size": ...}
//   GET    /files/{name}    -> archive bytes
//   DELETE /files/{name}    -> {"ok": true}
//
// Auth: one bearer token (SIDECAR_TOKEN) shared with Home Assistant. The Proton session itself lives
// in the CLI's credential store (PROTON_DRIVE_CREDENTIALS_STORE=pass in a container) and never leaves
// this process's volume.

import { createServer } from "node:http";
import { createWriteStream, createReadStream, promises as fs } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pipeline } from "node:stream/promises";

import { FOLDER, download, listFiles, remove, upload, version } from "./cli.mjs";

const PORT = Number(process.env.PORT ?? 8787);
const TOKEN = process.env.SIDECAR_TOKEN ?? "";
const SPOOL = process.env.SPOOL_DIR ?? join(tmpdir(), "proton-backup-sidecar");

if (!TOKEN) {
  console.error("SIDECAR_TOKEN is required: the sidecar refuses to run unauthenticated");
  process.exit(1);
}

await fs.mkdir(SPOOL, { recursive: true });

function authorised(req) {
  return req.headers.authorization === `Bearer ${TOKEN}`;
}

function json(res, status, body) {
  res.writeHead(status, { "content-type": "application/json" });
  res.end(JSON.stringify(body));
}

/** Reject path traversal: a backup name is a file name, never a path. */
function safeName(raw) {
  const name = decodeURIComponent(raw);
  if (!name || name.includes("/") || name.includes("..")) {
    throw new Error(`invalid backup name: ${name}`);
  }
  return name;
}

async function remotePathFor(name) {
  const files = await listFiles(FOLDER);
  if (!files.some((file) => file.name === name)) {
    return null;
  }
  return `${FOLDER}/${name}`;
}

const server = createServer(async (req, res) => {
  const started = Date.now();
  try {
    if (req.url === "/health") {
      const cliVersion = await version().catch((error) => `unavailable: ${error.message}`);
      return json(res, 200, { ok: true, folder: FOLDER, cli: cliVersion });
    }
    if (!authorised(req)) {
      return json(res, 401, { error: "unauthorised" });
    }

    if (req.method === "GET" && req.url === "/list") {
      return json(res, 200, { files: await listFiles(FOLDER) });
    }

    const match = req.url?.match(/^\/files\/(.+)$/);
    if (!match) {
      return json(res, 404, { error: "not found" });
    }
    const name = safeName(match[1]);

    if (req.method === "PUT") {
      // The CLI uploads from a path, so the body is spooled through the sidecar's own disk. HA never
      // writes a temp file; only this container does, and it is removed whatever happens.
      const spool = join(SPOOL, `${Date.now()}-${name}`);
      let bytes = 0;
      try {
        await pipeline(req, createWriteStream(spool));
        bytes = (await fs.stat(spool)).size;
        const existing = await remotePathFor(name);
        if (existing) {
          await remove(existing);
        }
        await upload(spool, FOLDER);
        return json(res, 201, { name, size: bytes });
      } finally {
        await fs.rm(spool, { force: true });
      }
    }

    if (req.method === "GET") {
      const remote = await remotePathFor(name);
      if (!remote) {
        return json(res, 404, { error: "no such backup" });
      }
      const target = join(SPOOL, `dl-${Date.now()}-${name}`);
      try {
        await download(remote, target);
        res.writeHead(200, { "content-type": "application/octet-stream" });
        await pipeline(createReadStream(target), res);
      } finally {
        await fs.rm(target, { force: true });
      }
      return;
    }

    if (req.method === "DELETE") {
      const remote = await remotePathFor(name);
      if (!remote) {
        return json(res, 404, { error: "no such backup" });
      }
      await remove(remote);
      return json(res, 200, { ok: true });
    }

    json(res, 405, { error: "method not allowed" });
  } catch (error) {
    console.error(JSON.stringify({ event: "request_failed", url: req.url, ms: Date.now() - started, error: String(error).slice(0, 400) }));
    if (!res.headersSent) {
      json(res, 502, { error: String(error).slice(0, 400) });
    } else {
      res.destroy();
    }
  }
});

server.listen(PORT, () => console.log(`proton-backup-sidecar on :${PORT}, folder ${FOLDER}`));
