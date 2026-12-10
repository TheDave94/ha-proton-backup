// Proton Drive CLI adapter. The sidecar's only job is to turn four HTTP operations into CLI calls.
//
// Why the CLI and not the SDK: `@protontech/drive-sdk` is a client library, not a login library. Its
// constructor requires `account`, `srpModule`, `openPGPCryptoModule`, `httpClient` and both caches
// (verified in dist/interface/index.d.ts of 0.25.0) — i.e. the host must implement Proton's SRP login,
// key unlock and crypto wiring itself, and Proton publishes no package that does it. Proton's own CLI
// builds those on top of the SDK and is shipped as a binary, which is exactly the piece we cannot
// write. So the sidecar owns the CLI; Home Assistant only speaks HTTP.
//
// Verified against the CLI README (ProtonDriveApps/sdk, cli/):
//   proton-drive auth login                      interactive, persists a session
//   proton-drive filesystem list <remote>        --json for machine output
//   proton-drive filesystem upload <local> <parent>
//   proton-drive filesystem download <remote> <local>
//   PROTON_DRIVE_CREDENTIALS_STORE=pass|keychain  container has no keyring - use `pass`
//   PROTON_DRIVE_CACHE_DIR=<dir>                  portable data root
// Not verified: the exact delete subcommand and the JSON shape of `filesystem list`. Both are
// normalised defensively below and their failures surface with the CLI's own stderr.

import { execFile } from "node:child_process";
import { promisify } from "node:util";

const run = promisify(execFile);

export const BIN = process.env.PROTON_DRIVE_BIN ?? "proton-drive";
export const FOLDER = (process.env.PROTON_FOLDER ?? "/my-files/HomeAssistant").replace(/\/+$/, "");

/** Run the CLI and return stdout; throw with stderr attached so a failure is never silent. */
export async function cli(args, { timeout = 3600_000 } = {}) {
  try {
    const { stdout } = await run(BIN, args, {
      timeout,
      maxBuffer: 32 * 1024 * 1024,
      env: { ...process.env, PROTON_DRIVE_LOG_LEVEL: process.env.PROTON_DRIVE_LOG_LEVEL ?? "ERROR" },
    });
    return stdout;
  } catch (error) {
    const stderr = (error.stderr ?? "").toString().trim().slice(0, 600);
    throw new Error(`${BIN} ${args.join(" ")} failed: ${stderr || error.message}`);
  }
}

/** `filesystem list --json`, normalised to [{name, size, uid}] across CLI output shapes. */
export async function listFiles(folder = FOLDER) {
  const raw = await cli(["filesystem", "list", folder, "--json"]);
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch {
    throw new Error(`unreadable CLI listing for ${folder}: ${raw.slice(0, 300)}`);
  }
  const entries = Array.isArray(parsed) ? parsed : parsed.files ?? parsed.children ?? parsed.items ?? [];
  return entries
    .map((entry) => ({
      name: entry.name ?? entry.Name ?? String(entry.path ?? "").split("/").pop(),
      size: Number(entry.size ?? entry.Size ?? entry.claimedSize ?? 0),
      uid: entry.uid ?? entry.nodeUid ?? null,
      isFolder: entry.isFolder ?? entry.type === "folder",
    }))
    .filter((entry) => entry.name && !entry.isFolder);
}

export async function mkdirIfNeeded(folder = FOLDER) {
  // `filesystem upload` creates the parent when it is missing in current releases; `filesystem list`
  // tells us whether the folder exists at all, and its error is the instrument if it does not.
  await listFiles(folder);
}

export async function upload(localPath, folder = FOLDER) {
  return cli(["filesystem", "upload", "--skip-thumbnails", localPath, folder]);
}

export async function download(remotePath, localPath) {
  return cli(["filesystem", "download", remotePath, localPath]);
}

export async function remove(remotePath) {
  try {
    return await cli(["filesystem", "delete", remotePath]);
  } catch (first) {
    // Older builds name it `trash`; both mean "gone from the folder", which is what a delete is here.
    try {
      return await cli(["filesystem", "trash", remotePath]);
    } catch {
      throw first;
    }
  }
}

export async function version() {
  return (await cli(["version"], { timeout: 30_000 })).trim();
}
