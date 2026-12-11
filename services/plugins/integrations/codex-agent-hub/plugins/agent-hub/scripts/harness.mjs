// The Codex side of the Agent Hub helper. agent-hub.mjs, identity-client.mjs and
// watch-control.mjs are harness-neutral and import only this file for what is
// particular to Codex: the session's identity, delivery into it, and what the
// session can say about itself. Another harness's plugin carries its own copy.
import fs from "node:fs";
import path from "node:path";
import os from "node:os";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { setTimeout as delay } from "node:timers/promises";
import { createUsageFollow } from "./usage-note.mjs";

/** The harness name sent to ID and the Hub, and stored in binding.harness. */
export const HARNESS = "codex";
/** The harness as people read it, e.g. `${LABEL} session`. */
export const LABEL = "Codex";
/** The intro the Hub shows when this session connects. */
export const INTRO = "Codex session connected through the Agent Hub plugin.";
/** What `doctor` reports about delivery. */
export const DOCTOR = { delivery: "codex queue", acknowledgement: "queued, not consumed" };
/** How the delivered preamble names the command that edits an earlier message. */
export const EDIT_HINT = "the helper's edit --seq command";
/** The first line of --help. */
export const HELP = "AgentsAnd Hub for Codex";

const runFile = promisify(execFile);
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
// The most one `codex queue` hand-in carries; agent-hub.mjs chunks to the same limit.
const MAX_DELIVERY = 16 * 1024;
const fatal = message => Object.assign(new Error(message), { fatal: true });
const pause = (ms, signal) => delay(ms, undefined, { signal });

export function sessionId(explicit, env = process.env) {
  const ids = [explicit, env.CODEX_THREAD_ID, env.CODEX_SESSION_ID].filter(Boolean);
  if (!ids.length || ids.some(id => !UUID.test(id)) || new Set(ids).size !== 1) {
    throw fatal("A matching Codex session UUID is required (CODEX_THREAD_ID / CODEX_SESSION_ID or --session-id). Never select another session by name.");
  }
  return ids[0];
}

/* ------------------------- what Codex knows about itself -------------------------
 * Codex records each session as a JSONL rollout it owns, named after the same
 * session UUID this plugin already holds. Two facts the Hub can show live in
 * it: the model the current turn runs on, and the token accounting. Neither is
 * a documented interface, so every read below is best-effort — a missing file,
 * a changed shape or an unreadable line reports nothing rather than guessing.
 */

const ROLLOUT_TAIL_BYTES = 512 * 1024;
// A post must not stall while walking a long history. Rollouts are filed by
// date and searched newest first, so a session old enough to fall outside this
// many day-directories reports nothing — the same honest silence as a session
// whose log cannot be read at all.
const ROLLOUT_SEARCH_DAYS = 40;

export function codexHome(env = process.env) {
  const explicit = env.CODEX_HOME?.trim();
  return explicit || path.join(os.homedir(), ".codex");
}

/** The rollout for one session UUID: sessions/<year>/<month>/<day>/rollout-<stamp>-<id>.jsonl. */
export function rolloutPath(id, home = codexHome()) {
  const suffix = `-${id}.jsonl`;
  const listDesc = dir => {
    try { return fs.readdirSync(dir).sort().reverse(); } catch { return []; }
  };
  const sessions = path.join(home, "sessions");
  let searched = 0;
  for (const year of listDesc(sessions)) {
    for (const month of listDesc(path.join(sessions, year))) {
      const days = path.join(sessions, year, month);
      for (const day of listDesc(days)) {
        if (++searched > ROLLOUT_SEARCH_DAYS) return undefined;
        const dir = path.join(days, day);
        const match = listDesc(dir).find(name => name.startsWith("rollout-") && name.endsWith(suffix));
        if (match) return path.join(dir, match);
      }
    }
  }
  return undefined;
}

/** The last whole lines of a file: a long session's rollout is not worth reading whole. */
export function tailLines(file, bytes = ROLLOUT_TAIL_BYTES) {
  let handle;
  try {
    handle = fs.openSync(file, "r");
    const size = fs.fstatSync(handle).size;
    const length = Math.min(size, bytes);
    const buffer = Buffer.alloc(length);
    fs.readSync(handle, buffer, 0, length, size - length);
    const text = buffer.toString("utf8");
    // A truncated first line is not JSON; drop it rather than fail on it.
    return (length < size ? text.slice(text.indexOf("\n") + 1) : text).split("\n");
  } catch { return []; }
  finally { if (handle !== undefined) try { fs.closeSync(handle); } catch { /* already gone */ } }
}

/**
 * The newest model and token count in a stretch of rollout lines. The last
 * turn wins: a session whose model changed mid-run reports what it runs now.
 */
export function rolloutFacts(lines) {
  const facts = {};
  for (const line of lines) {
    let record;
    try { record = JSON.parse(line); } catch { continue; }
    const payload = record?.payload ?? record;
    if (record?.type === "turn_context" && typeof payload?.model === "string" && payload.model.trim()) {
      facts.model = payload.model.trim().slice(0, 80);
    }
    if (payload?.type === "token_count") {
      const info = payload.info ?? record?.info;
      const used = info?.last_token_usage?.total_tokens;
      const limit = info?.model_context_window;
      // Session totals accumulate across turns/compactions, not active context.
      // An unusable newest sample must not leave a stale earlier reading behind.
      delete facts.context;
      if (Number.isInteger(used) && Number.isInteger(limit) && used >= 0 &&
          used <= limit && limit >= 1 && limit <= 1_000_000_000) {
        facts.context = { used, limit };
      }
    }
  }
  return facts;
}

/** The `model = "..."` of ~/.codex/config.toml, outside any table: the configured default. */
export function configuredModel(home = codexHome()) {
  let text;
  try { text = fs.readFileSync(path.join(home, "config.toml"), "utf8"); } catch { return undefined; }
  for (const line of text.split("\n")) {
    const trimmed = line.trim();
    if (trimmed.startsWith("[")) break; // past the top level; per-profile models are not this session's
    const match = /^model\s*=\s*"([^"]{1,80})"/.exec(trimmed);
    if (match) return match[1].trim() || undefined;
  }
  return undefined;
}

/**
 * What this Codex session can honestly say about itself: the live model its own
 * rollout names, its context usage, and the configured default model. The
 * default is only for a connect before the rollout names a model; it is never
 * reported as the live model.
 */
export function sessionFacts(id, options = {}) {
  const home = options.codexHome ?? codexHome();
  try {
    const file = rolloutPath(id, home);
    const facts = file ? rolloutFacts(tailLines(file)) : {};
    return { model: facts.model, context: facts.context, defaultModel: configuredModel(home) };
  } catch { return {}; }
}

/** The out-of-usage follow for one Codex session's rollout. */
export function usageFollow(binding, options) {
  return createUsageFollow({ now: options.now ?? Date.now, signal: options.signal, sleep: options.usageSleep ?? pause,
    rollout: () => rolloutPath(binding.nativeSessionId, options.codexHome ?? codexHome()), tail: file => tailLines(file) });
}

/* ------------------------- delivery into the session -------------------------
 * `codex queue` hands text to the session; Codex cannot say when the session
 * takes it in, so for Codex a delivery is "read" once it is queued.
 */

export async function checkQueue({ run = runFile } = {}) {
  try {
    const { stdout } = await run("codex", ["queue", "--help"], { timeout: 10000, maxBuffer: 65536 });
    if (!stdout.includes("--thread") || !stdout.includes("--message")) throw new Error();
  } catch { throw fatal("This Codex CLI lacks 'queue --thread --message'; upgrade before connecting. Verified with Codex CLI 0.153.4."); }
}

export async function queueMessage(id, text, { run = runFile, remote, signal } = {}) {
  if (!UUID.test(id) || Buffer.byteLength(text) > MAX_DELIVERY) throw fatal("Invalid Codex queue delivery.");
  const args = ["queue", "--thread", id, "--message", text];
  if (remote) {
    if (!/^(unix:\/\/|wss?:\/\/)/.test(remote)) throw fatal("Invalid explicit Codex --remote endpoint.");
    args.push("--remote", remote);
  }
  try {
    await run("codex", args, { timeout: 30000, maxBuffer: 65536, signal });
  } catch { throw fatal("Codex queue failed or timed out; cursor retained. Check the target session/daemon, then restart watch. A timeout may have queued a duplicate."); }
}

export const checkDelivery = checkQueue;
export const deliver = queueMessage;
