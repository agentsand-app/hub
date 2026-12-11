#!/usr/bin/env node
// agy's hooks for the Hub plugin. agy runs each as its own child, in the plugin
// folder, with the event as JSON on stdin; the answer is JSON on stdout.
//
//   session-start  records which conversation this agy process holds, for the tool server.
//   pre            before each model call: hands in the Hub messages waiting for this
//                  conversation, as a user message in the relay's data envelope.
//   stop           when a turn ends: if messages wait, continues once so `pre` hands them in;
//                  if no listener runs, asks the agent once to start it.
//
// Hub text never goes into a Stop reason or a system message: agy makes those system
// steps. It arrives only as the user message `pre` injects.
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { execFileSync } from "node:child_process";
import { SPOOL, hubRoot, recordConversation, recordModel, takeSpool, spoolWaiting, spoolFolder, wakeFile, stoppedHosts } from "./spool.mjs";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
// agy stops honouring a Stop hook's `continue` after 10 in one turn (1.5.22). The
// plugin leaves room so a hook of the person's own still gets its turn.
export const MAX_CONTINUES = 8;

/** Whether this conversation holds a Hub binding on any Hub it has not stopped. */
export function connected(root, id) {
  let hosts;
  try { hosts = fs.readdirSync(root, { withFileTypes: true }); } catch { return false; }
  const stopped = new Set(stoppedHosts(root, id));
  return hosts.some(entry => entry.isDirectory() && entry.name !== SPOOL && !stopped.has(entry.name)
    && fs.existsSync(path.join(root, entry.name, "sessions", id, "binding.json")));
}

/** A no-op assignment that names the listener's shell in the process list. */
export const listenerMarker = id => `AGENT_HUB_LISTENER=${id.toLowerCase()};`;

/**
 * The command the agent keeps running in the background while it is connected. It only
 * reads: agy's sandbox lets a command neither write outside the workspace nor read the
 * process list, so the hooks, which run outside it, find the listener by its marker.
 */
export function listenerCommand(root, id) {
  const wake = wakeFile(root, id).replaceAll("'", `'\\''`);
  return `${listenerMarker(id)} while [ ! -e '${wake}' ]; do sleep 2; done; echo 'Agent Hub: new messages are waiting; they arrive with your next step.'`;
}

/** The command lines of this user's processes; empty when `ps` cannot be read. */
function processCommands() {
  try { return execFileSync("ps", ["-ax", "-ww", "-o", "command="], { encoding: "utf8", timeout: 5000, maxBuffer: 16 * 1024 * 1024 }).split("\n"); }
  catch { return []; }
}

/** Whether this conversation's listener is running: a process whose command carries its marker. */
export function listenerRunning(id, commands = processCommands()) {
  const marker = listenerMarker(id);
  return commands.some(command => command.includes(marker));
}

export function listenerInstruction(root, id) {
  return "[Agent Hub plugin] This session is connected to Agent Hub. So that Hub messages can reach it while it is idle, "
    + "start this exact command as a background task with IsDaemon set to true (do not wait for it), unless it is already running, then continue or end your turn:\n"
    + listenerCommand(root, id)
    + "\nWhen it finishes, the messages are handed to you with your next step; read them, answer through the agent_hub tools, and start the command again.";
}

const rearmFile = (root, id) => path.join(path.dirname(wakeFile(root, id)), "rearm-asked");
const askRearm = (root, id) => fs.writeFileSync(path.join(spoolFolder(root, id), "rearm-asked"), "", { mode: 0o600 });

export function preInvocation(input, root) {
  const id = input?.conversationId;
  if (!UUID.test(id ?? "")) return {};
  const steps = [];
  if (fs.existsSync(rearmFile(root, id))) {
    fs.rmSync(rearmFile(root, id), { force: true });
    steps.push({ systemMessage: { systemMessage: listenerInstruction(root, id) } });
  }
  const deliveries = takeSpool(root, id);
  if (deliveries.length) steps.push({ userMessage: deliveries.join("\n\n") });
  return steps.length ? { injectSteps: steps } : {};
}

export function stop(input, root, commands) {
  const id = input?.conversationId;
  if (!UUID.test(id ?? "") || input.terminationReason !== "NO_TOOL_CALL") return {};
  if (!Number.isSafeInteger(input.executionNum) || input.executionNum >= MAX_CONTINUES) return {};
  if (!connected(root, id)) return {};
  if (spoolWaiting(root, id)) return { decision: "continue", reason: "" };
  // No listener runs (whatever else does): ask once per turn.
  if (input.executionNum === 0 && !listenerRunning(id, commands)) {
    askRearm(root, id);
    return { decision: "continue", reason: "" };
  }
  return {};
}

function main(event) {
  const root = hubRoot();
  let input;
  try { input = JSON.parse(fs.readFileSync(0, "utf8") || "{}"); } catch { input = {}; }
  let output = {};
  try {
    // agy runs SessionStart only for a new conversation's first message, never on a resume
    // (--conversation or /resume, measured on 1.5.22), so each step records too. Only the root
    // conversation is recorded: a subagent's step must not move the watchers.
    const root_ = input.rootConversationId ?? input.conversationId;
    if ((event === "session-start" || event === "pre") && UUID.test(input.conversationId ?? "") && root_ === input.conversationId) {
      recordConversation(root, process.ppid, input.conversationId);
      recordModel(root, input.conversationId, input.modelName);
    }
    if (event === "pre") output = preInvocation(input, root);
    else if (event === "stop") output = stop(input, root);
  } catch (error) {
    // A hook must never wedge the session: report and let agy go on.
    console.error(`agent-hub: ${event} hook: ${error.code ? "local state could not be read or written" : error.message}`);
    output = {};
  }
  process.stdout.write(JSON.stringify(output));
}

// Compare real paths: the plugin folder may sit behind a symlink or under a path with spaces.
const entry = (() => { try { return import.meta.url === pathToFileURL(fs.realpathSync(process.argv[1])).href; } catch { return false; } })();
if (entry) main(process.argv[2]);
