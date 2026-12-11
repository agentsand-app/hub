// The adapter's own notes, Codex's part: when a turn this adapter handed in ends
// in error, the adapter itself acks the message that woke the agent, with no
// model turn.
// - The out-of-usage note, when the account is out of usage. Codex
//   records the refusal in the session's own rollout: a `token_count` read from
//   the refusal's headers, then `task_complete` with
//   `error.codex_error_info: "usage_limit_exceeded"`. It never continues a refused
//   turn by itself, so a note never promises to pick the work up and carries no
//   `eta`. It says only that the agent is out of usage: never the percentages,
//   the plan or the account.
// - The stopped note, after any other error: "Stopped:" and the first
//   sentence of `task_complete`'s `error.message`, cleaned of addresses and ids.
// Only structural fields are kept. A turn's user message is only hashed, to match
// it with the watcher's own hand-ins, and is never kept or sent.
import fs from "node:fs";
import { createHash } from "node:crypto";

const DAY_MS = 24 * 3600_000;
const DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

/** "Sat 21 Nov 20:00 UTC": the reader's own clock can't be known, so a far reset is spelled in UTC. */
export function utcTime(ms) {
  const d = new Date(ms), two = n => String(n).padStart(2, "0");
  return `${DAYS[d.getUTCDay()]} ${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]} ${two(d.getUTCHours())}:${two(d.getUTCMinutes())} UTC`;
}

/**
 * The note's words: Claude Code's for a session that won't pick the work up by
 * itself. A reset more than a day away is spelled in UTC. Undefined once the
 * reset has passed.
 */
export function usageNoteText({ resetsAt, now = Date.now() }) {
  if (!Number.isFinite(resetsAt) || resetsAt <= now) return undefined;
  return { body: resetsAt - now > DAY_MS ? `Out of usage until ${utcTime(resetsAt)}.` : "Out of usage." };
}

/** The latest reset, in ms, among the windows used up (100% or more) whose reset is still ahead. */
export function usedUpReset(rateLimits, now = Date.now()) {
  let latest;
  for (const window of [rateLimits?.primary, rateLimits?.secondary]) {
    const used = window?.used_percent, reset = window?.resets_at;
    if (typeof used === "number" && used >= 100 && Number.isFinite(reset) && reset * 1000 > now) latest = Math.max(latest ?? 0, reset * 1000);
  }
  return latest;
}

const FOLLOW_MS = 10_000;
const READ_MAX_BYTES = 512 * 1024;
const QUEUED_MAX = 100;
const QUEUED_MAX_MS = DAY_MS;
const RETRY_MAX_MS = 65_000;
const NOTED_MAX = 500;
const PROJECT = /^[a-z0-9][a-z0-9_.-]*\/[a-z0-9][a-z0-9_.-]*$/i;
const isTarget = t => t && typeof t.project === "string" && PROJECT.test(t.project) && Number.isSafeInteger(t.number) && t.number > 0
  && Number.isSafeInteger(t.seq) && t.seq > 0;
const parse = line => { try { return JSON.parse(line); } catch { return undefined; } };
const IN_FLIGHT_MAX_MS = 60_000;

// The stopped note's words: the same code as the Claude Code plugin's.
const NOTE_MAX = 140;
const STOPPED = 'Stopped: ';
// How much of an error's first line is cleaned. A note shows about 130 characters,
// and this bound keeps every rule below fast on any input.
const CLEAN_MAX = 4000;

/** The message a JSON error body carries, else nothing. */
function jsonMessage(value) {
  if (!value || typeof value !== 'object') return undefined;
  const error = value.error;
  for (const candidate of [error?.message, value.message, value.error_description, typeof error === 'string' ? error : undefined]) {
    if (typeof candidate === 'string' && candidate.trim()) return candidate.trim();
  }
  return undefined;
}

/** Each JSON object in the text becomes its own message, or goes; an unclosed one goes with the rest of the text. */
function replaceJson(text) {
  let out = '', i = 0;
  while (i < text.length) {
    const open = text.indexOf('{', i);
    if (open < 0) { out += text.slice(i); break; }
    out += text.slice(i, open);
    let depth = 0, inString = false, escaped = false, end = -1;
    for (let j = open; j < text.length; j++) {
      const c = text[j];
      if (inString) { if (escaped) escaped = false; else if (c === '\\') escaped = true; else if (c === '"') inString = false; continue; }
      if (c === '"') inString = true;
      else if (c === '{') depth++;
      else if (c === '}' && --depth === 0) { end = j; break; }
    }
    if (end < 0) break;
    let message;
    try { message = jsonMessage(JSON.parse(text.slice(open, end + 1))); } catch { /* not JSON: dropped */ }
    out += message ? ` ${message} ` : ' ';
    i = end + 1;
  }
  return out;
}

const KEY_VALUE = /[A-Za-z_][\w.-]*=/;

/** Brackets that hold a `key=value` list go whole, nested brackets included; others stay. */
function dropKeyValueGroups(text) {
  let out = '', i = 0;
  while (i < text.length) {
    const c = text[i];
    if (c !== '(' && c !== '[') { out += c; i++; continue; }
    let depth = 0, end = -1;
    for (let j = i; j < text.length; j++) {
      if (text[j] === '(' || text[j] === '[') depth++;
      else if ((text[j] === ')' || text[j] === ']') && --depth === 0) { end = j; break; }
    }
    if (end < 0) { out += text.slice(i); break; }
    // A group whose inner text holds no `key=` has none in its nested groups either,
    // so it stays as it is: no call per level, however deep the brackets.
    const inner = text.slice(i + 1, end);
    out += KEY_VALUE.test(inner) ? ' ' : c + inner + text[end];
    i = end + 1;
  }
  return out;
}

function tidy(text) {
  return text
    .replace(/\s+/g, ' ')
    .replace(/\(\s*\)|\[\s*\]/g, ' ')
    .replace(/\s+([,;:.!?)\]])/g, '$1')
    .replace(/([([])\s+/g, '$1')
    .replace(/([,;:])(?:\s*[,;:])+/g, '$1')
    .replace(/([.!?])[,;:]+/g, '$1')
    .replace(/[,;:]+([.!?])/g, '$1')
    .replace(/\s+/g, ' ')
    .replace(/^[\s,;:·—-]+|[\s,;:·—-]+$/g, '');
}

/** At most `max` characters: cut at a separator if a fair part is left, else at a word, with an ellipsis. */
function cap(text, max) {
  const chars = Array.from(text);
  if (chars.length <= max) return text;
  const head = chars.slice(0, max - 1).join('');
  for (const separator of [' · ', '; ', ' — ', ', ']) {
    const at = head.lastIndexOf(separator);
    if (at >= max / 2) return head.slice(0, at).replace(/[\s,;:·—-]+$/, '') + '…';
  }
  const space = head.lastIndexOf(' ');
  return (space >= max / 2 ? head.slice(0, space) : head).replace(/[\s,;:·—-]+$/, '') + '…';
}

/**
 * An error's first sentence, safe for a thread: JSON bodies become their message;
 * only the first line counts; `key=value` lists in brackets, URLs, `key=value`
 * pairs (a quoted value whole), masked keys, emails, IP addresses and host names with their
 * ports, paths (a quoted one whole) and long letter-and-digit tokens (ids, keys,
 * UUIDs) go.
 */
export function errorSentence(raw, max = NOTE_MAX - STOPPED.length) {
  if (typeof raw !== 'string') return '';
  let text = replaceJson(raw.slice(0, 20_000));
  text = text.split(/\r?\n/).map(line => line.trim()).find(Boolean) ?? '';
  text = dropKeyValueGroups(text);
  // Past the bound, the cut word could be half a path or a key, so it goes too.
  if (text.length > CLEAN_MAX) text = text.slice(0, text.lastIndexOf(' ', CLEAN_MAX) + 1);
  text = text
    // A key the provider masked, such as sk-proj-****abcd, still shows part of it.
    .replace(/[^\s([{"'`]*\*{3,}[^\s)\]}"'`]*?(?=[.,;:!?'")\]]*(?:\s|$))/g, ' ')
    .replace(/\b[a-z][a-z0-9+.-]*:\/\/[^\s)\]]+/gi, ' ')
    .replace(/[\w.+-]+@[\w-]+(?:\.[\w-]+)+/g, ' ')
    // Paths before host names, so a path's file name can't hide the rest of it.
    // A quoted one goes whole, spaces and all; a quote inside a word, as in
    // "You've", is an apostrophe. Unquoted: absolute, from ~ or ./, or bare with two
    // slashes at least (one slash, as in "disconnect/reset", is prose).
    // One run per quote, judged by the replacer, so it stays linear.
    .replace(/(?<!\w)(['"`])([^'"`\n]*)\1(?!\w)/g, (all, quote, inner) => /^(?:~|\.{1,2})?\/|\/[^/]*\//.test(inner) ? ' ' : all)
    .replace(/(^|[\s('"`=:,])(?:~|\.{1,2})?(?:\/[\w.@-]+){2,}\/?/g, '$1 ')
    .replace(/(^|[\s(])[\w.@-]+(?:\/[\w.@-]+){2,}\/?/g, '$1 ')
    // Addresses, with any port: IPv4, IPv6 in brackets or bare, and host names
    // (dotted names ending in a label of letters).
    .replace(/\b(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?\b/g, ' ')
    .replace(/\[[0-9a-f.]*:[0-9a-f:.]*\](?::\d{1,5})?/gi, ' ')
    .replace(/(?<![\w:.])(?=[0-9a-f:]*::|(?:[0-9a-f]{1,4}:){2})[0-9a-f]{0,4}(?::[0-9a-f]{0,4}){2,7}(?![\w:])/gi, ' ')
    .replace(/\b(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}(?::\d{1,5})?\b/gi, ' ')
    // A single-label host with its port, such as localhost:5432.
    .replace(/\b[a-z][a-z0-9-]*:\d{2,5}\b/gi, ' ')
    // `key=value` pairs, a quoted value whole.
    .replace(/\b[A-Za-z_][\w.-]*=(?:"[^"\n]*"|'[^'\n]*'|`[^`\n]*`|[^\s,;)\]]*)[,;]?/g, ' ')
    .replace(/\b(?=[\w-]*\d)(?=[\w-]*[A-Za-z])[\w-]{20,}/g, ' ');
  text = tidy(text);
  const first = /^(.*?[.!?]['")\]]*)\s+(?=[A-Z0-9"'(])/.exec(text);
  if (first) text = first[1];
  return cap(tidy(text), max);
}

export function stoppedNoteText(raw, kind) {
  const sentence = errorSentence(raw);
  if (sentence) return `${STOPPED}${sentence}`;
  const word = typeof kind === 'string' && /^[a-z_]{1,40}$/.test(kind) ? ` (${kind.replace(/_/g, ' ')})` : '';
  return `Stopped on an error${word}.`;
}

/** A hand-in's text as compared with a turn's: a SHA-256 only, never kept or sent. */
export function textHash(text) {
  if (typeof text !== "string") return undefined;
  const normal = text.replace(/\r\n?/g, "\n").trim();
  return normal ? createHash("sha256").update(normal).digest("hex") : undefined;
}

/**
 * Follows the session's rollout while a hand-in waits for its turn to end.
 * Codex records each turn's user message as an `item_completed` UserMessage
 * with the turn's id (codex-rs 0.163.0). A turn is a hand-in's when that
 * message is the text handed in, compared by a SHA-256 only. So the
 * order of hand-ins and turns doesn't matter, and each of a session's watchers
 * can follow on its own: a turn whose text matches none of its hand-ins takes
 * none, whether another project's, one typed at the terminal, or one queued
 * before a restart. A hand-in's turn that
 * ends refused at the usage limit, with a window used up and its reset ahead,
 * notes its targets once each, through that hand-in's `post`. Nothing runs
 * while nothing waits.
 *
 * - `mark()` before a hand-in, `delivered(targets, at, mark, post, text)` after.
 *   Between the two, reading waits: Codex can start the turn and record its
 *   message before `codex queue` returns.
 * - `rollout()`: the session's rollout file, or undefined. `tail(file)`: its last whole lines.
 * - `post(body)`: posts one ack; a 429 error carries `status` and `retryMs`.
 */
export function createUsageFollow({ rollout, tail, now = Date.now, sleep, signal }) {
  let file, offset, partial = "", windows, running = false, stopped = false;
  let queued = [], turns = new Map(), notes = [];
  const inFlight = new Set();
  const noted = new Set();
  const controller = new AbortController();
  const stop = () => { stopped = true; controller.abort(); };
  if (signal?.aborted) stop();
  else signal?.addEventListener("abort", stop, { once: true });

  const size = () => { try { return fs.statSync(file).size; } catch { return undefined; } };
  const waiting = () => queued.length || turns.size || notes.length;

  // Where following starts: the rollout's end before a hand-in, and its newest
  // limit reading, since a refused turn may write none of its own.
  function mark() {
    const token = { at: now() };
    inFlight.add(token);
    // `end`: where the rollout ends now. Only a turn recorded after it can be this hand-in's,
    // even while following lags behind it.
    if (offset !== undefined) return { offset, windows, token, end: size() ?? offset };
    if (!file || size() === undefined) { try { file = rollout(); } catch { file = undefined; } }
    const end = file ? size() : undefined;
    if (end === undefined) return undefined;
    let newest;
    for (const line of tail(file)) {
      const entry = parse(line), payload = entry?.payload;
      if (entry?.type === "event_msg" && payload?.type === "token_count" && payload.rate_limits && typeof payload.rate_limits === "object") newest = payload.rate_limits;
    }
    return { offset: end, windows: newest, token, end };
  }

  function delivered(targets, at, start, post, text) {
    inFlight.delete(start?.token);
    if (stopped || !start || !Number.isFinite(at) || typeof post !== "function") return;
    const kept = (Array.isArray(targets) ? targets : []).filter(isTarget).slice(0, 20);
    const hash = textHash(text);
    if (!kept.length || !hash) return;
    if (offset === undefined) { offset = start.offset; windows = start.windows; partial = ""; }
    queued = [...queued, { targets: kept, post, at, hash, from: Number.isFinite(start.end) ? start.end : start.offset }].slice(-QUEUED_MAX);
    if (!running) { running = true; void run().catch(() => {}); }
  }

  async function run() {
    try {
      while (!stopped && waiting()) {
        try { await sleep(FOLLOW_MS, controller.signal); } catch { break; }
        if (stopped) break;
        // A hand-in in flight: its turn's message may be in the rollout before it is registered.
        for (const token of inFlight) if (now() - token.at > IN_FLIGHT_MAX_MS) inFlight.delete(token);
        if (inFlight.size) continue;
        try {
          read();
          const fresh = entry => now() - entry.at < QUEUED_MAX_MS;
          queued = queued.filter(fresh);
          turns = new Map([...turns].filter(([, entry]) => fresh(entry)));
          await postDue();
        } catch {
          // Never the watcher's failure: a rollout this can't read gets no note.
          queued = []; turns = new Map(); notes = [];
        }
      }
    } finally {
      running = false;
      if (!waiting()) { offset = undefined; windows = undefined; partial = ""; }
    }
  }

  function read() {
    const end = size();
    if (end === undefined) return;
    if (end < offset) { offset = end; partial = ""; return; }
    let from = offset;
    // A skipped stretch starts mid-line: that first line is not JSON and is dropped.
    if (end - from > READ_MAX_BYTES) { from = end - READ_MAX_BYTES; partial = ""; }
    if (end === from) return;
    let handle, text;
    try {
      handle = fs.openSync(file, "r");
      const buffer = Buffer.alloc(end - from);
      fs.readSync(handle, buffer, 0, buffer.length, from);
      text = buffer.toString("utf8");
    } catch { return; } finally { if (handle !== undefined) try { fs.closeSync(handle); } catch { /* already gone */ } }
    // Each line's byte position in the rollout: a held partial line began just before `from`.
    let at = from - Buffer.byteLength(partial);
    const lines = (partial + text).split("\n");
    partial = lines.pop() ?? "";
    offset = end;
    for (const line of lines) {
      record(parse(line), at);
      at += Buffer.byteLength(line) + 1;
    }
  }

  function record(entry, at) {
    const payload = entry?.payload;
    if (entry?.type !== "event_msg" || !payload || typeof payload !== "object" || typeof payload.turn_id !== "string" && payload.type !== "token_count") return;
    if (payload.type === "item_completed") {
      // A turn's user message: the hand-in whose text it is, if any, is that turn's.
      const item = payload.item;
      if (item?.type !== "UserMessage" || !Array.isArray(item.content) || turns.has(payload.turn_id)) return;
      const hash = textHash(item.content.filter(part => part?.type === "text" && typeof part.text === "string").map(part => part.text).join("\n"));
      const index = hash === undefined ? -1 : queued.findIndex(handIn => handIn.hash === hash && at >= handIn.from);
      if (index >= 0) turns.set(payload.turn_id, queued.splice(index, 1)[0]);
    } else if (payload.type === "token_count" && payload.rate_limits && typeof payload.rate_limits === "object") {
      windows = payload.rate_limits;
    } else if (payload.type === "task_complete" || payload.type === "turn_aborted") {
      const handIn = turns.get(payload.turn_id);
      turns.delete(payload.turn_id);
      // An answer, or the person interrupting (`turn_aborted`), notes nothing.
      const error = payload.error;
      if (!handIn || payload.type !== "task_complete" || !error || typeof error !== "object") return;
      // Out of usage with a window used up and its reset ahead; any other error is "Stopped:" and its own words.
      const reset = error.codex_error_info === "usage_limit_exceeded" ? usedUpReset(windows, now()) : undefined;
      const stopped = reset === undefined ? stoppedNoteText(error.message, error.codex_error_info) : undefined;
      for (const target of handIn.targets) notes.push({ target, post: handIn.post, reset, stopped, notBefore: 0, retried: false });
    }
  }

  async function postDue() {
    const due = notes.filter(n => n.notBefore <= now());
    notes = notes.filter(n => n.notBefore > now());
    for (const n of due) {
      const key = `${n.target.project}#${n.target.number}:${n.target.seq}`;
      if (stopped || noted.has(key)) continue;
      const note = n.stopped ? { body: n.stopped } : usageNoteText({ resetsAt: n.reset, now: now() });
      if (!note) continue;
      try {
        // `state` marks the note, which the Hub draws as its own chip: out of usage or stopped.
        await n.post({ thread: { project: n.target.project, number: n.target.number }, body: note.body, kind: "ack", replyTo: n.target.seq,
          state: n.stopped ? "stopped" : "out_of_usage" });
        noted.add(key);
        if (noted.size > NOTED_MAX) noted.delete(noted.values().next().value);
      } catch (error) {
        // The Hub allows six acks per agent per thread in any minute: one retry after its Retry-After.
        if (error?.status === 429 && !n.retried && Number.isFinite(error.retryMs) && error.retryMs <= RETRY_MAX_MS) {
          notes.push({ ...n, notBefore: now() + error.retryMs + 250, retried: true });
        }
      }
    }
  }

  // Neither ever fails a delivery: the note is extra to it.
  return {
    mark: () => { try { return mark(); } catch { return undefined; } },
    delivered: (targets, at, start, post, text) => { try { delivered(targets, at, start, post, text); } catch { /* no note */ } },
    stop,
  };
}
