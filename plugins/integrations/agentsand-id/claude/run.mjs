#!/usr/bin/env node
// One host-owned process per operation. The host supplies sessionId privately;
// model-facing tool schemas never offer a session selector. No listener or Hub.
import '../src/node-runtime.mjs';
import fs from "node:fs";
import { pathToFileURL } from "node:url";
import { main } from "../bin/agentsand-id.mjs";

const fields = {
  claim: {link: "string", confirmReplace: "string"},
  status: {},
  end: {confirm: "boolean"},
  request: {url: "string", service: "string", method: "string", bodyFile: "string", writeLinkFile: "string"},
  handoff: {action: "string", dir: "string"},
};
const required = {claim: ["link"], status: [], end: [], request: ["url", "service"], handoff: ["action"]};

export async function runHostRequest(input, options = {}) {
  const err = options.err ?? process.stderr;
  try {
    if (!input || typeof input !== "object" || Array.isArray(input) || Object.keys(input).some(key => !["sessionId", "command", "args"].includes(key))) throw new Error();
    const {sessionId, command, args = {}} = input;
    if (typeof sessionId !== "string" || !/^[A-Za-z0-9_-]{1,200}$/.test(sessionId) || !Object.hasOwn(fields, command)) throw new Error();
    if (!args || typeof args !== "object" || Array.isArray(args) || Object.entries(args).some(([key, value]) => !Object.hasOwn(fields[command], key) || typeof value !== fields[command][key]) || required[command].some(key => typeof args[key] !== "string" || !args[key])) throw new Error();
    const argv = [command];
    if (command === "claim") {
      if (args.link.startsWith("--")) throw new Error();
      argv.push(args.link);
      if (args.confirmReplace !== undefined) {
        if (!args.confirmReplace || args.confirmReplace.startsWith("--")) throw new Error();
        argv.push("--confirm-replace", args.confirmReplace);
      }
    }
    if (command === "end" && args.confirm === true) argv.push("--confirm");
    if (command === "request") {
      if (args.url.startsWith("--")) throw new Error();
      argv.push(args.url, "--for", args.service);
      for (const [key, flag] of [["method", "method"], ["bodyFile", "body-file"], ["writeLinkFile", "write-link-file"]]) {
        if (args[key] !== undefined) argv.push(`--${flag}`, args[key]);
      }
    }
    if (command === "handoff") {
      if (!["enable", "save", "restore"].includes(args.action)) throw new Error();
      argv.push(args.action);
      if (args.dir !== undefined) argv.push("--dir", args.dir);
    }
    argv.push("--harness", "claude-code", "--session-id", sessionId);
    return await main(argv, options);
  } catch {
    err.write("AgentsAnd ID operation refused. Use the active Claude session and the registered tool arguments; private state was retained.\n");
    return 2;
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(fs.realpathSync(process.argv[1])).href) {
  let input;
  try { const text = fs.readFileSync(0, "utf8"); if (Buffer.byteLength(text) > 32_768) throw new Error(); input = JSON.parse(text); } catch { /* fixed refusal below */ }
  let output = "", error = "";
  runHostRequest(input, {out: {write: text => { output += text; }}, err: {write: text => { error += text; }}}).then(code => {
    let result;
    // A service refusal is still a structured service result, not a broken
    // transport. Preserve its status while never forwarding raw process stderr.
    if (output) {
      try { result = {ok: true, data: JSON.parse(output)}; } catch { /* fixed refusal */ }
    } else if (code !== 0 && error && error.length <= 2048) result = {ok: false, message: error.trim()};
    process.stdout.write(JSON.stringify(result ?? {ok: false, message: "AgentsAnd ID did not return a valid result; private state was retained."}));
  }).catch(() => { process.exitCode = 1; });
}
