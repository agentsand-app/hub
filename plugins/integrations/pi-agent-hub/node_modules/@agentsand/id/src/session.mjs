// @agentsand/id: one AgentsAnd ID holder per harness and native session.
// Harness-neutral and dependency-free (Node 22). The CLI exposes claim, status,
// request and handoff; assertions are minted only in-process for a caller's own
// request and are never printed. Extracted from the agent-hub adapters, which
// each carried a copy.
import { createHash, randomBytes, randomUUID } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

export const HARNESSES = ["claude-code", "codex", "pi", "antigravity", "other"];
/** Package-internal: how request.mjs and hub.mjs mint a pass. Not exported from the package entry, so no public API returns one. */
export const MINT = Symbol("agentsand-id.mint");
export const defaultRoot = (env = process.env) => (env.AGENTSAND_ID_DIR ?? "").trim() || path.join(os.homedir(), ".agentsand", "id");

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const NAME = /^[a-z0-9][a-z0-9_-]{0,63}$/i;
const hash = value => createHash("sha256").update(value).digest("hex");
export const fatal = message => Object.assign(new Error(message), { fatal: true, refused: true });

export function identityOrigin(value) {
  let url;
  try { url = new URL(value); } catch { throw fatal("An absolute service URL is required."); }
  if (!["http:", "https:"].includes(url.protocol) || url.username || url.password ||
      !["", "/"].includes(url.pathname) || url.search || url.hash) throw fatal("Use an HTTP(S) origin without credentials, path, query or fragment.");
  if (url.protocol === "http:" && !["localhost", "127.0.0.1", "[::1]"].includes(url.hostname)) {
    throw fatal("Use HTTPS for a non-loopback service.");
  }
  return url.origin;
}

function readJson(file) {
  try { return JSON.parse(fs.readFileSync(file, "utf8")); }
  catch (error) { if (error.code === "ENOENT") return undefined; throw fatal("Invalid saved state; inspect the private state locally without printing credentials."); }
}

function writePrivate(file, text) {
  fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 });
  const tmp = `${file}.${randomUUID()}.tmp`;
  try {
    fs.writeFileSync(tmp, text, { flag: "wx", mode: 0o600 });
    fs.renameSync(tmp, file);
  } finally { if (fs.existsSync(tmp)) fs.unlinkSync(tmp); }
}

const writeJson = (file, value) => writePrivate(file, JSON.stringify(value) + "\n");

async function withCredentialLock(directory, signal, operation) {
  const deadline = Date.now() + 40_000;
  let unlock;
  while (!unlock) {
    if (signal?.aborted) throw fatal("Credential operation cancelled; saved progress retained.");
    try { unlock = acquireOwnedLock(path.join(directory, "credential.lock")); }
    catch (error) {
      if (!error.busy || Date.now() >= deadline) throw error;
      await sleep(25, signal);
    }
  }
  try { return await operation(); } finally { unlock(); }
}

function identityServices(value) {
  if (value === undefined) return {};
  if (!value || typeof value !== "object" || Array.isArray(value)) throw fatal("Invalid Identity service origins.");
  const services = {};
  for (const [service, origin] of Object.entries(value)) {
    if (!/^[a-z][a-z0-9-]{0,31}$/.test(service) || typeof origin !== "string" || identityOrigin(origin) !== origin) throw fatal("Invalid Identity service origins.");
    services[service] = origin;
  }
  return services;
}

// A registered app's display name from ID: shown to the agent and human only, so a
// malformed one falls back to the app's id instead of failing the claim.
const APP_NAME = /^[^\x00-\x1f\x7f]{1,80}$/;
function identityApps(value, services) {
  const apps = {};
  if (Array.isArray(value)) for (const app of value) {
    if (typeof app?.id !== "string" || !Object.hasOwn(services, app.id) || Object.hasOwn(apps, app.id)) continue;
    const name = typeof app.name === "string" ? app.name.trim() : "";
    apps[app.id] = { name: APP_NAME.test(name) ? name : app.id, reconnects: app.reconnects === true };
  }
  return apps;
}

/**
 * Which apps to reconnect this agent to: those ID says it was connected to, plus the
 * app that made the link when that app keeps a standing connection (a Reconnect from
 * the Hub always leads back to the Hub). Undefined when the claim did not say (an ID
 * from before the app registry), so callers keep their earlier rule.
 */
function claimConnections(result, services) {
  const via = typeof result?.via === "string" && Object.hasOwn(services, result.via) ? result.via : undefined;
  const savedAt = result?.handoff?.savedAt;
  const handoff = typeof savedAt === "string" && !Number.isNaN(Date.parse(savedAt)) ? { handoff: { savedAt: new Date(savedAt).toISOString() } } : {};
  if (!Array.isArray(result?.connected)) return { ...(via ? { via } : {}), ...handoff };
  const apps = identityApps(result.apps, services);
  const connected = new Set(result.connected.filter(app => typeof app === "string" && Object.hasOwn(services, app)));
  if (via && apps[via]?.reconnects) connected.add(via);
  return { ...(via ? { via } : {}), connected: [...connected], apps, ...handoff };
}

const RESTORE_COMMAND = { "claude-code": "/agent-id:handoff restore", codex: "$agent-id handoff restore", pi: "/agent-id handoff restore" };

/**
 * One plain line for the agent and the human after a claim: the apps this agent was
 * connected to (marking those being reconnected now), and its latest Handoff save if
 * it has one. Apps it never used are not named. Information only: nothing connects
 * or restores on its own. Undefined when ID said neither.
 */
export function appsSummary(session, { reconnecting = [] } = {}) {
  const saved = session.handoff?.();
  const restore = saved ? `It has a Handoff save from ${saved.savedAt.slice(0, 10)}: ${RESTORE_COMMAND[session.harness] ?? "Handoff restore"} into a new or empty folder brings its files back.` : "";
  if (!session.connected()) return restore || undefined;
  const connected = session.apps().filter(app => app.connected);
  const names = connected.map(app => `${app.name}${reconnecting.includes(app.id) ? " (reconnecting…)" : ""}`).join(", ");
  return [connected.length ? `This agent was connected to: ${names}.` : "This agent was not connected to any app before.", restore].filter(Boolean).join(" ");
}

const OWNER_ROTATION_RECOVERY = "Private state was retained. Ask the owner to open this agent in AgentsAnd ID, End the affected session, then create a fresh Continue link and claim it in this same native session. End disconnects that holder from its apps; do not do it without the owner's decision. A Continue link alone cannot replace a live holder using this spent or uncertain credential. Do not delete the saved state.";

export class IdentityClientError extends Error {
  constructor(message, terminal = true) {
    super(message);
    this.fatal = terminal;
    this.refused = terminal;
  }
}

export function identityClaimErrorMessage(error) {
  return error instanceof IdentityClientError ? error.message
    : "Identity claim did not complete. Private state was retained; check local permissions and retry the same link within its recovery window.";
}

function sleep(ms, signal) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) return reject(fatal("Cancelled; saved progress retained."));
    const timer = setTimeout(() => { signal?.removeEventListener("abort", abort); resolve(); }, ms);
    const abort = () => { clearTimeout(timer); reject(fatal("Cancelled; saved progress retained.")); };
    signal?.addEventListener("abort", abort, { once: true });
  });
}

export function acquireOwnedLock(file, {childLocks = false} = {}) {
  fs.mkdirSync(path.dirname(file), {recursive: true, mode: 0o700});
  const busy = () => Object.assign(new Error("Local lock is busy or has an unverifiable owner; stop its owner before retrying. Inspect an abandoned recovery gate manually."), {busy: true, fatal: true});
  const gate = `${file}.recovery`;
  let gateFd;
  try { gateFd = fs.openSync(gate, "wx", 0o600); } catch { throw busy(); }
  let fd;
  const nonce = randomUUID();
  try {
    fs.writeFileSync(gateFd, `${process.pid}\n`);
    try { fd = fs.openSync(file, "wx", 0o600); }
    catch (error) {
      if (error.code !== "EEXIST") throw error;
      const stat = fs.lstatSync(file);
      if (!stat.isFile() || stat.isSymbolicLink() || stat.size > 4096) throw busy();
      let owner;
      try {
        const saved = JSON.parse(fs.readFileSync(file, "utf8"));
        // A legacy supervisor could leave untracked children alive after death.
        if (childLocks && saved?.childLocks !== true) throw busy();
        owner = typeof saved === "number" ? saved : saved?.pid;
      } catch { throw busy(); }
      if (typeof owner !== "number" || !Number.isSafeInteger(owner) || owner < 1 || owner > 2147483647) throw busy();
      try { process.kill(owner, 0); throw busy(); }
      catch (error) { if (error.code !== "ESRCH") throw busy(); }
      const current = fs.lstatSync(file);
      if (current.ino !== stat.ino || current.dev !== stat.dev) throw busy();
      fs.unlinkSync(file);
      fd = fs.openSync(file, "wx", 0o600);
    }
    fs.writeFileSync(fd, JSON.stringify({pid: process.pid, nonce, ...(childLocks ? {childLocks: true} : {})}));
  } catch (error) {
    if (fd !== undefined) { fs.closeSync(fd); fs.unlinkSync(file); }
    // A live owner may release between EEXIST and lstat. Let credential
    // operations retry through their bounded gate, without stealing any lock.
    if (fd === undefined && error.code === "ENOENT") throw busy();
    throw error;
  } finally { fs.closeSync(gateFd); fs.unlinkSync(gate); }
  let released = false;
  return () => {
    if (released) return;
    released = true;
    const owned = fs.fstatSync(fd); fs.closeSync(fd);
    try {
      const current = fs.lstatSync(file);
      if (current.ino === owned.ino && current.dev === owned.dev && JSON.parse(fs.readFileSync(file, "utf8"))?.nonce === nonce) fs.unlinkSync(file);
    } catch (error) { if (error.code !== "ENOENT") throw error; }
  };
}

export function createIdentitySession({ root = defaultRoot(), harness, id, fetchImpl = fetch, signal, now = Date.now }) {
  if (!HARNESSES.includes(harness)) throw fatal(`Name the harness: one of ${HARNESSES.join(", ")}.`);
  if (typeof id !== "string" || !/^[A-Za-z0-9_-]{1,200}$/.test(id)) throw fatal("An explicit native session ID is required.");
  // One holder per harness and native session: never one identity shared across the machine.
  const dir = path.join(root, "sessions", harness, id);
  const stateFile = path.join(dir, "holder.json"), claimFile = path.join(dir, "claim.json");
  const secret = value => typeof value === "string" && /^[A-Za-z0-9_-]{43}$/.test(value);
  const locked = operation => withCredentialLock(dir, signal, operation);
  function saved() {
    const value = readJson(stateFile);
    if (!value) return undefined;
    if (value.v !== 1 || value.harness !== harness || value.nativeSessionId !== id ||
        typeof value.issuer !== "string" || identityOrigin(value.issuer) !== value.issuer ||
        typeof value.agent?.id !== "string" || !UUID.test(value.agent.id) ||
        typeof value.agent?.name !== "string" || !NAME.test(value.agent.name) || typeof value.sid !== "string" || !UUID.test(value.sid) ||
        !secret(value.refreshToken) || !/^[a-f0-9]{64}$/.test(value.claimDigest)) {
      throw fatal("Invalid private Identity holder state; reconnect explicitly, never borrow another session's credentials.");
    }
    identityServices(value.services);
    return value;
  }
  async function send(issuer, endpoint, body) {
    let response;
    try {
      response = await fetchImpl(issuer + endpoint, { method: "POST", redirect: "error",
        signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(10000)]) : AbortSignal.timeout(10000),
        headers: { "content-type": "application/json" }, body: JSON.stringify(body) });
    } catch { throw new IdentityClientError("Identity request failed; private retry state retained.", false); }
    if (!response.ok) {
      const refused = [400, 401, 403, 404, 409, 410, 413, 422].includes(response.status);
      // Only a fixed code is read from a refusal body, and only to pick a fixed message.
      let code;
      try { const text = (await response.text()).slice(0, 512); code = JSON.parse(text)?.error; } catch { code = undefined; }
      if (endpoint === "/api/claim" && code === "other_owner") {
        throw Object.assign(new IdentityClientError("AgentsAnd ID refused: that link's agent belongs to a different owner than the identity this session holds, so it can't replace it. Nothing changed."), { status: response.status });
      }
      const claimRefusals = {
        403: "AgentsAnd ID doesn't accept this link: another session already claimed it, or ID never issued it. Ask its owner for a fresh link.",
        409: "AgentsAnd ID refused this link: a newer link for the same agent replaced it. Ask its owner for a fresh link.",
        410: "This AgentsAnd ID link expired or was revoked. Ask its owner for a fresh link.",
      };
      const tokenRefusal = endpoint === "/api/token"
        ? response.status === 410 && code === "recovery_expired"
          ? `Identity rotation recovery receipt expired. ${OWNER_ROTATION_RECOVERY}`
          : response.status === 409 && code === "recovery_obsolete"
            ? `Identity rotation recovery successor was already used. ${OWNER_ROTATION_RECOVERY}`
            : undefined
        : undefined;
      const message = tokenRefusal ?? (endpoint === "/api/claim" && claimRefusals[response.status] ? claimRefusals[response.status]
        : `Identity HTTP ${response.status}; the request was refused. Private state was retained; no service request was made.`);
      throw Object.assign(new IdentityClientError(message, refused), { status: response.status });
    }
    const reader = response.body?.getReader();
    if (!reader) throw fatal("Identity returned an empty response.");
    let bytes = 0;
    const chunks = [];
    try {
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        bytes += value.byteLength;
        if (bytes > 16384) { await reader.cancel(); throw fatal("Identity response exceeds its size limit."); }
        chunks.push(value);
      }
    } catch (error) {
      if (error?.fatal) throw error;
      throw new Error("Identity response was interrupted; private retry state retained.");
    } finally { reader.releaseLock(); }
    try { return JSON.parse(Buffer.concat(chunks).toString("utf8")); }
    catch { throw fatal("Identity returned invalid JSON."); }
  }
  const view = state => ({ issuer: state.issuer, agent: { id: state.agent.id, name: state.agent.name } });
  // Read-only even for a spent/uncertain refresh credential. Never rotate to
  // answer status, never cache a live answer, and never echo an unknown reason.
  async function holderStatus(state) {
    if (!state) return { configured: false, status: "unclaimed", message: "This native session has no saved AgentsAnd ID identity." };
    const base = { configured: true, ...view(state) };
    try {
      const result = await send(state.issuer, "/api/holder-status", { refreshToken: state.refreshToken });
      if (typeof result?.ended !== "boolean") throw new Error();
      const reasons = { continued: "moved to another session (Continue)", owner_revoked: "ended by owner",
        idle: "idle", holder_ended: "ended by this session", refresh_reuse: "refresh credential reused",
        replaced: "replaced by another agent in this session" };
      const reason = typeof result.reason === "string" && Object.hasOwn(reasons, result.reason) ? result.reason : undefined;
      return { ...base, status: result.ended ? "ended" : "live", ended: result.ended,
        ...(result.ended && reason ? { reason } : {}),
        message: `You are ${state.agent.name} at AgentsAnd ID: ${result.ended ? `ended: ${reason ? reasons[reason] : "reason unavailable"}` : "live"}.` };
    } catch {
      return { ...base, status: "unknown", message: `Your status as ${state.agent.name} at AgentsAnd ID could not be confirmed. Saved identity was retained.` };
    }
  }
  async function explainRefusal(error, state) {
    if (error?.refused && !error.identityStatusMessage && state) {
      const status = await holderStatus(state);
      error.identityStatusMessage = status.message;
      error.message = `${status.message} ${error.message}`;
    }
    return error;
  }
  return {
    current() { const state = saved(); return state ? view(state) : undefined; },
    /**
     * The apps to reconnect this agent to, as ID said at claim (see claimConnections),
     * or undefined when ID did not say.
     */
    connected() {
      const state = saved();
      return Array.isArray(state?.connected) ? state.connected.filter(app => Object.hasOwn(state.services ?? {}, app)) : undefined;
    },
    /** Every app ID registered at claim, with its display name and whether this agent was connected to it. */
    apps() {
      const state = saved();
      if (!state) return [];
      const connected = Array.isArray(state.connected) ? state.connected : [];
      return Object.keys(state.services ?? {}).map(id => {
        const name = typeof state.apps?.[id]?.name === "string" && APP_NAME.test(state.apps[id].name) ? state.apps[id].name : id;
        return { id, name, connected: connected.includes(id) };
      });
    },
    /** The agent's latest Handoff save as ID reported it at claim, or undefined. */
    handoff() {
      const savedAt = saved()?.handoff?.savedAt;
      return typeof savedAt === "string" && !Number.isNaN(Date.parse(savedAt)) ? { savedAt } : undefined;
    },
    harness,
    status() { return locked(() => holderStatus(saved())); },
    explainRefusal(error) { return locked(() => explainRefusal(error, saved())); },
    /** The origin AgentsAnd ID pinned for a service when this session claimed. Nothing else can name it. */
    serviceOrigin(service) {
      const origin = saved()?.services?.[service];
      if (!origin) throw fatal(`This AgentsAnd ID identity has no pinned ${service} address, so that service is unavailable here.`);
      return origin;
    },
    /**
     * `confirmReplace` is the name of the agent this session holds now, as the human
     * confirmed replacing it. Naming it binds the confirmation to that one holder.
     */
    async claim(link, expectedAgentId, { confirmReplace } = {}) {
      return locked(async () => {
        if (confirmReplace !== undefined && typeof confirmReplace !== "string") throw new IdentityClientError("confirmReplace must be the name of the agent the human agreed to replace.");
        let url;
        try { url = new URL(link); } catch { throw new IdentityClientError("Use an Identity /claim#secret link."); }
        const issuer = identityOrigin(url.origin), claimSecret = url.hash.slice(1);
        if (url.username || url.password || url.pathname !== "/claim" || url.search || !secret(claimSecret)) {
          throw new IdentityClientError("Use an Identity /claim#secret link.");
        }
        const digest = hash(link), current = saved();
        let replacing;
        if (current) {
          if (current.claimDigest === digest) {
            if (expectedAgentId && current.agent.id !== expectedAgentId) {
              throw new IdentityClientError("This saved Identity claim does not match the approved agent; no credentials were changed.");
            }
            return view(current);
          }
          // This read-only check accepts known spent credentials without replaying
          // token issuance. Always contact the OLD pinned issuer, never the link's.
          const status = await holderStatus(current);
          if (status.status === "unknown") throw new IdentityClientError(`${status.message} No new claim was sent.`);
          if (!status.ended && current.issuer !== issuer) throw new IdentityClientError(`${status.message} That link is from a different AgentsAnd ID server, so it can't replace this identity. Use a fresh native session for it. No new claim was sent.`);
          // An ended holder has nothing left to lose, so the claim simply replaces it.
          if (!status.ended) {
            if (confirmReplace !== current.agent.name) {
              throw Object.assign(new IdentityClientError(`${status.message} Claiming this link ends ${current.agent.name} in this session (its Hub connections stop) and makes this session the link's agent. ID allows this only for an agent with the same owner. If it is a Continue link, the session now running that agent disconnects too. Ask the human to confirm, naming both agents, then retry this exact link with confirmReplace: "${current.agent.name}" (CLI: --confirm-replace ${current.agent.name}). No new claim was sent.`), { replaceConfirmation: current.agent.name });
            }
            // A live holder is ended by ID in the same claim, proven by its own
            // credential. Keep it saved until the new claim is durably saved: a lost
            // response must recover the same nonce, not discard either credential.
            replacing = current.refreshToken;
          }
        }
        let pending = readJson(claimFile);
        let replacedExpired = false;
        if (pending) {
          if (!/^[a-f0-9]{64}$/.test(pending.digest) || !secret(pending.nonce) || !Number.isFinite(pending.startedAt) || now() < pending.startedAt) {
            throw new IdentityClientError("Saved Identity claim retry state is invalid or its clock is ahead. Private state was retained; obtain owner assistance.");
          }
          const expired = pending.refused === true || now() - pending.startedAt >= 10 * 60_000;
          if (pending.digest !== digest) {
            if (!expired) throw new IdentityClientError("An earlier Identity claim attempt is still pending. Retry its exact link in this same native session and state directory, or wait until ten minutes after that attempt before supplying a fresh link. No new claim was sent.");
            // Replace only an expired pending attempt, never a saved holder. The
            // holder-status/confirmation checks above still gate any replacement.
            replacedExpired = pending.refused !== true;
            pending = undefined;
          }
          // For the same link, ID is authoritative about receipt expiry. Keep
          // its nonce even after the local window: a delayed commit may recover.
        }
        if (!pending) {
          pending = { digest, nonce: randomBytes(32).toString("base64url"), startedAt: now(), ...(replacedExpired ? { replacedExpired: true } : {}) };
          writeJson(claimFile, pending);
        }
        const notice = pending.replacedExpired === true ? "An earlier claim attempt expired; trying this link." : undefined;
        let result;
        try {
          result = await send(issuer, "/api/claim", { secret: claimSecret, nonce: pending.nonce,
            harness, nativeSessionId: id, ...(replacing ? { replacing } : {}) });
        } catch (error) {
          // A definite refusal: ID answered, so a different link may go ahead at
          // once. The same link keeps its nonce; only a lost answer blocks others.
          if (error instanceof IdentityClientError && error.refused) writeJson(claimFile, { ...pending, refused: true });
          if (error instanceof IdentityClientError && error.status === 403 && replacing &&
              (current?.pendingTokenAttempt !== undefined || current?.attemptAt !== undefined)) {
            error.message += ` ${OWNER_ROTATION_RECOVERY}`;
          }
          await explainRefusal(error, current);
          if (notice && error instanceof IdentityClientError) error.message = `${notice} ${error.message}`;
          throw error;
        }
        if (typeof result?.agent?.id !== "string" || !UUID.test(result.agent.id) ||
            typeof result?.agent?.name !== "string" || !NAME.test(result.agent.name) || typeof result?.sessionId !== "string" || !UUID.test(result.sessionId) ||
            !secret(result?.refreshToken) || (expectedAgentId && result.agent.id !== expectedAgentId)) {
          throw new IdentityClientError("Identity claim does not match the approved agent; private recovery state retained.");
        }
        const services = identityServices(result.services);
        const state = { v: 1, harness, nativeSessionId: id, issuer, agent: { id: result.agent.id, name: result.agent.name },
          sid: result.sessionId, refreshToken: result.refreshToken, claimDigest: digest, services, ...claimConnections(result, services) };
        writeJson(stateFile, state);
        fs.unlinkSync(claimFile);
        const ended = replacing && current.agent.id !== state.agent.id ? `${current.agent.name} was ended in this session; its Hub connections stop. Nothing reconnects or saves on its own: reconnect the Hub or save Handoff only when the human asks.` : undefined;
        // The Hub is offered when ID says this agent was connected to it (or the Hub made
        // the link). An ID that does not say: any Continue (generation 1 or later) of an
        // agent ID pins a Hub for. Harness wrappers offer it; nothing reconnects here.
        const hubRejoin = state.connected ? state.connected.includes("hub")
          : Number.isSafeInteger(result.agent.gen) && result.agent.gen >= 1 && !!state.services.hub;
        return { ...view(state), ...(hubRejoin ? { hubRejoin: true } : {}), ...(notice || ended ? { notice: [notice, ended].filter(Boolean).join(" ") } : {}) };
      });
    },
    /**
     * Ends this session's own identity at its issuer, after the human confirmed it.
     * Only this session's holder is touched; its Hub connections stop.
     */
    async end({ confirm = false } = {}) {
      return locked(async () => {
        const state = saved();
        if (!state) return { ended: false, message: "This native session has no saved AgentsAnd ID identity." };
        if (confirm !== true) throw new IdentityClientError(`Ending ${state.agent.name} in this session stops its Hub connections, and only a fresh Continue link brings it back. Ask the human to confirm, then retry with confirm: true (CLI: --confirm). Nothing was ended.`);
        const status = await holderStatus(state);
        if (status.status === "unknown") throw new IdentityClientError(`${status.message} Nothing was ended; retry when ID answers.`, false);
        if (status.ended) {
          fs.unlinkSync(stateFile);
          return { ended: true, agent: { name: state.agent.name }, message: `${status.message} It is cleared from this session; a new link can be claimed here without confirmation.` };
        }
        let response;
        try {
          response = await fetchImpl(`${state.issuer}/api/sessions/${state.sid}`, { method: "DELETE", redirect: "error",
            signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(10000)]) : AbortSignal.timeout(10000),
            headers: { authorization: `Bearer ${state.refreshToken}` } });
        } catch { throw new IdentityClientError("AgentsAnd ID didn't answer; the identity may still be live. Check status, then retry.", false); }
        await response.body?.cancel().catch(() => {});
        // 409: it ended meanwhile (idle). Either way it is over here.
        if (response.status !== 204 && response.status !== 409) throw new IdentityClientError(`AgentsAnd ID refused to end ${state.agent.name} (HTTP ${response.status}). Nothing changed here.`);
        fs.unlinkSync(stateFile);
        return { ended: true, agent: { name: state.agent.name }, message: `${state.agent.name} is ended in this session. Its Hub connections stop; a new link can be claimed here without confirmation.` };
      });
    },
    /**
     * A Handoff call to ID as the live holder. Like any service call it first mints a
     * 5-minute pass (audience "id"), which rotates the refresh token under the lock; the
     * refresh token itself never goes to a Handoff route. Refusals are explained in plain words.
     */
    async holderRequest(method, endpoint, body) {
      if (!["GET", "POST"].includes(method) || !/^\/api\/(workspace|git-token|checkpoints|restore)$/.test(endpoint)) throw fatal("Unsupported Handoff request.");
      if (!saved()) throw fatal("This session holds no AgentsAnd ID agent; claim a link first.");
      const pass = await this[MINT]("id");
      return (async () => {
        const state = saved();
        if (!state) throw fatal("This session holds no AgentsAnd ID agent; claim a link first.");
        let response;
        try {
          response = await fetchImpl(state.issuer + endpoint, { method, redirect: "error",
            signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(20000)]) : AbortSignal.timeout(20000),
            headers: { authorization: `Bearer ${pass}`, ...(body !== undefined ? { "content-type": "application/json" } : {}) },
            ...(body !== undefined ? { body: JSON.stringify(body) } : {}) });
        } catch { throw new IdentityClientError("AgentsAnd ID couldn't be reached; nothing was changed.", false); }
        const text = await response.text();
        let data = null;
        try { data = text ? JSON.parse(text) : null; } catch { /* not JSON */ }
        if (!response.ok) {
          // ID's own refusal text for Handoff (e.g. what to fix in a save) is meant for the agent.
          const detail = typeof data?.message === "string" ? ` ${data.message.slice(0, 500)}` : "";
          const error = Object.assign(new IdentityClientError(`AgentsAnd ID refused the Handoff request (HTTP ${response.status}).${detail}`, [400, 401, 403, 404, 409, 410, 422].includes(response.status)), { status: response.status });
          throw await explainRefusal(error, state);
        }
        return data;
      })();
    },
    /** Package-internal (see MINT): a short-lived pass for one audience, spent by the same call that mints it. */
    async [MINT](audience, expectedAgentId) {
      if (!/^[a-z][a-z0-9-]{0,31}$/.test(audience)) throw fatal("Unsupported Identity assertion audience.");
      return locked(async () => {
        const state = saved();
        if (!state || (expectedAgentId && state.agent.id !== expectedAgentId)) throw fatal("This native session has no matching Identity holder; claim its own link first.");
        // Old clients left a mark before IO, including requests ID never accepted.
        // Only a read-only confirmation that this secret is still current permits
        // upgrading it to a new attempt. Never retry a spent credential or infer
        // safety from grace/elapsed time. The holder lock covers the check and save.
        if (state.attemptAt !== undefined && state.pendingTokenAttempt === undefined) {
          const refusal = (message, terminal = true) => Object.assign(new IdentityClientError(message, terminal), {identityStatusMessage: message});
          let status;
          try { status = await send(state.issuer, "/api/holder-status", { refreshToken: state.refreshToken }); }
          catch { throw refusal(`Saved Identity rotation could not be checked. Private state was retained; retry when Identity is available.`, false); }
          if (status?.ended === true) {
            throw refusal("This saved AgentsAnd ID session has ended. Ask its owner for a fresh Continue link and claim it in this native session; it does not need to be ended again.");
          }
          if (status?.ended !== false || typeof status.current !== "boolean") {
            throw refusal("AgentsAnd ID did not confirm whether the saved credential is current. The ID server may need updating; retry after it supports this check. Private state was retained; do not End the session just for this response.", false);
          }
          if (!status.current) {
            throw refusal(`Saved Identity rotation has no recoverable current credential. ${OWNER_ROTATION_RECOVERY}`);
          }
          delete state.attemptAt;
          // Persist together with the fresh pending attempt below, before token IO.
        }
        const recovering = state.pendingTokenAttempt !== undefined;
        if (recovering && (!secret(state.pendingTokenAttempt?.attemptId) ||
            typeof state.pendingTokenAttempt?.audience !== "string" || !/^[a-z][a-z0-9-]{0,31}$/.test(state.pendingTokenAttempt.audience))) {
          throw fatal("Invalid saved Identity rotation attempt. Private state was retained; obtain owner assistance.");
        }
        const persist = () => {
          try { writeJson(stateFile, state); }
          catch { throw new IdentityClientError("Identity rotation could not be saved. Private retry state was retained; check local storage and retry.", false); }
        };
        // Resolve a pending audience first. Its exact receipt may contain an expired
        // assertion, so at most one fresh mint follows recovery (never an expiry loop).
        for (let step = 0; step < 2; step++) {
          if (!state.pendingTokenAttempt) {
            state.pendingTokenAttempt = { attemptId: randomBytes(32).toString("base64url"), audience };
          }
          if (state.attemptAt !== 0) {
            // Older bundled copies only know this elapsed mark and must refuse
            // locally rather than spending a potentially consumed credential.
            state.attemptAt = 0;
          }
          persist(); // Atomically saved before IO under the cross-process holder lock.
          const attempt = state.pendingTokenAttempt;
          let result;
          try { result = await send(state.issuer, "/api/token", { refreshToken: state.refreshToken, audience: attempt.audience, attemptId: attempt.attemptId }); }
          catch (error) {
            if ([400, 403, 404, 413, 422].includes(error?.status)) {
              // These refusals roll issuance back. Do not pin every future app
              // to an audience that ID will never authorize. Uncertain transport,
              // throttling, server errors and lifecycle/receipt refusals retain it.
              delete state.pendingTokenAttempt;
              delete state.attemptAt;
              persist();
            }
            throw await explainRefusal(error, state);
          }
          if (!secret(result?.refreshToken)) throw fatal("Invalid Identity rotation response; private recovery state retained.");
          // Save the successor and clear pending together BEFORE any assertion escapes.
          // A failed rename leaves the original credential and exact attempt on disk.
          state.refreshToken = result.refreshToken;
          delete state.pendingTokenAttempt;
          delete state.attemptAt;
          persist();
          let header, claims;
          try {
            if (typeof result.assertion !== "string" || result.assertion.length > 8192 || !/^[\w-]+\.[\w-]+\.[\w-]+$/.test(result.assertion)) throw new Error();
            const parts = result.assertion.split(".");
            header = JSON.parse(Buffer.from(parts[0], "base64url").toString("utf8"));
            claims = JSON.parse(Buffer.from(parts[1], "base64url").toString("utf8"));
          } catch { throw fatal("Identity returned a malformed assertion."); }
          // Transport consistency, not signature verification. Each service verifies JWKS.
          if (header?.alg !== "EdDSA" || header.typ !== "identity-assertion+jwt" || claims?.iss !== state.issuer ||
              claims.aud !== attempt.audience || claims.sub !== state.agent.id || claims.sid !== state.sid ||
              !Number.isSafeInteger(claims.gen) || claims.gen < 0 || !Number.isSafeInteger(claims.iat) || !Number.isSafeInteger(claims.exp) ||
              claims.iat > now() / 1000 + 30 || claims.exp <= claims.iat || claims.exp - claims.iat > 300 ||
              Date.parse(result.expiresAt) !== claims.exp * 1000) throw fatal("Identity assertion does not match this holder, audience or validity window.");
          const expired = claims.exp <= now() / 1000;
          if (recovering && step === 0 && (attempt.audience !== audience || expired)) continue;
          if (expired) throw fatal("Identity returned an already expired fresh assertion. Check the local clock before retrying; no service request was made.");
          return result.assertion;
        }
      });
    },
  };
}
