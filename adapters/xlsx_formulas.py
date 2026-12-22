"""Which texts of a workbook may not be translated because formulas read them.

Formulas are never rewritten, so a translated cell must not change what they
return.  ``=LEFT(A1,1)="A"`` is TRUE for "Accepted" and FALSE for "Прийнято",
although the formula does not mention the text.  Every reference of a formula
gets one of these states:

* dropped   the text cannot matter: ``SUM(A1:A9)``, ``COUNTA``, ``A1<>""``;
* ``LIT``   the text is only compared with a literal: ``A1="Accepted"``,
            ``COUNTIF(A:A,"*valve*")``.  Texts that match a literal are kept
            by the caller, the others may be translated as long as the
            translation does not match a literal either;
* ``PURE``  the formula shows the text as it is: ``=A1``;
* ``DERIVED`` the formula shows a text made of it: ``=A1&" "&B1``;
* ``FULL``  anything else: the text is kept.

``PURE`` and ``DERIVED`` texts may be translated unless another formula reads
the cell that shows them, so the states are followed through such cells.
Unknown functions count as ``FULL``.  If a formula computes the *address* of
the text it reads (``INDIRECT``), no list of cells can be given:
:class:`Unresolvable` is raised and the document is refused.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass, replace
from typing import Iterable, Optional

MAX_ROW, MAX_COL = 1048576, 16384
_MAX_FORMULA = 8192            # Excel's own limit
_MAX_DEPTH = 80                # Excel allows 64 levels of functions

PURE, DERIVED, LIT, FULL = "pure", "derived", "literal", "full"


class Unresolvable(Exception):
    """The texts a formula depends on cannot be listed."""


@dataclass(frozen=True)
class Ref:
    """A rectangle on one sheet; ``rel`` tells which edges move with the cell
    that holds the formula (row 1, column 1, row 2, column 2)."""
    sheet: str
    r1: int = 1
    c1: int = 1
    r2: int = MAX_ROW
    c2: int = MAX_COL
    rel: tuple = (False,) * 4

    def at(self, origin: tuple, region: tuple) -> "Ref":
        """The cells read by a formula written for ``origin`` (row, column)
        and filled over ``region`` (r1, c1, r2, c2)."""
        if not any(self.rel):
            return self
        up, left = region[0] - origin[0], region[1] - origin[1]
        down, right = region[2] - origin[0], region[3] - origin[1]
        r1, c1, r2, c2 = self.r1, self.c1, self.r2, self.c2
        rows = [r + d for r, m in ((r1, self.rel[0]), (r2, self.rel[2]))
                for d in ((up, down) if m else (0,))]
        cols = [c + d for c, m in ((c1, self.rel[1]), (c2, self.rel[3]))
                for d in ((left, right) if m else (0,))]
        if min(rows) < 1 or max(rows) > MAX_ROW or min(cols) < 1 or max(cols) > MAX_COL:
            return Ref(self.sheet)                       # wraps around the sheet
        return Ref(self.sheet, min(rows), min(cols), max(rows), max(cols))


ANYWHERE = Ref("")                # target of INDIRECT


@dataclass(frozen=True)
class Table:
    sheet: str
    box: tuple                    # r1, c1, r2, c2
    columns: tuple                # normalized names


# ── tokens ──────────────────────────────────────────────────────────────────
_BRACKETS = r"\[(?:[^\[\]']|'.|\[(?:[^\[\]']|'.)*\])*\]"
_TOKEN = re.compile(
    r'(?P<text>"(?:[^"]|"")*")'
    r"|(?P<space>[ \t\r\n]+)"
    r"|(?P<error>#[A-Z0-9/_]+[!?]?)"
    r"|(?P<num>(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?(?![\w.:!$\[]))"
    rf"|(?P<name>(?:'(?:[^']|'')*'|{_BRACKETS}|[\w.$:!\\?@])+)(?P<call>\()?"
    r"|(?P<op><>|<=|>=|[-+*/^&=<>%])"
    r"|(?P<punct>[(){},;])", re.DOTALL)
_CELL = re.compile(r"(\$?)([A-Z]{1,3})(\$?)([1-9]\d{0,6})", re.IGNORECASE)
_COLS = re.compile(r"(\$?)([A-Z]{1,3}):(\$?)([A-Z]{1,3})", re.IGNORECASE)
_ROWS = re.compile(r"(\$?)([1-9]\d{0,6}):(\$?)([1-9]\d{0,6})")
_SHEET = re.compile(r"((?:'(?:[^']|'')*'|[^'!\[\]])*|\[\d+\][^!]*)!(.*)", re.DOTALL)
_ITEM = re.compile(r"\[((?:[^\[\]']|'.)*)\]", re.DOTALL)


def _tokens(formula: str) -> list[tuple[str, str]]:
    if len(formula) > _MAX_FORMULA:
        raise Unresolvable("formula too long")
    out, pos = [], 0
    while pos < len(formula):
        m = _TOKEN.match(formula, pos)
        if m is None:
            raise Unresolvable("formula syntax")
        kind = m.lastgroup
        if kind == "call":
            out.append(("func", m["name"]))
        elif kind != "space":
            out.append((kind, m.group(0)))
        pos = m.end()
    return out


def column_number(letters: str) -> int:
    n = 0
    for ch in letters.upper():
        n = n * 26 + ord(ch) - 64
    return n


def cell_position(ref: str) -> tuple[int, int]:
    m = _CELL.fullmatch(ref)
    if m is None or not (1 <= int(m[4]) <= MAX_ROW and column_number(m[2]) <= MAX_COL):
        raise Unresolvable("cell address")
    return int(m[4]), column_number(m[2])


def parse_box(text: str) -> tuple[int, int, int, int]:
    """"A1:B5", "A:B", "3:4" or "A1" as (r1, c1, r2, c2)."""
    ref = _a1(text, "")
    if ref is None:
        raise Unresolvable("cell address")
    return ref.r1, ref.c1, ref.r2, ref.c2


def _a1(text: str, sheet: str) -> Optional[Ref]:
    parts = text.split(":")
    cells = [_CELL.fullmatch(p) for p in parts]
    if len(parts) <= 2 and all(cells):
        a, b = cells[0], cells[-1]
        points = [(int(m[4]), column_number(m[2]), not m[3], not m[1]) for m in (a, b)]
        if all(r <= MAX_ROW and c <= MAX_COL for r, c, _, _ in points):
            (ra, ca, rra, rca), (rb, cb, rrb, rcb) = points
            if ra > rb:
                ra, rra, rb, rrb = rb, rrb, ra, rra
            if ca > cb:
                ca, rca, cb, rcb = cb, rcb, ca, rca
            return Ref(sheet, ra, ca, rb, cb, (rra, rca, rrb, rcb))
        return None
    m = _COLS.fullmatch(text)
    if m:
        (a, x), (b, y) = sorted(((column_number(m[2]), not m[1]),
                                 (column_number(m[4]), not m[3])))
        return Ref(sheet, 1, a, MAX_ROW, b, (False, x, False, y)) if b <= MAX_COL else None
    m = _ROWS.fullmatch(text)
    if m:
        (a, x), (b, y) = sorted(((int(m[2]), not m[1]), (int(m[4]), not m[3])))
        return Ref(sheet, a, 1, b, MAX_COL, (x, False, y, False)) if b <= MAX_ROW else None
    return None


# ── states ──────────────────────────────────────────────────────────────────
@dataclass
class _Value:
    """Result of a part of a formula: a literal or something computed."""
    deps: list                              # (state, Ref)
    kind: str = ""                          # "text", "num", "array" for literals
    literals: tuple = ()                    # texts of the literal

    def turned(self, pure: Optional[str], derived: Optional[str]) -> list:
        """Dependencies after the value was used: PURE and DERIVED become the
        given states (None: dropped), decided ones stay."""
        new = {PURE: pure, DERIVED: derived, LIT: LIT, FULL: FULL}
        return [(new[s], r) for s, r in self.deps if new[s]]

    def full(self) -> list:
        return self.turned(FULL, FULL)

    def literal(self) -> list:
        return self.turned(LIT, FULL)

    def derived(self) -> list:
        return self.turned(DERIVED, DERIVED)

    def ignored(self) -> list:
        return self.turned(None, FULL)


# Functions that ignore what a referenced text says (it stays a text and
# never becomes empty).
_IGNORE = frozenset("""SUM AVERAGE AVERAGEA MIN MINA MAX MAXA COUNT COUNTA COUNTBLANK PRODUCT
    SUBTOTAL AGGREGATE SUMSQ SUMPRODUCT MEDIAN LARGE SMALL STDEV STDEV.S STDEV.P STDEVP STDEVA
    VAR VAR.S VAR.P VARP VARA GEOMEAN HARMEAN MODE MODE.SNGL RANK RANK.EQ RANK.AVG PERCENTILE
    PERCENTILE.INC PERCENTILE.EXC QUARTILE QUARTILE.INC QUARTILE.EXC ROW ROWS COLUMN COLUMNS
    AREAS SHEET SHEETS ISBLANK ISTEXT ISNONTEXT ISNUMBER ISERROR ISERR ISNA ISLOGICAL ISREF
    ISFORMULA N TYPE ERROR.TYPE""".split())
_SHOW = frozenset({"IFERROR", "IFNA", "T", "SINGLE", "ANCHORARRAY", "TRANSPOSE"})
_MAKE_TEXT = frozenset({"CONCATENATE", "CONCAT", "TEXTJOIN", "UPPER", "LOWER", "PROPER",
                        "TRIM", "CLEAN"})
# position of the first (range, criterion) pair
_CRITERIA = {"COUNTIF": 0, "COUNTIFS": 0, "SUMIF": 0, "AVERAGEIF": 0, "SUMIFS": 1,
             "AVERAGEIFS": 1, "MAXIFS": 1, "MINIFS": 1}


def _criterion(crit: _Value) -> str:
    """How a criterion reads its range: "literal", "number" or "full"."""
    if crit.kind == "num":
        return "number"
    if crit.kind not in ("text", "array"):
        return "full"
    result = "number"
    for text in crit.literals:
        m = re.match(r"(<>|<=|>=|=|<|>)?(.*)", text, re.DOTALL)
        if re.fullmatch(r"[-+]?[\d.,]*(?:E[-+]?\d+)?%?", m[2], re.IGNORECASE):
            continue                        # compared as numbers, or with ""
        if m[1] in ("<", ">", "<=", ">="):
            return "full"
        result = "literal"
    return result


class Workbook:
    """Sheets, names and tables that formulas may refer to."""

    def __init__(self, sheets: list[str], normalize) -> None:
        self.sheets = [s.casefold() for s in sheets]            # in tab order
        self._norm = normalize
        self.names: dict[tuple[str, str], str] = {}             # (sheet or "", name)
        self.tables: dict[str, Table] = {}
        self._name_deps: dict[tuple, list] = {}

    # ── references ──────────────────────────────────────────────────────────
    def _operand(self, token: str, here: str, cell: Optional[tuple], depth: int) -> list:
        """Dependencies of one operand: address, name or table reference."""
        m = _SHEET.fullmatch(token)
        if m is None:
            sheets, rest = [here], token
        else:
            prefix, rest = m[1], m[2]
            if "[" in prefix:
                return []                                        # another workbook
            if prefix.startswith("'") and prefix.endswith("'"):
                prefix = prefix[1:-1].replace("''", "'")
            ends = [p.casefold() for p in prefix.split(":")]
            if any(e not in self.sheets for e in ends):
                return []                                        # broken reference
            a, b = sorted((self.sheets.index(ends[0]), self.sheets.index(ends[-1])))
            sheets = self.sheets[a:b + 1]
        if not rest:
            return []                                            # Sheet1!#REF!
        out = []
        for sheet in sheets:
            ref = _a1(rest, sheet)
            if ref is not None:
                out.append((PURE, ref))
            elif "[" in rest:
                out += self._structured(rest, here, cell)
            elif ":" in rest or "!" in rest:                     # ends given by names
                pieces = [d for p in re.split(r"[:]", rest) if p
                          for d in self._operand(p, sheet, cell, depth)]
                out += _whole_sheets(pieces)
            else:
                out += self._name(rest, sheet, depth)
        return out

    def _name(self, name: str, sheet: str, depth: int) -> list:
        key = name.casefold()
        for scope in (sheet, ""):
            if (scope, key) in self.names:
                break
        else:
            table = self.tables.get(key)
            return [(PURE, Ref(table.sheet, *table.box))] if table else []
        cached = self._name_deps.get((scope, key))
        if cached is None:
            self._name_deps[scope, key] = []                     # a name in itself
            found = self.dependencies(self.names[scope, key], sheet, None, depth + 1)
            # relative addresses in names move with the cell that uses them
            cached = [(s, Ref(r.sheet) if any(r.rel) else r) for s, r in found]
            self._name_deps[scope, key] = cached
        return list(cached)

    def _structured(self, text: str, here: str, cell: Optional[tuple]) -> list:
        """``Table[Column]``, ``Table[[#This Row],[A]:[B]]``, ``[Column]``."""
        name, _, inner = text.partition("[")
        if name:
            table = self.tables.get(name.casefold())
            tables = [table] if table else []
        else:
            tables = [t for t in self.tables.values() if t.sheet == here and (
                cell is None or t.box[0] <= cell[0] <= t.box[2] and t.box[1] <= cell[1] <= t.box[3])]
        inner = inner[:-1]
        items = _ITEM.findall(inner) if "[" in inner else [inner]
        wanted = [self._norm(re.sub(r"'(.)", r"\1", i.lstrip("@"))) for i in items
                  if i.lstrip("@") and not i.startswith("#")]
        out = []
        for t in tables:
            r1, c1, r2, c2 = t.box
            places = [t.columns.index(w) for w in wanted if w in t.columns]
            if not wanted or len(places) != len(wanted):
                places = [0, c2 - c1]
            out.append((PURE, Ref(t.sheet, r1, c1 + min(places), r2, c1 + max(places))))
        return out

    # ── formulas ────────────────────────────────────────────────────────────
    def dependencies(self, formula: str, sheet: str, cell: Optional[tuple] = None,
                     depth: int = 0) -> list:
        """[(state, Ref)] of a formula on ``sheet`` (without the leading "=")."""
        if depth > 20:
            raise Unresolvable("names nested too deeply")
        parser = _Parser(self, _tokens(formula), sheet.casefold(), cell, depth)
        value = parser.expression(0)
        if parser.pos != len(parser.tokens):
            raise Unresolvable("formula syntax")
        return list(dict.fromkeys(value.deps))

    def literal_kind(self, formula: str) -> str:
        """"text" or "num" if the formula is just a literal, else ""."""
        parser = _Parser(self, _tokens(formula), "", None, 0)
        value = parser.expression(0)
        return value.kind if parser.pos == len(parser.tokens) else ""


def _whole_sheets(deps: list) -> list:
    return [(s, r if r is ANYWHERE else Ref(r.sheet)) for s, r in deps]


class _Parser:
    def __init__(self, book: Workbook, tokens: list, sheet: str,
                 cell: Optional[tuple], depth: int):
        self.book, self.tokens, self.sheet = book, tokens, sheet
        self.cell, self.name_depth = cell, depth
        self.pos = 0

    def _peek(self) -> tuple[str, str]:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else ("end", "")

    def expression(self, depth: int, union: bool = False) -> _Value:
        """Everything up to the next separator or closing bracket."""
        if depth > _MAX_DEPTH:
            raise Unresolvable("formula nested too deeply")
        sides, compare = [self._side(depth, union)], []
        while self._peek()[0] == "op" and self._peek()[1] in ("=", "<>", "<", ">", "<=", ">="):
            compare.append(self._peek()[1])
            self.pos += 1
            sides.append(self._side(depth, union))
        if not compare:
            return sides[0]
        if len(sides) == 2:
            for lit, other in (sides, sides[::-1]):
                if lit.kind == "num" or lit.literals == ("",) and compare[0] in ("=", "<>"):
                    return _Value(other.turned(None, None))  # a text is not a number
                if lit.kind in ("text", "array") and compare[0] in ("=", "<>"):
                    return _Value(other.literal())
        return _Value([d for s in sides for d in s.full()])

    def _side(self, depth: int, union: bool) -> _Value:
        """Operands joined by anything but a comparison."""
        parts: list[_Value] = []
        arithmetic = joined = whole = False
        after_operand = False
        while True:
            kind, text = self._peek()
            if kind == "op" and text in ("=", "<>", "<", ">", "<=", ">=") or kind == "end":
                break
            if kind == "punct" and text in (")", "}", ";") or \
                    kind == "punct" and text == "," and not union:
                break
            self.pos += 1
            if kind == "op":
                if text == "&":
                    joined = True
                else:
                    arithmetic = True
                after_operand = False
            elif (kind, text) == ("punct", ","):
                after_operand = False                             # union of ranges
            else:
                if kind in ("name", "func") and text.startswith(":"):
                    if not after_operand:
                        raise Unresolvable("formula syntax")
                    whole = True                                  # INDEX(...):B5
                    text = text[1:]
                if kind == "func" and ":" in text:
                    whole = True                                  # A1:INDEX(...)
                    prefix, _, text = text.rpartition(":")
                    parts.append(_Value(self.book._operand(
                        prefix, self.sheet, self.cell, self.name_depth)))
                parts.append(self._operand(kind, text, depth))
                after_operand = True
        if not parts:
            return _Value([], "num")                              # omitted argument
        if whole:
            parts = [_Value(_whole_sheets(p.deps)) for p in parts]
        if arithmetic:
            if len(parts) == 1 and parts[0].kind == "num":
                return _Value([], "num")                          # -5, 5%
            return _Value([d for p in parts for d in p.full()])
        if joined:
            return _Value([d for p in parts for d in p.derived()])
        if len(parts) == 1:
            return parts[0]
        return _Value([d for p in parts for d in p.deps])         # union, intersection

    def _operand(self, kind: str, text: str, depth: int) -> _Value:
        if kind == "text":
            return _Value([], "text", (text[1:-1].replace('""', '"'),))
        if kind in ("num", "error"):
            return _Value([], "num", (text,))
        if kind == "name":
            if text.upper() in ("TRUE", "FALSE"):
                return _Value([], "num", (text.upper(),))
            return _Value(self.book._operand(text.lstrip("@"), self.sheet, self.cell,
                                             self.name_depth))
        if kind == "func":
            return self._function(text, self._arguments(depth))
        if text == "(":
            value = self.expression(depth + 1, union=True)
            self._close(")")
            return value
        if text == "{":
            texts = []
            while self._peek() != ("punct", "}"):
                k, t = self._peek()
                if k == "end":
                    raise Unresolvable("formula syntax")
                if k == "text":
                    texts.append(t[1:-1].replace('""', '"'))
                self.pos += 1
            self.pos += 1
            return _Value([], "array", tuple(texts))
        raise Unresolvable("formula syntax")

    def _close(self, bracket: str) -> None:
        if self._peek() != ("punct", bracket):
            raise Unresolvable("formula syntax")
        self.pos += 1

    def _arguments(self, depth: int) -> list[_Value]:
        if self._peek() == ("punct", ")"):
            self.pos += 1
            return []
        args = [self.expression(depth + 1)]
        while self._peek() == ("punct", ","):
            self.pos += 1
            args.append(self.expression(depth + 1))
        self._close(")")
        return args

    def _function(self, name: str, args: list[_Value]) -> _Value:
        name = re.sub(r"^@?(?:_xlfn\.|_xlws\.|_xludf\.)*", "", name, flags=re.IGNORECASE).upper()

        def use(rule) -> _Value:
            return _Value([d for i, a in enumerate(args) for d in rule(i, a)])

        if name in _IGNORE:
            return use(lambda i, a: a.ignored())
        if name in _SHOW:
            return use(lambda i, a: a.deps)
        if name in _MAKE_TEXT:
            return use(lambda i, a: a.derived())
        if name == "TEXT":
            return use(lambda i, a: a.derived() if i == 0 else a.full())
        if name in ("IF", "CHOOSE", "HYPERLINK"):
            return use(lambda i, a: a.deps if i else a.full())
        if name == "IFS":
            return use(lambda i, a: a.deps if i % 2 else a.full())
        if name in ("INDEX", "FILTER"):
            return use(lambda i, a: a.full() if i else a.deps)
        if name == "XLOOKUP":
            return use(lambda i, a: a.deps if i in (2, 3) else a.full())
        if name == "OFFSET":
            return use(lambda i, a: a.full() if i else _whole_sheets(a.deps))
        if name == "INDIRECT":
            return _Value([(PURE, ANYWHERE)] + use(lambda i, a: a.full()).deps)
        if name in _CRITERIA:
            return self._criteria(args, _CRITERIA[name])
        if name == "MATCH" and len(args) == 3 and args[0].kind == "text" \
                and args[2].kind == "num" and args[2].literals in (("0",), ("FALSE",)):
            return _Value(args[1].literal())
        if name == "VLOOKUP" and len(args) in (3, 4):
            found = self._vlookup(args)
            if found is not None:
                return found
        return use(lambda i, a: a.full())

    @staticmethod
    def _criteria(args: list[_Value], first: int) -> _Value:
        deps = []
        for i, a in enumerate(args):
            if i >= first and (i - first) % 2 == 0 and i + 1 < len(args) \
                    and not (first == 0 and i == 2 and len(args) == 3):
                how = _criterion(args[i + 1])
                deps += {"literal": a.literal, "number": a.ignored, "full": a.full}[how]()
            elif i >= first and (i - first) % 2 == 1:
                deps += a.full()                       # the criterion itself
            else:
                deps += a.ignored()                    # cells to add up
        return _Value(deps)

    @staticmethod
    def _vlookup(args: list[_Value]) -> Optional[_Value]:
        """Only the key column decides; column N is shown."""
        table, column = args[1].deps, args[2]
        if len(table) != 1 or table[0][0] != PURE or table[0][1] is ANYWHERE \
                or column.kind != "num" or not column.literals:
            return None
        ref, n = table[0][1], column.literals[0]
        if not n.isdigit() or not 1 <= int(n) <= ref.c2 - ref.c1 + 1:
            return None
        left, keep = ref.c1, ref.rel

        def col(k: int) -> Ref:
            return replace(ref, c1=left + k, c2=left + k, rel=(keep[0], keep[1], keep[2], keep[1]))

        return _Value(args[0].full() + [(FULL, col(0)), (PURE, col(int(n) - 1))]
                      + [d for a in args[3:] for d in a.full()])


# ── following the states through cells ──────────────────────────────────────
class Region:
    """A set of cells of one sheet given as rectangles."""

    def __init__(self) -> None:
        # (c1, c2) -> sorted, disjoint row intervals
        self._rows: dict[tuple[int, int], list[list[int]]] = defaultdict(list)

    def add(self, r1: int, c1: int, r2: int, c2: int) -> list[tuple[int, int]]:
        """Add a rectangle; returns the row intervals that are new."""
        spans = self._rows[c1, c2]
        i = bisect_left(spans, r1, key=lambda s: s[1] + 1)
        new, row, j = [], r1, i
        while j < len(spans) and spans[j][0] <= r2 + 1:
            if row < spans[j][0]:
                new.append((row, min(r2, spans[j][0] - 1)))
            row = max(row, spans[j][1] + 1)
            j += 1
        if row <= r2:
            new.append((row, r2))
        if new:
            low = min(r1, spans[i][0]) if j > i else r1
            high = max(r2, spans[j - 1][1]) if j > i else r2
            spans[i:j] = [[low, high]]
        return new

    def __contains__(self, cell: tuple[int, int]) -> bool:
        row, col = cell
        for (c1, c2), spans in self._rows.items():
            if c1 <= col <= c2:
                i = bisect_right(spans, row, key=lambda s: s[0]) - 1
                if i >= 0 and spans[i][1] >= row:
                    return True
        return False


_ROW_OF_CELL = re.compile(r"(?<![\w$.])(\$?[A-Za-z]{1,3})(\d{1,7})(?![\w(.!])")
_QUOTED = re.compile(r"'[^']*'")
_MAX_CACHE = 20_000


class Tracker:
    """Collects formulas, then tells which cells must keep their text."""

    def __init__(self, book: Workbook):
        self.book = book
        self.full: dict[str, Region] = defaultdict(Region)
        self._literal: dict[str, Region] = defaultdict(Region)
        self._todo: list[tuple[str, Ref]] = []
        # cells that show texts of other cells: sheet -> column -> {row: deps}
        self._shown: dict[str, dict[int, dict[int, list]]] = \
            defaultdict(lambda: defaultdict(dict))
        self._cache: dict[tuple, tuple] = {}
        self._arrays: dict[str, list[tuple[tuple, list]]] = defaultdict(list)

    def protect(self, sheet: str, box: tuple) -> None:
        self._todo.append((FULL, Ref(sheet.casefold(), *box)))

    def cell(self, sheet: str, row: int, col: int, formula: str) -> None:
        origin, deps = self._filled_down(sheet, row, col, formula)
        if not deps:
            return
        box, shown = (row, col, row, col), []
        for state, ref in deps:
            ref = ref.at(origin, box)
            if state in (FULL, LIT):
                self._need(state, ref)
            else:
                shown.append((state, ref))
        if shown:
            self._shown[sheet.casefold()][col][row] = shown

    def _filled_down(self, sheet: str, row: int, col: int, formula: str) -> tuple:
        """(cell, dependencies) of the first formula of the column that is the
        same up to its row: large tables repeat one formula in every row."""
        if "[" in formula:                       # table columns may look like cells
            return (row, col), self.book.dependencies(formula, sheet, (row, col))
        key = (sheet, col, _ROW_OF_CELL.sub(lambda m: f"{m[1]}{int(m[2]) - row:+}", formula),
               tuple(_QUOTED.findall(formula)))
        found = self._cache.get(key)
        if found is None:
            found = (row, col), self.book.dependencies(formula, sheet, (row, col))
            if len(self._cache) < _MAX_CACHE:
                self._cache[key] = found
        return found

    def fill(self, sheet: str, origin: tuple, cells: Iterable[tuple], formula: str) -> None:
        """A formula written for ``origin`` that also stands in ``cells``."""
        deps = self.book.dependencies(formula, sheet, origin)
        if not deps:
            return
        sheet = sheet.casefold()
        cells = list(cells)
        box = (min(r for r, _ in cells), min(c for _, c in cells),
               max(r for r, _ in cells), max(c for _, c in cells))
        shown = []
        for state, ref in deps:
            if state in (FULL, LIT):
                self._need(state, ref.at(origin, box))
            else:
                shown.append((state, ref))
        if shown:
            for r, c in cells:
                self._shown[sheet][c][r] = [(s, ref.at(origin, (r, c, r, c)))
                                            for s, ref in shown]

    def array(self, sheet: str, box: tuple, formula: str) -> None:
        shown = []
        for state, ref in self.book.dependencies(formula, sheet, box[:2]):
            ref = replace(ref, rel=(False,) * 4) if ref is not ANYWHERE else ref
            if state in (FULL, LIT):
                self._need(state, ref)
            else:
                shown.append((state, ref))
        if shown:
            self._arrays[sheet.casefold()].append((box, shown))

    def condition(self, sheet: str, boxes: list[tuple], formula: str,
                  strict: bool = True) -> None:
        """A rule for the cells ``boxes``, written for the first of them.

        ``strict=False``: the rule does not change a result by itself (a list
        of allowed values), so an address it computes is not a reason to
        refuse the document."""
        # programs disagree on "the first cell" of a rule with several areas
        origins = {(min(b[0] for b in boxes), min(b[1] for b in boxes)), boxes[0][:2]}
        for state, ref in self.book.dependencies(formula, sheet, boxes[0][:2]):
            state = FULL if state in (PURE, DERIVED) else state
            if ref is ANYWHERE and not strict:
                continue
            for box in boxes:
                for origin in origins:
                    self._need(state, ref.at(origin, box))

    def _need(self, state: str, ref: Ref) -> None:
        if ref is ANYWHERE:
            if state == FULL:
                raise Unresolvable("INDIRECT")
            return                                   # literals are kept everywhere
        self._todo.append((state, ref))

    def finish(self) -> dict[str, Region]:
        """{sheet name in lower case: cells whose texts must be kept}."""
        rows = {s: {c: sorted(cells) for c, cells in cols.items()}
                for s, cols in self._shown.items()}
        while self._todo:
            state, ref = self._todo.pop()
            region = (self.full if state == FULL else self._literal)[ref.sheet]
            fresh = region.add(ref.r1, ref.c1, ref.r2, ref.c2)
            if not fresh:
                continue
            for col, numbers in rows.get(ref.sheet, {}).items():
                if not ref.c1 <= col <= ref.c2:
                    continue
                for low, high in fresh:
                    for r in numbers[bisect_left(numbers, low):bisect_right(numbers, high)]:
                        self._follow(state, self._shown[ref.sheet][col][r])
            for box, deps in self._arrays.get(ref.sheet, ()):
                if ref.c1 <= box[3] and box[1] <= ref.c2 and \
                        any(low <= box[2] and box[0] <= high for low, high in fresh):
                    self._follow(state, deps)
        return self.full

    def _follow(self, state: str, deps: list) -> None:
        for how, ref in deps:
            self._need(LIT if state == LIT and how == PURE else FULL, ref)
