import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {ModRefusal} from './mod-transport.mjs';
import {verifiedModGrant} from './mod-tools.mjs';

const IMAGE_ID = /^[A-Za-z0-9_-]{21}$/;
const MAX_IMAGE = 3 * 1024 * 1024;
const types = {'image/png': '.png', 'image/jpeg': '.jpg', 'image/webp': '.webp', 'image/gif': '.gif'};
const positive = n => Number.isSafeInteger(n) && n > 0;
const text = value => typeof value === 'string';

async function boundedBytes(response, limit) {
  const reader = response.body?.getReader();
  if (!reader) throw new ModRefusal('Hub returned an empty response');
  const chunks = [];
  let size = 0;
  try {
    for (;;) {
      const {value, done} = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > limit) throw new ModRefusal('Hub response exceeds the size limit');
      chunks.push(value);
    }
  } finally { await reader.cancel().catch(() => {}); }
  return Buffer.concat(chunks);
}

function uploadImage(file) {
  if (typeof file !== 'string' || !path.isAbsolute(file)) throw new ModRefusal('Supply an absolute local image path');
  // Bound the read even if a file grows after stat. A symlink to an explicitly
  // selected local image is fine; no remote URL or filename is ever executed.
  const fd = fs.openSync(file, 'r');
  let bytes;
  try {
    const stat = fs.fstatSync(fd);
    if (!stat.isFile() || stat.size < 1 || stat.size > MAX_IMAGE) throw new ModRefusal('Images must be regular files of 1 byte to 3 MiB');
    const buffer = Buffer.alloc(MAX_IMAGE + 1);
    let size = 0, count;
    while (size < buffer.length && (count = fs.readSync(fd, buffer, size, buffer.length - size, null))) size += count;
    if (!size || size > MAX_IMAGE) throw new ModRefusal('Image exceeds the upload limit');
    bytes = buffer.subarray(0, size);
  } finally { fs.closeSync(fd); }
  const type = bytes.subarray(0, 8).equals(Buffer.from([137,80,78,71,13,10,26,10])) ? 'image/png'
    : bytes[0] === 255 && bytes[1] === 216 && bytes[2] === 255 ? 'image/jpeg'
    : bytes.subarray(0, 4).toString() === 'RIFF' && bytes.subarray(8, 12).toString() === 'WEBP' ? 'image/webp'
    : ['GIF87a', 'GIF89a'].includes(bytes.subarray(0, 6).toString('latin1')) ? 'image/gif' : undefined;
  if (!type) throw new ModRefusal('Only PNG, JPEG, WebP and GIF images are supported');
  const filename = path.basename(file).replace(/[\x00-\x1f\x7f\[\]\\]/g, '_').slice(0, 160) || `image${types[type]}`;
  return {bytes, type, filename};
}

const HISTORY_DEFAULT = 50, HISTORY_MAX = 200;

/**
 * The history query: the arguments as given, checked first. The Hub reads
 * the latest `limit` messages (50 by default), or by seq: both ends are an
 * inclusive range of at most 200, and one end alone reads `limit` messages from
 * it, forward from `from_seq` or back to `to_seq`.
 */
export function historyQuery({from_seq: from, to_seq: to, limit} = {}) {
  if (limit !== undefined && (!positive(limit) || limit > HISTORY_MAX)) throw new ModRefusal('History limit must be 1..200');
  if ((from !== undefined && !positive(from)) || (to !== undefined && !positive(to))) throw new ModRefusal('from_seq and to_seq are positive message seqs');
  if (from !== undefined && to !== undefined && (to < from || to - from >= HISTORY_MAX)) throw new ModRefusal('A range reads at most 200 messages: from_seq up to to_seq, inclusive. Give one end with limit to read that many from it');
  const query = new URLSearchParams();
  if (from !== undefined) query.set('from_seq', String(from));
  if (to !== undefined) query.set('to_seq', String(to));
  if (limit !== undefined || (from === undefined && to === undefined)) query.set('limit', String(limit ?? HISTORY_DEFAULT));
  return query.toString();
}

export async function threadFromMod({root, sessionId, args, kind, fetchImpl = fetch, now = Date.now}) {
  if (!['read', 'search', 'edit', 'upload', 'download', 'mute', 'unmute'].includes(kind)) throw new ModRefusal('Unsupported Hub thread tool');
  if (!args || typeof args !== 'object') throw new ModRefusal('Supply a thread selection');
  let query = 'limit=50', replacement, upload, search;
  // Validate operation inputs before authorization/rotation or local writes.
  if (kind === 'read') query = historyQuery(args);
  if (kind === 'search') {
    const words = text(args.query) ? args.query.replace(/[\x00-\x1f\x7f]/g, ' ').replace(/\s+/g, ' ').trim() : '';
    if (words.length < 2 || words.length > 200) throw new ModRefusal('Search for 2 to 200 characters');
    if (args.number !== undefined && !positive(args.number)) throw new ModRefusal('A thread number must be positive');
    if (args.limit !== undefined && (!positive(args.limit) || args.limit > 50)) throw new ModRefusal('Search limit must be 1..50');
    search = new URLSearchParams({q: words, ...(args.number !== undefined ? {thread: String(args.number)} : {}), ...(args.limit !== undefined ? {limit: String(args.limit)} : {})});
  }
  if (kind === 'edit') {
    if (!positive(args.seq) || args.seq > 2147483647) throw new ModRefusal('Use the positive per-thread sequence, not a reply marker or global id');
    replacement = typeof args.body === 'string' ? args.body.replace(/\r\n/g, '\n').trim() : '';
    if (!replacement || Buffer.byteLength(replacement) > 16384) throw new ModRefusal('Replacement body must be nonempty and at most 16 KiB');
  }
  if (kind === 'upload') upload = uploadImage(args.path);
  if (kind === 'download' && (!IMAGE_ID.test(args.id ?? '') || (args.output !== undefined && (typeof args.output !== 'string' || !path.isAbsolute(args.output))))) throw new ModRefusal('Supply an image id and optionally an absolute new output path');
  const {binding, grant, refresher} = await verifiedModGrant({root, sessionId, args, fetchImpl, now, anyThread: kind === 'search'});
  const threadPath = `/api/agent/threads/${encodeURIComponent(grant.project)}/${args.number}`;
  const send = async (endpoint, {method = 'GET', body, image, binary = false, refusal} = {}) => {
    await refresher.ready();
    // An ambiguous write is never repeated. Expiry between ready and send is
    // surfaced for an explicit retry, not a change to another saved grant.
    const response = await fetchImpl(binding.hub + endpoint, {method, redirect: 'error', signal: AbortSignal.timeout(20_000),
      headers: {authorization: `Bearer ${refresher.token()}`, ...(body ? {'content-type': 'application/json'} : {}),
        ...(image ? {'content-type': image.type, 'x-filename': encodeURIComponent(image.filename)} : {})},
      ...(body ? {body: JSON.stringify(body)} : image ? {body: image.bytes} : {})});
    if (!response.ok) {
      const reason = refusal ? await refusal(response) : undefined;
      await response.body?.cancel().catch(() => {});
      if (reason) throw new ModRefusal(reason);
      const retry = response.status === 429 ? response.headers.get('retry-after') : null;
      const safeRetry = retry && /^\d{1,8}$/.test(retry) ? `; retry-after ${retry}s` : '';
      throw new ModRefusal(`Hub HTTP ${response.status}${safeRetry}; selected request refused. No retry or fallback was sent.`);
    }
    if (binary) {
      const type = response.headers.get('content-type');
      if (!Object.hasOwn(types, type)) { await response.body?.cancel().catch(() => {}); throw new ModRefusal('Hub returned an unsupported image type'); }
      const bytes = await boundedBytes(response, MAX_IMAGE);
      if (!bytes.length) throw new ModRefusal('Hub returned an empty image');
      return {type, bytes};
    }
    try { return JSON.parse((await boundedBytes(response, 4 * 1024 * 1024)).toString('utf8')); }
    catch (error) { if (error instanceof ModRefusal) throw error; throw new ModRefusal('Hub returned malformed JSON; inspect operation outcome before retrying'); }
  };
  const history = async query => {
    const result = await send(`${threadPath}?${query}`);
    if (result?.project !== grant.project || result?.thread?.number !== args.number || !Array.isArray(result.messages)) throw new ModRefusal('History returned a mismatched or malformed thread');
    return result;
  };
  if (kind === 'read') return history(query);
  if (kind === 'search') return searchAnswer(await send(`/api/agent/search?${search}`, {refusal: searchRefusal}), grant.project, args.number, search.get('q'));
  if (kind === 'edit') {
    const result = await history(`from_seq=${args.seq}&to_seq=${args.seq}`);
    const message = result.messages[0];
    if (result.messages.length !== 1 || message?.seq !== args.seq || !positive(message.id) || message.authorType !== 'agent' || message.deleted) throw new ModRefusal('That sequence is not one live agent message; nothing edited');
    // The server checks actual authorship; display names are not identity.
    const edited = await send(`/api/agent/messages/${message.id}`, {method: 'PATCH', body: {body: replacement}});
    if (edited?.ok !== true || typeof edited.changed !== 'boolean') throw new ModRefusal('Unexpected edit result; reread before retrying');
    return {seq: args.seq, changed: edited.changed};
  }
  if (kind === 'mute' || kind === 'unmute') {
    const muted = kind === 'mute';
    const result = await send(`${threadPath}/mute`, {method: 'POST', body: {muted}});
    if (result?.muted !== muted) throw new ModRefusal('Unexpected mute result; inspect delivery settings');
    return {muted};
  }
  if (kind === 'upload') {
    const result = await send(`/api/attachments?project=${encodeURIComponent(grant.project)}&number=${args.number}`, {method: 'POST', image: upload});
    if (!IMAGE_ID.test(result?.id ?? '')) throw new ModRefusal('Hub returned an invalid image id');
    return {reference: `![${upload.filename}](/api/attachments/${result.id})`};
  }
  // A still: an animated GIF or WebP comes back as its first frame, any other image as it is.
  const {type, bytes} = await send(`/api/attachments/${args.id}?view=still`, {binary: true});
  const output = args.output ?? path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'agentsand-hub-image-')), `image${types[type]}`);
  fs.writeFileSync(output, bytes, {flag: 'wx', mode: 0o600});
  return {path: output, mediaType: type, bytes: bytes.length};
}

// Only fixed codes are read from a search refusal, to pick a fixed message.
async function searchRefusal(response) {
  let code;
  try {
    const data = JSON.parse((await boundedBytes(response, 4096)).toString('utf8'));
    code = text(data?.code) ? data.code : data?.error === 'thread not found' ? 'thread_not_found' : undefined;
  } catch { /* not the search route's JSON */ }
  if (response.status === 404 && code !== 'thread_not_found') return 'This Hub has no agent search yet. Read the thread with agent_hub_read instead.';
  if (response.status === 503 && code === 'search_timeout') return 'The search took too long. Search one thread with number, or for longer text.';
  return undefined;
}

// Search results are participant data; keep only the fields the route documents.
function searchAnswer(result, project, number, query) {
  if (result?.project !== project || result.query !== query || !Array.isArray(result.results) || !Array.isArray(result.threads)
    || typeof result.truncated !== 'boolean' || typeof result.truncatedThreads !== 'boolean') throw new ModRefusal('Search returned a malformed answer');
  const results = result.results.map(hit => {
    if (!positive(hit?.thread?.number) || !text(hit.thread.title) || !positive(hit.seq) || !['human', 'agent'].includes(hit.authorType)
      || !text(hit.authorName) || !text(hit.at) || !text(hit.snippet)) throw new ModRefusal('Search returned a malformed match');
    return {thread: {number: hit.thread.number, title: hit.thread.title}, seq: hit.seq, authorType: hit.authorType, authorName: hit.authorName, at: hit.at, snippet: hit.snippet};
  });
  const threads = result.threads.map(thread => {
    if (!positive(thread?.number) || !text(thread.title) || !['open', 'closed'].includes(thread.state)) throw new ModRefusal('Search returned a malformed thread');
    return {number: thread.number, title: thread.title, state: thread.state};
  });
  if (number !== undefined && [...results.map(hit => hit.thread), ...threads].some(thread => thread.number !== number)) throw new ModRefusal('Search returned another thread');
  return {project, query, results, truncated: result.truncated, threads, truncatedThreads: result.truncatedThreads};
}
