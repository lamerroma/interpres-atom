"""Checks of a Polyglot translation.  They only report, they never change it.

Compared are the units of ``polyglot_layout`` (a line and its translation, or
a block where the lines could not be matched), so a figure lost in one
paragraph is not hidden by the same figure added in another one.

* completeness: parts the model did not finish, lost paragraphs, a text that
  breaks off or stays in the source language;
* numbers and units: values, not spellings; the rules for "3,000", "15,7" and
  units are those of ``text_adapter.quantities``;
* designations ("RCP-2", "NP 306.2.141-08", "Section 7.3") must keep their
  spelling;
* abbreviations: kept, translated by a glossary term, lost, or new.

Everything that is not certain is a line for the reader ("check this"), not
an error of the translation.
"""

from __future__ import annotations

import difflib
import re
from collections import Counter
from dataclasses import dataclass, field

import polyglot_glossary as glossary
from polyglot_layout import Layout, Unit
from text_adapter import quantities

COMPLETE, CHECK, PARTIAL = "complete", "check", "partial"
MAX_CHECKS = 60

# Cyrillic letters that look like Latin ones
_FOLD = str.maketrans("АВЕКМНОРСТХаеорсхІіЈј", "ABEKMHOPCTXaeopcxIiJj")
_DENSE = frozenset(("zh", "zh-Hant", "ja", "ko", "th"))      # far fewer characters
_CYRILLIC = frozenset(("uk", "ru", "bg", "sr", "mk", "be"))


@dataclass
class Report:
    status: str = COMPLETE
    warnings: list[str] = field(default_factory=list)   # completeness, layout
    checks: list[dict] = field(default_factory=list)    # {"kind", "text"}


def _where(unit: Unit) -> str:
    if unit.last_paragraph > unit.paragraph:
        return f"абзаци {unit.paragraph}–{unit.last_paragraph}"
    return f"абзац {unit.paragraph}"


def _ranges(numbers) -> str:
    """"2, 5–7" """
    out: list[list[int]] = []
    for n in sorted(set(numbers)):
        if out and n == out[-1][1] + 1:
            out[-1][1] = n
        else:
            out.append([n, n])
    return ", ".join(str(a) if a == b else f"{a}–{b}" for a, b in out)


def _paragraphs(units) -> str:
    numbers = {n for u in units for n in range(u.paragraph, u.last_paragraph + 1)}
    return ("абзац " if len(numbers) == 1 else "абзаци ") + _ranges(numbers)


# ── designations ────────────────────────────────────────────────────────────
_TOKEN = re.compile(r"(?<![\w&])\w+(?:[.\-‑/:_]\w+)+(?!\w)|(?<![\w&])\w+(?!\w)")
_STANDARD = (r"(?:IEC|ISO|EN|DIN|ASME|ANSI|ASTM|IEEE|API|AWS|CFR|NUREG|TECDOC|IAEA|SSR|SSG|GSR|GSG|"
             r"NS|RG|NP|KTA|RCC|DN|PN|НП|ДСТУ|ДБН|ДСП|СОУ|ГОСТ|НАПБ)")
# "NP 306.2.141-08", "IEC 61508", "DBN V.2.6-98"; other capitals only with
# a number that cannot be a quantity ("QMS 4.2.1")
_NAMED = re.compile(rf"(?<!\w)(?:{_STANDARD}|[A-ZА-ЯІЇЄҐ]{{2,6}}(?=[ \u00a0]\d+(?:\.\d+){{2}}))"
                    r"[ \u00a0](?:[A-ZА-ЯІЇЄҐ]\.)?\d+(?:[.\-‑/:]\w+)*(?!\w)")
_REF_WORD = (r"(?:sections?|clauses?|chapters?|paragraphs?|paras?|articles?|tables?|figures?|figs?|"
             r"appendix|annex|items?|steps?|versions?|ver|v|revisions?|rev|releases?|"
             r"розділ\w*|підрозділ\w*|пункт\w*|пп?|глав\w*|таблиц\w*|рис|рисун\w*|додат\w*|"
             r"верс\w*|ревіз\w*|редакц\w*|ред|крок\w*|статт\w*)")
_REF = re.compile(rf"(?<!\w){_REF_WORD}\.?[ \u00a0]*(?:No\.?|№)?[ \u00a0]*"
                  r"(\d+(?:\.\d+)+(?:(?:,|[ ]?[-–][ ]?|[ ](?:and|or|to|і|й|та|або|до)[ ])[ ]?\d+(?:\.\d+)+)*)"
                  r"(?![\w%]|[ \u00a0]?%)", re.IGNORECASE)
_DOTTED = re.compile(r"\d+(?:\.\d+)+")
_LEADING = re.compile(r"^\s*(?:#{1,6}\s+)?(\d+(?:\.\d+)+)\.?(?=[ \t\u00a0]+[^\W\d_])", re.MULTILINE)
_ORDINARY_PART = re.compile(r"\d+|\d+(?:st|nd|rd|th|s|x)|\d+x\d+|[a-zа-яіїєґ']+|"
                            r"[A-ZА-ЯІЇЄҐ][a-zа-яіїєґ']{2,}")


def _is_designation(token: str) -> bool:
    """"RCP-2", "v2.1", "1RL21AA001"; not "48-hour", "3-out-of-4", "2x100"."""
    if not re.search(r"\d", token) or quantities.changed_unit_name(token, "m"):
        return False                    # no figure, or a unit such as "m2"
    return not all(_ORDINARY_PART.fullmatch(p) for p in re.split(r"[.\-‑/:_]", token))


def _designations(text: str) -> list[str]:
    """Every occurrence; ``text`` is without units after numbers."""
    out, rest = [], text
    for m in list(_NAMED.finditer(text)):
        out.append(m.group())
    rest = _NAMED.sub(" ¦ ", rest)
    out += [m.group() for m in _TOKEN.finditer(rest) if _is_designation(m.group())]
    return out


def _references(text: str) -> list[str]:
    """Section numbers and versions that could be taken for decimals ("7.3").
    Longer ones ("4.2.1") are compared literally by ``quantities``."""
    found = [n for m in _REF.finditer(text) for n in _DOTTED.findall(m.group(1))]
    for m in _LEADING.finditer(text):
        # "7.3 MPa at the inlet" is a quantity
        if not any(q.unit for q in quantities.find(text[m.start(1):m.end(1) + 12])[:1]):
            found.append(m.group(1))
    return [n for n in found if n.count(".") == 1]


def _exactly(token: str) -> re.Pattern:
    body = r"[ \u00a0\u202f]?".join(re.escape(p) for p in re.split(r"[ \u00a0]", token))
    body = re.sub(r"\\-|‑", "[-‑]", body)
    return re.compile(rf"(?<![\w]){body}(?!\w|[.\-/]\d)")


# ── numbers ─────────────────────────────────────────────────────────────────
_SUPERSCRIPT = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺", "0123456789-+")
_POWER = re.compile(r"(?<=10)([⁻⁺]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+)|(?<=10)\^\(?([-−–+]?\d+)\)?")
_SCIENTIFIC = re.compile(r"(?<![\w.,])(\d+(?:[.,]\d+)?)[EeЕе]([-−–+]?\d+)(?!\w)")
_OUT_OF = re.compile(r"(?<=\d)[-‑ ]out[-‑ ]of[-‑ ](?=\d)", re.IGNORECASE)
# "48-hour", "100-MW", "48-годинний"; not the endings in "5-ти", "1-й"
_COMPOUND = re.compile(r"(?<=\d)[-‑](?=[^\W\d_])(?!(?:ти|и|х|ма|го|й|а|я|е|є|ій|ї|ої|му|им|их|га)(?!\w))")
# not one letter: "1-A" is a name
_HYPHEN_UNIT = re.compile(r"(?<![\w\-‑/])(\d+(?:[.,]\d+)?)[-‑]([^\W\d_]{2,4})(?![\w\-‑])")
_ISO_DATE = re.compile(r"(?<![\w.\-])(\d{4})-(\d\d)-(\d\d)(?![\w\-])")
_DATE = re.compile(r"(?<![\w.])(\d\d?)\.(\d\d?)\.(\d{4})(?![\w]|\.\d)")


def _date(day: str, month: str, year: str) -> str:
    return f" {int(day)} ; {int(month)} ; {year} "


def _unit_after_hyphen(m: re.Match) -> str:
    known = any(q.unit for q in quantities.find(f"{m[1]} {m[2]}"))
    return f"{m[1]} {m[2]}" if known else m.group()


def _plain_powers(text: str) -> str:
    """"10⁻⁶" and "1.0E-05" as two numbers, "100-MW" as "100 MW", so that
    they are not taken for designations."""
    text = _POWER.sub(lambda m: " ^ " + (m[1].translate(_SUPERSCRIPT) if m[1] else m[2]), text)
    text = _SCIENTIFIC.sub(lambda m: f"{m[1]} × 10 ^ {'-' * (m[2][0] in '-−–')}{int(m[2].strip('-−–+'))}", text)
    return _HYPHEN_UNIT.sub(_unit_after_hyphen, text)


def _plain_numbers(text: str) -> str:
    """Compounds and dates in forms that ``quantities`` reads."""
    text = _OUT_OF.sub(" / ", text)
    text = _ISO_DATE.sub(lambda m: _date(m[3], m[2], m[1]), text)
    text = _DATE.sub(lambda m: _date(m[1], m[2], m[3]), text)
    return _COMPOUND.sub(" ", text)


def _pairs(missing: list[str], extra: list[str]) -> str:
    if len(missing) == len(extra) == 1:
        return f"{missing[0]} → {extra[0]}"
    out = []
    if missing:
        out.append("немає " + ", ".join(missing))
    if extra:
        out.append("зайве " + ", ".join(extra))
    return "; ".join(out)


def _blank(pattern: re.Pattern, text: str) -> str:
    """``text`` without the matches; look-alike letters count as the same."""
    folded = text if pattern.search(text) else text.translate(_FOLD)
    for m in reversed(list(pattern.finditer(folded))):
        text = text[:m.start()] + "¦" + text[m.end():]
    return text


def _check_numbers(unit: Unit, lang_from: str, lang_to: str, add) -> None:
    src, out = _plain_powers(unit.source), _plain_powers(unit.text)
    if not re.search(r"\d", src + out):
        return
    where = _where(unit)
    bare_src, bare_out = quantities.blank_units(src), quantities.blank_units(out)
    lost = []
    for token, n in Counter(_designations(bare_src)).items():
        cyrillic = bool(re.search("[а-яіїєґ]", token, re.IGNORECASE))
        if cyrillic and lang_to not in _CYRILLIC:
            continue                    # transliterated: only its figures are compared
        exact = _exactly(token)
        have = len(exact.findall(bare_out))
        if have < n:
            alike = len(_exactly(token.translate(_FOLD)).findall(bare_out.translate(_FOLD)))
            if alike >= n:
                add("designations", f"{where}: {token} у перекладі має літери іншої абетки, "
                                    "схожі на вигляд")
            else:
                lost += [token] * (n - max(have, alike))
        src, out = _blank(exact, src), _blank(_exactly(token.translate(_FOLD)), out)
    changed = [t for t in _designations(bare_out) if t not in bare_src]
    for token in list(lost):
        near = difflib.get_close_matches(token, changed, 1, 0.6)
        if near:                        # "TS-2026/04 → TS-2026/05"
            add("designations", f"{where}: {token} → {near[0]}")
            changed.remove(near[0])
            lost.remove(token)
            out = _exactly(near[0]).sub("¦", out, count=1)
    if lost:
        add("designations", f"{where}: змінено або втрачено " + ", ".join(dict.fromkeys(lost)))
        # the figures of a changed designation were reported: not once more
        for token in lost:
            for d in quantities.NUM.findall(token):
                out = re.sub(rf"(?<![\d.,]){re.escape(d)}(?!\d|[.,]\d)", " ", out, count=1)
    for ref, n in Counter(_references(src)).items():
        have = len(re.findall(rf"(?<![\d.,]){re.escape(ref)}(?!\d|[.,]\d)", out))
        local = len(re.findall(rf"(?<![\d.,]){re.escape(ref.replace('.', ','))}(?!\d|[.,]\d)", out))
        if have < n and local:
            add("designations", f"{where}: номер {ref} записано як десятковий дріб "
                                f"{ref.replace('.', ',')}")
    src, out = _plain_numbers(src), _plain_numbers(out)
    q_src, q_out = quantities.find(src, lang_from), quantities.find(out, lang_to)
    missing, extra, unclear = quantities.difference(
        quantities.find(quantities.blank_units(src), style=quantities.comma_style(src, lang_from)),
        quantities.find(quantities.blank_units(out), style=quantities.comma_style(out, lang_to)))
    if missing or extra:
        add("numbers", f"{where}: " + _pairs([q.text for q in missing], [q.text for q in extra]))
    for n in dict.fromkeys(map(str, unclear)):
        add("numbers", f"{where}: неоднозначний запис {n}")
    for change in dict.fromkeys(quantities.changed_units(q_src, q_out)):
        add("units", f"{where}: {change}")


# ── abbreviations ───────────────────────────────────────────────────────────
_CAPS = r"A-ZА-ЯІЇЄҐ"
_ABBREVIATION = re.compile(rf"(?<![\w&\-‑/.])([{_CAPS}](?:[{_CAPS}\d]*|&(?:amp;)?)[{_CAPS}][{_CAPS}\d]*)"
                           r"(?=(?:e?s|[-‑'’]?[а-яіїєґ]{1,4})?(?![\w&]))(?![-‑/.]\w*\d)")
_WORD = re.compile(r"[^\W\d_]+")
_ROMAN = re.compile(r"[IVXІХ]+")
# known in the industry: checked in headings too
KNOWN = frozenset(
    "RCS ECCS RCP MSIV LOCA EDG NDE I&C PSR RTO RPO MFA RBAC SIEM NPP PWR BWR VVER WWER RPV PRA PSA "
    "HVAC SCADA PLC DCS UPS IAEA IEC ISO ASME IEEE SBO RHR HPCI LPCI HMI CPU VPN SQL TCP KKS SSC "
    "ALARA ALARP AFW CVCS ESF RPS ATWS LCO FMEA HAZOP".split())
_WORDS = frozenset(
    "A AN AND ANY ALL ARE AS AT BE BY DO FOR FROM GO HAS HIGH IF IN IS IT LOW MAY MUST NEW NO NOT NOTE "
    "NOTES OF OFF OK ON ONE ONLY OPEN OR OUT PLAN SCOPE SHALL SHUT START STOP TEST THE THIS TO TRUE "
    "FALSE TWO UP USE VALVE WAS WE WILL WITH YES DATE DRAFT FINAL ITEM LIST PAGE PART TABLE TITLE "
    "АБО БЕЗ В ВСІ ДЛЯ ДО З ЗА І ЇХ Й НА НЕ НІ ПІД ПО ПРИ ПРО ТА ТАК ТО У ЦЕ ЩО ЯК".split())


def _abbreviations(line: str) -> list[str]:
    """Words in capitals of one line, with "EDGs" as "EDG"."""
    line = _NAMED.sub("¦", quantities.blank_units(line))        # "NP 306.2.141-08" is checked as a whole
    return [m.group(1).replace("&amp;", "&") for m in _ABBREVIATION.finditer(line)
            if not _ROMAN.fullmatch(m.group(1))]


class _Capitals:
    """Tells abbreviations from ordinary words written in capitals."""

    def __init__(self, text: str, known):
        self.known = known
        self.words = {w.upper() for w in _WORD.findall(text) if len(w) > 1 and not w.isupper()}
        # "Emergency Diesel Generator (EDG)" defines an abbreviation
        self.defined = {t for line in text.split("\n") for t in _abbreviations(line)
                        if f"({t})" in line or f"({t}s)" in line}
        self.defined |= {t for line in text.split("\n") if not self._shouting(line)
                         for t in _abbreviations(line)
                         if len(t) <= 6 and t not in _WORDS and t not in self.words}

    @staticmethod
    def _shouting(line: str) -> bool:
        """A line (or most of it) in capitals."""
        words = [w for w in _WORD.findall(line) if len(w) > 1]
        small = [w for w in words if not w.isupper()]
        return bool(words) and len(small) * 3 <= len(words)

    def of(self, line: str) -> list[str]:
        out = []
        for t in _abbreviations(line):
            if t in self.known or re.search(r"[\d&]", t):
                out.append(t)
            elif t in _WORDS or t in self.words or len(t) > 6:
                continue
            elif t in self.defined or not re.search("[AEIOUYАЕЄИІЇОУЮЯ]", t):
                out.append(t)
        return out


def _in_capitals_run(line: str, token: str) -> bool:
    """One of several words in capitals next to each other ("SAFETY FIRST")."""
    word = rf"[{_CAPS}]{{2,}}"
    return bool(re.search(rf"(?<!\w)(?:{word}[ ]+{re.escape(token)}|{re.escape(token)}[ ]+{word})(?!\w)",
                          line)) and token not in KNOWN


def _check_abbreviations(units, reference, lang_from: str, lang_to: str, add) -> None:
    """``reference``: glossary terms, whether or not they were in the prompt."""
    source, text = "\n".join(u.source for u in units), "\n".join(u.text for u in units)
    targets: dict[str, set] = {}
    for term in reference:
        for form in (term.target, *term.target_variants):
            if _abbreviations(form) == [form]:
                targets.setdefault(form, set()).add(term.source)
    ours = {t for term in reference for form in (term.source, *term.source_variants)
            for t in _abbreviations(form)}
    in_source = _Capitals(source, KNOWN | ours)
    in_text = _Capitals(text, KNOWN | ours | set(targets))
    everywhere = {t.translate(_FOLD) for line in source.split("\n") for t in _abbreviations(line)}
    total: Counter = Counter()
    lost: dict[str, list] = {}
    replaced: dict[tuple, list] = {}
    new: dict[str, list] = {}
    for unit in units:
        wanted = [t for line in unit.source.split("\n") for t in in_source.of(line)
                  if not _in_capitals_run(line, t) or t in in_source.known or t in in_source.defined]
        total.update(set(wanted))
        folded = unit.text.translate(_FOLD)
        found = glossary.find(unit.source, reference, lang_from) if wanted or targets else []
        approved = {id(f.term) for f in glossary.find(unit.text, [f.term for f in found],
                                                      lang_to, target=True)}
        gone = []
        for t in dict.fromkeys(wanted):
            form = re.escape(t.translate(_FOLD)).replace("&", "&(?:amp;)?")
            if re.search(rf"(?<![A-Za-z\d&]){form}(?![A-Z\d&])", folded):
                continue                                    # kept
            terms = [f.term for f in found if any(t in _abbreviations(s) for s in f.surfaces)]
            if not any(id(term) in approved for term in terms):
                gone.append(t)
        allowed = {form for f in found for form in (f.term.target, *f.term.target_variants)}
        # emphasis in the source ("shall NOT") is emphasis in the translation
        emphasis = any(t not in wanted for line in unit.source.split("\n") for t in _abbreviations(line))
        fresh = [t for line in unit.text.split("\n") for t in in_text.of(line)
                 if t.translate(_FOLD) not in everywhere and t not in allowed
                 and (t in in_text.known or not (emphasis or _in_capitals_run(line, t)))]
        fresh = list(dict.fromkeys(fresh))
        if len(gone) == len(fresh) == 1:
            replaced.setdefault((gone[0], fresh[0]), []).append(unit)
            continue
        for t in gone:
            lost.setdefault(t, []).append(unit)
        for t in fresh:
            new.setdefault(t, []).append(unit)

    def foreign(t: str) -> str:
        return f" (у глосарії це {', '.join(sorted(targets[t]))})" if t in targets else ""
    for (a, b), where in replaced.items():
        note = foreign(b) or ", глосарій цього не підтверджує"
        add("abbreviations", f"{a} → {b}{note}: {_paragraphs(where)}")
    for t, where in lost.items():
        add("abbreviations", f"{t}: немає ні позначення, ні відповідника з глосарія "
                             f"({_paragraphs(where)}; усього в {total[t]})")
    for t, where in new.items():
        add("abbreviations", f"{t}: немає в оригіналі{foreign(t)}: {_paragraphs(where)}")


# ── completeness ────────────────────────────────────────────────────────────
_LETTERS = re.compile(r"[^\W\d_]")
_CLOSED = re.compile(r"[.!?…。！？][\"'»”’)\]]*\s*$")
_BROKEN = re.compile(r"(?:[,(–—-]|(?<!\w)(?:і|й|та|або|в|у|на|з|із|до|для|від|при|що|and|or|of|the|to|in))\s*$",
                     re.IGNORECASE)


def _breaks_off(unit: Unit) -> bool:
    if not _CLOSED.search(unit.source) or _CLOSED.search(unit.text) or not unit.text.strip():
        return False
    return bool(_BROKEN.search(unit.text)) or \
        bool(re.search(r"\w$", unit.text.rstrip())) and len(unit.text) < 0.6 * len(unit.source)


def _untranslated(unit: Unit, lang_from: str, lang_to: str) -> bool:
    words = [w for w in _WORD.findall(unit.text) if len(w) > 2 and not w.isupper()]
    if len(words) < 5:
        return False
    if (lang_from in _CYRILLIC) != (lang_to in _CYRILLIC) and lang_to not in _DENSE:
        wrong = [w for w in words if bool(re.match("[а-яіїєґ]", w, re.IGNORECASE)) != (lang_to in _CYRILLIC)]
        return len(wrong) > 0.6 * len(words)
    return unit.text.split() == unit.source.split()


def _check_completeness(layout: Layout, lang_from: str, lang_to: str, report: Report) -> None:
    dense = lang_from in _DENSE or lang_to in _DENSE
    units = layout.units
    failed = [u for u in units if u.failed]
    cut, lost, short, foreign, loose, added = [], [], [], [], [], []
    for i, u in enumerate(units):
        if u.failed:
            continue
        a, b = len(u.source), len(u.text)
        if not u.text.strip():
            # joined to the line before or after it?
            near = [n for n in units[max(0, i - 1):i + 2] if n is not u and not n.failed]
            joined = any(len(n.text) >= 0.75 * (len(n.source) + a) for n in near)
            (loose if joined or not _LETTERS.search(u.source) else lost).append(u)
        elif not u.source.strip():
            added.append(u)
        elif _breaks_off(u):
            cut.append(u)
        elif _untranslated(u, lang_from, lang_to):
            foreign.append(u)
        elif not dense and not u.matched and a >= 200 and b < 0.5 * a:
            lost.append(u)              # the model stopped after the first lines
        elif not dense and (a >= 80 and b < 0.45 * a if u.matched else a >= 30 and b < 0.6 * a):
            short.append(u)
        elif not u.matched:
            loose.append(u)
    say = report.warnings.append
    if failed:
        say(f"Переклад неповний: модель не завершила частину тексту, там залишено ОРИГІНАЛ "
            f"({_paragraphs(failed)}).")
    if lost:
        say(f"Переклад неповний: у перекладі немає відповідника для частини тексту ({_paragraphs(lost)}).")
    if cut:
        say(f"Переклад неповний: текст обривається ({_paragraphs(cut)}).")
    if foreign:
        say(f"Схоже, частина тексту залишилася без перекладу ({_paragraphs(foreign)}).")
    if short:
        say(f"Можливо, пропущено зміст: переклад значно коротший за оригінал ({_paragraphs(short)}).")
    if added:
        say(f"У перекладі є рядки, яких немає в оригіналі: {len(added)}, біля "
            + _paragraphs(added).replace("абзаци", "абзаців").replace("абзац ", "абзацу ") + ".")
    if loose:
        say(f"Межі рядків не вдалося зіставити з оригіналом, їх залишено як у моделі ({_paragraphs(loose)}). "
            "Перевірте розбивку на абзаци.")
    ours = Counter(x.strip() for u in units for x in u.source.split("\n"))
    theirs = Counter(x.strip() for u in units if not u.failed for x in u.text.split("\n"))
    limit = max(ours.values(), default=1)
    repeated = [t for t, n in theirs.items() if len(t) >= 30 and n > limit]
    if repeated:
        say(f"Можливо, модель повторила текст: однакових рядків {len(repeated)}, перший: "
            f"«{repeated[0][:60]}…».")
    if failed or lost or cut:
        report.status = PARTIAL


def review(layout: Layout, lang_from: str, lang_to: str, reference=()) -> Report:
    """Everything a person should look at.  ``reference`` are the glossary
    terms for this direction (``polyglot_glossary.combine``)."""
    report = Report()
    _check_completeness(layout, lang_from, lang_to, report)

    def add(kind: str, text: str) -> None:
        report.checks.append({"kind": kind, "text": text})
    units = [u for u in layout.units if not u.failed and u.source.strip() and u.text.strip()]
    for unit in units:
        _check_numbers(unit, lang_from, lang_to, add)
    _check_abbreviations(units, list(reference), lang_from, lang_to, add)
    if len(report.checks) > MAX_CHECKS:
        more = len(report.checks) - MAX_CHECKS
        report.checks[MAX_CHECKS:] = [{"kind": "more", "text": f"ще {more}"}]
    if report.status == COMPLETE and (report.warnings or report.checks):
        report.status = CHECK
    return report
