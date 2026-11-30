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
_TOKEN = re.compile(r'\s*("[^"]*"|\+∞|-∞|∞|\+inf\b|-inf\b|→|->|>=|<=|≥|≤|∩|' + _NUM + r'\s*%|' + _NUM +
                    r"(?:s|min|h|d)?(?![A-Za-z0-9_])|[A-Za-z_][A-Za-z0-9_']*(?:-[A-Za-z][A-Za-z0-9_']*)*|[()\[\],;:&|+\-=<>!])")
KEYWORDS = {"no", "not", "and", "or", "in", "at", "on", "of", "if", "then", "else", "let", "first", "where", "for",
            "duration", "max", "excluding", "self-placed", "non-contradicting", "user", "edits", "mode"}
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
    return k if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k) and k not in KEYWORDS and k not in ANCHORS else f'"{k}"'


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

    def kinds(self) -> list[str]:
        return self.f.kinds()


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
    if isinstance(f, Window):
        inner = show(f.f) if isinstance(f.f, Dur) else f"({show(f.f)})"
        s = ("" if f.present else "no ") + f"{inner} in {show_interval(f.lo, f.hi, f.lo_closed, f.hi_closed)}"
        return s + (" [excluding self-placed]" if f.exclude_self else "")
    if isinstance(f, (And, Or)):
        if not f.parts:
            return "true"
        s = (" & " if isinstance(f, And) else " or ").join(show(p, True) for p in f.parts)
        return f"({s})" if inner and len(f.parts) > 1 else s
    raise TypeError(f)


# ---------------------------------------------------------------- positions written


@dataclass(frozen=True)
class Ref:
    """name + off: an anchor (p, l, r, now), a bound variable, or ±∞ (name "+inf"/"-inf")."""
    name: str
    off: Fraction = Fraction(0)


@dataclass(frozen=True)
class Edge:
    """l(f, var) or r(f, var), + off."""
    side: str
    f: object
    var: str
    off: Fraction = Fraction(0)


@dataclass(frozen=True)
class Max:
    parts: tuple


def show_pos(a) -> str:
    if isinstance(a, Max):
        return "max(" + ", ".join(map(show_pos, a.parts)) + ")"
    if isinstance(a, Ref) and a.name in ("+inf", "-inf"):
        return "+∞" if a.name == "+inf" else "-∞"
    base = a.name if isinstance(a, Ref) else f"{a.side}({show(a.f)}, {a.var})"
    if a.off:
        return f"{base} {'+' if a.off > 0 else '-'} {show_duration(abs(a.off))}"
    return base


def show_interval(lo, hi, lc, hc) -> str:
    return f"{'[' if lc else '('}{show_pos(lo)}, {show_pos(hi)}{']' if hc else ')'}"


def refs(a) -> set:
    if isinstance(a, Max):
        return set().union(*(refs(p) for p in a.parts))
    return {a.name} if isinstance(a, Ref) else {a.var}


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

    def __str__(self) -> str:
        s = f"{show_kind(self.kind)} {_fmt(self.value)}%"
        s += f" at {show_pos(self.at)}" + (" on " if self.domains else "") if self.at is not None else f" on {self.on}" + (" ∩ " if self.domains else "")
        return s + " ∩ ".join(map(str, self.domains))


@dataclass(frozen=True)
class Places:
    items: tuple
    clip: bool = False  # where non-contradicting user edits

    def __str__(self) -> str:
        return " & ".join(map(str, self.items)) + (" where non-contradicting user edits" if self.clip else "")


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


def placed_kinds(node) -> list[tuple[str, Fraction]]:
    if isinstance(node, Places):
        return [(p.kind, p.value) for p in node.items]
    if isinstance(node, First):
        return placed_kinds(node.body) if node.body is not None else []
    if isinstance(node, Let):
        return list(dict.fromkeys(placed_kinds(node.then) + placed_kinds(node.other)))
    return []


@dataclass(frozen=True)
class TimedRule:
    label: str
    base: object  # the left side without its windows
    windows: tuple
    rhs: object
    text: str = ""

    @property
    def scheduling(self) -> bool:
        return bool(self.windows) or not isinstance(self.rhs, Places)

    def places(self) -> list[tuple[str, Fraction]]:
        return list(dict.fromkeys(placed_kinds(self.rhs)))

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
            return Edge(tok, f, var, self.offset())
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
        if self.peek() == "let":
            self.next()
            var = self.name()
            self.expect("=")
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


@dataclass
class TimedRules:
    rules: list
    durations: dict = field(default_factory=dict)  # kind -> ("exact" | "minimum", seconds)
    restricted: dict = field(default_factory=dict)  # kind -> the labels that may place it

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
            if c.kind == kind and (c.value is None or c.value != value):
                out = out | c.region
        return out

    def env(self, comp):
        return {"l": comp.lo if comp is not None else None, "r": _right(comp) if comp is not None else None, "now": self.now}

    def pos(self, a, env, vals):
        if isinstance(a, Max):
            return max((self.pos(x, env, vals) for x in a.parts), key=_key)
        if isinstance(a, Ref):
            if a.name == "+inf":
                return INF
            if a.name == "-inf":
                return -INF
            x = env.get(a.name)
            if x is None:
                raise TimedError(f"{a.name} has no value there")
        else:
            t = env[a.var]
            iv = _component(region_of(a.f, vals), t)
            if iv is None:
                raise TimedError(f"{show(a.f)} is not met at {a.var}")
            x = iv.lo if a.side == "l" else _right(iv)
        return x + a.off if type(x) is Pos else x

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
                out.append((p.kind, p.value, s, node.clip))
            return out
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
        raise TypeError(node)

    def where(self, p: Place, env, vals, comp) -> IntervalSet:
        if p.at is not None:
            if "p" in refs(p.at):
                s = comp_set(comp).shift(self.pos(p.at, {**env, "p": Pos(0)}, vals))
            else:
                x = self.pos(p.at, env, vals)
                s = IntervalSet.of(Interval.point(x)) if type(x) is Pos else EMPTY
        elif "p" in refs(p.on.lo) | refs(p.on.hi):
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

    def free_from(self, span: Span, env, vals, kinds, t):
        """t if these kinds can be put on the span at t: no user edit contradicted, directly
        or through the rules, and each one's declared duration kept; else a later t to try."""
        s = self.span(span, env, vals)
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
                comps = region_of(rule.base, vals).intervals
                last_past = max((i for i, iv in enumerate(comps) if iv.lo < self.now), default=None)
                for i, iv in enumerate(comps):
                    key = (n, iv.lo, _right(iv))
                    if key in done:
                        continue
                    env = self.env(iv)
                    due = _right(iv)
                    for w in rule.windows:
                        due = max(due, self.pos(w.hi, env, vals), key=_key)
                    if type(due) is not Pos or due > self.horizon:
                        continue
                    if due < self.now and i != last_past:
                        continue
                    if not self.windows_hold(rule, env, vals, key):
                        continue
                    cand = (_key(due), n, _key(iv.lo))
                    if best is None or cand < best[0]:
                        best = (cand, n, rule, iv, key, due)
            if best is None:
                break
            _, n, rule, iv, key, due = best
            done.add(key)
            self.decisions.append((rule.label, iv.lo, _right(iv), due))
            for kind, value, s, clipped in self.execute(rule.rhs, self.env(iv), vals, iv, rule):
                if not s:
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
            present = iv is not None and bool(region_of(w.f, seen) & IntervalSet.of(iv))
            if present != w.present:
                return False
        return True


def comp_set(comp) -> IntervalSet:
    return IntervalSet.of(comp)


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
