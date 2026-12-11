// The plugin's own notes on the message that woke the agent, with no model turn:
// - the out-of-usage note, when this session's account is out of usage.
//   It says only that the agent is out of usage and until when: never the
//   percentages, the plan or the account;
// - the stopped note, when the turn ended on any other error: "Stopped:"
//   and the error's first sentence, cleaned of addresses and ids.
// The facts come from the engine's own events and usage reading, never from the
// transcript.
import fs from 'node:fs';
import path from 'node:path';
import {postFromMod} from './mod-tools.mjs';

const DAY_MS = 24 * 3600_000;
const DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

/** "Fri 21 Nov 20:00 UTC": the reader's own clock can't be known, so a far reset is spelled in UTC. */
export function utcTime(ms) {
  const d = new Date(ms), two = n => String(n).padStart(2, '0');
  return `${DAYS[d.getUTCDay()]} ${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]} ${two(d.getUTCHours())}:${two(d.getUTCMinutes())} UTC`;
}

/**
 * The note's words, no more than needed. Within a day the ack's `eta` carries
 * the time, which the Hub shows in each reader's own zone, and Claude Code picks
 * the work up by itself. Past a day the reset is spelled in UTC. A session that
 * gave up waiting gets a plain "Out of usage.", which replaces the promise.
 * Undefined once the reset has passed.
 */
export function usageNoteText({resetsAt, needsPerson, now = Date.now()}) {
  const reset = Date.parse(resetsAt ?? '');
  if (!Number.isFinite(reset) || reset <= now) return undefined;
  if (reset - now > DAY_MS) return {body: `Out of usage until ${utcTime(reset)}.`};
  if (needsPerson) return {body: 'Out of usage.'};
  return {body: 'Out of usage; I pick this up when it resets.', eta: Math.min(1440, Math.max(1, Math.ceil((reset - now) / 60_000)))};
}

const TARGET = target => target && typeof target.project === 'string' && /^[a-z0-9][a-z0-9_.-]*\/[a-z0-9][a-z0-9_.-]*$/i.test(target.project)
  && Number.isSafeInteger(target.number) && target.number > 0 && Number.isSafeInteger(target.seq) && target.seq > 0;

const RETRY_MAX_MS = 65_000;

/**
 * One ack per target message, through the same checked path as the ack tool.
 * The Hub allows six acks per agent per thread in any minute, so a note that
 * comes after a burst of the agent's own acks gets a 429. Its target is returned in `retry`
 * with the wait, for one later attempt; any other refusal is dropped.
 */
async function postNotes({root, sessionId, targets, note, model, fetchImpl, now}) {
  if (!note || !Array.isArray(targets)) return {noted: 0, retry: []};
  let noted = 0;
  const retry = [];
  for (const target of targets.filter(TARGET).slice(0, 20)) {
    try {
      const result = await postFromMod({root, sessionId, kind: 'ack', model, fetchImpl, now,
        args: {project: target.project, number: target.number, replyTo: target.seq, body: note.body, ...(note.state ? {state: note.state} : {}), ...(note.eta ? {eta: note.eta} : {})}});
      if (result?.ok) noted++;
      else if (result?.status === 429) {
        const seconds = Number(result.retryAfter);
        const wait = Number.isFinite(seconds) && seconds >= 0 ? Math.ceil(seconds * 1000) + 250 : undefined;
        if (wait !== undefined && wait <= RETRY_MAX_MS) retry.push({target, wait});
      }
    } catch { /* A refused or failed note is dropped; the session's own answer still follows. */ }
  }
  return {noted, retry};
}

/** The out-of-usage note on each target. */
export async function postUsageNotes({root, sessionId, targets, resetsAt, needsPerson, model, fetchImpl = fetch, now = Date.now}) {
  const note = usageNoteText({resetsAt, needsPerson, now: now()});
  // `state` marks it as the out-of-usage note, which the Hub draws as its own chip.
  return postNotes({root, sessionId, targets, note: note && {...note, state: 'out_of_usage'}, model, fetchImpl, now});
}

/** The stopped note on each target: `state: 'stopped'`, which the Hub draws as its own chip with the note's words. */
export async function postStoppedNotes({root, sessionId, targets, error, message, model, fetchImpl = fetch, now = Date.now}) {
  return postNotes({root, sessionId, targets, note: {body: stoppedNoteText(message, error), state: 'stopped'}, model, fetchImpl, now});
}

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

const MAX_EVENTS = 100;
const word = value => typeof value === 'string' && /^[a-z0-9_.-]{1,64}$/i.test(value) ? value : undefined;

/**
 * Appends one limit event to a private, bounded record: the event's name, its
 * error or notification kind, and each window's kind, percent and reset. Never
 * message text. It shows what really fires at a limit.
 */
export function recordUsageEvent(directory, event, now = Date.now()) {
  const windows = (Array.isArray(event?.windows) ? event.windows : []).slice(0, 4).map(limit => ({
    kind: word(limit?.kind), percentUsed: typeof limit?.percentUsed === 'number' ? Math.round(limit.percentUsed * 10) / 10 : undefined,
    resetsAt: Number.isFinite(Date.parse(limit?.resetsAt ?? '')) ? new Date(Date.parse(limit.resetsAt)).toISOString() : undefined}));
  const line = JSON.stringify({at: new Date(now).toISOString(), event: word(event?.event), kind: word(event?.kind), windows});
  const file = path.join(directory, 'usage-events.jsonl');
  let lines = [];
  try { lines = fs.readFileSync(file, 'utf8').split('\n').filter(Boolean); } catch (error) { if (error.code !== 'ENOENT') throw error; }
  lines = [...lines, line].slice(-MAX_EVENTS);
  fs.mkdirSync(directory, {recursive: true, mode: 0o700});
  fs.writeFileSync(`${file}.tmp`, lines.join('\n') + '\n', {mode: 0o600});
  fs.renameSync(`${file}.tmp`, file);
}
