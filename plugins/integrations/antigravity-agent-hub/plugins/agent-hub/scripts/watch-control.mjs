// Private capability RPC for stopping this session's owned watcher. Never kill
// a PID from a stale file: a live listener must prove it owns this capability.
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import {randomBytes, timingSafeEqual} from 'node:crypto';
const refusal = () => Object.assign(new Error('The owned watcher could not be controlled. Inspect its local status; no process was killed and no cursor was changed.'), {fatal: true});
const loopback = '127.0.0.1';
const descriptorPath = directory => path.join(directory, 'watch-control.json');
function descriptor(directory) {
  const file = descriptorPath(directory);
  let stat;
  try { stat = fs.lstatSync(file); } catch (error) { if (error.code === 'ENOENT') return; throw refusal(); }
  if (!stat.isFile() || stat.isSymbolicLink() || stat.size > 1024) throw refusal();
  let value;
  try { value = JSON.parse(fs.readFileSync(file, 'utf8')); } catch { throw refusal(); }
  if (!Number.isSafeInteger(value.port) || value.port < 1 || value.port > 65535 || !/^[a-f0-9]{64}$/.test(value.secret)) throw refusal();
  return value;
}

export async function serveWatchControl(directory, stop) {
  const secret = randomBytes(32).toString('hex');
  const expected = Buffer.from(`Bearer ${secret}`);
  const server = http.createServer((request, response) => {
    const supplied = Buffer.from(request.headers.authorization ?? '');
    if (request.method !== 'POST' || request.url !== '/stop' || supplied.length !== expected.length || !timingSafeEqual(supplied, expected)) {
      response.writeHead(403); response.end(); return;
    }
    response.writeHead(200, {'content-type': 'application/json', 'cache-control': 'no-store'});
    response.end('{"stopping":true}', stop);
  });
  server.headersTimeout = 5000;
  server.requestTimeout = 5000;
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, loopback, () => {server.removeListener('error', reject); resolve();});
  });
  const file = descriptorPath(directory), tmp = `${file}.${secret}.tmp`;
  try {
    fs.writeFileSync(tmp, JSON.stringify({port: server.address().port, secret}), {flag: 'wx', mode: 0o600});
    fs.renameSync(tmp, file);
  } catch (error) {
    fs.rmSync(tmp, {force: true}); server.closeAllConnections(); server.close(); throw error;
  }
  return async () => {
    await new Promise(resolve => {server.close(resolve); server.closeAllConnections();});
    if (descriptor(directory)?.secret === secret) fs.unlinkSync(file);
  };
}

export async function stopWatcher(directory) {
  const saved = descriptor(directory);
  if (!saved) return {stopping: false, message: 'No owned watcher control is saved for this session and Hub.'};
  try {
    const response = await fetch(`http://${loopback}:${saved.port}/stop`, {method: 'POST', redirect: 'error',
      signal: AbortSignal.timeout(5000), headers: {authorization: `Bearer ${saved.secret}`}});
    const reader = response.body?.getReader();
    if (!reader) throw refusal();
    const chunks = [];
    let size = 0;
    try {
      if (!response.ok) throw refusal();
      for (;;) {
        const {value, done} = await reader.read();
        if (done) break;
        size += value.byteLength;
        if (size > 128) throw refusal();
        chunks.push(value);
      }
    } finally { await reader.cancel().catch(() => {}); }
    if (Buffer.concat(chunks).toString('utf8') !== '{"stopping":true}') throw refusal();
    return {stopping: true};
  } catch { throw refusal(); }
}
