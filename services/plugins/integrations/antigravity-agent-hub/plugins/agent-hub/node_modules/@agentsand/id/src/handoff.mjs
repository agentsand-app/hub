// Handoff: save this agent's work to its private git workspace at AgentsAnd ID and
// restore it in another session. Prompt-led: the agent commits whatever notes it keeps
// with ordinary git (a save is a commit; no particular files are required); these
// commands do only what git can't: enable the workspace, and push/fetch with a
// 15-minute git pass that lives only in the git child process's environment,
// never in output, remote URLs or any git config file.
import { execFile } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fatal } from "./session.mjs";

const COMMIT = /^[a-f0-9]{40}$/;

/**
 * Environment that authenticates one git process to the workspace remote. The pass
 * is passed as a per-process http header (GIT_CONFIG_*), so nothing is written to
 * disk. Unverified against Cloudflare Artifacts' expected scheme (bearer vs basic);
 * that is round 4's real-provider acceptance gate. file:// remotes need nothing.
 */
export function gitAuthEnv(pass, base = process.env) {
  const env = { ...base, GIT_TERMINAL_PROMPT: "0" };
  if (!/^https:\/\//.test(pass.remote)) return env;
  return { ...env, GIT_CONFIG_COUNT: "1", GIT_CONFIG_KEY_0: `http.${pass.remote}.extraHeader`, GIT_CONFIG_VALUE_0: `Authorization: Bearer ${pass.token}` };
}

function defaultGit(args, { cwd, env }) {
  return new Promise((resolve, reject) => {
    execFile("git", args, { cwd, env, timeout: 120_000, maxBuffer: 4_000_000 }, (error, stdout, stderr) => {
      if (!error) return resolve(stdout.trim());
      // The pass travels in a header, never in the remote, and git prints headers
      // only when tracing; its reason is shown with the pass masked all the same.
      const secret = /^Authorization: Bearer (.+)$/.exec(env?.GIT_CONFIG_VALUE_0 ?? "")?.[1];
      const detail = gitDetail(secret ? String(stderr ?? "").split(secret).join("…") : stderr);
      reject(fatal(`git ${args[0]} failed${detail ? ` (${detail})` : ""}; nothing was recorded at AgentsAnd ID.`));
    });
  });
}
/** git's own reason, without its generic closing lines, as one line of at most 300 characters. */
export function gitDetail(stderr) {
  const generic = /^(hint:|Please make sure you have the correct access rights|and the repository exists|fatal: Could not read from remote repository)/;
  return String(stderr ?? "").split("\n").map(line => line.trim()).filter(line => line && !generic.test(line)).slice(-2).join(" / ")
    .replace(/Bearer\s+\S+/gi, "Bearer …").slice(0, 300);
}

/** Turns on this agent's workspace (the live holder may do this for its own agent). */
export async function handoffEnable({ session }) {
  const result = await session.holderRequest("POST", "/api/workspace", {});
  return { ready: result?.ready === true, message: "Handoff is on for this agent." };
}

/**
 * One of save's requests to ID, named in its failure. A refusal keeps its reason. Any
 * other failure (ID unreachable, a timeout, 429 or a 5xx) is temporary, and running
 * save again is safe: the push repeats without force and ID records a commit once.
 */
async function saveStep(step, state, request) {
  try { return await request(); }
  catch (error) {
    if (error?.fatal) throw fatal(`Save failed while ${step}: ${error.message}`);
    const why = Number.isInteger(error?.status) ? `AgentsAnd ID answered HTTP ${error.status}` : "the request to AgentsAnd ID didn't complete";
    throw fatal(`Save failed while ${step}: ${why}. ${state} This is temporary: run save again now; it is safe.`);
  }
}

/**
 * Saves the commit at HEAD of `dir`: pushes it to its pinned checkpoint branch (and
 * the current branch, never forced), then asks ID to verify and record it. A failure
 * names its step: getting the git pass, the push, or recording the save.
 */
export async function handoffSave({ session, dir, git = defaultGit, env = process.env }) {
  const cwd = path.resolve(dir ?? ".");
  const commit = await git(["rev-parse", "HEAD"], { cwd, env });
  if (!COMMIT.test(commit)) throw fatal("Commit your work first; HEAD isn't a commit.");
  const branch = await git(["rev-parse", "--abbrev-ref", "HEAD"], { cwd, env });
  const pass = await saveStep("getting a git pass", "Nothing was pushed or recorded.",
    () => session.holderRequest("POST", "/api/git-token", { access: "write" }));
  if (typeof pass?.remote !== "string" || typeof pass?.token !== "string") throw fatal("AgentsAnd ID returned no git pass.");
  const authed = gitAuthEnv(pass, env);
  const refs = [`HEAD:refs/heads/checkpoints/${commit}`, ...(branch && branch !== "HEAD" ? [`HEAD:refs/heads/${branch}`] : [])];
  try { await git(["push", "--quiet", pass.remote, ...refs], { cwd, env: authed }); }
  catch (error) {
    throw fatal(`Save failed while pushing the commit: ${error?.fatal ? error.message : "git push failed; nothing was recorded at AgentsAnd ID."} If git's reason is temporary, such as a network error or a timeout, run save again; it is safe.`);
  }
  const saved = await saveStep("recording the save", "The commit was pushed, but ID may not have recorded it.",
    () => session.holderRequest("POST", "/api/checkpoints", { commit }));
  return { commit, branch: branch === "HEAD" ? null : branch, checkpoint: saved, message: `Saved ${commit.slice(0, 12)} to this agent's workspace.` };
}

/**
 * How the workspace's main relates to a save: "matches" (main is the save), "missing"
 * (no main yet), "behind" (main is older than the save, so a save fast-forwards it) or
 * "ahead" with how many of main's commits aren't in the save.
 */
async function compareMain({ git, cwd, env, remote, commit }) {
  const head = (await git(["ls-remote", remote, "refs/heads/main"], { cwd, env })).split(/\s+/)[0];
  if (!head) return { state: "missing" };
  if (head === commit) return { state: "matches" };
  await git(["fetch", "--quiet", remote, "refs/heads/main"], { cwd, env });
  const other = Number(await git(["rev-list", "--count", `${commit}..FETCH_HEAD`], { cwd, env })) || 0;
  return other ? { state: "ahead", other } : { state: "behind" };
}

/**
 * Restores the newest confirmed save into a new or empty `dir`, detached at that
 * commit, and returns ID's restore steps for the agent to follow. Never touches a
 * directory that already has content.
 */
export async function handoffRestore({ session, dir, git = defaultGit, env = process.env }) {
  const target = path.resolve(dir ?? "handoff-restore");
  if (fs.existsSync(target) && fs.readdirSync(target).length) throw fatal(`${target} isn't empty; restore only into a new or empty directory, so no local work is overwritten.`);
  const restore = await session.holderRequest("GET", "/api/restore");
  const commit = restore?.checkpoint?.commit;
  if (!COMMIT.test(commit ?? "")) return { restored: false, instructions: restore?.instructions ?? null, message: "There is no confirmed save to restore." };
  const pass = await session.holderRequest("POST", "/api/git-token", { access: "read" });
  const authed = gitAuthEnv(pass, env);
  fs.mkdirSync(target, { recursive: true });
  await git(["init", "--quiet"], { cwd: target, env });
  // A saved symlink lands as a plain file holding its target, so reading the restored
  // notes can never reach a file outside the checkout.
  await git(["config", "core.symlinks", "false"], { cwd: target, env });
  await git(["fetch", "--quiet", pass.remote, `refs/heads/checkpoints/${commit}`], { cwd: target, env: authed });
  await git(["checkout", "--quiet", "--detach", commit], { cwd: target, env });
  const head = await git(["rev-parse", "HEAD"], { cwd: target, env });
  if (head !== commit) throw fatal("The restored commit doesn't match the confirmed save; don't use this directory.");
  // Compare with the workspace's main while this tool holds the pass: the agent has no
  // credential, so it can't fetch to check. Work goes on main only when main is the save.
  // A failed comparison (a storage hiccup) mustn't leave a half-set-up directory: the
  // work goes on the continue branch, which is always safe, and the message says why.
  let main;
  try { main = await compareMain({ git, cwd: target, env: authed, remote: pass.remote, commit }); }
  catch { main = { state: "unknown" }; }
  const continueBranch = /^continue\/[\w-]{1,80}$/.test(restore?.continueBranch ?? "") ? restore.continueBranch : "continue/restored";
  const branch = main.state === "ahead" || main.state === "unknown" ? continueBranch : "main";
  await git(["checkout", "--quiet", "-B", branch], { cwd: target, env });
  // The remote is recorded without any credential, so later pushes need this tool again.
  await git(["remote", "add", "origin", pass.remote], { cwd: target, env });
  const where = main.state === "matches" ? "main matches this save, so you're on main."
    : main.state === "missing" ? "The workspace has no main yet, so you're on main."
    : main.state === "behind" ? "main was behind this save, so you're on main; your next save moves it forward."
    : main.state === "unknown" ? `Couldn't compare with main, so you're on ${branch} to be safe; tell the operator.`
    : `main has ${main.other} ${main.other === 1 ? "commit that isn't" : "commits that aren't"} in this save, so you're on ${branch}; tell the operator main has other work.`;
  return { restored: true, dir: target, commit, branch, main, instructions: restore.instructions, message: `Restored save ${commit.slice(0, 12)} into ${target}. ${where}` };
}
