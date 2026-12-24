/**
 * Splits a text into parts for the model.
 *
 * Same size and same first choice (a blank line) as Polyglot's chunkText(),
 * with three differences: the text between two parts is known, so it can be
 * put back exactly; a part does not end with a heading or with a line that
 * announces a list; and a line end is preferred to a sentence end.
 */

const MIN_FILL = 0.3; // as in chunkText()
const BLANK_LINE = /[^\S\n]*\n(?:[^\S\n]*\n)+/g;
const LINE_END = /[^\S\n]*\n/g;
const SENTENCE_END = /(?<=[.!?…;]["'»”)\]]*)\s+/g;
const SPACE = /\s+/g;

/** A heading or an introduction ("The pump shall:") belongs to what follows. */
function belongsToNext(line) {
  const s = line.trim();
  if (s.endsWith(":")) return true;
  return s.length <= 100 && !/[.!?…;,]["'»”)\]]*$/.test(s) && !/^\s*[-–—•·▪■◦○●‣*]\s/.test(s);
}

function cut(text, max) {
  const from = Math.max(1, Math.ceil(max * MIN_FILL));
  const ends = (re) => [...text.slice(0, max + 1).matchAll(re)]
    .map((m) => m.index).filter((at) => at >= from && at <= max);
  const blank = ends(BLANK_LINE);
  const lines = ends(LINE_END);
  const good = (at) => !belongsToNext(text.slice(text.lastIndexOf("\n", at - 1) + 1, at));
  for (const found of [blank.filter(good), lines.filter(good), blank, lines]) {
    if (found.length) return found.at(-1);
  }
  for (const re of [SENTENCE_END, SPACE]) {
    const found = ends(re);
    if (found.length) return found.at(-1);
  }
  // no space at all: never inside a surrogate pair
  return max > 1 && /[\ud800-\udbff]/.test(text[max - 1]) ? max - 1 : max;
}

/** Parts without outer white space; each is an exact piece of `text`, in order. */
export function splitText(text, max) {
  const parts = [];
  let rest = text.trim();
  while (rest.length > max) {
    const at = cut(rest, max);
    parts.push(rest.slice(0, at).trimEnd());
    rest = rest.slice(at).trimStart();
  }
  if (rest) parts.push(rest);
  return parts;
}
