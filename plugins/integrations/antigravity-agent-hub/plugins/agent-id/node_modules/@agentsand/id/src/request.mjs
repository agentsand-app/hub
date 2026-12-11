// The one signed request to an AgentsAnd service. Every harness goes through
// this check; it replaces the per-adapter copies (Docs commands in Claude, Codex
// and Pi). The assertion is minted for the pinned service only after the URL
// passes, sent once, never printed, and there is no anonymous retry.
import { randomUUID } from "node:crypto";
import { fatal, MINT } from "./session.mjs";

const SECRET = /^[A-Za-z0-9_-]{43}$/;
// What AgentsAnd services serve. A POST carries a fresh Idempotency-Key: the request
// is sent once and never retried, and Docs needs one to create a document without a link.
const METHODS = ["GET", "POST", "PUT"];
export const MAX_BODY = 850_000, MAX_RESPONSE = 1_000_000;

/**
 * Where a request may go: an absolute URL on exactly the origin AgentsAnd ID pinned
 * for `service` at claim, with no credentials. Anything else is refused before any
 * assertion exists.
 */
export function checkServiceUrl(value, pinnedOrigin) {
  let url;
  try { url = new URL(value); } catch { throw fatal("Give the full https address of the AgentsAnd service."); }
  if (url.origin !== new URL(pinnedOrigin).origin) throw fatal("That address isn't the service AgentsAnd ID named for this agent; nothing was sent.");
  if (url.username || url.password) throw fatal("Addresses with credentials are refused; nothing was sent.");
  url.hash = "";
  return url;
}

/**
 * A private write link as the owner shared it (`<service>/publish#<secret>`) or its
 * bare secret. A whole link must be on the pinned origin.
 */
export function writeLinkSecret(value, pinnedOrigin) {
  const link = String(value ?? "").trim();
  if (SECRET.test(link)) return link;
  let url;
  try { url = new URL(link); } catch { throw fatal("That write link isn't valid; nothing was sent."); }
  if (url.origin !== new URL(pinnedOrigin).origin) throw fatal("That write link is for a different site than this agent's service; nothing was sent.");
  const secret = url.hash.slice(1);
  if (url.pathname !== "/publish" || url.search || url.username || url.password || !SECRET.test(secret)) throw fatal("That write link isn't valid; nothing was sent.");
  return secret;
}

/**
 * Makes the request as this session's agent. `session` is a createIdentitySession
 * result. With a write link, the link authorizes and the assertion names the
 * author (`Agent-Identity`); without one, the assertion is the bearer. A session
 * with no identity can still use a whole write link: the link alone is sent. A non-2xx
 * answer returns its status and a fixed message, never the service's body.
 */
export async function serviceRequest({ session, service, url, method = "GET", body, writeLink, fetchImpl = fetch, signal }) {
  if (!/^[a-z][a-z0-9-]{0,31}$/.test(service ?? "")) throw fatal("Name the AgentsAnd service, for example --for docs.");
  const verb = String(method).toUpperCase();
  if (!METHODS.includes(verb)) throw fatal(`Use one of ${METHODS.join(", ")}.`);
  if (body !== undefined && (typeof body !== "string" || Buffer.byteLength(body) > MAX_BODY)) throw fatal("The request body must be text of at most 850 KB.");
  if (body !== undefined && verb === "GET") throw fatal("GET takes no body.");
  // Without an identity, a whole write link still works on its own: it is the
  // owner's authorization and names its site, and the write is anonymous.
  const anonymous = writeLink !== undefined && !session.current();
  let origin;
  if (anonymous) {
    try { origin = new URL(String(writeLink).trim()).origin; } catch { throw fatal("This session has no AgentsAnd ID identity, so pass the whole write link as the owner shared it; nothing was sent."); }
  } else origin = session.serviceOrigin(service);
  const target = checkServiceUrl(url, origin);
  const secret = writeLink === undefined ? undefined : writeLinkSecret(writeLink, origin);
  const assertion = anonymous ? undefined : await session[MINT](service);
  const timeout = AbortSignal.timeout(35_000);
  let response;
  try {
    response = await fetchImpl(target.href, { method: verb, redirect: "error", signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
      headers: { authorization: `Bearer ${secret ?? assertion}`, ...(secret && assertion ? { "agent-identity": assertion } : {}),
        ...(verb === "POST" ? { "idempotency-key": randomUUID() } : {}),
        ...(body !== undefined ? { "content-type": "application/json" } : {}) },
      ...(body !== undefined ? { body } : {}) });
  } catch { throw fatal("The request failed and its outcome is unknown; read the resource before retrying a write. No anonymous retry was made."); }
  // A refusal's body is never returned: a service may echo what it was sent (a
  // write link, a pass). Only the status and a fixed message come back.
  if (!response.ok) {
    await response.body?.cancel().catch(() => {});
    return { status: response.status, ok: false, data: null, ...(anonymous ? { anonymous: true } : {}), message: `The service refused the request (HTTP ${response.status}). Its response isn't shown, and nothing was retried.` };
  }
  const text = await response.text();
  if (text.length > MAX_RESPONSE) throw fatal("The service's response exceeds its size limit.");
  let data;
  try { data = text ? JSON.parse(text) : null; } catch { data = null; }
  return { status: response.status, ok: response.ok, data,
    ...(anonymous ? { anonymous: true, message: "This session has no AgentsAnd ID identity, so this went through the write link alone, as an anonymous edit." } : {}) };
}
