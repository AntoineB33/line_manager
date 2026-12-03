"""Timed rules: the element rules of requirement.md that look along the line.

OmniApp's default rules (docs/scheduler/default_scheduler_rules.md) are written with
constructs that rules.py's language does not have: a rule reads its own kind further on
(a 20s break 20 minutes after the last one), so its kinds depend on each other in a cycle
that RuleSet refuses, and its right side searches for a position. They are read here and
evaluated by a sweep along the line, separately from solver.py.

Kinds are written "in quotes" (any text) or as a plain word. Positions are in seconds; a
duration is a number with a unit (20s, 5min, 1h, 1d) or a bare number of seconds.

Left side (a boolean expression met at positions p):
    "K" 100%, "K" >= 50%, "K", not E, E & E, E or E, (E)      as rules.py (Atom, Not, And, Or)
    (E, duration >= 15min)   the maximal continuous intervals of E as long as that (>=, >, <=, <, =)
    no (E) in (r, r + 1h) [excluding self-placed]
    (E) in [l - 5min, l)     window predicates: E present (at least one point of it in the
                             window) or absent; the window is relative to l, r or now. They
                             are conjuncts of the whole left side: the rest of it (its base)
                             gives the maximal intervals i = [l, r) where it is met, and the
                             windows are read for each i.
Right side:
    "K" 100% at p on [now, +∞)                     a placement (at a position, or on an
    "K" 100% on [l - 1h, l) ∩ [now, +∞)            interval), clipped to domains
    ... where non-contradicting user edits          only on the points where no user edit
                                                    is contradicted (directly or through
                                                    the rules: the placement's consequences)
    first t >= max(r + 20min, now) where C and C: P
        the leftmost t at or after the bound where every condition holds, then P with t;
        nothing when there is none. A condition is "E at t" or "non-contradicting user
        edits for [t, t + 20s)": every kind the rule places, put on that interval, makes no
        user edit false and keeps its declared duration (an exact or minimum length of each
        of its maximal intervals).
    let t = first x >= ... where ...; if E at t then P else P
        l(E, t) / r(E, t): the edges of the maximal interval of E containing t.
    if E at t then P else P          a test at a variable already bound (nests: else if ...)
    let t' = max(l(E, t), now); P    a variable bound to a position written, then P with it
    nothing                          places nothing (a branch that cancels)
    The test "(E, duration > 5min) at t" holds where the maximal interval of E containing t
    is longer than 5min.

Evaluation (`evaluate`): the rules with a window or a search ("scheduling" rules) are
decided one instance (a maximal interval i of their base) at a time, by increasing
decision time (the end of i's windows, or r); each decides on the line as the instances
before it left it, and what it places stays: what is decided is never revisited. The
other rules are a closure, applied until nothing changes after each decision. An
instance whose decision time is before the chip fell due in the frozen past: only the
last instance of its rule before the chip is still owed (and the bound "max(..., now)"
puts it at the chip); the earlier ones are history.

Element types (`parse_document`): "K": exact duration = 20s / minimum duration = 15min,
and "K": generated script may place only via rule (R4) / via rules (R4, R5) / may never
place. A rule that places a restricted kind without being designated is refused.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from fractions import Fraction

from intervals import EPS, INF, Interval, IntervalSet, Pos
from intervals import _fmt as _pfmt
from region import Region
from rules import And, Atom, Not, Or, RuleError, _fmt

UNITS = {"s": 1, "min": 60, "h": 3600, "d": 86400}
_NUM = r"\d+(?:/\d+|\.\d+)?"
_TOKEN = re.compile(r'\s*("[^"]*"|\+∞|-∞|∞|\+inf\b|-inf\b|→|->|↔|>=|<=|≥|≤|∩|ε|' + _NUM + r'\s*%|' + _NUM +
                    r"(?:s|min|h|d)?(?![A-Za-z0-9_])|[A-Za-z_][A-Za-z0-9_']*(?:-[A-Za-z][A-Za-z0-9_']*)*|[()\[\],;:&|+\-=<>!])")
KEYWORDS = {"no", "not", "and", "or", "in", "at", "on", "of", "if", "then", "else", "let", "first", "where", "for",
            "duration", "max", "excluding", "self-placed", "non-contradicting", "user", "edits", "mode", "nothing"}
ANCHORS = ("p", "l", "r", "now")
_OPS = {">=": ">=", "<=": "<=", ">": ">", "<": "<", "=": "=", "≥": ">=", "≤": "<="}
_CMP = {">=": lambda a, b: a >= b, "<=": lambda a, b: a <= b, ">": lambda a, b: a > b, "<": lambda a, b: a < b,
        "=": lambda a, b: a == b}
STEPS = 100000  # the most steps of a search or a sweep before it is refused


class TimedError(RuleError):
    pass


def tokens(text: str) -> list[str]:
    out, i, text = [], 0, text.strip()
    while i < len(text):
        m = _TOKEN.match(text, i)
        if not m:
            raise TimedError(f"unexpected {text[i:].strip()[:12]!r}")
        out.append(m.group(1))
        i = m.end()
        while i < len(text) and text[i].isspace():
            i += 1
    return out


def duration(tok: str) -> Fraction:
    m = re.fullmatch(rf"({_NUM})(s|min|h|d)?", tok)
    if not m:
        raise TimedError(f"a duration is expected, not {tok!r}")
    return Fraction(m.group(1)) * UNITS[m.group(2) or "s"]


def show_duration(d: Fraction) -> str:
    for u in ("d", "h", "min"):
        if d and (d / UNITS[u]).denominator == 1:
            return f"{_fmt(d / UNITS[u])}{u}"
    return f"{_fmt(d)}s"


def show_kind(k: str) -> str:
    return f'"{k}"'


# ---------------------------------------------------------------- left sides


@dataclass(frozen=True)
class Dur:
    """(f, duration op d): the maximal intervals of f as long as that."""
    f: object
    op: str
    d: Fraction

    def kinds(self) -> list[str]:
        return self.f.kinds()

    def region(self, vals, universe, empty):
        got = self.f.region(vals, universe, empty).on(-INF, INF)
        return Region.of(IntervalSet(iv for iv in got.intervals if _CMP[self.op](iv.length, self.d)))


@dataclass(frozen=True)
class Window:
    """(f) in [lo, hi) (present) or no (f) in [lo, hi) (absent)."""
    f: object
    lo: object
    hi: object
    lo_closed: bool
    hi_closed: bool
    present: bool
    exclude_self: bool = False
    every: bool = False  # "E on I" (formal): E at every position of I

    def kinds(self) -> list[str]:
        return self.f.kinds()


@dataclass(frozen=True)
class EndOf:
    """end of E (formal): the right bound of each maximal interval of E."""
    f: object

    def kinds(self) -> list[str]:
        return self.f.kinds()

    def region(self, vals, universe, empty):
        got = self.f.region(vals, universe, empty).on(-INF, INF)
        return Region.of(IntervalSet(Interval.point(iv.hi) for iv in got.intervals if type(iv.hi) is Pos))


@dataclass(frozen=True)
class MinusInf:
    """-∞ (formal): met only at p = -∞, the left end of the line (no position of it)."""

    def kinds(self) -> list[str]:
        return []

    def region(self, vals, universe, empty):
        return empty


def show(f, inner=False) -> str:
    if isinstance(f, Atom):
        k = show_kind(f.kind)
        if f.op == "present":
            return k
        return f"{k} {_fmt(f.value)}%" if f.op == "=" else f"{k} {f.op} {_fmt(f.value)}%"
    if isinstance(f, Not):
        return "not " + show(f.f, True)
    if isinstance(f, Dur):
        return f"({show(f.f)}, duration {f.op} {show_duration(f.d)})"
    if isinstance(f, EndOf):
        return "end of " + (show(f.f) if isinstance(f.f, Dur) else f"({show(f.f)})")
    if isinstance(f, MinusInf):
        return "-∞"
    if isinstance(f, Window):
        inner = show(f.f) if isinstance(f.f, Dur) else f"({show(f.f)})"
        s = ("" if f.present else "no ") + f"{inner} {'on' if f.every else 'in'} {show_interval(f.lo, f.hi, f.lo_closed, f.hi_closed)}"
        return s + (" [excluding self-placed]" if f.exclude_self else "")
    if isinstance(f, (And, Or)):
        if not f.parts:
            return "true" if isinstance(f, And) else "false"
        s = (" & " if isinstance(f, And) else " or ").join(show(p, True) for p in f.parts)
        return f"({s})" if inner and len(f.parts) > 1 else s
    raise TypeError(f)


# ---------------------------------------------------------------- positions written


@dataclass(frozen=True)
class Ref:
    """name + off + eps ε: an anchor (p, l, r, now), a bound variable, or ±∞ (name "+inf"/"-inf")."""
    name: str
    off: Fraction = Fraction(0)
    eps: int = 0


@dataclass(frozen=True)
class Edge:
    """l(f, at) or r(f, at), + off + eps ε (at: a position written)."""
    side: str
    f: object
    at: object
    off: Fraction = Fraction(0)
    eps: int = 0


@dataclass(frozen=True)
class Max:
    parts: tuple


@dataclass(frozen=True)
class IfPos:
    """(if C then a else b) (formal): a position chosen by a condition."""
    cond: object
    a: object
    b: object


@dataclass(frozen=True)
class FirstPos:
    """first x >= bound for R where C (formal): the smallest position x >= bound (and right of the chip) where C is
    met and R can be chosen; +∞ if there is none."""
    var: str
    bound: object
    rhs: object
    cond: object = None


def _show_off(off: Fraction, eps: int) -> str:
    s = f" {'+' if off > 0 else '-'} {show_duration(abs(off))}" if off else ""
    if eps:
        s += f" {'+' if eps > 0 else '-'} " + ("ε" if abs(eps) == 1 else f"{abs(eps)}ε")
    return s


def show_pos(a) -> str:
    if isinstance(a, Max):
        return "max(" + ", ".join(map(show_pos, a.parts)) + ")"
    if isinstance(a, IfPos):
        return f"(if {show_cond(a.cond)} then {show_pos(a.a)} else {show_pos(a.b)})"
    if isinstance(a, FirstPos):
        return f"first {a.var} >= {show_pos(a.bound)} for {a.rhs}" + (f" where {show_cond(a.cond)}" if a.cond is not None else "")
    if isinstance(a, Ref) and a.name in ("+inf", "-inf"):
        return "+∞" if a.name == "+inf" else "-∞"
    base = a.name if isinstance(a, Ref) else f"{a.side}({show(a.f)}, {show_pos(a.at)})"
    return base + _show_off(a.off, a.eps)


# ---------------------------------------------------------------- conditions (formal): E at x, not, and, or


@dataclass(frozen=True)
class CAt:
    f: object
    at: object


@dataclass(frozen=True)
class CNot:
    c: object


@dataclass(frozen=True)
class CAnd:
    parts: tuple


@dataclass(frozen=True)
class COr:
    parts: tuple


def show_cond(c, inner=False) -> str:
    if isinstance(c, CAt):
        return f"{show(c.f, True)} at {show_pos(c.at)}"
    if isinstance(c, CNot):
        return "not " + show_cond(c.c, True)
    s = (" and " if isinstance(c, CAnd) else " or ").join(show_cond(p, True) for p in c.parts)
    return f"({s})" if inner else s


def cond_refs(c) -> set:
    if isinstance(c, CAt):
        return refs(c.at)
    if isinstance(c, CNot):
        return cond_refs(c.c)
    return set().union(*(cond_refs(p) for p in c.parts))


def show_interval(lo, hi, lc, hc) -> str:
    return f"{'[' if lc else '('}{show_pos(lo)}, {show_pos(hi)}{']' if hc else ')'}"


def refs(a) -> set:
    if isinstance(a, Max):
        return set().union(*(refs(p) for p in a.parts))
    if isinstance(a, IfPos):
        return cond_refs(a.cond) | refs(a.a) | refs(a.b)
    if isinstance(a, FirstPos):
        return refs(a.bound)  # (its own variable is bound inside it)
    return {a.name} if isinstance(a, Ref) else refs(a.at)


# ---------------------------------------------------------------- right sides


@dataclass(frozen=True)
class Span:
    """An interval written: lo, hi (positions written) and its closed ends."""
    lo: object
    hi: object
    lc: bool
    hc: bool

    def __str__(self) -> str:
        return show_interval(self.lo, self.hi, self.lc, self.hc)


@dataclass(frozen=True)
class Place:
    """K v% at a / on span, ∩ domains."""
    kind: str
    value: Fraction
    at: object  # a position written, or None
    on: Span | None
    domains: tuple = ()
    start: bool = False  # "K from x" (formal): K at x and no K at x - ε

    def __str__(self) -> str:
        s = f"{show_kind(self.kind)} {_fmt(self.value)}%"
        word = "from" if self.start else "at"
        s += f" {word} {show_pos(self.at)}" + (" on " if self.domains else "") if self.at is not None else f" on {self.on}" + (" ∩ " if self.domains else "")
        return s + " ∩ ".join(map(str, self.domains))


@dataclass(frozen=True)
class Places:
    items: tuple
    clip: bool = False  # where non-contradicting user edits
    possible: bool = False  # written "where possible" (formal): also nothing at or left of the chip

    def __str__(self) -> str:
        if self.possible:
            return " & ".join(map(str, self.items)) + " where possible"
        return " & ".join(map(str, self.items)) + (" where non-contradicting user edits" if self.clip else "")


@dataclass(frozen=True)
class RAnd:
    """A and B on a right side (formal), when one of them is not a plain placement."""
    parts: tuple

    def __str__(self) -> str:
        return " and ".join(_rparen(p) for p in self.parts)


@dataclass(frozen=True)
class ROr:
    """A or B on a right side (formal): where none holds, the leftmost operand that can be chosen."""
    parts: tuple

    def __str__(self) -> str:
        return " or ".join(_rparen(p) for p in self.parts)


def _rparen(p) -> str:
    return f"({p})" if isinstance(p, (RAnd, ROr)) or isinstance(p, Places) and len(p.items) > 1 else str(p)


@dataclass(frozen=True)
class IfC:
    """if C then A else B (formal), C a condition."""
    cond: object
    then: object
    other: object

    def __str__(self) -> str:
        return f"if {show_cond(self.cond)} then {self.then} else {self.other}"


@dataclass(frozen=True)
class At:
    f: object
    var: str

    def __str__(self) -> str:
        return f"{show(self.f)} at {self.var}"


@dataclass(frozen=True)
class Free:
    span: Span

    def __str__(self) -> str:
        return f"non-contradicting user edits for {self.span}"


@dataclass(frozen=True)
class First:
    var: str
    bound: object
    conds: tuple
    body: object = None

    def __str__(self) -> str:
        s = f"first {self.var} >= {show_pos(self.bound)} where " + " and ".join(map(str, self.conds))
        return s + (f": {self.body}" if self.body is not None else "")


@dataclass(frozen=True)
class Let:
    var: str
    first: First
    test: object
    then: object
    other: object

    def __str__(self) -> str:
        return f"let {self.var} = {self.first}; if {show(self.test)} at {self.var} then {self.then} else {self.other}"


@dataclass(frozen=True)
class If:
    """if test at var then P else P, var bound before."""
    var: str
    test: object
    then: object
    other: object

    def __str__(self) -> str:
        return f"if {show(self.test)} at {self.var} then {self.then} else {self.other}"


@dataclass(frozen=True)
class Bind:
    """let var = a position written; body."""
    var: str
    at: object
    body: object

    def __str__(self) -> str:
        return f"let {self.var} = {show_pos(self.at)}; {self.body}"


@dataclass(frozen=True)
class Nothing:
    """Places nothing."""

    def __str__(self) -> str:
        return "nothing"


def placed_kinds(node) -> list[tuple[str, Fraction]]:
    if isinstance(node, Places):
        return [(p.kind, p.value) for p in node.items]
    if isinstance(node, First):
        return placed_kinds(node.body) if node.body is not None else []
    if isinstance(node, (Let, If, IfC)):
        return list(dict.fromkeys(placed_kinds(node.then) + placed_kinds(node.other)))
    if isinstance(node, Bind):
        return placed_kinds(node.body)
    if isinstance(node, (RAnd, ROr)):
        return list(dict.fromkeys(k for p in node.parts for k in placed_kinds(p)))
    return []


def _closure_rhs(node) -> bool:
    """A right side the closure applies: placements, "and" and "or" of them."""
    if isinstance(node, (Places, Nothing)):
        return True
    return isinstance(node, (RAnd, ROr)) and all(_closure_rhs(p) for p in node.parts)


@dataclass(frozen=True)
class TimedRule:
    label: str
    base: object  # the left side without its windows
    windows: tuple
    rhs: object
    text: str = ""

    @property
    def scheduling(self) -> bool:
        return bool(self.windows) or not _closure_rhs(self.rhs)

    def places(self) -> list[tuple[str, Fraction]]:
        return [kv for kv in dict.fromkeys(placed_kinds(self.rhs)) if kv[1] > 0]

    def __str__(self) -> str:
        left = And(tuple(([self.base] if not (isinstance(self.base, And) and not self.base.parts) else []) + list(self.windows)))
        return (f"({self.label}) " if self.label else "") + show(left if len(left.parts) != 1 else left.parts[0]) + f" → {self.rhs}"


# ---------------------------------------------------------------- parsing


class _Parser:
    def __init__(self, text: str) -> None:
        self.t, self.i = tokens(text), 0

    def peek(self, n=0):
        return self.t[self.i + n] if self.i + n < len(self.t) else None

    def next(self):
        tok = self.peek()
        if tok is None:
            raise TimedError("the rule ends too early")
        self.i += 1
        return tok

    def expect(self, *toks):
        tok = self.next()
        if tok not in toks:
            raise TimedError(f"{' or '.join(map(repr, toks))} expected, not {tok!r}")
        return tok

    def words(self, *ws):
        for w in ws:
            self.expect(w)

    # left sides
    def expr(self):
        parts = [self.conj()]
        while self.peek() in ("or", "|"):
            self.next()
            parts.append(self.conj())
        return parts[0] if len(parts) == 1 else Or(tuple(parts))

    def conj(self):
        parts = [self.unary()]
        while self.peek() in ("&", "and") and self.peek(1) != "non-contradicting":
            self.next()
            parts.append(self.unary())
        return parts[0] if len(parts) == 1 else And(tuple(parts))

    def unary(self):
        tok = self.peek()
        if tok in ("not", "no", "!"):
            self.next()
            f = self.unary()
            if isinstance(f, Window):
                return Window(f.f, f.lo, f.hi, f.lo_closed, f.hi_closed, not f.present, f.exclude_self)
            return Not(f)
        if tok == "(":
            self.next()
            f = self.expr()
            if self.peek() == ",":
                self.next()
                self.expect("duration")
                op = _OPS.get(self.next())
                if op is None:
                    raise TimedError("a comparison is expected after 'duration'")
                f = Dur(f, op, duration(self.next()))
            self.expect(")")
            if self.peek() == "in":
                self.next()
                lo, hi, lc, hc = self.span_parts()
                excl = False
                if self.peek() == "[" and self.peek(1) == "excluding":
                    self.words("[", "excluding", "self-placed", "]")
                    excl = True
                if "p" in refs(lo) | refs(hi):
                    raise TimedError("a window is relative to l, r or now, not p")
                return Window(f, lo, hi, lc, hc, True, excl)
            return f
        kind = self.kind()
        op = "present"
        if self.peek() in _OPS:
            op = _OPS[self.next()]
        if self.peek() is not None and self.peek().endswith("%"):
            v = _percent(self.next())
            return Atom(kind, "=" if op == "present" else op, v)
        if op != "present":
            raise TimedError(f"{kind} {op} needs a percentage")
        return Atom(kind)

    def kind(self) -> str:
        tok = self.next()
        if tok.startswith('"'):
            k = tok[1:-1].strip()
            if not k:
                raise TimedError("an empty kind")
            return k
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", tok) or tok in KEYWORDS:
            raise TimedError(f"a kind is expected, not {tok!r}")
        return tok

    # positions
    def pos(self):
        tok = self.next()
        if tok in ("+∞", "∞", "+inf"):
            return Ref("+inf")
        if tok in ("-∞", "-inf"):
            return Ref("-inf")
        if tok == "max":
            self.expect("(")
            parts = [self.pos()]
            while self.peek() == ",":
                self.next()
                parts.append(self.pos())
            self.expect(")")
            return Max(tuple(parts)) if len(parts) > 1 else parts[0]
        if tok in ("l", "r") and self.peek() == "(":
            self.next()
            f = self.expr()
            self.expect(",")
            var = self.name()
            self.expect(")")
            return Edge(tok, f, Ref(var), self.offset())
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_']*", tok) or tok in KEYWORDS:
            raise TimedError(f"a position is expected, not {tok!r}")
        return Ref(tok, self.offset())

    def offset(self) -> Fraction:
        off = Fraction(0)
        while self.peek() in ("+", "-") and self.peek(1) is not None and re.fullmatch(rf"{_NUM}(?:s|min|h|d)?", self.peek(1)):
            sign = 1 if self.next() == "+" else -1
            off += sign * duration(self.next())
        return off

    def name(self) -> str:
        tok = self.next()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_']*", tok) or tok in KEYWORDS or tok in ANCHORS:
            raise TimedError(f"a variable is expected, not {tok!r}")
        return tok

    def span_parts(self):
        lc = self.expect("[", "(") == "["
        lo = self.pos()
        self.expect(",")
        hi = self.pos()
        hc = self.expect("]", ")") == "]"
        return lo, hi, lc, hc

    def span(self) -> Span:
        return Span(*self.span_parts())

    # right sides
    def rhs(self):
        if self.peek() == "nothing":
            self.next()
            return Nothing()
        if self.peek() == "if":
            self.next()
            test = self.expr()
            self.expect("at")
            var = self.name()
            self.expect("then")
            then = self.rhs()
            self.expect("else")
            return If(var, test, then, self.rhs())
        if self.peek() == "let":
            self.next()
            var = self.name()
            self.expect("=")
            if self.peek() != "first":
                at = self.pos()
                self.expect(";")
                return Bind(var, at, self.rhs())
            first = self.first(var, body=False)
            self.expect(";")
            self.expect("if")
            test = self.expr()
            self.expect("at")
            if self.name() != var:
                raise TimedError(f"the test is read at {var}")
            self.expect("then")
            then = self.rhs()
            self.expect("else")
            return Let(var, first, test, then, self.rhs())
        if self.peek() == "first":
            return self.first(None, body=True)
        items = [self.place()]
        while self.peek() in ("&", "and"):
            self.next()
            items.append(self.place())
        clip = False
        if self.peek() == "where":
            self.words("where", "non-contradicting", "user", "edits")
            clip = True
        return Places(tuple(items), clip)

    def first(self, bound_to, body: bool) -> First:
        self.expect("first")
        var = self.name()
        self.expect(">=", "≥")
        bound = self.pos()
        self.expect("where")
        conds = [self.cond(var)]
        while self.peek() == "and":
            self.next()
            conds.append(self.cond(var))
        rest = None
        if body:
            self.expect(":")
            rest = self.rhs()
        return First(var, bound, tuple(conds), rest)

    def cond(self, var):
        if self.peek() == "non-contradicting":
            self.words("non-contradicting", "user", "edits", "for")
            s = self.span()
            if var not in refs(s.lo) | refs(s.hi):
                raise TimedError(f"the interval of the edits is relative to {var}")
            return Free(s)
        f = self.expr()
        self.expect("at")
        if self.name() != var:
            raise TimedError(f"a condition is read at {var}")
        return At(f, var)

    def place(self) -> Place:
        kind = self.kind()
        value = Fraction(100)
        if self.peek() is not None and self.peek().endswith("%"):
            value = _percent(self.next())
        if value == 0:
            raise TimedError("a timed rule places elements, it does not remove them")
        at, on, domains = None, None, []
        if self.peek() == "at":
            self.next()
            at = self.pos()
        elif self.peek() == "on":
            self.next()
            on = self.span()
        else:
            at = Ref("p")
        while self.peek() in ("on", "∩"):
            self.next()
            d = self.span()
            if "p" in refs(d.lo) | refs(d.hi):
                raise TimedError("a domain is not relative to p")
            domains.append(d)
        return Place(kind, value, at, on, tuple(domains))


def _percent(tok: str) -> Fraction:
    v = Fraction(tok[:-1].strip())
    if not 0 <= v <= 100:
        raise TimedError(f"percentage {_fmt(v)} not in [0, 100]")
    return v


_LABEL = re.compile(r"\s*\(([A-Za-z]+\d+[A-Za-z0-9]*)\)\s*")
_RULE_START = re.compile(r"\(([A-Za-z]+\d+[A-Za-z0-9]*)\)\s")  # (a label then a comma is prose naming rules)


def parse_timed_rule(text: str) -> TimedRule:
    """One rule, "(R4) left → right" (the label is optional)."""
    t = " ".join(text.split())
    label = ""
    m = _LABEL.match(t)
    if m:
        label, t = m.group(1), t[m.end():]
    parts = re.split(r"→|->", t, maxsplit=1)
    if len(parts) != 2:
        raise TimedError(f"a rule has an arrow: {text.strip()!r}")
    p = _Parser(parts[0])
    lhs = p.expr()
    if p.peek() is not None:
        raise TimedError(f"unexpected {p.peek()!r} in the left side")
    conj = lhs.parts if isinstance(lhs, And) else (lhs,)
    windows = tuple(c for c in conj if isinstance(c, Window))
    base = [c for c in conj if not isinstance(c, Window)]
    if _has_window(And(tuple(base))):
        raise TimedError("a window predicate is a conjunct of the whole left side")
    if not base:
        raise TimedError("a rule needs a left side besides its windows")
    q = _Parser(parts[1])
    rhs = q.rhs()
    if q.peek() is not None:
        raise TimedError(f"unexpected {q.peek()!r} in the right side")
    _check_names(rhs, set(ANCHORS))
    return TimedRule(label, base[0] if len(base) == 1 else And(tuple(base)), windows, rhs, text.strip())


def _has_window(f) -> bool:
    if isinstance(f, Window):
        return True
    if isinstance(f, (Not, Dur)):
        return _has_window(f.f)
    if isinstance(f, (And, Or)):
        return any(_has_window(p) for p in f.parts)
    return False


def _check_names(node, known: set) -> None:
    def pos(a, known):
        for n in refs(a):
            if n not in known and n not in ("+inf", "-inf"):
                raise TimedError(f"{n} is not defined there")
    if isinstance(node, Places):
        for p in node.items:
            for a in ([p.at] if p.at is not None else [p.on.lo, p.on.hi]) + [x for d in p.domains for x in (d.lo, d.hi)]:
                pos(a, known)
    elif isinstance(node, First):
        pos(node.bound, known)
        inner = known | {node.var}
        for c in node.conds:
            if isinstance(c, Free):
                pos(c.span.lo, inner), pos(c.span.hi, inner)
        if node.body is not None:
            _check_names(node.body, inner)
    elif isinstance(node, Let):
        _check_names(node.first, known)
        inner = known | {node.var}
        _check_names(node.then, inner)
        _check_names(node.other, inner)
    elif isinstance(node, If):
        pos(Ref(node.var), known)
        _check_names(node.then, known)
        _check_names(node.other, known)
    elif isinstance(node, Bind):
        pos(node.at, known)
        if isinstance(node.at, FirstPos):
            _check_first(node.at, known)
        _check_names(node.body, known | {node.var})
    elif isinstance(node, IfC):
        _check_cond(node.cond, known)
        _check_names(node.then, known)
        _check_names(node.other, known)
    elif isinstance(node, (RAnd, ROr)):
        for p in node.parts:
            _check_names(p, known)


def _check_cond(c, known) -> None:
    for n in cond_refs(c):
        if n not in known and n not in ("+inf", "-inf"):
            raise TimedError(f"{n} is not defined there")
    for a in _cond_positions(c):
        _check_pos(a, known)


def _cond_positions(c) -> list:
    if isinstance(c, CAt):
        return [c.at]
    if isinstance(c, CNot):
        return _cond_positions(c.c)
    return [a for p in c.parts for a in _cond_positions(p)]


def _check_pos(a, known) -> None:
    if isinstance(a, FirstPos):
        _check_first(a, known)
    elif isinstance(a, IfPos):
        _check_cond(a.cond, known)
        _check_pos(a.a, known)
        _check_pos(a.b, known)
    elif isinstance(a, Max):
        for x in a.parts:
            _check_pos(x, known)
    elif isinstance(a, Edge):
        _check_pos(a.at, known)


def _check_first(f: FirstPos, known) -> None:
    for n in refs(f.bound):
        if n not in known and n not in ("+inf", "-inf"):
            raise TimedError(f"{n} is not defined there")
    _check_pos(f.bound, known)
    inner = known | {f.var}
    if f.cond is not None:
        _check_cond(f.cond, inner)
    _check_names(f.rhs, inner)


@dataclass
class TimedRules:
    rules: list
    durations: dict = field(default_factory=dict)  # kind -> ("exact" | "minimum", seconds)
    restricted: dict = field(default_factory=dict)  # kind -> the labels that may place it
    goals: str = ""  # (formal) the goals line, as written
    start: list = field(default_factory=list)  # (formal) (kind, where, user edit) of the start state
    given: list = field(default_factory=list)  # (formal) (name, kind of thing) the user gives

    def __post_init__(self) -> None:
        labels = [r.label for r in self.rules if r.label]
        if len(set(labels)) != len(labels):
            raise TimedError("two rules have the same label")
        for k, allowed in self.restricted.items():
            for a in allowed:
                if a not in labels:
                    raise TimedError(f"{show_kind(k)} is placed via {a}, which is not a rule")
        for r in self.rules:
            for k, _ in r.places():
                if k in self.restricted and r.label not in self.restricted[k]:
                    raise TimedError(f"({r.label}) places {show_kind(k)}, which " + (
                        "the generated script may never place" if not self.restricted[k] else
                        "only " + ", ".join(f"({a})" for a in self.restricted[k]) + " may place"))
        self.closure = [r for r in self.rules if not r.scheduling]
        self.scheduling = [r for r in self.rules if r.scheduling]


_DURATION = re.compile(r'-?\s*"([^"]+)"\s*:\s*(exact|minimum)\s+duration\s*=\s*(\S+?)\.?\s*$')
_RESTRICTION = re.compile(r'-?\s*"([^"]+)"\s*:\s*generated script may (?:place only via rules? \(([^)]*)\)|never place).*$')


def parse_document(text: str) -> TimedRules:
    """default_scheduler_rules.md: its duration constraints, its placement restrictions and
    its element rules (`rule_texts`)."""
    durations, restricted = _document(text)[1:]
    return TimedRules([parse_timed_rule(t) for _, t in rule_texts(text)], durations, restricted)


def rule_texts(text: str) -> list[tuple[str, str]]:
    """The element rules of the document, (label, text): each "(Rn) ..." until the next
    one, a blank line or a heading. A section whose heading says "(examples)" is not read."""
    return _document(text)[0]


def _document(text: str):
    rules, durations, restricted = [], {}, {}
    section, current = "", None

    def flush():
        nonlocal current
        if current is not None:
            rules.append((_RULE_START.match(current).group(1), current))
            current = None
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("#"):
            flush()
            section = s.lstrip("#").strip().lower()
            continue
        if "(examples)" in section:
            continue
        if not s:
            flush()
            continue
        if section.startswith("duration constraints"):
            m = _DURATION.match(s)
            if not m:
                raise TimedError(f"a duration constraint like '\"K\": exact duration = 20s' is expected, not {s!r}")
            durations[m.group(1)] = (m.group(2), duration(m.group(3)))
        elif section.startswith("placement restrictions"):
            m = _RESTRICTION.match(s)
            if not m:
                raise TimedError(f"a placement restriction is expected, not {s!r}")
            restricted[m.group(1)] = tuple(a.strip() for a in m.group(2).split(",")) if m.group(2) else ()
        elif _RULE_START.match(s):
            flush()
            current = s
        elif current is not None:
            current += " " + s
    flush()
    return rules, durations, restricted


# ---------------------------------------------------------------- the formal syntax (requirements § Formal syntax)


def _normalize(text: str) -> str:
    return text.replace("−", "-")


class _Formal(_Parser):
    """The formal syntax of a set of rules (OmniApp's scheduler_requirements.md § Formal syntax): element types
    between quotation marks, names without them (`names`: name -> formula)."""

    def __init__(self, text: str, names: dict) -> None:
        super().__init__(_normalize(text))
        self.names = names
        self.placing = False  # reading an element expression a right side places: "on I" is its placement

    # left sides
    def unary(self):
        tok = self.peek()
        if tok in ("not", "no"):
            self.next()
            f = self.unary()
            if isinstance(f, Window):
                if not (f.every and f.present):
                    raise TimedError("'no' before a window is read only as 'no E on I'")
                return Window(f.f, f.lo, f.hi, f.lo_closed, f.hi_closed, False, True)
            return Not(f)
        if tok == "end" and self.peek(1) == "of":
            self.words("end", "of")
            return self.postfix(EndOf(self.unary()))
        if tok in ("-∞", "-inf"):
            self.next()
            return MinusInf()
        if tok == "(":
            self.next()
            f = self.expr()
            self.expect(")")
            return self.postfix(f)
        if tok is not None and tok.startswith('"'):
            kind = self.kind()
            op = "present"
            if self.peek() in _OPS and self.peek(1) is not None and self.peek(1).endswith("%"):
                op = _OPS[self.next()]
            if self.peek() is not None and self.peek().endswith("%"):
                return self.postfix(Atom(kind, "=" if op == "present" else op, _percent(self.next())))
            return self.postfix(Atom(kind))
        name = self.next()
        if name not in self.names:
            raise TimedError(f"{name!r} is not a name: an element type is written between quotation marks")
        return self.postfix(self.names[name])

    def postfix(self, f):
        while True:
            if self.peek() == "for" and self.peek(1) in _OPS:
                self.next()
                op = _OPS[self.next()]
                f = Dur(f, op, duration(self.next()))
            elif self.peek() == "on" and self.peek(1) in ("[", "(") and not self.placing:
                self.next()
                lo, hi, lc, hc = self.span_parts()
                return Window(f, lo, hi, lc, hc, True, True, every=True)
            else:
                return f

    def kind(self) -> str:
        tok = self.next()
        if not tok.startswith('"') or not tok[1:-1].strip():
            raise TimedError(f"an element type is expected, not {tok!r}")
        return tok[1:-1].strip()

    # conditions
    def cond(self):
        parts = [self.cand()]
        while self.peek() == "or":
            self.next()
            parts.append(self.cand())
        return parts[0] if len(parts) == 1 else COr(tuple(parts))

    def cand(self):
        parts = [self.cnot()]
        while self.peek() == "and":
            self.next()
            parts.append(self.cnot())
        return parts[0] if len(parts) == 1 else CAnd(tuple(parts))

    def cnot(self):
        if self.peek() == "not":
            self.next()
            return CNot(self.cnot())
        f = self.conj_no_and()
        self.expect("at")
        return CAt(f, self.pos())

    def conj_no_and(self):
        """E in "E at x": an element expression (its "and" written "&" or inside parentheses)."""
        parts = [self.unary()]
        while self.peek() == "&":
            self.next()
            parts.append(self.unary())
        return parts[0] if len(parts) == 1 else And(tuple(parts))

    # positions
    def pos(self):
        tok = self.peek()
        if tok == "(" and self.peek(1) == "if":
            self.next()
            self.next()
            c = self.cond()
            self.expect("then")
            a = self.pos()
            self.expect("else")
            b = self.pos()
            self.expect(")")
            return IfPos(c, a, b)
        if tok == "first":
            self.next()
            var = self.name()
            self.expect(">=", "≥")
            bound = self.pos()
            self.expect("for")
            rhs = self.rhs_and()
            c = None
            if self.peek() == "where":
                self.next()
                c = self.cond()
            return FirstPos(var, bound, rhs, c)
        tok = self.next()
        if tok in ("+∞", "∞", "+inf"):
            return Ref("+inf")
        if tok in ("-∞", "-inf"):
            return Ref("-inf")
        if tok in ("l", "r") and self.peek() == "(":
            self.next()
            f = self.expr()
            self.expect(",")
            at = self.pos()
            self.expect(")")
            off, eps = self.offsets()
            return Edge(tok, f, at, off, eps)
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_']*", tok) or tok in KEYWORDS:
            raise TimedError(f"a position is expected, not {tok!r}")
        off, eps = self.offsets()
        return Ref(tok, off, eps)

    def offsets(self):
        off, eps = Fraction(0), 0
        while self.peek() in ("+", "-") and self.peek(1) is not None and (
                self.peek(1) == "ε" or re.fullmatch(rf"{_NUM}(?:s|min|h|d)?", self.peek(1))):
            sign = 1 if self.next() == "+" else -1
            tok = self.next()
            if tok == "ε":
                eps += sign
            else:
                off += sign * duration(tok)
        return off, eps

    # right sides
    def rhs(self):
        if self.peek() == "nothing":
            self.next()
            return Nothing()
        if self.peek() == "if":
            self.next()
            c = self.cond()
            self.expect("then")
            a = self.rhs()
            self.expect("else")
            return IfC(c, a, self.rhs())
        if self.peek() == "let":
            self.next()
            var = self.name()
            self.expect("=")
            at = self.pos()
            self.expect(";")
            return Bind(var, at, self.rhs())
        out = self.rhs_or()
        if self.peek() == "where":
            self.words("where", "possible")
            if not isinstance(out, Places):
                raise TimedError("'where possible' follows placements")
            out = Places(out.items, True, True)
        return out

    def rhs_or(self):
        parts = [self.rhs_and()]
        while self.peek() == "or":
            self.next()
            parts.append(self.rhs_and())
        return parts[0] if len(parts) == 1 else ROr(tuple(parts))

    def rhs_and(self):
        parts = [self.rhs_atom()]
        while self.peek() in ("and", "&"):
            self.next()
            parts.append(self.rhs_atom())
        return _conjoin(parts)

    def rhs_atom(self):
        if self.peek() == "(":
            self.next()
            r = self.rhs_or()
            self.expect(")")
            return r
        self.placing = True
        try:
            f = self.unary()
        finally:
            self.placing = False
        at, on, start = Ref("p"), None, False
        if self.peek() in ("at", "from"):
            start = self.next() == "from"
            at = self.pos()
        elif self.peek() == "on":
            self.next()
            at, on = None, self.span()
        return _to_rhs(f, at, on, start)


def _conjoin(parts):
    parts = [p for p in parts if not isinstance(p, Nothing)]
    if not parts:
        return Nothing()
    if all(isinstance(p, Places) and not p.clip for p in parts):
        return Places(tuple(i for p in parts for i in p.items))
    return parts[0] if len(parts) == 1 else RAnd(tuple(parts))


def _to_rhs(f, at, on, start):
    """An element expression on a right side: an element without a percentage is 100%, "no E" is E 0% (and not E
    for an expression of elements)."""
    def place(kind, value):
        return Places((Place(kind, value, at, on, (), start),))
    if isinstance(f, Atom):
        if f.op not in ("present", "="):
            raise TimedError(f"a right side places a percentage, not {show(f)}")
        return place(f.kind, Fraction(100) if f.op == "present" else f.value)
    if isinstance(f, Not):
        g = f.f
        if isinstance(g, Atom) and g.op == "present":
            return place(g.kind, Fraction(0))
        if isinstance(g, Or):
            return _conjoin([_to_rhs(Not(p), at, on, start) for p in g.parts])
        if isinstance(g, And):
            return ROr(tuple(_to_rhs(Not(p), at, on, start) for p in g.parts)) if g.parts else Nothing()
        if isinstance(g, Not):
            return _to_rhs(g.f, at, on, start)
        raise TimedError(f"a right side cannot place {show(f)}")
    if isinstance(f, And):
        return _conjoin([_to_rhs(p, at, on, start) for p in f.parts])
    if isinstance(f, Or):
        if not f.parts:
            raise TimedError("a right side cannot place 'false'")
        return ROr(tuple(_to_rhs(p, at, on, start) for p in f.parts))
    raise TimedError(f"a right side cannot place {show(f)}")


def _pointwise(f) -> bool:
    """A left side met at points only (end of E, -∞): p is then the point itself."""
    if isinstance(f, (EndOf, MinusInf)):
        return True
    if isinstance(f, Or):
        return bool(f.parts) and all(_pointwise(p) for p in f.parts)
    if isinstance(f, And):
        return any(_pointwise(p) for p in f.parts)
    return False


def _deep_minus_inf(f) -> bool:
    if isinstance(f, MinusInf):
        return True
    if isinstance(f, (Not, Dur, EndOf, Window)):
        return _deep_minus_inf(f.f)
    if isinstance(f, (And, Or)):
        return any(_deep_minus_inf(p) for p in f.parts)
    return False


def parse_formal_rule(label: str, left: str, right: str, names: dict) -> TimedRule:
    """One rule "left → right" of the formal syntax."""
    p = _Formal(left, names)
    lhs = p.expr()
    if p.peek() is not None:
        raise TimedError(f"unexpected {p.peek()!r} in the left side")
    conj = lhs.parts if isinstance(lhs, And) else (lhs,)
    windows = tuple(c for c in conj if isinstance(c, Window))
    base = [c for c in conj if not isinstance(c, Window)]
    if _has_window(And(tuple(base))):
        raise TimedError("a window predicate is a conjunct of the whole left side")
    if not base:
        raise TimedError("a rule needs a left side besides its windows")
    base_f = base[0] if len(base) == 1 else And(tuple(base))
    if _deep_minus_inf(base_f) and not _minus_inf(base_f):
        raise TimedError("-∞ is read as an operand of the left side's 'or'")
    if any("p" in refs(w.lo) | refs(w.hi) for w in windows) and not _pointwise(base_f):
        raise TimedError("a window relative to p needs a left side met at points")
    q = _Formal(right, names)
    rhs = q.rhs()
    if q.peek() is not None:
        raise TimedError(f"unexpected {q.peek()!r} in the right side")
    _check_names(rhs, set(ANCHORS))
    text = " ".join(f"{left} → {right}".split())
    # the rule reads the line without what is there only because of its own right side
    windows = tuple(Window(w.f, w.lo, w.hi, w.lo_closed, w.hi_closed, w.present, True, w.every) for w in windows)
    return TimedRule(label, base_f, windows, rhs, text)


def _split_rule(text: str):
    t = _normalize(" ".join(text.split()))
    for arrow in ("↔", "→", "->"):
        if arrow in t:
            a, b = t.split(arrow, 1)
            return arrow, a.strip(), b.strip()
    raise TimedError(f"a rule has an arrow: {text.strip()!r}")


def _top_split(text: str, sep=",") -> list[str]:
    out, depth, cur = [], 0, ""
    for ch in text:
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        if ch == sep and depth == 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur.strip())
    return out


GIVEN_KINDS = ("element types", "rules", "periodic intervals", "goals")


def _exact_duration(rule: TimedRule):
    """'"K" → "K" on [l, l + d] and no "K" at l + d + ε': K lasts exactly d."""
    r = rule.rhs
    if rule.windows or not isinstance(rule.base, Atom) or rule.base.op != "present" or not isinstance(r, Places):
        return None
    if len(r.items) != 2 or r.clip:
        return None
    a, b = r.items
    k = rule.base.kind
    if not (a.kind == b.kind == k and a.value == 100 and b.value == 0 and a.on is not None and b.at is not None):
        return None
    lo, hi = a.on.lo, a.on.hi
    if not (isinstance(lo, Ref) and lo == Ref("l") and isinstance(hi, Ref) and hi.name == "l" and hi.eps == 0 and hi.off > 0
            and a.on.lc and a.on.hc and b.at == Ref("l", hi.off, 1)):
        return None
    return k, hi.off


def parse_formal(text: str, tasks=(), tree_rules=()) -> TimedRules:
    """A set of rules in the formal syntax (OmniApp's default_scheduler_rules_math.md). `tasks`: the element types
    the user gives as "element types"; `tree_rules`: the rules the user gives as "rules", in the same syntax. The
    rules are labelled R1, R2, ... in their order ("A ↔ B" gives two)."""
    names: dict = {}
    given: list = []
    goals = ""
    reserved: list = []
    start: list = []
    items: list = []  # rule texts, in order
    in_start = False
    for raw in _normalize(text).splitlines():
        line = raw.split("//", 1)[0].rstrip()
        if not line.strip():
            continue
        s = line.strip()
        indented = line[0].isspace()
        if not indented:
            in_start = False
        if s.startswith("given:"):
            parts = [x.strip() for x in s[len("given:"):].split(",", 1)]
            if len(parts) != 2 or parts[1] not in GIVEN_KINDS:
                raise TimedError(f"'given: N, K' with K one of {', '.join(GIVEN_KINDS)} is expected, not {s!r}")
            name, kind = parts
            given.append((name, kind))
            if kind == "element types":
                names[name] = Or(tuple(Atom(t) for t in tasks))
            continue
        if s.startswith("goals:"):
            goals = " ".join(s[len("goals:"):].split())
            continue
        m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+)", s)
        if m and not indented:
            f = _Formal(m.group(2), names)
            names[m.group(1)] = f.expr()
            if f.peek() is not None:
                raise TimedError(f"unexpected {f.peek()!r} in the name {m.group(1)}")
            continue
        if indented and s.startswith("- ") and in_start:
            m2 = re.fullmatch(r"-\s*(not user edit|user edit):\s*(.+)", s)
            if not m2:
                raise TimedError(f"'not user edit:' or 'user edit:' is expected under 'start:', not {s!r}")
            for part in _top_split(m2.group(2)):
                m3 = re.fullmatch(r'"([^"]+)"\s+on\s+(.+)', part)
                if not m3:
                    raise TimedError(f"'\"E\" on I' is expected in the start state, not {part!r}")
                start.append((m3.group(1), " ".join(m3.group(2).split()), m2.group(1) == "user edit"))
            continue
        if s.startswith("- "):
            body = s[2:].strip()
            if body == "start:":
                in_start = True
                continue
            if body.startswith("reserved:"):
                for part in _top_split(body[len("reserved:"):]):
                    if not (part.startswith('"') and part.endswith('"')):
                        raise TimedError(f"an element type is expected after 'reserved:', not {part!r}")
                    reserved.append(part[1:-1])
                continue
            items.append(body)
            continue
        if indented and items:
            items[-1] += " " + s
            continue
        raise TimedError(f"unexpected line {s!r}")
    if any(k == "rules" for _, k in given):
        items += list(tree_rules)
    elif tree_rules:
        raise TimedError("the document takes no rules of the user")
    rules: list = []
    for body in items:
        arrow, a, b = _split_rule(body)
        pairs = [(a, b)] if arrow != "↔" else [(a, b), (b, a)]
        for left, right in pairs:
            rules.append(parse_formal_rule(f"R{len(rules) + 1}", left, right, names))
    durations = {}
    for r in rules:
        got = _exact_duration(r)
        if got is not None:
            durations[got[0]] = ("exact", got[1])
    restricted = {k: tuple(r.label for r in rules if any(kk == k for kk, _ in r.places())) for k in reserved}
    return TimedRules(rules, durations, restricted, goals, start, given)


# ---------------------------------------------------------------- the line


EMPTY = IntervalSet()


def line_of(items) -> dict:
    """(kind, lo, hi, value) half-open intervals [lo, hi) -> kind -> value -> IntervalSet."""
    out: dict = {}
    for kind, lo, hi, v in items:
        iv = Interval.make(lo, hi, lo != -INF, False)
        if iv is not None:
            by = out.setdefault(kind, {})
            by[Fraction(v)] = by.get(Fraction(v), EMPTY) | IntervalSet.of(iv)
    return out


def _regions(vals) -> dict:
    return {k: {v: Region.of(s) for v, s in by.items()} for k, by in vals.items()}


_MEMO: dict = {}


def region_of(f, vals) -> IntervalSet:
    """Where f is met on this line (remembered for the line object it was read on)."""
    key = (f, id(vals))
    got = _MEMO.get(key)
    if got is not None and got[0] is vals:
        return got[1]
    out = f.region(_regions(vals), Region.universe(), Region.empty()).on(-INF, INF)
    if len(_MEMO) > 4096:
        _MEMO.clear()
    _MEMO[key] = (vals, out)
    return out


def _add(vals, kind, value, s: IntervalSet):
    """vals with value on s for kind, except where kind already has another value; and the
    points refused."""
    if not s:
        return vals, EMPTY
    by = dict(vals.get(kind, {}))
    other = EMPTY
    for v, g in by.items():
        if v != value:
            other = other | g
    refused = s & other
    by[value] = by.get(value, EMPTY) | (s - other)
    out = dict(vals)
    out[kind] = by
    return out, refused


def _component(s: IntervalSet, x):
    for iv in s.intervals:
        if iv.lo <= x <= iv.hi:
            return iv
    return None


def _right(iv) -> object:
    """r, the right edge of a maximal interval: the first position after it."""
    return iv.hi + EPS if type(iv.hi) is Pos else INF


@dataclass
class Claim:
    """A user edit: kind is value on region (None: kind absent)."""
    kind: str
    region: IntervalSet
    value: Fraction | None = None


@dataclass
class Result:
    line: dict
    placed: list  # (label, kind, value, IntervalSet), in the order they were made
    contradictions: list  # (label, kind, IntervalSet): placed against a user edit, or refused by the line
    decisions: list  # (label, l, r, decision time)


class Evaluator:
    def __init__(self, rules: TimedRules, line: dict, claims=(), now=0, horizon=None) -> None:
        self.rules = rules
        self.base_line = line
        self.claims = list(claims)
        self.now = Pos(now) if type(now) is not Pos else now
        self.horizon = INF if horizon is None else (Pos(horizon) if type(horizon) is not Pos else horizon)
        self.placed: list = []  # (label, owner, kind, value, IntervalSet)
        self.contradictions: list = []
        self.decisions: list = []

    # what user edits forbid
    def forbidden(self, kind, value) -> IntervalSet:
        out = EMPTY
        for c in self.claims:
            if c.kind != kind:
                continue
            if value == 0 and c.value is not None or value != 0 and (c.value is None or c.value != value):
                out = out | c.region
        return out

    def env(self, comp):
        if comp is MINUS_INF:
            return {"l": -INF, "r": -INF, "p": -INF, "now": self.now}
        out = {"l": comp.lo if comp is not None else None, "r": _right(comp) if comp is not None else None, "now": self.now}
        if comp is not None and comp.lo == comp.hi:
            out["p"] = comp.lo  # a left side met at points: p is the point
        return out

    def pos(self, a, env, vals):
        if isinstance(a, Max):
            return max((self.pos(x, env, vals) for x in a.parts), key=_key)
        if isinstance(a, IfPos):
            return self.pos(a.a if self.holds(a.cond, env, vals) else a.b, env, vals)
        if isinstance(a, FirstPos):
            t = self.earliest_for(a, env, vals)
            return INF if t is None else t
        if isinstance(a, Ref):
            if a.name == "+inf":
                return INF
            if a.name == "-inf":
                return -INF
            x = env.get(a.name)
            if x is None:
                raise TimedError(f"{a.name} has no value there")
        else:
            t = self.pos(a.at, env, vals)
            iv = _component(region_of(a.f, vals), t) if type(t) is Pos else None
            if iv is None:
                raise TimedError(f"{show(a.f)} is not met at {show_pos(a.at)}")
            x = iv.lo if a.side == "l" else _right(iv)
        return x + a.off + Pos(0, a.eps) if type(x) is Pos else x

    # conditions (formal)
    def holds(self, c, env, vals) -> bool:
        if isinstance(c, CAt):
            x = self.pos(c.at, env, vals)
            return type(x) is Pos and region_of(c.f, vals).contains(x)
        if isinstance(c, CNot):
            return not self.holds(c.c, env, vals)
        if isinstance(c, CAnd):
            return all(self.holds(p, env, vals) for p in c.parts)
        return any(self.holds(p, env, vals) for p in c.parts)

    def cond_set(self, c, var, env, vals) -> IntervalSet:
        """The positions x of var where the condition holds."""
        if isinstance(c, CAt):
            if var not in refs(c.at):
                return IntervalSet.universe() if self.holds(c, env, vals) else EMPTY
            if not isinstance(c.at, Ref) or c.at.name != var:
                raise TimedError(f"a condition on {var} reads {var} plus a distance, not {show_pos(c.at)}")
            return region_of(c.f, vals).shift(-(Pos(c.at.off, c.at.eps)))
        if isinstance(c, CNot):
            return self.cond_set(c.c, var, env, vals).complement()
        out = IntervalSet.universe() if isinstance(c, CAnd) else EMPTY
        for p in c.parts:
            s = self.cond_set(p, var, env, vals)
            out = out & s if isinstance(c, CAnd) else out | s
        return out

    def span(self, s: Span, env, vals) -> IntervalSet:
        lo, hi = self.pos(s.lo, env, vals), self.pos(s.hi, env, vals)
        iv = Interval.make(lo, hi, s.lc and lo != -INF, s.hc and hi != INF)
        return IntervalSet.of(iv) if iv is not None else EMPTY

    # the line: given, what the scheduling rules placed, and the closure
    def line(self, without=None, record=False):
        vals = dict(self.base_line)
        for label, owner, kind, value, s in self.placed:
            if owner != without or owner is None:
                vals, _ = _add(vals, kind, value, s)
        return self.close(vals, record)

    def close(self, vals, record=False):
        for _ in range(64):
            changed = False
            for rule in self.rules.closure:
                for comp in region_of(rule.base, vals).intervals:
                    for kind, value, s, clipped in self.execute(rule.rhs, self.env(comp), vals, comp, rule):
                        if value == 0:
                            bad = s & _present(vals, kind)
                            if bad and record:
                                self.contradictions.append((rule.label, kind, bad))
                            continue
                        new = s - (vals.get(kind, {}).get(value, EMPTY))
                        if new:
                            vals, refused = _add(vals, kind, value, new)
                            bad = refused | (EMPTY if clipped else new & self.forbidden(kind, value))
                            if bad and record:
                                self.contradictions.append((rule.label, kind, bad))
                            changed = changed or bool(new - refused)
            if not changed:
                return vals
        raise TimedError("the rules do not settle")

    def execute(self, node, env, vals, comp, rule):
        """The placements of a right side: (kind, value, IntervalSet, clipped)."""
        if isinstance(node, Places):
            out = []
            for p in node.items:
                s = self.where(p, env, vals, comp)
                if node.clip:
                    s = s - self.forbidden(p.kind, p.value)
                if node.possible:
                    s = s - IntervalSet.up_to(self.now)
                out.append((p.kind, p.value, s, node.clip))
            return out
        if isinstance(node, RAnd):
            return [x for part in node.parts for x in self.execute(part, env, vals, comp, rule)]
        if isinstance(node, ROr):
            return self.choose(node, env, vals, comp, rule)
        if isinstance(node, IfC):
            branch = node.then if self.holds(node.cond, env, vals) else node.other
            return self.execute(branch, env, vals, comp, rule)
        if isinstance(node, First):
            t = self.earliest(node, env, vals, rule)
            return [] if t is None else self.execute(node.body, {**env, node.var: t}, vals, comp, rule)
        if isinstance(node, Let):
            t = self.earliest(node.first, env, vals, rule)
            if t is None:
                return []
            inner = {**env, node.var: t}
            branch = node.then if region_of(node.test, vals).contains(t) else node.other
            return self.execute(branch, inner, vals, comp, rule)
        if isinstance(node, If):
            branch = node.then if region_of(node.test, vals).contains(env[node.var]) else node.other
            return self.execute(branch, env, vals, comp, rule)
        if isinstance(node, Bind):
            t = self.pos(node.at, env, vals)
            return [] if type(t) is not Pos else self.execute(node.body, {**env, node.var: t}, vals, comp, rule)
        if isinstance(node, Nothing):
            return []
        raise TypeError(node)

    def choose(self, node, env, vals, comp, rule):
        """An "or" on a right side: where no operand holds yet, the leftmost one that can be chosen there (no user
        edit contradicted by what it places)."""
        ops = [self.execute(part, env, vals, comp, rule) for part in node.parts]
        where = EMPTY
        for op in ops:
            for _, _, s, _ in op:
                where = where | s
        held = EMPTY
        for op in ops:
            ok = where
            for kind, value, s, _ in op:
                have = vals.get(kind, {}).get(value, EMPTY) if value != 0 else _present(vals, kind).complement()
                ok = ok & (have | s.complement())
            held = held | ok
        left = where - held
        out = []
        for op in ops:
            if not left:
                break
            ok = left
            for kind, value, s, _ in op:
                ok = ok - (s & self.forbidden(kind, value))
            if ok:
                out += [(kind, value, s & ok, True) for kind, value, s, _ in op]
                left = left - ok
        return out

    def where(self, p: Place, env, vals, comp) -> IntervalSet:
        if p.at is not None:
            if "p" in refs(p.at) and comp is not None and comp is not MINUS_INF and comp.lo != comp.hi:
                s = comp_set(comp).shift(self.pos(p.at, {**env, "p": Pos(0)}, vals))
            else:
                x = self.pos(p.at, env, vals)
                s = IntervalSet.of(Interval.point(x)) if type(x) is Pos else EMPTY
        elif "p" in refs(p.on.lo) | refs(p.on.hi) and comp is not None and comp is not MINUS_INF and comp.lo != comp.hi:
            s = comp_set(comp) + self.span(p.on, {**env, "p": Pos(0)}, vals)
        else:
            s = self.span(p.on, env, vals)
        for d in p.domains:
            s = s & self.span(d, env, vals)
        return s

    def earliest(self, first: First, env, vals, rule):
        """The leftmost t at or after the bound where every condition holds; None if none."""
        t = self.pos(first.bound, env, vals)
        kinds = rule.places()
        for _ in range(STEPS):
            if type(t) is not Pos:
                return None
            moved = False
            for c in first.conds:
                inner = {**env, first.var: t}
                if isinstance(c, At):
                    nxt = (region_of(c.f, vals) & IntervalSet.of(Interval(t, INF, True, False))).inf()
                else:
                    nxt = self.free_from(c.span, inner, vals, kinds, t)
                if nxt != t:
                    t, moved = nxt, True
                    break
            if not moved:
                return t
        raise TimedError(f"({rule.label}) finds no position in {STEPS} steps")

    def earliest_for(self, first: FirstPos, env, vals):
        """first x >= bound for R where C: the leftmost x, right of the chip, where C holds and R can be chosen
        (`chosen_from`); None if there is none."""
        t = self.pos(first.bound, env, vals)
        if type(t) is float and t < 0 or type(t) is Pos and t <= self.now:
            t = self.now + EPS  # nothing placed at or left of the chip
        kinds = [kv for kv in placed_kinds(first.rhs) if kv[1] > 0]
        for _ in range(STEPS):
            if type(t) is not Pos:
                return None
            inner = {**env, first.var: t}
            if first.cond is not None:
                nxt = (self.cond_set(first.cond, first.var, env, vals) & IntervalSet.of(Interval(t, INF, True, False))).inf()
                if nxt != t:
                    t = nxt
                    continue
            s = EMPTY
            for kind, value, got, _ in self.execute(first.rhs, inner, vals, None, None):
                if value == 0:
                    continue
                spec = self.rules.durations.get(kind)
                for iv in got.intervals:
                    s = s | (IntervalSet.of(Interval(iv.lo, iv.lo + spec[1], True, True)) if spec is not None and type(iv.lo) is Pos else IntervalSet.of(iv))
            nxt = self.free_from_set(s, vals, kinds, t)
            if nxt == t:
                return t
            t = nxt
        raise TimedError(f"first {first.var} finds no position in {STEPS} steps")

    def free_from(self, span: Span, env, vals, kinds, t):
        return self.free_from_set(self.span(span, env, vals), vals, kinds, t)

    def free_from_set(self, s: IntervalSet, vals, kinds, t):
        """t if these kinds can be put on s at t: no user edit contradicted, directly
        or through the rules, and each one's declared duration kept; else a later t to try."""
        if not s:
            return t
        start = s.intervals[0].lo
        for kind, value in kinds:
            spec = self.rules.durations.get(kind)
            if spec is not None:
                have = EMPTY
                for g in vals.get(kind, {}).values():
                    have = have | g
                merged = _component(have | s, start)
                n = merged.length
                if spec[0] == "exact" and n != spec[1] or spec[0] == "minimum" and n < spec[1]:
                    touching = [iv for iv in have.intervals if iv.lo <= s.intervals[-1].hi + EPS and iv.hi + EPS >= start]
                    if not touching:
                        return INF  # the interval itself is not of that duration: nowhere
                    return t + ((touching[-1].hi + EPS + EPS) - start)
            before = vals  # (closed already)
            after, _ = _add(before, kind, value, s)
            after = self.close(after)
            for k2, by in after.items():
                for v2, g in by.items():
                    new = g - before.get(k2, {}).get(v2, EMPTY)
                    bad = new & self.forbidden(k2, v2) if new else EMPTY
                    if bad:
                        return t + max((bad.sup() + EPS) - start, EPS, key=_key)
        return t

    def run(self) -> Result:
        done = set()
        for _ in range(STEPS):
            vals = self.line()
            best = None
            for n, rule in enumerate(self.rules.scheduling):
                comps = list(region_of(rule.base, vals).intervals)
                last_past = max((i for i, iv in enumerate(comps) if iv.lo < self.now), default=None)
                if _minus_inf(rule.base):
                    # -∞ is the first instance, owed only while no later one is in the past
                    comps.insert(0, MINUS_INF)
                    last_past = 0 if last_past is None else last_past + 1
                for i, iv in enumerate(comps):
                    key = (n, -INF, -INF) if iv is MINUS_INF else (n, iv.lo, _right(iv))
                    if key in done:
                        continue
                    env = self.env(iv)
                    if iv is MINUS_INF:
                        if i != last_past:
                            continue
                        due = -INF
                    else:
                        due = _right(iv)
                        for w in rule.windows:
                            due = max(due, self.pos(w.hi, env, vals), key=_key)
                        if type(due) is not Pos or due > self.horizon:
                            continue
                        if due < self.now and i != last_past:
                            continue
                    if not self.windows_hold(rule, env, vals, key):
                        continue
                    cand = (_key(due), n, _key(-INF if iv is MINUS_INF else iv.lo))
                    if best is None or cand < best[0]:
                        best = (cand, n, rule, iv, key, due)
            if best is None:
                break
            _, n, rule, iv, key, due = best
            done.add(key)
            self.decisions.append((rule.label, -INF if iv is MINUS_INF else iv.lo, -INF if iv is MINUS_INF else _right(iv), due))
            for kind, value, s, clipped in self.execute(rule.rhs, self.env(iv), vals, iv, rule):
                if not s:
                    continue
                if value == 0:
                    bad = s & _present(vals, kind)
                    if bad:
                        self.contradictions.append((rule.label, kind, bad))
                    continue
                if not clipped:
                    bad = s & self.forbidden(kind, value)
                    if bad:
                        self.contradictions.append((rule.label, kind, bad))
                self.placed.append((rule.label, key, kind, value, s))
        else:
            raise TimedError("the sweep does not end")
        line = self.line(record=True)
        # what the closure placed, rule by rule (for the report)
        placed = [(label, kind, value, s) for label, _, kind, value, s in self.placed]
        base = dict(self.base_line)
        for label, _, kind, value, s in self.placed:
            base, _ = _add(base, kind, value, s)
        for rule in self.rules.closure:
            got = {}
            for comp in region_of(rule.base, line).intervals:
                for kind, value, s, _ in self.execute(rule.rhs, self.env(comp), line, comp, rule):
                    if value != 0:
                        got[(kind, value)] = got.get((kind, value), EMPTY) | s
            for (kind, value), s in got.items():
                s = s - base.get(kind, {}).get(value, EMPTY)
                if s:
                    placed.append((rule.label, kind, value, s))
        return Result(line, placed, self.contradictions, self.decisions)

    def windows_hold(self, rule, env, vals, key) -> bool:
        own = any(owner == key for _, owner, _, _, _ in self.placed)
        excluded = None
        for w in rule.windows:
            if w.exclude_self and own and excluded is None:
                excluded = self.line(without=key)
            seen = excluded if w.exclude_self and own else vals
            lo, hi = self.pos(w.lo, env, vals), self.pos(w.hi, env, vals)
            iv = Interval.make(lo, hi, w.lo_closed and lo != -INF, w.hi_closed and hi != INF)
            if w.every and w.present:
                if iv is not None and not IntervalSet.of(iv).issubset(region_of(w.f, seen)):
                    return False
                continue
            present = iv is not None and bool(region_of(w.f, seen) & IntervalSet.of(iv))
            if present != w.present:
                return False
        return True


def comp_set(comp) -> IntervalSet:
    return IntervalSet.of(comp)


MINUS_INF = object()  # the instance of a left side at p = -∞


def _minus_inf(f) -> bool:
    return isinstance(f, MinusInf) or isinstance(f, Or) and any(isinstance(p, MinusInf) for p in f.parts)


def _present(vals, kind) -> IntervalSet:
    out = EMPTY
    for g in vals.get(kind, {}).values():
        out = out | g
    return out


def _key(x):
    """Positions and ±∞ in one order."""
    if type(x) is Pos:
        return (0, x.x, x.k)
    return (1 if x > 0 else -1, Fraction(0), 0)


def evaluate(rules: TimedRules, line: dict, claims=(), now=0, horizon=None) -> Result:
    """The line after the timed rules, from the chip at now to the horizon (see the module)."""
    return Evaluator(rules, line, claims, now, horizon).run()


def show_line(vals) -> list[str]:
    return [f"{show_kind(k)} {_fmt(v)}%: {s}" for k in sorted(vals) for v, s in sorted(vals[k].items()) if s]


def show_result(res: Result) -> dict:
    return {
        "placed": [f"({lab}) {show_kind(k)} {_fmt(v)}%: {s}" for lab, k, v, s in res.placed],
        "contradictions": [f"({lab}) {show_kind(k)}: {s}" for lab, k, s in res.contradictions],
        "decisions": [f"({lab}) [{_pfmt(l)}, {_pfmt(r)}) due {_pfmt(d)}" for lab, l, r, d in res.decisions],
        "line": show_line(res.line),
    }
