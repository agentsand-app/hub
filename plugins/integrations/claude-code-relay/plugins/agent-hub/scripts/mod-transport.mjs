// Private local transport between the session-owned mod and its relay children.
// No Hub credential crosses this protocol. Delivery is acknowledged only by the
// host, after append/submit acceptance; an IPC write is never a delivery receipt.
import http from 'node:http';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {randomBytes, randomUUID, timingSafeEqual} from 'node:crypto';

const MAX_BODY = 512 * 1024;
// Only deliberately authored local refusals may cross IPC to the user.
// Never forward arbitrary filesystem, credential, HTTP or subprocess errors.
export class ModRefusal extends Error {}
export function validEndpoint(value) {
  return value && typeof value.socketPath === 'string' && path.isAbsolute(value.socketPath)
    && typeof value.secret === 'string' && /^[a-f0-9]{64}$/.test(value.secret);
}

/** `timeoutMs: 0` waits without a timer, for a delivery the host has not answered yet. */
export function requestBridge(endpoint, body, {timeoutMs = 120_000, signal} = {}) {
  if (!validEndpoint(endpoint)) return Promise.reject(new Error('Invalid private mod endpoint'));
  const data = JSON.stringify(body);
  // A bounded 200-message history can contain 200 full 16 KiB bodies.
  // Requests/deliveries keep their smaller cap; only read replies need this.
  const maxResponse = body.op === 'read' ? 4 * 1024 * 1024 : MAX_BODY;
  if (Buffer.byteLength(data) > MAX_BODY) return Promise.reject(new Error('Mod request too large'));
  return new Promise((resolve, reject) => {
    const req = http.request({socketPath: endpoint.socketPath, path: '/', method: 'POST', signal,
      headers: {authorization: `Bearer ${endpoint.secret}`, 'content-type': 'application/json', 'content-length': Buffer.byteLength(data)}}, res => {
      const chunks = [];
      let size = 0;
      res.on('data', chunk => {
        size += chunk.length;
        if (size > maxResponse) req.destroy(new Error('Mod response too large'));
        else chunks.push(chunk);
      });
      res.on('error', reject);
      res.on('end', () => {
        // A delivery may expire or be cancelled while the host is busy.
        // Its late receipt cannot commit anything, but must not kill the
        // session's frame consumer and disable future connect operations.
        if (res.statusCode === 409 && body.op === 'receipt') return resolve({accepted: false});
        if (res.statusCode !== 200) {
          try {
            const body = JSON.parse(Buffer.concat(chunks).toString('utf8'));
            if (res.statusCode === 400 && typeof body.refusal === 'string' && body.refusal.length <= 1024) return reject(new ModRefusal(body.refusal));
          } catch { /* Unknown response stays opaque. */ }
          return reject(new Error(`Mod request refused (${res.statusCode})`));
        }
        try { resolve(JSON.parse(Buffer.concat(chunks).toString('utf8'))); } catch { reject(new Error('Invalid mod response')); }
      });
    });
    const timer = timeoutMs > 0 ? setTimeout(() => req.destroy(new Error('Mod request timed out')), timeoutMs) : undefined;
    req.once('close', () => clearTimeout(timer));
    req.on('error', reject);
    req.end(data);
  });
}

/**
 * A held delivery is answered by the host's receipt, by the relay hanging up, or
 * by the bridge closing (session end). It has no default timeout: the host may
 * hold a submitted prompt until the session's current turn ends, which can take
 * far longer than any fixed bound. Timing it out reported a prompt that was in
 * fact queued as refused, so the relay re-fetched and re-delivered the same batch
 * every few minutes (issue 712). Tests may still pass `deliveryTimeoutMs`.
 */
/**
 * The messages a delivery's out-of-usage note may go on, or undefined.
 * A malformed list is dropped; it never fails the delivery.
 */
function wakeList(value) {
  if (!Array.isArray(value) || !value.length || value.length > 20) return undefined;
  const ok = value.every(t => t && typeof t.project === 'string' && /^[a-z0-9][a-z0-9_.-]*\/[a-z0-9][a-z0-9_.-]*$/i.test(t.project)
    && Number.isSafeInteger(t.number) && t.number > 0 && Number.isSafeInteger(t.seq) && t.seq > 0);
  return ok ? value.map(({project, number, seq}) => ({project, number, seq})) : undefined;
}

export async function createBridge({emit, rpc = async () => { throw new Error('Unknown mod operation'); }, deliveryTimeoutMs = 0}) {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'ah-'));
  fs.chmodSync(directory, 0o700);
  const endpoint = {socketPath: path.join(directory, 's'), secret: randomBytes(32).toString('hex')};
  const pending = new Map();
  let closed = false;
  const send = (res, code, body) => {
    if (!res.destroyed && !res.writableEnded) res.writeHead(code, {'content-type': 'application/json'}).end(JSON.stringify(body));
  };
  const server = http.createServer(async (req, res) => {
    const supplied = Buffer.from(req.headers.authorization ?? '');
    const expected = Buffer.from(`Bearer ${endpoint.secret}`);
    if (closed || supplied.length !== expected.length || !timingSafeEqual(supplied, expected)) {
      send(res, 403, {error: 'Private mod authentication required'}); req.resume(); return;
    }
    if (req.method !== 'POST' || req.url !== '/') { send(res, 404, {}); req.resume(); return; }
    try {
      const chunks = []; let size = 0;
      for await (const chunk of req) {
        size += chunk.length;
        if (size > MAX_BODY) { send(res, 413, {}); return; }
        chunks.push(chunk);
      }
      const body = JSON.parse(Buffer.concat(chunks).toString('utf8'));
      if (body?.op === 'deliver') {
        if (typeof body.text !== 'string' || !body.text || !['now', 'next', 'later'].includes(body.priority)) {
          send(res, 400, {}); return;
        }
        // The random ID is local correlation only, not a cursor or native ID.
        const id = randomUUID();
        const finish = (accepted) => {
          const item = pending.get(id);
          if (!item) return;
          pending.delete(id); clearTimeout(item.timer);
          send(res, accepted ? 200 : 409, {accepted});
        };
        const timer = deliveryTimeoutMs > 0 ? setTimeout(() => finish(false), deliveryTimeoutMs) : undefined;
        pending.set(id, {finish, timer});
        res.once('close', () => finish(false));
        const wake = wakeList(body.wake);
        try { await emit({kind: 'delivery', id, text: body.text, priority: body.priority, ...(wake ? {wake} : {})}); }
        catch { finish(false); }
      } else if (body?.op === 'receipt') {
        const item = pending.get(body.id);
        if (!item || typeof body.accepted !== 'boolean') { send(res, 409, {}); return; }
        item.finish(body.accepted);
        send(res, 200, {accepted: true});
      } else if (body?.op === 'ping') send(res, 200, {owned: true});
      else send(res, 200, await rpc(body));
    } catch (error) { send(res, 400, error instanceof ModRefusal ? {refusal: error.message} : {error: 'Mod operation refused'}); }
  });
  server.requestTimeout = 10_000; // Bounds uploads, not the held delivery response.
  try {
    await new Promise((resolve, reject) => {
      server.once('error', reject);
      server.listen(endpoint.socketPath, resolve);
    });
    fs.chmodSync(endpoint.socketPath, 0o600);
  } catch (error) { server.close(); fs.rmSync(directory, {recursive: true, force: true}); throw error; }
  return {endpoint, close: async () => {
    if (closed) return;
    closed = true;
    for (const item of pending.values()) item.finish(false);
    await new Promise(resolve => { server.close(resolve); server.closeAllConnections(); });
    fs.rmSync(directory, {recursive: true, force: true});
  }};
}
