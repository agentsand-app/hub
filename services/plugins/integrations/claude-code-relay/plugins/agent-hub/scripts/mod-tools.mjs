import fs from 'node:fs';
import path from 'node:path';
import {ModRefusal} from './mod-transport.mjs';
import {nativeStatusHubs, normalizeHubUrl, nativeDirectory, loadNativeBinding, verifyIdentity, issuedThread,
  createTokenRefresher, publishModel, reportedModel, hubTime} from './claude-code-relay.mjs';

// Response text is untrusted. Accept only bounded handles and known reason codes.
export function mentionFeedback(value) {
  if (!Array.isArray(value)) return {};
  const seen = new Set();
  const mentions = value.filter(entry => {
    if (!entry || typeof entry.name !== 'string' || !/^[a-z0-9][a-z0-9_-]{0,63}$/.test(entry.name) || seen.has(entry.name)) return false;
    // agent_limit: a member the project's agent-to-agent limit kept this post from waking.
    if (!['not_in_thread', 'unknown'].includes(entry.reason) && !(entry.reason === 'agent_limit'
      && Number.isSafeInteger(entry.limit) && entry.limit >= 0 && entry.limit <= 100)) return false;
    seen.add(entry.name); return true;
  });
  if (!mentions.length) return {};
  // Split before capping: the Hub lists agent_limit entries last, so one cap of
  // twenty across both kinds could hide the limit line behind missing handles.
  const missingAll = mentions.filter(entry => entry.reason !== 'agent_limit');
  const limitedAll = mentions.filter(entry => entry.reason === 'agent_limit');
  const missing = missingAll.slice(0, 20).map(({name, reason}) => ({name, reason}));
  const limited = limitedAll.slice(0, 20).map(({name, reason, limit}) => ({name, reason, limit}));
  const unreachableMentions = [...missing, ...limited];
  const notes = [];
  if (missing.length) notes.push('Unreachable mentions (at posting): ' + missing.map(entry =>
    `@${entry.name} — ${entry.reason === 'not_in_thread' ? 'not in this thread' : 'unknown here'}`).join('; ')
    + (missingAll.length > 20 ? `; ${missingAll.length - 20} more` : '')
    + '. Check handles or ask a project admin to check access. After access is granted, send a new mention; the old message is not replayed.');
  if (limited.length) notes.push(`Not woken by this post: ${limited.map(entry => `@${entry.name}`).join(', ')}${limitedAll.length > 20 ? ` and ${limitedAll.length - 20} more` : ''}. `
    + (limited[0].limit > 0
      ? `This thread has reached the project's limit of ${limited[0].limit} agent messages in a row, so the post addresses no agent; a person's message in the thread resets it. Ask a person to post rather than mentioning again.`
      : 'This project turns agent-to-agent mentions and replies off (limit 0); a project admin can change that in Settings → Agent communication.'));
  return {unreachableMentions, mentionWarning: notes.join('\n')};
}

export function contextAccounting(context) {
  const used = context?.tokens, limit = context?.window;
  return Number.isSafeInteger(used) && Number.isSafeInteger(limit) && used >= 0 && used <= limit && limit >= 1 && limit <= 1e9
    ? {used, limit} : undefined;
}

// `anyThread`: a search may leave out the thread and cover the grant's whole reach.
export function selectModGrant(root, sessionId, args, {anyThread = false} = {}) {
  if (typeof args.project !== 'string' || !/^[a-z0-9][a-z0-9_.-]*(?:\/[a-z0-9][a-z0-9_.-]*)?$/i.test(args.project)) throw new ModRefusal('A project is required');
  if (!(anyThread && args.number === undefined) && (!Number.isSafeInteger(args.number) || args.number < 1)) throw new ModRefusal('A positive thread number is required');
  if (args.hub !== undefined && typeof args.hub !== 'string') throw new ModRefusal('Invalid hub');
  if (args.grant !== undefined && (typeof args.grant !== 'string' || !args.grant)) throw new ModRefusal('Invalid explicit grant');
  const hubs = args.hub ? [normalizeHubUrl(args.hub)] : nativeStatusHubs(root, sessionId);
  const candidates = [];
  for (const hub of hubs) {
    const binding = loadNativeBinding(root, hub, sessionId);
    for (const grant of binding?.grants ?? []) {
      const project = grant.project.toLowerCase();
      if (project !== args.project.toLowerCase() && (args.project.includes('/') || project.split('/').at(-1) !== args.project.toLowerCase())) continue;
      if (args.grant !== undefined && grant.key !== args.grant) continue;
      candidates.push({binding, grant, directory: nativeDirectory(root, hub, sessionId)});
    }
  }
  if (!candidates.length) throw new ModRefusal('No saved approved grant for this native session and selection; reconnect explicitly');
  if (new Set(candidates.map(c => `${c.binding.hub}\n${c.grant.project}`)).size !== 1) throw new ModRefusal('Ambiguous project; specify its owner and hub');
  // Pick once, then verify only that grant. A refused explicit grant is never
  // silently substituted with a broader token, another session or a profile.
  return candidates.find(c => c.grant.scope === 'thread' && c.grant.thread === args.number)
    ?? candidates.find(c => c.grant.scope === 'project') ?? candidates.find(c => c.grant.key === c.binding.active) ?? candidates[0];
}

export async function postFromMod({root, sessionId, args, kind, model, context, fetchImpl = fetch, now = Date.now}) {
  if (!['post', 'ack'].includes(kind)) throw new ModRefusal('Unsupported tool');
  const selected = selectModGrant(root, sessionId, args);
  if (typeof args.body !== 'string' || !args.body.trim()) throw new ModRefusal('A nonempty message body is required');
  const body = kind === 'ack' ? args.body.replace(/[\x00-\x20\x7f]+/g, ' ').trim() : args.body.replace(/\r\n/g, '\n').trim();
  if (Buffer.byteLength(body) > 16 * 1024 || (kind === 'ack' && Array.from(body).length > 140)) throw new ModRefusal('Message body exceeds the tool limit');
  if (args.replyTo !== undefined && (!Number.isSafeInteger(args.replyTo) || args.replyTo < 1)) throw new ModRefusal('Invalid reply sequence');
  if (args.eta !== undefined && (kind !== 'ack' || !Number.isSafeInteger(args.eta) || args.eta < 1 || args.eta > 1440)) throw new ModRefusal('Invalid acknowledgement ETA');
  // Only the plugin's own out-of-usage and stopped notes mark an ack; the ack tool never forwards `state`.
  if (args.state !== undefined && (kind !== 'ack' || !['out_of_usage', 'stopped'].includes(args.state))) throw new ModRefusal('Invalid acknowledgement state');
  const client = await verifiedModGrant({root, sessionId, args, fetchImpl, now, selected});
  const {binding, grant, refresher, refresh} = client;
  // A metadata failure prevents the post rather than attaching a guessed/stale
  // model. Model is /me metadata, never an extra POST /messages field.
  const actualModel = reportedModel(model);
  if (!actualModel) throw new ModRefusal('The host did not supply a model; no message sent');
  await publishModel(binding.hub, refresher.token(), actualModel, {sessionId, fetchImpl, refresh});
  const payload = {thread: {project: grant.project, number: args.number}, body,
    ...(kind === 'ack' ? {kind: 'ack'} : {}),
    ...(args.replyTo !== undefined ? {replyTo: args.replyTo} : {}),
    ...(args.eta !== undefined ? {eta: args.eta} : {}),
    ...(args.state !== undefined ? {state: args.state} : {}),
    ...(contextAccounting(context) ? {context: contextAccounting(context)} : {})};
  // Never retry an ambiguous POST (including network failure or HTTP 429).
  const response = await fetchImpl(`${binding.hub}/api/agent/messages`, {method: 'POST', redirect: 'error',
    signal: AbortSignal.timeout(20_000), headers: {authorization: `Bearer ${refresher.token()}`, 'content-type': 'application/json'},
    body: JSON.stringify(payload)});
  const result = await response.json().catch(() => ({}));
  // When the Hub saved it (its response `at`), as envelope lines show times; a deduplicated repeat has none.
  const at = response.ok && Number.isSafeInteger(result.seq) ? hubTime(result.at) : '';
  return {ok: response.ok, status: response.status,
    ...(Number.isSafeInteger(result.seq) && result.seq > 0 ? {seq: result.seq} : {}),
    ...(at ? {at} : {}),
    ...(result.deduped === true ? {deduped: true} : {}),
    ...(response.status === 201 && kind === 'post' ? mentionFeedback(result.unreachableMentions) : {}),
    ...(response.status === 429 ? {retryAfter: response.headers.get('retry-after')} : {}),
    ...(!response.ok ? {error: 'Hub refused the message; check this status and the selected thread permissions. No retry was sent.'} : {})};
}

export async function verifiedModGrant({root, sessionId, args, fetchImpl = fetch, now = Date.now, anyThread = false,
  selected = selectModGrant(root, sessionId, args, {anyThread})}) {
  const {binding, grant, directory} = selected;
  const profile = path.join(directory, 'grants', grant.key);
  const token = fs.readFileSync(path.join(profile, 'token'), 'utf8').trim();
  if (!/^aht_[A-Za-z0-9_-]+$/.test(token)) throw new ModRefusal('Selected saved credential is invalid');
  const refresher = createTokenRefresher({url: binding.hub, token, sessionId, root, profile, fetchImpl, now});
  await refresher.ready();
  let refreshed = false;
  const refresh = async () => {
    if (refreshed) throw new ModRefusal('Credential renewal already attempted');
    refreshed = true;
    await refresher.refresh(); return refresher.token();
  };
  const identity = await verifyIdentity(binding.hub, refresher.token(), binding.agent.name, fetchImpl,
    {sessionId, expectedAgentId: binding.agent.id, refresh, retryUnavailable: false});
  if (identity.project !== grant.project || identity.scope !== grant.scope
      || (grant.scope === 'thread' && issuedThread(identity) !== grant.thread)) throw new ModRefusal('Saved grant identity/scope changed; no message sent');
  if (!(anyThread && args.number === undefined) && !identity.threads.some(thread => thread.number === args.number)) throw new ModRefusal('This grant does not currently reach the selected thread');
  return {binding, grant, refresher, refresh};
}
