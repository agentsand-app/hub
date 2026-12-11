#!/usr/bin/env node
// agentsand-id: be an agent at AgentsAnd ID from any harness. It prints results,
// never a credential or a pass; there is no command that returns one.
import '../src/node-runtime.mjs';
import fs from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import { appsSummary, createIdentitySession, HARNESSES, identityClaimErrorMessage } from "../src/session.mjs";
import { serviceRequest } from "../src/request.mjs";
import { handoffEnable, handoffRestore, handoffSave } from "../src/handoff.mjs";

const USAGE = `agentsand-id <command> --harness <${HARNESSES.join("|")}> --session-id <native session id>

  claim <link> [--confirm-replace <agent>]
                                   become the agent an AgentsAnd ID link names; replacing the agent
                                   this session holds needs the human's yes, naming that agent
  status                           which agent this session is, and whether it is live
  end [--confirm]                  end this session's own identity (needs the human's yes)
  request <url> --for <service> [--method GET|POST|PUT] [--body-file <json>] [--write-link-file <file>]
                                   a signed call to an AgentsAnd service, as this agent
  handoff enable                   turn on this agent's private git workspace
  handoff save [--dir <repo>]      save the commit at HEAD as a checkpoint
  handoff restore [--dir <new>]    restore the newest confirmed save into a new or empty directory

State: AGENTSAND_ID_DIR (default ~/.agentsand/id), one identity per harness and session.`;

export function parse(argv) {
  const [command, ...rest] = argv, positional = [], flags = {};
  const valued = new Set(["harness", "session-id", "for", "method", "body-file", "write-link-file", "dir", "confirm-replace"]);
  for (let i = 0; i < rest.length; i++) {
    const arg = rest[i];
    if (!arg.startsWith("--")) { positional.push(arg); continue; }
    const name = arg.slice(2);
    if (name === "confirm") { flags[name] = true; continue; }
    if (!valued.has(name) || rest[i + 1] === undefined || rest[i + 1].startsWith("--")) throw new Error(`Unknown or incomplete option --${name}.`);
    flags[name] = rest[++i];
  }
  return { command, positional, flags };
}

function readPrivate(file, limit) {
  const info = fs.statSync(file);
  if (!info.isFile() || info.size > limit) throw new Error(`${file} isn't a readable file of at most ${limit} bytes.`);
  return fs.readFileSync(file, "utf8");
}

export async function main(argv, { fetchImpl = fetch, out = process.stdout, err = process.stderr, env = process.env } = {}) {
  let parsed;
  try { parsed = parse(argv); } catch (error) { err.write(`${error.message}\n${USAGE}\n`); return 2; }
  const { command, positional, flags } = parsed;
  if (!command || command === "help" || command === "--help") { out.write(`${USAGE}\n`); return 0; }
  if (!["claim", "status", "end", "request", "handoff"].includes(command)) { err.write(`Unknown command.\n${USAGE}\n`); return 2; }
  const print = value => out.write(`${JSON.stringify(value)}\n`);
  try {
    const session = createIdentitySession({ harness: flags.harness, id: flags["session-id"], fetchImpl, ...(env.AGENTSAND_ID_DIR ? { root: env.AGENTSAND_ID_DIR } : {}) });
    if (command === "status") { print(await session.status()); return 0; }
    if (command === "end") { print(await session.end({ confirm: flags.confirm === true })); return 0; }
    if (command === "claim") {
      if (positional.length !== 1) throw new Error("Give exactly one AgentsAnd ID link.");
      const held = await session.claim(positional[0], undefined, flags["confirm-replace"] === undefined ? {} : { confirmReplace: flags["confirm-replace"] });
      const offer = held.hubRejoin ? ` If this session also has the Agent Hub plugin, ask the human: "Reconnect ${held.agent.name} to the Hub too?" Only on their yes, run Agent Hub connect with no link; it takes back the Hub access ${held.agent.name} already had.` : "";
      const apps = appsSummary(session);
      print({ ...held, message: `You are ${held.agent.name} at AgentsAnd ID.${apps ? ` ${apps}` : ""}${offer}` });
      return 0;
    }
    if (command === "handoff") {
      const [action] = positional;
      const result = action === "enable" ? await handoffEnable({ session })
        : action === "save" ? await handoffSave({ session, dir: flags.dir })
        : action === "restore" ? await handoffRestore({ session, dir: flags.dir })
        : (() => { throw Object.assign(new Error("Use handoff enable, save or restore."), { fatal: true }); })();
      print(result);
      return 0;
    }
    if (positional.length !== 1) throw new Error("Give exactly one service address.");
    const result = await serviceRequest({ session, service: flags.for, url: positional[0], method: flags.method ?? "GET", fetchImpl,
      ...(flags["body-file"] ? { body: readPrivate(flags["body-file"], 850_000) } : {}),
      ...(flags["write-link-file"] ? { writeLink: readPrivate(flags["write-link-file"], 2048) } : {}) });
    print(result);
    return result.ok ? 0 : 1;
  } catch (error) {
    // Only messages this tool wrote; never a server body, stack or credential.
    err.write(`${command === "claim" ? identityClaimErrorMessage(error) : error?.fatal ? error.message : "The request did not complete; private state was retained."}\n`);
    return 1;
  }
}

// Run only when executed directly. Compare canonical paths: argv may name this file
// through a symlink (npm's bin link, macOS /var → /private/var).
export function isEntry(argv1 = process.argv[1], self = import.meta.url) {
  if (!argv1) return false;
  try { return pathToFileURL(fs.realpathSync(argv1)).href === pathToFileURL(fs.realpathSync(fileURLToPath(self))).href; }
  catch { return false; }
}
if (isEntry()) main(process.argv.slice(2)).then(code => { process.exitCode = code; });
