// Сервер пода агента (specs/agent.md, Т-2). Принимает реплику от веб-приложения и запускает Codex:
// POST /turn {message, thread_id?} → поток NDJSON — события `codex exec --json`. Одна реплика за раз.
// Ключ пода (AGENT_KEY) — и для входа сюда, и для MCP и прокси модели в приложении. Других секретов в поде нет.
import { spawn } from "node:child_process";
import { timingSafeEqual } from "node:crypto";
import { mkdirSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";

const { AGENT_KEY, SHOUTOUT_URL, AGENT_MODEL, CODEX_HOME } = process.env;
const TURN_SECONDS = 600;
const WORK = process.env.AGENT_WORK || "/home/agent/work";
const PROMPT = process.env.AGENT_PROMPT || "/agent/prompt.md";

mkdirSync(CODEX_HOME, { recursive: true });
mkdirSync(WORK, { recursive: true });
writeFileSync(`${CODEX_HOME}/config.toml`, `
model = ${JSON.stringify(AGENT_MODEL)}
model_provider = "shoutout"
model_instructions_file = ${JSON.stringify(PROMPT)}
approval_policy = "never"
sandbox_mode = "read-only"

[model_providers.shoutout]
name = "Shoutout"
base_url = ${JSON.stringify(`${SHOUTOUT_URL}/agent/llm/v1`)}
env_key = "AGENT_KEY"
wire_api = "responses"

[mcp_servers.shoutout]
url = ${JSON.stringify(`${SHOUTOUT_URL}/mcp`)}
bearer_token_env_var = "AGENT_KEY"
tool_timeout_sec = 120
`);

function authorized(req) {
  const got = Buffer.from(req.headers["x-agent-key"] || "");
  const want = Buffer.from(AGENT_KEY || "");
  return want.length > 0 && got.length === want.length && timingSafeEqual(got, want);
}

function readJson(req) {
  return new Promise((resolve, reject) => {
    let body = "";
    req.on("data", (c) => { body += c; if (body.length > 100_000) reject(new Error("too large")); });
    req.on("end", () => { try { resolve(JSON.parse(body)); } catch (e) { reject(e); } });
  });
}

let busy = false;

createServer(async (req, res) => {
  if (req.method === "GET" && req.url === "/healthz") return res.end("ok");
  if (req.method !== "POST" || req.url !== "/turn") { res.statusCode = 404; return res.end(); }
  if (!authorized(req)) { res.statusCode = 401; return res.end(); }
  if (busy) { res.statusCode = 409; return res.end(JSON.stringify({ error: "busy" })); }
  let msg;
  try { msg = await readJson(req); } catch { res.statusCode = 400; return res.end(); }
  if (typeof msg.message !== "string" || !msg.message.trim()) { res.statusCode = 400; return res.end(); }
  const thread = typeof msg.thread_id === "string" && /^[0-9a-f-]{8,64}$/.test(msg.thread_id) ? msg.thread_id : null;
  const args = ["exec", ...(thread ? ["resume", thread] : []), "--json", "--skip-git-repo-check", msg.message];
  busy = true;
  res.writeHead(200, { "content-type": "application/x-ndjson" });
  // stdin закрыт: иначе Codex ждёт продолжения реплики со стандартного ввода
  const codex = spawn("codex", args, { cwd: WORK, env: process.env, stdio: ["ignore", "pipe", "pipe"] });
  const timer = setTimeout(() => codex.kill("SIGTERM"), TURN_SECONDS * 1000);
  let tail = "";
  codex.stdout.on("data", (chunk) => {
    const lines = (tail + chunk).split("\n");
    tail = lines.pop();
    for (const line of lines) if (line.startsWith("{")) res.write(line + "\n");
  });
  codex.stderr.on("data", (chunk) => process.stderr.write(chunk));
  req.on("close", () => { if (!res.writableEnded) codex.kill("SIGTERM"); });
  codex.on("close", (code) => {
    clearTimeout(timer);
    busy = false;
    if (tail.startsWith("{")) res.write(tail + "\n");
    if (code) res.write(JSON.stringify({ type: "exit", code }) + "\n");
    res.end();
  });
}).listen(Number(process.env.AGENT_PORT || 8080), () => console.log("agent pod listening"));
