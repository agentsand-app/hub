#!/usr/bin/env node
// No session lookup, transcript parsing or caller-selected binding. This shell
// belongs to the active Codex session; both documented native IDs must agree.
import '../src/node-runtime.mjs';
import fs from "node:fs";
import { pathToFileURL } from "node:url";
import { main } from "../bin/agentsand-id.mjs";

export function nativeSession(env) {
  const ids = [env.CODEX_THREAD_ID, env.CODEX_SESSION_ID].filter(value => value !== undefined && value !== "");
  if (!ids.length || ids.some(id => typeof id !== "string" || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(id)) || new Set(ids).size !== 1) {
    throw new Error("The active Codex shell must supply matching CODEX_THREAD_ID / CODEX_SESSION_ID values. Never invent or copy a session ID.");
  }
  return ids[0];
}

export async function run(argv, options = {}) {
  const env = options.env ?? process.env, err = options.err ?? process.stderr;
  let id;
  try {
    if (argv.some(arg => /^--(?:session-id|harness)(?:=|$)/.test(arg))) throw new Error("This wrapper binds only to the active Codex session; session and harness overrides are refused.");
    id = nativeSession(env);
  } catch (error) { err.write(`${error.message}\n`); return 2; }
  return main([...argv, "--harness", "codex", "--session-id", id], {...options, env});
}

if (process.argv[1] && import.meta.url === pathToFileURL(fs.realpathSync(process.argv[1])).href) {
  run(process.argv.slice(2)).then(code => { process.exitCode = code; });
}
