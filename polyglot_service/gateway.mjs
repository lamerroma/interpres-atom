/**
 * The only way of this service to a model: the Ollama Gateway.
 *
 * GatewayClient takes the place of Polyglot's own OllamaClient.  It keeps the
 * request Polyglot builds (prompt, num_ctx, num_predict, temperature) and
 * replaces everything that touches the outside world:
 *
 *  - never starts Ollama, never pulls a model, never uses a cloud host;
 *  - proves that the address is our gateway before a token or a text goes
 *    there (same HMAC exchange as ollama_gateway/client.py);
 *  - one AbortSignal per job stops queued and running calls: closing the
 *    connection makes the gateway drop the call and Ollama stop generating;
 *  - no retries: a retry would join the shared queue again behind the user's
 *    back.  An answer that ends without `done` is an error, not a result;
 *  - Polyglot's process-wide semaphore is not used, so one user waiting in
 *    the gateway queue does not block the others.
 *
 * Transport is node:http with its own Agent: no proxy from the environment,
 * no redirects, and none of fetch's fixed 300 s limit on waiting for headers,
 * which is shorter than the gateway queue may take.
 */
import { createHmac, randomBytes, timingSafeEqual } from "node:crypto";
import http from "node:http";
import https from "node:https";
import { OllamaClient } from "@mcptoolshop/polyglot-mcp/ollama";

const MAX_INFO_BYTES = 4 << 20;
const MAX_LINE_CHARS = 1 << 20;

/** An error with a fixed code; carries no text of the user and no address. */
export class ServiceError extends Error {
  constructor(code) {
    super(code);
    this.name = "ServiceError";
    this.code = code;
  }
}

const proof = (token, ...parts) =>
  createHmac("sha256", token).update(["interpres-gateway-identity", ...parts].join("|")).digest("hex");

const STATUS_CODES = {
  401: "gateway_rejected",
  403: "gateway_rejected",
  404: "model_not_found",
  409: "cancelled",
  429: "engine_busy",
  503: "engine_busy",
  504: "engine_timeout",
};
const STREAM_CODES = {
  cancelled: "cancelled",
  ollama_timeout: "engine_timeout",
};

export class Gateway {
  constructor(url, { queueTimeoutMs, readTimeoutMs, infoTimeoutMs = 5000 }) {
    const u = new URL(url);
    if (!["http:", "https:"].includes(u.protocol) || u.username || u.search || u.hash) {
      throw new Error("POLYGLOT_GATEWAY_URL must be a plain http(s) URL");
    }
    this.base = u;
    this.url = u.origin + u.pathname.replace(/\/+$/, "");
    this.lib = u.protocol === "https:" ? https : http;
    this.agent = new this.lib.Agent({ keepAlive: false });
    this.queueTimeoutMs = queueTimeoutMs;
    this.readTimeoutMs = readTimeoutMs;
    this.infoTimeoutMs = infoTimeoutMs;
  }

  /** Resolves with the response once its headers are here. */
  request(method, path, { headers = {}, body, signal, headerTimeoutMs, idleTimeoutMs }) {
    return new Promise((resolve, reject) => {
      if (signal?.aborted) return reject(new ServiceError("cancelled"));
      let timer;
      const fail = (code) => {
        clearTimeout(timer);
        reject(new ServiceError(signal?.aborted ? "cancelled" : code));
      };
      const req = this.lib.request(this.url + path, { method, agent: this.agent, headers, signal });
      timer = setTimeout(() => {
        fail("engine_timeout");
        req.destroy();
      }, headerTimeoutMs);
      req.on("error", () => fail("gateway_unreachable"));
      req.on("response", (res) => {
        clearTimeout(timer);
        res.setTimeout(idleTimeoutMs, () => res.destroy(new ServiceError("engine_timeout")));
        res.on("error", () => {}); // also reported to whoever reads the body
        resolve(res);
      });
      req.end(body);
    });
  }

  async json(path, headers, signal) {
    const res = await this.request("GET", path, {
      headers, signal, headerTimeoutMs: this.infoTimeoutMs, idleTimeoutMs: this.infoTimeoutMs,
    });
    let size = 0;
    const parts = [];
    try {
      for await (const part of res) {
        size += part.length;
        if (size > MAX_INFO_BYTES) throw new ServiceError("gateway_unreachable");
        parts.push(part);
      }
      return { status: res.statusCode, data: JSON.parse(Buffer.concat(parts).toString("utf8")) };
    } catch {
      if (signal?.aborted) throw new ServiceError("cancelled");
      return { status: res.statusCode, data: null };
    } finally {
      res.destroy();
    }
  }

  /** Throws unless the address answers as the gateway that knows `token`. */
  async verify(token, signal) {
    const nonce = randomBytes(16).toString("hex");
    const { data } = await this.json("/gateway/v1/identity", {
      "X-Interpres-Nonce": nonce,
      "X-Interpres-Proof": proof(token, "ask", nonce),
    }, signal);
    const want = Buffer.from(proof(token, "answer", nonce, String(data?.instance)));
    const got = Buffer.from(String(data?.proof));
    if (typeof data?.instance !== "string" || want.length !== got.length || !timingSafeEqual(want, got)) {
      throw new ServiceError("gateway_identity");
    }
  }
}

export class GatewayClient extends OllamaClient {
  /** `credential` is "<token>:<owner>:<job>:text", made by Interpres-Atom per job. */
  constructor(gateway, credential, { signal, onCall, prepare } = {}) {
    super(gateway.url);
    this.apiKey = undefined; // whatever OLLAMA_API_KEY says
    this.cloud = false;
    this.gateway = gateway;
    this.credential = credential;
    this.signal = signal;
    this.onCall = onCall;
    this.prepare = prepare; // (request, number of the part) -> request of a model profile
    this.stats = { calls: 0, queueMs: 0, outputTokens: 0, evalMs: 0, ctxUsed: 0, numCtx: 0 };
  }

  headers(extra) {
    return { ...(extra ?? {}), Authorization: `Bearer ${this.credential}` };
  }

  async listModels() {
    const { status, data } = await this.gateway.json("/api/tags", this.headers(), this.signal);
    if (status !== 200 || !Array.isArray(data?.models)) {
      throw new ServiceError(status === 200 || status >= 500 ? "engine_unavailable"
        : STATUS_CODES[status] ?? "engine_unavailable");
    }
    return data.models.filter((m) => typeof m?.name === "string");
  }

  /** Once per job: Polyglot asks before every part. */
  async isAvailable() {
    this.verified ??= this.gateway.verify(this.credential.split(":")[0], this.signal);
    await this.verified;
    return true;
  }

  /** Polyglot would start `ollama serve` here. */
  async ensureRunning() {
    return this.isAvailable();
  }

  async hasModel(name) {
    const wanted = name.includes(":") ? [name] : [name, `${name}:latest`];
    return (await this.listModels()).some((m) => wanted.includes(m.name));
  }

  /** Polyglot would download the model here. */
  async ensureModel(name) {
    this.found ??= this.hasModel(name); // one job, one model
    if (await this.found) return true;
    throw new ServiceError("model_not_found");
  }

  async generate(req) {
    return this.generateStream(req, () => {});
  }

  async generateStream(request, onToken) {
    const part = this.stats.calls++;
    const req = this.withContext(this.prepare ? this.prepare(request, part) : request);
    this.stats.numCtx = req.options.num_ctx;
    this.onCall?.(part);
    const g = this.gateway;
    const res = await g.request("POST", "/api/generate", {
      headers: this.headers({ "Content-Type": "application/json" }),
      body: JSON.stringify({ ...req, stream: true }),
      signal: this.signal,
      headerTimeoutMs: g.queueTimeoutMs + g.readTimeoutMs,
      idleTimeoutMs: g.readTimeoutMs,
    });
    try {
      if (res.statusCode !== 200) {
        throw new ServiceError(STATUS_CODES[res.statusCode]
          ?? (res.statusCode >= 500 ? "engine_unavailable" : "engine_rejected"));
      }
      this.stats.queueMs += Math.round(1000 * (Number(res.headers["x-gateway-queue-seconds"]) || 0));
      return await this.collect(res, onToken);
    } catch (err) {
      if (this.signal?.aborted) throw new ServiceError("cancelled");
      throw err instanceof ServiceError ? err : new ServiceError("engine_unavailable");
    } finally {
      res.destroy();
    }
  }

  async collect(res, onToken) {
    let text = "";
    let buf = "";
    res.setEncoding("utf8");
    for await (const part of res) {
      buf += part;
      let nl;
      while ((nl = buf.indexOf("\n")) !== -1) {
        const line = buf.slice(0, nl).trim();
        buf = buf.slice(nl + 1);
        if (!line) continue;
        let chunk;
        try {
          chunk = JSON.parse(line);
        } catch {
          throw new ServiceError("engine_unavailable");
        }
        if (chunk.error) throw new ServiceError(STREAM_CODES[chunk.code] ?? "engine_unavailable");
        if (chunk.response) {
          text += chunk.response;
          onToken(chunk.response);
        }
        if (chunk.done) {
          this.stats.outputTokens += chunk.eval_count || 0;
          this.stats.ctxUsed = Math.max(this.stats.ctxUsed, (chunk.prompt_eval_count || 0) + (chunk.eval_count || 0));
          this.stats.evalMs += Math.round((chunk.eval_duration || 0) / 1e6);
          return { ...chunk, response: text };
        }
      }
      if (buf.length > MAX_LINE_CHARS) throw new ServiceError("engine_unavailable");
    }
    // Polyglot's own client would return the part it got as the translation
    throw new ServiceError("stream_broken");
  }
}
