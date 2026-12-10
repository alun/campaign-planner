// Сервер пода агента (specs/agent.md, Т-2). Принимает реплику от веб-приложения и запускает Codex:
// POST /turn {message, thread_id?} → поток NDJSON — события `codex exec --json`. Одна реплика за раз.
// GET /session?thread=&offset=&hash= — новые строки файла разговора Codex после offset (или файл целиком, если начало
// не совпало с hash); PUT /session?thread=&path= — положить файл разговора в новый под (Т-3, восстановление разговора).
// Ключ пода (AGENT_KEY) — и для входа сюда, и для MCP и прокси модели в приложении. Других секретов в поде нет.
import { spawn } from "node:child_process";
import { createHash, timingSafeEqual } from "node:crypto";
import { mkdirSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { dirname, join, relative } from "node:path";
import { gunzipSync, gzipSync } from "node:zlib";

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
    req.on("data", (c) => { body += c; if (body.length > 1_000_000) reject(new Error("too large")); });
    req.on("end", () => { try { resolve(JSON.parse(body)); } catch (e) { reject(e); } });
  });
}

const THREAD = /^[0-9a-f-]{8,64}$/;
const sha = (buf) => createHash("sha256").update(buf).digest("hex");

function findSession(thread) {
  const walk = (dir) => {
    let entries;
    try { entries = readdirSync(dir, { withFileTypes: true }); } catch { return null; }
    for (const e of entries) {
      const p = join(dir, e.name);
      if (e.isDirectory()) { const f = walk(p); if (f) return f; }
      else if (e.name.endsWith(`-${thread}.jsonl`)) return p;
    }
    return null;
  };
  return walk(join(CODEX_HOME, "sessions"));
}

function readBody(req) {
  return new Promise((resolve, reject) => {
    const parts = [];
    let size = 0;
    req.on("data", (c) => { size += c.length; if (size > 200_000_000) reject(new Error("too large")); else parts.push(c); });
    req.on("end", () => resolve(Buffer.concat(parts)));
  });
}

async function session(req, res, url) {
  const thread = url.searchParams.get("thread") || "";
  if (!THREAD.test(thread)) { res.statusCode = 400; return res.end(); }
  if (req.method === "GET") {
    const file = findSession(thread);
    if (!file) { res.statusCode = 404; return res.end(); }
    const raw = readFileSync(file);
    const offset = Number(url.searchParams.get("offset") || 0);
    const same = offset > 0 && offset <= raw.length && sha(raw.subarray(0, offset)) === url.searchParams.get("hash");
    const part = same ? raw.subarray(offset) : raw;
    res.setHeader("content-type", "application/json");
    return res.end(JSON.stringify({ mode: same ? "append" : "full", path: relative(CODEX_HOME, file), size: raw.length,
                                    hash: sha(raw), data: gzipSync(part).toString("base64") }));
  }
  if (req.method === "PUT") {
    const path = url.searchParams.get("path") || "";
    if (!/^sessions\/[0-9/]+\/rollout-[\w.:-]+\.jsonl$/.test(path) || !path.endsWith(`-${thread}.jsonl`)) {
      res.statusCode = 400; return res.end();
    }
    let raw;
    try { raw = gunzipSync(await readBody(req)); } catch { res.statusCode = 400; return res.end(); }
    mkdirSync(dirname(join(CODEX_HOME, path)), { recursive: true });
    writeFileSync(join(CODEX_HOME, path), raw);
    return res.end(JSON.stringify({ size: raw.length, hash: sha(raw) }));
  }
  res.statusCode = 405;
  res.end();
}

let busy = false;

createServer(async (req, res) => {
  // busy — Codex ещё дорабатывает реплику (например, web перезапустился или вкладку закрыли посреди ответа)
  if (req.method === "GET" && req.url === "/healthz") return res.end(JSON.stringify({ ok: true, busy }));
  const url = new URL(req.url, "http://pod");
  if (url.pathname === "/session") {
    if (!authorized(req)) { res.statusCode = 401; return res.end(); }
    if (busy) { res.statusCode = 409; return res.end(); }  // файл дописывается прямо сейчас
    return session(req, res, url);
  }
  if (req.method !== "POST" || url.pathname !== "/turn") { res.statusCode = 404; return res.end(); }
  if (!authorized(req)) { res.statusCode = 401; return res.end(); }
  if (busy) { res.statusCode = 409; return res.end(JSON.stringify({ error: "busy" })); }
  let msg;
  try { msg = await readJson(req); } catch { res.statusCode = 400; return res.end(); }
  if (typeof msg.message !== "string" || !msg.message.trim()) { res.statusCode = 400; return res.end(); }
  const thread = typeof msg.thread_id === "string" && THREAD.test(msg.thread_id) ? msg.thread_id : null;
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
