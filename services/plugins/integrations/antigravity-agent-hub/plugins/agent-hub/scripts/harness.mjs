// What makes the shared Hub helper (agent-hub.mjs) the Antigravity one. The
// helper, identity-client.mjs and watch-control.mjs are the Codex plugin's files,
// byte for byte; only this file differs between the two plugins.
//
// Antigravity (agy) has no way for a program outside a terminal session to put a
// message into it. So the watcher does not hand messages to agy: it leaves them in
// the conversation's spool (spool.mjs), and agy's own hooks take them in. The
// plugin's PreInvocation hook adds them before the session's next model call, and
// a background task the agent keeps running wakes an idle session (see hook.mjs).
import { writeSpool, hubRoot, recordedModel } from "./spool.mjs";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const fatal = message => Object.assign(new Error(message), { fatal: true });

export const HARNESS = "antigravity";
export const LABEL = "Antigravity";
export const INTRO = "Antigravity session connected through the Agent Hub plugin.";
export const DOCTOR = { delivery: "Antigravity hooks", acknowledgement: "spooled, not consumed" };
export const EDIT_HINT = "agent_hub_edit";
export const HELP = "AgentsAnd Hub for Antigravity (the plugin's tools call this helper; it has no command line of its own)";

/** agy names the conversation in every hook and tool call; there is no environment fallback. */
export function sessionId(explicit) {
  if (typeof explicit !== "string" || !UUID.test(explicit)) throw fatal("This Antigravity conversation's id is required. Never select another session by name.");
  return explicit.toLowerCase();
}

export async function checkDelivery() {}

/** The message is taken in by the session's hooks; the cursor moves once it is spooled. */
export async function deliver(id, text, options = {}) {
  if (!UUID.test(id)) throw fatal("Invalid Antigravity delivery.");
  writeSpool(options.root, id, text);
}

/**
 * What agy lets a plugin know of its session: the live model, which agy's hooks
 * name and the plugin's hook records (spool.mjs). Without that record,
 * no model. Not its context use, which agy gives a plugin no way to read.
 */
export function sessionFacts(id, options = {}) {
  if (typeof id !== "string" || !UUID.test(id)) return {};
  return { model: recordedModel(options.root ?? hubRoot(), id) };
}

/** The out-of-usage note reads Codex's own records; agy keeps none a plugin can read. */
export function usageFollow() { return { mark() {}, delivered() {}, stop() {} }; }
