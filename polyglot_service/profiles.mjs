/**
 * Model profiles: what is sent to which model.
 *
 * Polyglot keeps running the job (parts, streaming, polish, validation).  A
 * profile only builds the request for one part.  To add a model, add an entry
 * to PROFILES; a model that matches none gets Polyglot's own request.
 *
 * Mode "polyglot" uses no profile at all and is the control for comparisons.
 */
import { buildPrompt } from "@mcptoolshop/polyglot-mcp/translate";
import { buildGlossaryHint, SOFTWARE_GLOSSARY } from "@mcptoolshop/polyglot-mcp/glossary";
import { estimateTokens as polyglotTokens, numPredictFor, resolveNumCtx } from "@mcptoolshop/polyglot-mcp/ollama";

/** Tokens the chat template of a model adds around the prompt, with reserve. */
const TEMPLATE_TOKENS = 64;
const MIN_OUTPUT = 256;

/**
 * Careful token estimate.  Polyglot counts one token per three characters,
 * which is too few for Cyrillic and far too few for Chinese or Japanese.
 */
export function estimateTokens(text) {
  let tokens = 0;
  for (const ch of text) {
    const c = ch.codePointAt(0);
    tokens += c < 0x80 ? 1 / 3 : c < 0x0e00 ? 1 / 2 : 1;
  }
  return Math.ceil(tokens);
}

/** Language names as in the Hy-MT3 language table, where Polyglot's differ. */
const HY_LANGUAGES = { zh: "Chinese", "zh-Hant": "Traditional Chinese" };

/**
 * Templates "Default Translation" and "Terminology" (English versions) of
 * https://github.com/Tencent-Hunyuan/Hy-MT3 (Apache-2.0), without the
 * Markdown emphasis of the table they are printed in.
 */
export function hyPrompt({ target, text, terms }) {
  const lang = HY_LANGUAGES[target.code] ?? target.name;
  if (terms.length === 0) {
    return `Translate the following text into ${lang}. Note that you should only output the translated result without any additional explanation:\n\n${text}`;
  }
  const pairs = terms.map((t) => `${t.name} translates to ${t.target}`).join("\n");
  return `Reference the following translations:\n${pairs}\n\nTranslate the following text into ${lang}. Note that you must ONLY output the translated result without any additional explanation:\n\n${text}`;
}

/** Polyglot's own prompt; only the choice of the terms is ours. */
function polyglotPrompt({ source, target, text, terms }) {
  const lang = target.code.split("-")[0].toLowerCase();
  const entries = terms.map((t) => ({ term: t.name, translations: { [lang]: t.target } }));
  // the names are appended because a term may be broken over two lines in the text
  const searched = [text, ...terms.map((t) => t.name)].join("\n");
  return buildPrompt(source, target, text, buildGlossaryHint(searched, target.code, [...SOFTWARE_GLOSSARY, ...entries]));
}

const POLYGLOT = {
  id: "polyglot",
  prompt: polyglotPrompt,
  numCtx: resolveNumCtx,
  /** Output tokens to keep free when terms are chosen. */
  reserve: (text) => Math.max(MIN_OUTPUT, 3 * polyglotTokens(text)),
  request: (base, prompt, text, numCtx) => ({
    ...base,
    prompt,
    options: { ...base.options, num_predict: numPredictFor(prompt, text, numCtx) },
  }),
};

const HY_MT3 = {
  id: "hy-mt3",
  // 1.8B and 7B; the vendor gives other parameters for 30B-A3B
  match: /(^|\/)hy-mt3-(1\.8b|7b)(?![a-z0-9])/i,
  prompt: hyPrompt,
  numCtx: (model) => Math.min(8192, resolveNumCtx(model)),
  reserve: (text) => Math.min(4096, Math.max(MIN_OUTPUT, 2 * estimateTokens(text))),
  request: (base, prompt, text, numCtx) => ({
    model: base.model,
    prompt,
    // an error instead of a silently shortened prompt or a shifted window
    // (ignored by Ollama versions that do not know these fields)
    truncate: false,
    shift: false,
    options: {
      temperature: 0.7,
      top_p: 0.6,
      top_k: 20,
      repeat_penalty: 1.05, // "repetition_penalty" of the model card
      num_ctx: numCtx,
      num_predict: Math.min(4096, numCtx - TEMPLATE_TOKENS - estimateTokens(prompt)), // "max_tokens"
    },
  }),
};

export const PROFILES = [HY_MT3];

export const profileFor = (model) => PROFILES.find((p) => p.match.test(model)) ?? POLYGLOT;

const isWord = (ch) => ch !== undefined && /[\p{L}\p{N}_]/u.test(ch);

/**
 * Terms that occur in this part.  Interpres-Atom has already found them in
 * the whole text; `forms` are the words exactly as written there.  Longest
 * first, so "circuit" is not reported where only "primary circuit" stands.
 */
export function termsInPart(text, terms) {
  const forms = terms.flatMap((term, rank) => term.forms.map((form) => ({ form, rank })))
    .sort((a, b) => b.form.length - a.form.length || a.rank - b.rank);
  const taken = new Uint8Array(text.length);
  const names = new Map();
  for (const { form, rank } of forms) {
    for (let at = text.indexOf(form); at !== -1; at = text.indexOf(form, at + 1)) {
      const end = at + form.length;
      if (isWord(text[at - 1]) || isWord(text[end]) || taken.subarray(at, end).some(Boolean)) continue;
      taken.fill(1, at, end);
      if (!names.has(rank)) names.set(rank, form.replace(/\s+/g, " "));
    }
  }
  return terms.flatMap((term, rank) => names.has(rank)
    ? [{ id: term.id, name: names.get(rank), target: term.target }] : []);
}

/**
 * The request for one part.  Terms are added in their order of priority while
 * prompt + reserved output still fit into the context; the rest is left out
 * and reported.  Returns null if the text does not fit even without terms.
 */
export function buildRequest(profile, base, { source, target, text, terms }) {
  const numCtx = profile.numCtx(base.model);
  const room = (prompt) => numCtx - TEMPLATE_TOKENS - estimateTokens(prompt);
  const present = termsInPart(text, terms);
  const make = (n) => profile.prompt({ source, target, text, terms: present.slice(0, n) });
  if (room(make(0)) < Math.max(MIN_OUTPUT, estimateTokens(text))) return null;
  // the prompt grows with every term: binary search for the last that fits
  const reserve = profile.reserve(text);
  let fit = 0;
  for (let low = 1, high = present.length; low <= high;) {
    const mid = (low + high) >> 1;
    if (room(make(mid)) >= reserve) {
      fit = mid;
      low = mid + 1;
    } else high = mid - 1;
  }
  return {
    request: profile.request(base, make(fit), text, numCtx),
    used: present.slice(0, fit).map((t) => t.id),
  };
}
