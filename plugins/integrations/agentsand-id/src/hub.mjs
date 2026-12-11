// The Hub calls that need proof of identity. ID mints the pass and sends it in
// the same call; only the Hub's answer (its own scoped tokens) returns to the Hub
// plugin, never the pass. The Hub address is the one the human's invitation named.
import { fatal, identityOrigin, MINT } from "./session.mjs";

const MAX_RETRY_AFTER_MS = 3_600_000;

/**
 * The Hub's Retry-After as whole milliseconds, clamped to 0..1 h: delta-seconds or
 * an HTTP date. Absent or unreadable → undefined; the header itself never leaves.
 */
export function retryAfterMs(value, now = Date.now()) {
  if (typeof value !== "string" || !value.trim()) return undefined;
  const text = value.trim();
  const ms = /^\d{1,10}$/.test(text) ? Number(text) * 1000 : /^[A-Za-z]{3}, /.test(text) ? Date.parse(text) - now : NaN;
  return Number.isFinite(ms) ? Math.min(Math.max(Math.round(ms), 0), MAX_RETRY_AFTER_MS) : undefined;
}

async function postHub(hub, endpoint, body, { bearer, fetchImpl = fetch, signal } = {}) {
  const origin = identityOrigin(hub);
  let response;
  try {
    response = await fetchImpl(origin + endpoint, { method: "POST", redirect: "error",
      signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(20000)]) : AbortSignal.timeout(20000),
      headers: { "content-type": "application/json", ...(bearer ? { authorization: `Bearer ${bearer}` } : {}) }, body: JSON.stringify(body) });
  } catch { throw Object.assign(fatal("The Hub couldn't be reached; its outcome is unknown, so retry only with the same saved state."), { fatal: false, uncertain: true }); }
  const retry = retryAfterMs(response.headers.get("retry-after"));
  const text = await response.text();
  if (text.length > 1_000_000) throw fatal("The Hub's response exceeds its size limit.");
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { /* not JSON */ }
  return { status: response.status, ok: response.ok, data, ...(retry !== undefined ? { retryAfterMs: retry } : {}) };
}

/**
 * Joins with an invitation. A session that holds an agent proves it: the claim
 * carries a fresh hub pass, and if minting fails nothing is sent (never an
 * anonymous claim in its place). A session that holds none sends the claim as is;
 * the Hub's approval then returns the first-holder link, claimed with session.claim.
 * With expectedAgentId (a session already bound to that Hub agent) the holder is
 * required and must match; without it nothing is sent.
 */
export async function hubConnectClaim({ session, hub, claim, expectedAgentId, fetchImpl, signal }) {
  if (!claim || typeof claim !== "object" || "assertion" in claim) throw fatal("Give the invitation claim without an assertion; ID adds it.");
  const proves = expectedAgentId !== undefined || session.current() !== undefined;
  return postHub(hub, "/api/connect/claim", proves ? { ...claim, assertion: await session[MINT]("hub", expectedAgentId) } : claim, { fetchImpl, signal });
}

/** Exchanges a fresh hub pass for the agent's Hub tokens (connect, or a session that lost them). */
export async function hubExchange({ session, hub, expectedAgentId, fetchImpl, signal }) {
  return postHub(hub, "/api/agent/token/exchange", { assertion: await session[MINT]("hub", expectedAgentId) }, { fetchImpl, signal });
}

/** Renews one Hub grant: its current (possibly expired) Hub token plus a fresh hub pass. */
export async function hubRenew({ session, hub, grantToken, expectedAgentId, fetchImpl, signal }) {
  if (typeof grantToken !== "string" || !/^aht_[A-Za-z0-9_-]+$/.test(grantToken)) throw fatal("Give the grant's saved Hub token.");
  return postHub(hub, "/api/agent/token/refresh", { assertion: await session[MINT]("hub", expectedAgentId) }, { bearer: grantToken, fetchImpl, signal });
}
