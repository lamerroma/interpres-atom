/**
 * Internal HTTP service around Polyglot MCP 1.14.0, used as a library.
 *
 *   GET  /health        -> {"status", "version"}
 *   GET  /v1/languages  -> {"languages": [{"code", "name"}]}
 *   POST /v1/translate  -> NDJSON stream; Authorization: Bearer <gateway credential>
 *        {"text", "from", "to", "model", "mode", "glossary": [{"source", "target", "forms"}]}
 *        mode "auto": request by model profile (profiles.mjs), "forms" are the
 *        words of the text that stand for the term; mode "polyglot": Polyglot
 *        does everything itself, "forms" are not used
 *        result in mode "auto": "parts" [{"source", "text", "status"}], status
 *        "ok", "cut" or "empty"; for the last two "text" is the source
 *        events: start, chunk, delta, ping, then one result or error
 *
 * Only Interpres-Atom calls it.  It holds no token of its own: without the
 * per-job credential of Interpres-Atom nothing reaches the gateway.  Closing
 * the connection cancels the job.  Texts live only in the memory of the
 * request; nothing is logged but codes.
 *
 * Settings: POLYGLOT_GATEWAY_URL (required), POLYGLOT_HOST (127.0.0.1),
 * POLYGLOT_PORT (8021), POLYGLOT_NUM_CTX (Polyglot's own, 8192),
 * POLYGLOT_QUEUE_TIMEOUT (900 s), POLYGLOT_READ_TIMEOUT (300 s).
 */
import { readFileSync } from "node:fs";
import http from "node:http";

// Node itself enforces "no disk writes, no child processes" (`ollama serve`,
// Colab CLI).  Without that the service does not run.
const perm = process.permission;
if (!perm || perm.has("fs.write") || perm.has("child")) {
  console.error("Start with: node --permission --allow-fs-read=<this directory> server.mjs");
  process.exit(2);
}
// Polyglot reads these on import: other hosts, cloud keys, Colab, own model.
for (const name of Object.keys(process.env)) {
  if (/^OLLAMA_|^COLAB_|^POLYGLOT_(PROVIDER|COLAB|MODEL|CONCURRENCY)/i.test(name)) delete process.env[name];
}

const { translate, chunkText, getChunkSize } = await import("@mcptoolshop/polyglot-mcp/translate");
const { LANGUAGES, resolveLanguage } = await import("@mcptoolshop/polyglot-mcp/languages");
const { buildGlossaryHint } = await import("@mcptoolshop/polyglot-mcp/glossary");
const { buildRequest, profileFor } = await import("./profiles.mjs");
const { splitText } = await import("./parts.mjs");
const { Gateway, GatewayClient, ServiceError } = await import("./gateway.mjs");

const VERSION = JSON.parse(readFileSync(
  new URL("./node_modules/@mcptoolshop/polyglot-mcp/package.json", import.meta.url), "utf8")).version;
const MAX_BODY = 4 << 20;
const MAX_TERMS = 200;
const MAX_TERM_CHARS = 200;
const MAX_FORMS = 50;
const PING_MS = 1000;

const seconds = (name, fallback) => {
  const n = Number(process.env[name] || fallback);
  if (!(n > 0)) throw new Error(`${name} must be a positive number`);
  return n * 1000;
};
const gateway = new Gateway(process.env.POLYGLOT_GATEWAY_URL ?? "", {
  queueTimeoutMs: seconds("POLYGLOT_QUEUE_TIMEOUT", 900),
  readTimeoutMs: seconds("POLYGLOT_READ_TIMEOUT", 300),
});

/** Codes of PolyglotError -> codes of this service. */
const POLYGLOT_CODES = {
  UNSUPPORTED_LANGUAGE: "unsupported_language",
  SAME_LANGUAGE: "same_language",
  PROMPT_EXCEEDS_CONTEXT: "prompt_too_large",
};

function sendJson(res, status, obj) {
  res.writeHead(status, { "Content-Type": "application/json", "Cache-Control": "no-store" });
  res.end(JSON.stringify(obj));
}

async function readBody(req) {
  let size = 0;
  const parts = [];
  for await (const part of req) {
    size += part.length;
    if (size > MAX_BODY) throw new ServiceError("input_too_large");
    parts.push(part);
  }
  return Buffer.concat(parts).toString("utf8");
}

const line = (v, max) =>
  typeof v === "string" && v.trim() !== "" && v.length <= max && !/[\u0000-\u001f\u007f]/.test(v);

function parseJob(raw) {
  let job;
  try {
    job = JSON.parse(raw);
  } catch {
    throw new ServiceError("bad_request");
  }
  const { text, from, to, model, mode = "auto", glossary = [] } = job ?? {};
  if (typeof text !== "string" || !text.trim() || !line(from, 40) || !line(to, 40) || !line(model, 256)
      || !["auto", "polyglot"].includes(mode) || !Array.isArray(glossary) || glossary.length > MAX_TERMS
      || !glossary.every((g) => line(g?.source, MAX_TERM_CHARS) && line(g?.target, MAX_TERM_CHARS)
        && (mode === "polyglot" || (Array.isArray(g.forms) && g.forms.length > 0 && g.forms.length <= MAX_FORMS
          && g.forms.every((f) => typeof f === "string" && f.trim() && f.length <= 2 * MAX_TERM_CHARS))))) {
    throw new ServiceError("bad_request");
  }
  return { text, from, to, model, mode, glossary };
}

/** Polyglot puts the source text in place of a cut or empty answer. */
function statusOf(result) {
  if (result.warnings.some((w) => /hit the num_predict cap/.test(w))) return "cut";
  return result.warnings.some((w) => /returned empty output/.test(w)) ? "empty" : "ok";
}

async function runJob(job, credential, signal, emit) {
  const target = resolveLanguage(job.to);
  const lang = target?.code.split("-")[0].toLowerCase();
  const glossary = job.glossary.map((g) => ({
    term: g.source.trim(), translations: { [lang]: g.target.trim() },
  }));
  const profile = job.mode === "auto" ? profileFor(job.model) : null;
  // without a profile: the parts exactly as translate() is going to make them
  const parts = (profile ? splitText : chunkText)(job.text.trim(), getChunkSize(job.model));
  const total = parts.length;
  const source = resolveLanguage(job.from);
  const terms = job.glossary.map((g, id) => ({ id, target: g.target.trim(), forms: g.forms }));
  const used = new Set();
  emit({ type: "start", total });
  const client = new GatewayClient(gateway, credential, {
    signal,
    onCall: (done) => emit({ type: "chunk", done, total }),
    prepare: profile && ((base, part) => {
      const built = buildRequest(profile, base, { source, target, text: parts[part], terms });
      if (!built) throw new ServiceError("prompt_too_large");
      built.used.forEach((id) => used.add(id));
      return built.request;
    }),
  });
  const run = (text) => translate(text, job.from, job.to, {
    client,
    model: job.model,
    // with a profile the terms are added in prepare()
    glossary: profile ? [] : glossary,
    onToken: (piece) => emit({ type: "delta", text: piece }),
  });
  const started = Date.now();
  const results = [];
  // one by one: which translation belongs to which part stays known
  for (const text of profile ? parts : [job.text]) {
    if (signal.aborted) throw new ServiceError("cancelled");     // no next part after a stop
    results.push(await run(text));
  }
  const s = client.stats;
  emit({
    type: "result",
    text: results.map((r) => r.translation).join("\n\n"),
    parts: profile ? results.map((r, i) => ({ source: parts[i], text: r.translation, status: statusOf(r) })) : null,
    warnings: results.flatMap((r) => r.warnings),
    model: job.model,
    chunks: total,
    duration_ms: Date.now() - started,
    queue_ms: s.queueMs,
    output_tokens: s.outputTokens,
    eval_ms: s.evalMs,
    ctx_used: s.ctxUsed,
    num_ctx: s.numCtx,
    profile: profile ? profile.id : "control",
    // indexes of the glossary entries that were in a prompt
    terms_in_prompt: profile ? [...used].sort((a, b) => a - b)
      : glossary.flatMap((g, i) => (parts.some((p) => buildGlossaryHint(p, target.code, [g])) ? [i] : [])),
  });
}

async function handleTranslate(req, res) {
  const abort = new AbortController();
  res.on("close", () => abort.abort());
  const credential = /^Bearer ([\x21-\x7e]{16,400})$/.exec(req.headers.authorization ?? "")?.[1];
  if (!credential) return sendJson(res, 401, { code: "gateway_rejected" });
  let job;
  try {
    job = parseJob(await readBody(req));
  } catch (err) {
    const code = err instanceof ServiceError ? err.code : "bad_request";
    return sendJson(res, code === "input_too_large" ? 413 : 400, { code });
  }
  res.writeHead(200, { "Content-Type": "application/x-ndjson", "Cache-Control": "no-store" });
  const emit = (event) => {
    if (!res.destroyed) res.write(JSON.stringify(event) + "\n");
  };
  const ping = setInterval(() => emit({ type: "ping" }), PING_MS);
  try {
    await runJob(job, credential, abort.signal, emit);
  } catch (err) {
    const code = err instanceof ServiceError ? err.code : POLYGLOT_CODES[err?.code] ?? "internal";
    if (code !== "cancelled") console.error(`translate failed: ${code}${code === "internal" ? ` (${err?.name})` : ""}`);
    emit({ type: "error", code });
  } finally {
    clearInterval(ping);
    res.end();
  }
}

const server = http.createServer((req, res) => {
  const route = `${req.method} ${req.url}`;
  if (route === "POST /v1/translate") {
    handleTranslate(req, res).catch((err) => {
      console.error(`request failed: ${err?.name}`);
      res.destroy();
    });
  } else if (route === "GET /health") {
    sendJson(res, 200, { status: "ok", version: VERSION });
  } else if (route === "GET /v1/languages") {
    sendJson(res, 200, { languages: LANGUAGES });
  } else {
    sendJson(res, 404, { code: "not_found" });
  }
});

for (const sig of ["SIGTERM", "SIGINT"]) process.on(sig, () => process.exit(0));
server.listen(Number(process.env.POLYGLOT_PORT || 8021), process.env.POLYGLOT_HOST || "127.0.0.1", () => {
  console.log(`polyglot ${VERSION} service on port ${server.address().port}`);
});
