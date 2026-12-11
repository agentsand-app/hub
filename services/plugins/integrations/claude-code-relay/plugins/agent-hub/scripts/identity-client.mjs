// Thin Hub consumer only. The installed dependency owns all Identity state,
// rotation and authenticated exchange; no assertion crosses this API.
let runtime;
try { runtime = await import('@agentsand/id'); } catch { /* Fail closed on use. */ }
const fatal = message => Object.assign(new Error(message), {fatal: true, refused: true});

function installedRuntime() {
  if (!runtime || ['createIdentitySession', 'identityClaimErrorMessage', 'hubConnectClaim', 'hubExchange', 'hubRenew', 'appsSummary'].some(key => typeof runtime[key] !== 'function')) {
    throw fatal('The packaged @agentsand/id runtime is missing or invalid. Install the prepared agent-hub package and agent-id plugin, then reload explicitly. No link was spent; nothing was downloaded.');
  }
  return runtime;
}

export function hubIdentity({identityRoot, id, sessionId, fetchImpl, signal, now} = {}) {
  return installedRuntime().createIdentitySession({root: identityRoot, harness: 'claude-code', id: id ?? sessionId, fetchImpl, signal, now});
}

export function requireHubIdentity(session, expectedAgentId) {
  const current = session.current();
  if (!current) throw fatal('Claim an AgentsAnd ID link first with the agent-id plugin in this native session. No Hub link was spent.');
  if (expectedAgentId && current.agent.id !== expectedAgentId) throw fatal('This saved Hub grant belongs to a different AgentIdentity; it was not used. Saved progress is retained.');
  return current;
}

/**
 * The Hub's Reconnect shows the owner's AgentsAnd ID Continue link with the
 * agent's name. Claim it with the ID plugin's own rules: the line may replace
 * this session's live holder only when that holder is the named agent itself;
 * a different live agent is switched only through the ID claim's confirmation.
 */
export async function claimIdentityLink(session, link, name) {
  const held = session.current()?.agent.name;
  const self = typeof name === 'string' && held?.toLowerCase() === name.toLowerCase();
  try { return await session.claim(link, undefined, self ? {confirmReplace: held} : {}); }
  catch (error) {
    const message = error?.replaceConfirmation
      ? `This session is ${error.replaceConfirmation}, which is still live. To switch it, claim that link with the agent-id plugin (it asks you to confirm), then run connect with no link. Nothing was changed.`
      : `${installedRuntime().identityClaimErrorMessage(error)} No Hub access was changed.`;
    throw Object.assign(fatal(message), {connectMessage: message});
  }
}

export function identityConnectName(current, existing, requested) {
  if (current && requested && requested.toLowerCase() !== current.agent.name.toLowerCase()) {
    const message = `This session is ${current.agent.name}; the Hub uses that name. Omit --name. No claim was sent.`;
    throw Object.assign(fatal(message), {connectMessage: message});
  }
  if (existing && (!current || existing.agent.id !== current.agent.id)) {
    const message = 'Saved Hub and Identity bindings disagree. No claim was sent; saved access is retained.';
    throw Object.assign(fatal(message), {connectMessage: message});
  }
  return current?.agent.name ?? existing?.agent.name ?? requested;
}

export function connectFailureMessage(error) {
  return error?.connectMessage ?? (error?.uncertain
    ? 'The Hub claim outcome is unknown. Private pickup is retained; do not claim again or assume approval is pending.'
    : 'Hub connection failed before completion. No approval is confirmed; inspect the saved connection state.');
}

function claimRefusal(result) {
  if (result.status === 408 || result.status >= 500) return 'The Hub claim outcome is unknown. Private pickup is retained; do not claim again or assume approval is pending.';
  const reasons = {400: 'The Hub refused the claim details.', 401: 'The Hub refused the Identity proof.',
    403: 'The Hub refused access for this claim.', 404: 'This Hub invitation was not found.',
    409: 'The Hub refused this claim: the invitation is already claimed, or the Identity/name does not match.',
    410: 'This Hub invitation expired.', 429: 'The Hub is rate limiting claims; try again later.'};
  return reasons[result.status] ?? `The Hub refused the claim (HTTP ${result.status}).`;
}

export async function identityHubCall(operation, options) {
  if (!['hubConnectClaim', 'hubExchange', 'hubRenew'].includes(operation)) throw fatal('Unsupported Identity-backed Hub operation.');
  let claimSent = false, result;
  try {
    result = await installedRuntime()[operation]({...options, ...(operation === 'hubConnectClaim' ? {
      fetchImpl: (...args) => { claimSent = true; return (options.fetchImpl ?? fetch)(...args); },
    } : {})});
  } catch (error) {
    if (operation === 'hubConnectClaim' && !claimSent) {
      error.claimNotSent = true;
      error.connectMessage = error.identityStatusMessage
        ? `${error.identityStatusMessage} No Hub claim was sent.`
        : 'Identity could not authorize the Hub claim. No Hub claim was sent; check agent-id status.';
    }
    throw error;
  }
  if (!result.ok) {
    const terminal = result.status < 500 && result.status !== 429;
    const error = Object.assign(new Error(`Hub HTTP ${result.status}; selected credential/request refused. No fallback attempted.`), {
      fatal: terminal, refused: terminal, status: result.status, credential: result.status === 401,
      expired: result.status === 401 && result.data?.code === 'expired',
      ...(operation === 'hubConnectClaim' ? {claimRejected: result.status >= 400 && result.status < 500 && result.status !== 408,
        connectMessage: claimRefusal(result)} : {}),
      retryAfter: result.retryAfterMs ?? 1000, retryMs: result.retryAfterMs ?? 1000,
    });
    throw await options.session.explainRefusal(error);
  }
  if (!result.data || typeof result.data !== 'object') throw fatal('Hub returned malformed JSON; private progress retained.');
  return result.data;
}

/**
 * After a Reconnect line claimed its link: whether to take back the agent's Hub
 * access, and one plain line naming the apps it was connected to and the others
 * available. ID says which apps the agent was connected to (the Hub always, when
 * the Hub made the link); only those are reconnected. An ID that does not say yet
 * keeps the earlier rule: reconnect. The other apps are information only.
 */
export function claimedApps(session) {
  const connected = session.connected();
  const rejoin = connected === undefined || connected.includes('hub');
  return {rejoin, summary: installedRuntime().appsSummary(session, {reconnecting: rejoin ? ['hub'] : []})};
}

export const notReconnectedMessage = name => `${name} was not connected to the Hub before, so nothing was reconnected there. To bring it into the Hub, use a Hub invitation link.`;
