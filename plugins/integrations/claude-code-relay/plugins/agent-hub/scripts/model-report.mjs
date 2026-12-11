import './node-runtime.mjs';
import fs from "node:fs";
import path from "node:path";
import os from "node:os";
import {createHash, randomUUID} from "node:crypto";
import {pathToFileURL} from "node:url";

export const modelId = value => typeof value === "string" && value.trim().length <= 80 ? value.trim() || undefined : undefined;
function modelFile(root, sessionId) {
  if (typeof sessionId !== "string" || !sessionId || sessionId.length > 200 || /[\x00-\x20\x7f]/.test(sessionId)) return undefined;
  return path.join(root, "session-models", `${createHash("sha256").update(sessionId).digest("hex")}.txt`);
}
export function recordSessionModel(root, input) {
  if (!["SessionStart", "PostModelSwitch"].includes(input?.hook_event_name)) return;
  const file = modelFile(root, input.session_id);
  if (!file) return;
  const model = modelId(input.hook_event_name === "PostModelSwitch" ? input.to_model : input.model);
  if (!model) {fs.rmSync(file, {force: true}); return;}
  fs.mkdirSync(path.dirname(file), {recursive: true, mode: 0o700});
  const temporary = `${file}.${randomUUID()}`;
  try {fs.writeFileSync(temporary, model, {mode: 0o600, flag: "wx"}); fs.renameSync(temporary, file);}
  finally {fs.rmSync(temporary, {force: true});}
}
if (process.argv[1] && fs.existsSync(process.argv[1]) && import.meta.url === pathToFileURL(fs.realpathSync(process.argv[1])).href) {
  // Documented SessionStart/PostModelSwitch stdin only. Never open transcript_path
  // or send hook payloads to the network. Reporting cannot block startup/switching.
  try {
    let input = "";
    for await (const chunk of process.stdin) {input += chunk; if (Buffer.byteLength(input) > 65536) throw Error("limit");}
    recordSessionModel(process.env.AGENT_HUB_DIR?.trim() || path.join(os.homedir(), ".agent-hub"), JSON.parse(input));
  } catch { /* Quiet best effort; absent stays absent. */ }
}
