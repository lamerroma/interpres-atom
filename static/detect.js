// Source language of a text.  Polyglot needs it named, and the gateway is not
// asked for it: the alphabet and common words decide, in the browser.
// Returns {language, sure} or null; the page shows the result to the user.

const SCRIPTS = [
  ['Japanese', /[\u3040-\u30ff]/g], ['Korean', /[\uac00-\ud7af]/g], ['Chinese', /[\u4e00-\u9fff]/g],
  ['Greek', /[\u0370-\u03ff]/g], ['Hebrew', /[\u0590-\u05ff]/g], ['Arabic', /[\u0600-\u06ff]/g],
  ['Hindi', /[\u0900-\u097f]/g], ['Gujarati', /[\u0a80-\u0aff]/g], ['Thai', /[\u0e00-\u0e7f]/g],
  ['cyrillic', /[\u0400-\u04ff]/g], ['latin', /[a-z\u00c0-\u024f\u1e00-\u1eff]/gi],
];

const WORDS = {
  English: 'the and of to is are for with in be by on this that shall from not or as at was',
  German: 'der die das und ist nicht mit für von den ein eine werden auf bei zu im des wird sind',
  French: 'le la les des est et une dans pour que sur avec par du au sont pas qui être ne',
  Spanish: 'el los las es una para que con por del en se y no un como más al son la',
  Italian: 'il gli della che per con una sono nel di non è dei alla le si del la da essere',
  Portuguese: 'o os as da do em uma não para com que por dos é ao são na no se um',
  Polish: 'w i z na do nie jest się że dla przez oraz są od po lub jak być ze to',
  Czech: 'je v na se že pro s jsou z nebo být a při do ve není podle který jako po',
  Slovak: 'je v na sa že pre s sú z alebo byť a pri do vo nie podľa ktorý ako po',
  Romanian: 'este și în de la cu pentru sunt nu din care pe un o prin sau mai fi al se',
  Hungarian: 'a az és egy nem hogy van meg vagy kell is ez csak azt mint el lehet be',
  Turkish: 've bir bu için ile de da olarak olan değil veya gibi daha çok en her ne kadar',
  Dutch: 'de het een van en is niet met voor op zijn dat te in worden bij aan of door wordt',
  Swedish: 'och är att det en som för med på av inte ett i den till vid från eller ska kan',
  Danish: 'og er at det en som for med på af ikke et i den til ved fra eller skal kan',
  Finnish: 'ja on ei se että olla kun tai ovat mutta myös kuin jos sen joka mukaan oli voi',
  Indonesian: 'yang dan di untuk dengan dari adalah pada ini tidak ke dalam atau akan oleh itu',
  Vietnamese: 'và của là các có được trong cho không một với để này khi người những từ đã',
};
const SETS = Object.entries(WORDS).map(([name, words]) => [name, new Set(words.split(' '))]);

// letters that belong to one language of the list
const LETTERS = {
  German: /ß/g, Spanish: /[ñ¿¡]/g, Portuguese: /[ãõ]/g, Polish: /[ąęłńśźż]/g, Czech: /[ěřů]/g,
  Slovak: /[ľĺŕ]/g, Romanian: /[șțşţ]/g, Hungarian: /[őű]/g, Turkish: /[ığ]/g, Danish: /[æø]/g,
  Vietnamese: /[ơưạảấầẩẫậắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹ]/g,
};

const count = (text, re) => (text.match(re) || []).length;

export function detectLanguage(full) {
  const text = full.slice(0, 6000).toLowerCase();
  const [script, letters] = SCRIPTS.map(([name, re]) => [name, count(text, re)])
    // kanji of a Japanese text count for it as soon as there is kana
    .map(([name, n], _, all) => [name, name === 'Japanese' && n ? n + all[2][1] : n])
    .reduce((best, x) => (x[1] > best[1] ? x : best), ['', 0]);
  if (!letters) return null;
  if (script === 'Arabic' && /[پچژگ]/.test(text)) return {language: 'Persian', sure: true};
  if (script === 'cyrillic') {
    const uk = count(text, /[іїєґ]/g), ru = count(text, /[ыэъё]/g);
    if (!uk && !ru) return {language: 'Ukrainian', sure: false};
    if (uk >= ru) return {language: 'Ukrainian', sure: true};
    return {language: /[ыэё]/.test(text) ? 'Russian' : 'Bulgarian', sure: true};
  }
  if (script !== 'latin') return {language: script, sure: true};

  const words = text.match(/[\p{L}]+/gu) || [];
  const scores = SETS.map(([name, set]) => [name, words.filter((w) => set.has(w)).length
    + 2 * (LETTERS[name] ? count(text, LETTERS[name]) : 0)]).sort((a, b) => b[1] - a[1]);
  const [[best, first], [, second]] = scores;
  // names and equipment lists have no common words: English is the usual case here
  if (!first) return {language: 'English', sure: false};
  return {language: best, sure: first >= 2 && first > second * 1.2};
}
