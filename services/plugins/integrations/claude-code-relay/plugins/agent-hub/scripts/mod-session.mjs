#!/usr/bin/env node
// Owned by $.process.spawn, never a Bash background task. All secrets stay in
// Node/private IPC; the mod receives only an ephemeral local endpoint and text.
import './node-runtime.mjs';
import fs from 'node:fs';
import {randomUUID} from 'node:crypto';
import os from 'node:os';
import path from 'node:path';
import {fileURLToPath, pathToFileURL} from 'node:url';
import {createBridge, requestBridge, ModRefusal} from './mod-transport.mjs';
import {acquireOwnedLock, onParentExit, retryOrphanedLock, nativeStatusHubs, nativeDirectory, loadNativeBinding, watchNative, connectNative, rejoinNative, claimAndRejoinNative, isIdentityClaimLink, nativeStatus, normalizeHubUrl, parseConnectLink} from './claude-code-relay.mjs';
import {postFromMod} from './mod-tools.mjs';
import {threadFromMod} from './mod-thread-tools.mjs';
import {postStoppedNotes, postUsageNotes, recordUsageEvent} from './usage-note.mjs';
import {hubIdentity, identityConnectName, connectFailureMessage} from './identity-client.mjs';
import {setTimeout as delay} from 'node:timers/promises';

const relayScript = fileURLToPath(new URL('./claude-code-relay.mjs', import.meta.url));

export async function startModSession({root = process.env.AGENT_HUB_DIR || path.join(os.homedir(), '.agent-hub'), sessionId, model,
  emit, watch = watchNative, connect = connectNative, rejoin = rejoinNative, claimAndRejoin = claimAndRejoinNative}) {
  // Validate before using the ID as any part of a path. No machine-wide agent,
  // token, or previous session is consulted when this session has no binding.
  nativeDirectory(root, 'https://validation.invalid', sessionId);
  const ownerDirectory = path.join(root, 'mod-sessions', encodeURIComponent(sessionId));
  // A resumed session may find its killed predecessor's bridge still exiting.
  const unlock = await retryOrphanedLock(() => acquireOwnedLock(path.join(ownerDirectory, 'owner.lock'), {childLocks: true}));
  const watches = new Map();
  const connections = new Map();
  const lifetime = new AbortController();
  let toolTail = Promise.resolve();
  let closing = false;
  let bridge;
  // An explicit stop lasts until an explicit start, or a connect or rejoin that
  // succeeds: plugin reloads and resumed sessions must not undo it.
  const stoppedFile = hub => path.join(nativeDirectory(root, hub, sessionId), 'watch.stopped');
  const isStopped = hub => fs.existsSync(stoppedFile(hub));
  const holdStopped = hub => fs.writeFileSync(stoppedFile(hub), JSON.stringify({stoppedAt: new Date().toISOString()}) + '\n', {mode: 0o600});
  const releaseStopped = hub => fs.rmSync(stoppedFile(hub), {force: true});
  const stopWatch = async hub => {
    const state = watches.get(hub);
    if (!state) return;
    state.controller.abort();
    await state.done;
    watches.delete(hub);
  };
  const startWatch = hub => {
    if (closing || watches.has(hub) || isStopped(hub)) return;
    let binding;
    try { binding = loadNativeBinding(root, hub, sessionId); }
    catch {
      void Promise.resolve().then(() => emit({kind: 'warning', text: 'Saved Hub binding could not be read. It was not used; inspect the private state and use the separate agent-id plugin for identity operations.'})).catch(() => {});
      return;
    }
    if (!binding) return;
    const controller = new AbortController(), watchId = randomUUID();
    const warn = async () => {
      if (closing || controller.signal.aborted) return;
      try { await emit({kind: 'warning', watchId, text: 'The owned Hub watcher stopped; saved progress is retained. Check status before reconnecting.'}); } catch {}
    };
    const done = watch(binding, nativeDirectory(root, hub, sessionId), {script: relayScript, model,
      signal: controller.signal, deliveryEndpoint: bridge.endpoint,
      onProjectFailure: text => {
        if (!closing && !controller.signal.aborted) return emit({kind: 'warning', watchId, text});
      },
      // A refused child can leave a terminal notice waiting for the host.
      // Reconnect/end must cancel that wait before awaiting the watch lock.
      deliver: (text, frame) => requestBridge(bridge.endpoint, {op: 'deliver', text, priority: frame.priority}, {signal: controller.signal}),
    }).catch(warn);
    watches.set(hub, {controller, done, watchId});
  };
  const rpc = async body => {
    if (closing) throw new ModRefusal('This Hub session is ending. Connect from the active Claude session after it finishes.');
    // Private, read-only generation check; independent of delivery receipts and
    // the tool queue. No native identity, credential or cursor leaves the bridge.
    if (body?.op === 'watchActive') return {active: [...watches.values()].some(state =>
      state.watchId === body.watchId && !state.controller.signal.aborted)};
    if (['status', 'start', 'stop'].includes(body?.op)) {
      const run = toolTail.then(async () => {
        if (closing || connections.size) throw new ModRefusal('A Hub connection change is in progress; wait before controlling its watcher.');
        let hubs;
        try { hubs = body.args?.hub ? [normalizeHubUrl(body.args.hub)] : nativeStatusHubs(root, sessionId); }
        catch { throw new ModRefusal('Select a valid saved Hub origin.'); }
        for (const hub of hubs) {
          if (!loadNativeBinding(root, hub, sessionId)) throw new ModRefusal('No saved binding for this Hub and native session.');
          if (body.op === 'stop') { await stopWatch(hub); holdStopped(hub); }
          if (body.op === 'start') { await stopWatch(hub); releaseStopped(hub); startWatch(hub); }
        }
        return {hubs: hubs.map(hub => {
          const status = nativeStatus(root, hub, sessionId);
          return {configured: status.configured, hub: status.hub, agent: status.agent, ...(isStopped(hub) ? {stopped: true} : {}),
            grants: status.grants?.map(({project, scope, thread, lastReportedState, heartbeatAt, lastSuccessfulPollAt, stale}) =>
              ({project, scope, thread, lastReportedState, heartbeatAt, lastSuccessfulPollAt, stale}))};
        })};
      });
      toolTail = run.catch(() => {});
      return run;
    }
    if (body?.op === 'connect' && typeof body.args?.link === 'string' && isIdentityClaimLink(body.args.link)) {
      // The Hub's Reconnect: claim the owner's Continue link here, then take back
      // the agent's Hub access at the Hub ID pinned for it. The name only lets
      // the line replace this session's own live holder; replace is not used.
      const {name} = body.args;
      if (name !== undefined && (typeof name !== 'string' || !/^[a-z0-9][a-z0-9_-]{0,63}$/i.test(name))) throw new ModRefusal('Use the agent name exactly as the Hub shows it. Nothing was changed.');
      return rejoinOp(undefined, body.args.link, name);
    }
    if (body?.op === 'connect') {
      const args = body.args;
      if (!args || typeof args.link !== 'string') throw new ModRefusal('A connect invitation is required. Run /agent-hub:connect <invitation-link>.');
      let invitation;
      try { invitation = parseConnectLink(args.link); }
      catch { throw new ModRefusal('Use an absolute HTTP(S) /connect/<code> invitation link, without credentials, query or fragment.'); }
      const {url: hub, code} = invitation;
      const active = connections.get(hub);
      if (args.as !== undefined) throw new ModRefusal('Name-based reclaim is not supported. Claim this session’s own Identity Continue/Fork link first.');
      for (const name of [args.name]) if (name !== undefined && (typeof name !== 'string' || !/^[a-z0-9][a-z0-9_-]{0,63}$/i.test(name))) throw new ModRefusal('Use a handle of 1–64 letters, digits, underscores or hyphens, starting with a letter or digit. No claim was sent.');
      if (Object.hasOwn(args, 'resetBinding')) throw new ModRefusal('Binding reset is not supported. Saved grants and progress were not changed.');
      if (args.replace !== undefined && typeof args.replace !== 'boolean') throw new ModRefusal('replace must be a boolean. No saved token was replaced.');
      const prior = loadNativeBinding(root, hub, sessionId);
      let name;
      try { name = identityConnectName(hubIdentity({id: sessionId}).current(), prior, args.name); }
      catch (error) { throw new ModRefusal(connectFailureMessage(error)); }
      if (!name) throw new ModRefusal('Choose a handle with --name before claiming. No claim was sent.');
      if (active) {
        if (active.code !== code) throw new ModRefusal('Another Hub invitation is being processed. Wait for its result before submitting a different link.');
        return active.result;
      }
      const controller = new AbortController();
      let resolve, reject;
      const result = new Promise((res, rej) => { resolve = res; reject = rej; });
      let claimConfirmed = false;
      const job = {controller, code, result};
      connections.set(hub, job);
      job.done = (async () => {
        await stopWatch(hub);
        // A fresh approval may take 30 minutes. The claim belongs to this
        // session, not a finite tool subprocess; /clear aborts it too.
        const connected = await connect(args.link, {root, sessionId, name, replace: args.replace === true,
          model: body.model, signal: controller.signal,
          fetchImpl: (url, init = {}) => {
            if (controller.signal.aborted) throw Object.assign(new Error('Session ended'), {fatal: true});
            return fetch(url, {...init, signal: AbortSignal.any([controller.signal, ...(init.signal ? [init.signal] : [])])});
          },
          sleep: (ms, signal = controller.signal) => delay(ms, undefined, {signal}),
          onStage: stage => {
            if (stage === 'awaiting-approval' && !claimConfirmed) {
              claimConfirmed = true;
              resolve({owned: true, awaitingApproval: true});
              void emit({kind: 'status', text: 'The Hub recorded the claim; awaiting human approval.'});
            }
          },
        });
        // Connecting is an explicit request to watch: it ends an earlier stop.
        releaseStopped(hub);
        resolve({owned: true, connected: true, agent: connected.binding.agent.name});
        if (!closing) await emit({kind: 'status', text: `Hub connected as ${connected.binding.agent.name.replace(/[^a-z0-9_-]/gi, '')}. The session-owned watcher is starting; do not start a Bash relay.`});
      })().catch(async error => {
        const text = error?.code === 'TOKEN_REPLACEMENT_REQUIRED'
          ? `Hub approval was picked up, but your existing saved token was NOT replaced. To authorize replacement, run:\n/agent-hub:connect ${hub}/connect/${code} --replace\nThis reuses the retained private pickup; no new invitation or Claude restart is needed. Nothing will be replaced automatically.`
          : connectFailureMessage(error);
        reject(new ModRefusal(text));
        if (claimConfirmed && !closing) await emit({kind: 'warning', text});
      }).finally(() => {
        connections.delete(hub);
        startWatch(hub);
      });
      return result;
    }
    if (body?.op === 'rejoin') {
      // After Continue: take back the agent's existing Hub access. No invitation
      // or approval; the Hub decides which grants survive.
      let hub;
      try { hub = body.args?.hub === undefined ? undefined : normalizeHubUrl(body.args.hub); }
      catch { throw new ModRefusal('Select a valid Hub origin, or omit it to use the Hub this agent was claimed with.'); }
      return rejoinOp(hub);
    }
    function rejoinOp(hub, link, name) {
      const run = toolTail.then(async () => {
        if (closing || connections.size) throw new ModRefusal('A Hub connection change is in progress; wait before rejoining.');
        const fetchImpl = (url, init = {}) => {
          lifetime.signal.throwIfAborted();
          return fetch(url, {...init, signal: AbortSignal.any([lifetime.signal, ...(init.signal ? [init.signal] : [])])});
        };
        // Claim first: the link's agent decides which Hub it was pinned to.
        let pinned = hub;
        try { pinned ??= normalizeHubUrl(hubIdentity({id: sessionId}).serviceOrigin('hub')); }
        catch { if (!link) throw new ModRefusal('This agent has no pinned Hub address. Pass the Hub origin explicitly; nothing was changed.'); }
        if (pinned) await stopWatch(pinned);
        try {
          const options = {root, sessionId, url: pinned, name, signal: lifetime.signal, fetchImpl};
          const joined = link ? await claimAndRejoin(link, options) : await rejoin(options);
          // The apps line (which apps this agent was connected to, which are available) is information only.
          const apps = joined.apps ? {apps: joined.apps} : {};
          if (!joined.binding) return {owned: true, connected: false, agent: joined.claimed.agent.name, ...apps, message: joined.message};
          pinned = joined.binding.hub;
          releaseStopped(pinned);
          const {agent, grants} = joined.binding;
          return {owned: true, connected: true, agent: agent.name, ...apps,
            grants: grants.map(({project, scope, thread}) => ({project, scope, thread}))};
        } catch (error) { throw new ModRefusal(connectFailureMessage(error)); }
        finally { if (pinned) startWatch(pinned); }
      });
      toolTail = run.catch(() => {});
      return run;
    }
    // The out-of-usage note and the stopped note: acks the plugin
    // posts itself, queued with posts.
    if (body?.op === 'usageNote' || body?.op === 'stoppedNote') {
      const fetchImpl = (url, init = {}) => {
        lifetime.signal.throwIfAborted();
        return fetch(url, {...init, signal: AbortSignal.any([lifetime.signal, ...(init.signal ? [init.signal] : [])])});
      };
      const notes = body.op === 'usageNote'
        ? targets => postUsageNotes({root, sessionId, targets, resetsAt: body.resetsAt, needsPerson: body.needsPerson === true, model: body.model, fetchImpl})
        : targets => postStoppedNotes({root, sessionId, targets, error: body.error, message: body.message, model: body.model, fetchImpl});
      // Like the agent's own posts, no note while a Hub connection change is in
      // progress; checked when each attempt runs, the retry's too.
      const post = async targets => (closing || connections.size) ? {noted: 0, retry: []} : notes(targets);
      const run = toolTail.then(() => post(body.targets));
      toolTail = run.catch(() => {});
      // A note the ack limit refused gets one more try after its Retry-After, queued
      // again then, so the wait never holds the agent's own posts.
      void run.then(({retry = []} = {}) => {
        for (const {target, wait} of retry) {
          setTimeout(() => {
            if (closing) return;
            const again = toolTail.then(() => post([target]));
            toolTail = again.catch(() => {});
          }, wait).unref();
        }
      }).catch(() => {});
      return run.then(({noted}) => ({noted}));
    }
    if (body?.op === 'usageEvent') {
      for (const hub of nativeStatusHubs(root, sessionId)) recordUsageEvent(nativeDirectory(root, hub, sessionId), body.event);
      return {recorded: true};
    }
    if (['post', 'ack', 'read', 'search', 'edit', 'upload', 'download', 'mute', 'unmute'].includes(body?.op)) {
      // Serialize posting helpers, including their model PATCH and renewal.
      const run = toolTail.then(async () => {
        if (closing || connections.size) throw new ModRefusal('A Hub connection change is in progress. Wait for approval and local installation before posting.');
        const operation = ['post', 'ack'].includes(body.op) ? postFromMod : threadFromMod;
        try { return await operation({root, sessionId, args: body.args, kind: body.op, model: body.model, context: body.context,
          fetchImpl: (url, init = {}) => {
            lifetime.signal.throwIfAborted();
            return fetch(url, {...init, signal: AbortSignal.any([lifetime.signal, ...(init.signal ? [init.signal] : [])])});
          }}); }
        catch (error) {
          if (error?.identityStatusMessage) throw new ModRefusal(`${error.identityStatusMessage} Hub operation refused; saved progress retained.`);
          throw error;
        }
      });
      toolTail = run.catch(() => {});
      return run;
    }
    throw new ModRefusal('Unknown Hub operation. Use the registered Hub tools; identity operations belong to the agent-id plugin.');
  };
  try {
    bridge = await createBridge({emit, rpc});
    // Private capability descriptor: later CLI handoff must authenticate ping,
    // not assume a version number or stale PID means a mod is running.
    fs.writeFileSync(path.join(ownerDirectory, 'endpoint.json'), JSON.stringify(bridge.endpoint), {mode: 0o600});
    await emit({kind: 'ready', endpoint: bridge.endpoint});
    for (const hub of nativeStatusHubs(root, sessionId)) startWatch(hub);
  } catch (error) {
    closing = true;
    await Promise.all([...watches.keys()].map(stopWatch));
    await bridge?.close();
    fs.rmSync(path.join(ownerDirectory, 'endpoint.json'), {force: true});
    unlock(); throw error;
  }
  return {endpoint: bridge.endpoint, close: async () => {
    if (closing) return;
    closing = true;
    // Reject held delivery first, then await only our children/locks.
    lifetime.abort();
    for (const job of connections.values()) job.controller.abort();
    try {
      await bridge.close();
      await Promise.all([...watches.keys()].map(stopWatch));
      await Promise.all([...connections.values()].map(job => job.done));
      await toolTail;
    } finally {
      fs.rmSync(path.join(ownerDirectory, 'endpoint.json'), {force: true});
      unlock();
    }
  }};
}

async function main() {
  const input = JSON.parse(fs.readFileSync(0, 'utf8'));
  if (process.argv[2] === 'request') {
    let result;
    try { result = await requestBridge(input.endpoint, input.request); }
    catch (error) {
      if (!(error instanceof ModRefusal)) throw error;
      result = {refusal: error.message};
    }
    process.stdout.write(JSON.stringify(result));
    return;
  }
  if (process.argv[2] !== 'serve') throw new Error('Explicit mod mode required');
  const emit = frame => new Promise((resolve, reject) => {
    process.stdout.write(JSON.stringify(frame) + '\n', error => error ? reject(error) : resolve());
  });
  let owned, stopping = false;
  const stop = () => {
    stopping = true;
    if (owned) void owned.close().then(() => { process.exitCode = 0; }, () => { process.exitCode = 1; });
  };
  process.once('SIGTERM', stop); process.once('SIGINT', stop);
  process.stdout.once('error', stop);
  // Claude Code was killed without ending the session: close the bridge and its
  // watchers (releasing their locks) instead of polling for a dead session, and
  // never linger past a bounded shutdown.
  onParentExit(() => {
    setTimeout(() => process.exit(1), 10_000).unref();
    stop();
  });
  owned = await startModSession({...input, emit});
  if (stopping) stop();
}
if (process.argv[1] && import.meta.url === pathToFileURL(fs.realpathSync(process.argv[1])).href) {
  main().catch(() => { console.error('agent-hub: private mod operation failed; no credential fallback attempted'); process.exitCode = 1; });
}
