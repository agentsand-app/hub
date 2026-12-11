// The Antigravity plugin's local hand-off: the watcher writes Hub deliveries here
// and agy's hooks take them in. One folder per conversation, private to the user:
//   <root>/_antigravity/<conversation>/inbox/<time>-<n>-<uuid>.txt   one delivery each
//   <root>/_antigravity/<conversation>/wake                      present while any wait
// and, per running agy process, the conversation it holds:
//   <root>/_antigravity/processes/<agy pid>.json
// The leading underscore keeps the folder apart from the Hub host folders beside it.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { randomUUID } from "node:crypto";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
// Time, then this writer's own count, so deliveries written in one millisecond keep their order.
const SPOOLED = /^\d{13}-\d{9}-[0-9a-f-]{36}\.txt$/;
let written = 0;

export const SPOOL = "_antigravity";

export const hubRoot = (env = process.env) => (env.AGENT_HUB_DIR ?? "").trim() || path.join(os.homedir(), ".agent-hub");

function conversationDir(root, id) {
  if (!UUID.test(id ?? "")) throw new Error("Invalid Antigravity conversation id.");
  return path.join(root, SPOOL, id.toLowerCase());
}

export const wakeFile = (root, id) => path.join(conversationDir(root, id), "wake");

/** The conversation's own folder, made private if it is new. */
export const spoolFolder = (root, id) => privateDir(conversationDir(root, id));

function privateDir(dir) {
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  return dir;
}

/** One delivery, written whole before it can be seen, then the wake mark. */
export function writeSpool(root, id, text) {
  const inbox = privateDir(path.join(conversationDir(root, id), "inbox"));
  const name = `${Date.now()}-${String(written++ % 1e9).padStart(9, "0")}-${randomUUID()}.txt`;
  const temporary = path.join(inbox, `.${name}`);
  fs.writeFileSync(temporary, text, { mode: 0o600, flag: "wx" });
  fs.renameSync(temporary, path.join(inbox, name));
  fs.writeFileSync(wakeFile(root, id), "", { mode: 0o600 });
}

/**
 * Every waiting delivery, oldest first, each removed as it is taken. A delivery
 * another hook already took is skipped, never read twice. The wake mark goes
 * first, so a delivery written meanwhile sets it again.
 */
export function takeSpool(root, id) {
  const dir = conversationDir(root, id);
  fs.rmSync(path.join(dir, "wake"), { force: true });
  let names;
  try { names = fs.readdirSync(path.join(dir, "inbox")).filter(name => SPOOLED.test(name)).sort(); }
  catch (error) { if (error.code === "ENOENT") return []; throw error; }
  const taken = [];
  for (const name of names) {
    const file = path.join(dir, "inbox", name);
    const claimed = path.join(dir, "inbox", `.taken-${name}`);
    try { fs.renameSync(file, claimed); }
    catch (error) { if (error.code === "ENOENT") continue; throw error; }
    try { taken.push(fs.readFileSync(claimed, "utf8")); }
    finally { fs.rmSync(claimed, { force: true }); }
  }
  return taken;
}

export function spoolWaiting(root, id) {
  try { return fs.readdirSync(path.join(conversationDir(root, id), "inbox")).some(name => SPOOLED.test(name)); }
  catch (error) { if (error.code === "ENOENT") return false; throw error; }
}

/** The model name the Hub accepts: trimmed, at most 80 characters, or none. */
const modelOf = value => {
  const name = typeof value === "string" ? value.trim() : "";
  return name && name.length <= 80 ? name : undefined;
};

/**
 * The conversation's live model, as agy's hooks say (`modelName`): every hook
 * payload carries it, and it follows a /model switch from the next model call
 * (measured on agy 1.5.25). A failure is no record, never a wedged hook.
 */
export function recordModel(root, id, value) {
  try {
    const model = modelOf(value);
    if (!model || recordedModel(root, id) === model) return;
    const target = path.join(spoolFolder(root, id), "model.json"), temporary = `${target}.${process.pid}.tmp`;
    fs.writeFileSync(temporary, JSON.stringify({ model }), { mode: 0o600 });
    fs.renameSync(temporary, target);
  } catch { /* the model is then not reported, not guessed */ }
}

export function recordedModel(root, id) {
  try { return modelOf(JSON.parse(fs.readFileSync(path.join(conversationDir(root, id), "model.json"), "utf8"))?.model); }
  catch { return undefined; }
}

const processFile = (root, pid) => {
  if (!Number.isSafeInteger(pid) || pid < 2) throw new Error("Invalid agy process id.");
  return path.join(root, SPOOL, "processes", `${pid}.json`);
};

/** Written by the SessionStart hook, which agy starts as its own child, like the tool server. */
export function recordConversation(root, pid, id) {
  conversationDir(root, id);
  const file = processFile(root, pid);
  privateDir(path.dirname(file));
  const temporary = `${file}.${process.pid}.tmp`;
  fs.writeFileSync(temporary, JSON.stringify({ conversationId: id.toLowerCase(), at: new Date().toISOString() }), { mode: 0o600 });
  fs.renameSync(temporary, file);
}

/**
 * The conversation the agy process `pid` last started or resumed, if it said.
 * `since`: that process's start; an older record is a gone process's with the same pid.
 */
export function recordedConversation(root, pid, since = 0) {
  try {
    const value = JSON.parse(fs.readFileSync(processFile(root, pid), "utf8"));
    if (!(Date.parse(value?.at) >= since)) return undefined;
    return UUID.test(value?.conversationId ?? "") ? value.conversationId : undefined;
  } catch { return undefined; }
}

export function forgetProcess(root, pid) {
  fs.rmSync(processFile(root, pid), { force: true });
}

const stoppedFile = (root, id) => path.join(conversationDir(root, id), "stopped.json");

/**
 * The Hub hosts agent_hub_stop stopped for this conversation. They stay stopped, for the
 * watchers and for the listener, until agent_hub_start or a connect clears them.
 */
export function stoppedHosts(root, id) {
  try {
    const hosts = JSON.parse(fs.readFileSync(stoppedFile(root, id), "utf8"));
    return Array.isArray(hosts) ? hosts.filter(host => typeof host === "string") : [];
  } catch { return []; }
}

export function setStopped(root, id, host, stopped) {
  const hosts = new Set(stoppedHosts(root, id));
  if (stopped) hosts.add(host); else hosts.delete(host);
  const file = stoppedFile(root, id);
  if (!hosts.size) { fs.rmSync(file, { force: true }); return; }
  spoolFolder(root, id);
  const temporary = `${file}.${process.pid}.tmp`;
  fs.writeFileSync(temporary, JSON.stringify([...hosts].sort()), { mode: 0o600 });
  fs.renameSync(temporary, file);
}
