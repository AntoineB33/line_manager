"""Timed rules (scripts/timed.py): OmniApp's default rules read and evaluated as written.

The rules come from OmniApp's docs/scheduler/default_scheduler_rules_math.md, the formal syntax (OMNIAPP_RULES, or
its usual path); the few rules written here use \\u2192 for the arrow, so that the golden
files' scan of the rules written in the tests does not read them."""

import os
import sys
import unittest
from fractions import Fraction as F
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

from intervals import EPS, Interval, IntervalSet, Pos  # noqa: E402
from timed import Claim, TimedError, TimedRules, evaluate, line_of, parse_formal, parse_formal_rule, parse_timed_rule, show_result  # noqa: E402

DOC = Path(os.environ.get("OMNIAPP_RULES", r"C:\Users\antoi\Documents\Home\code\kotlin\OmniApp\docs\scheduler\default_scheduler_rules_math.md"))
H, MIN = 3600, 60
LOCKED = ["no computer unlocked", "no phone unlocked"]


def co(a, b):
    return IntervalSet.of(Interval(a, b, True, False))


def cc(a, b):
    return IntervalSet.of(Interval(a, b, True, True))


@unittest.skipUnless(DOC.exists(), "OmniApp's default_scheduler_rules_math.md is not there")
class DefaultRules(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = DOC.read_text(encoding="utf-8")
        cls.rules = parse_formal(cls.text)

    def run_on(self, items, claims=(), now=0, horizon=4 * H):
        return evaluate(self.rules, line_of(items), claims, now, horizon)

    def line(self, res, kind):
        out = IntervalSet()
        for by in res.line.get(kind, {}).values():
            out = out | by
        return out

    def starts(self, res, kind):
        return [iv.lo for iv in self.line(res, kind).intervals]

    def test_reads_the_document_as_written(self):
        self.assertEqual([r.label for r in self.rules.rules], [f"R{i}" for i in range(1, 17)])
        self.assertEqual(self.rules.durations["20s break"], ("exact", F(20)))
        self.assertEqual(self.rules.durations["15min break"], ("exact", F(15 * MIN)))
        self.assertEqual(self.rules.restricted["sleep"], ())
        self.assertEqual(self.rules.restricted["5min break"], ("R4", "R7"))
        self.assertEqual([r.label for r in self.rules.scheduling], ["R6", "R7", "R8"])
        self.assertEqual([k for k, _ in self.rules.given], ["Tasks", "TreeRules", "Nights", "PresenceRatios", "MinimumTimes"])
        self.assertIn(("sleep", "Nights", True), self.rules.start)
        self.assertIn(("inactivity", "(-∞, +∞)", False), self.rules.start)
        self.assertTrue(self.rules.goals.startswith('minimize "inactivity" ≫'))

    def test_given_tasks_and_tree_rules(self):
        rs = parse_formal(self.text, tasks=("task A", "task B"), tree_rules=['"task A" \u2192 no "no screen"'])
        self.assertEqual(str(rs.rules[14]), '(R15) "inactivity" → "task A" 0% at p & "task B" 0% at p')
        self.assertEqual(rs.rules[-1].label, "R17")
        res = evaluate(rs, line_of([("task A", 100, 200, 100), ("5min break", 150, 160, 100)]), (), 0, 300)
        self.assertEqual(str(self.line(res, "inactivity")), "(-inf, 100) U [200, +inf)")
        self.assertIn(("R17", "no screen"), [(lab, k) for lab, k, _ in res.contradictions])
        with self.assertRaisesRegex(TimedError, "not a name"):
            parse_formal(self.text, tree_rules=['A \u2192 "x"'])

    def test_minus_infinity_puts_the_first_20s_break_right_of_the_chip(self):
        res = self.run_on([], horizon=30 * MIN)
        self.assertEqual(self.line(res, "20s break").intervals[0], Interval(EPS, Pos(20, 1), True, True))
        self.assertEqual(self.starts(res, "20s break")[1], Pos(1220, 1))  # 20 minutes after its end
        # a 20s break in the past is the last instance: -∞ is history
        res = self.run_on([("20s break", -300, -280, 100)], horizon=30 * MIN)
        self.assertEqual(self.starts(res, "20s break")[1], 920)  # [-300, -280] closed by its duration rule: 20 minutes after -280

    def test_chains_from_the_last_breaks(self):
        res = self.run_on([("no screen", -1200, 0, 100), ("20s break", -10, 10, 100)], horizon=3 * H)
        self.assertEqual(self.starts(res, "5min break"), [3610])  # an hour after the end of the no screen (the 20s break's, 10)
        self.assertEqual(self.starts(res, "15min break"), [7210])  # two hours after it
        self.assertTrue(self.line(res, "5min break").issubset(self.line(res, "no screen")))
        self.assertEqual(res.contradictions, [])

    def test_a_break_due_while_locked_rolls_back_to_the_start_of_the_lock(self):
        lock = [(k, 3500, 3980, 100) for k in LOCKED]
        res = self.run_on([("no screen", -1200, 0, 100)] + lock, horizon=2 * H)
        self.assertEqual(self.starts(res, "5min break"), [3500])
        # a lock of 15 minutes or more in (p, p + 1h) is the left side's: no 5min break for that p
        long = [(k, 3500, 4700, 100) for k in LOCKED]
        res = self.run_on([("no screen", -1200, 0, 100)] + long, horizon=2 * H)
        self.assertEqual(self.starts(res, "5min break"), [])

    def test_a_5min_break_due_behind_the_chip_under_a_lock_is_cancelled(self):
        lock = [(k, 3900, 5000, 100) for k in LOCKED]
        res = self.run_on([("no screen", -1200, 0, 100)] + lock, now=4000, horizon=2 * H)
        self.assertTrue(all(x > 5000 for x in self.starts(res, "5min break")))  # only the next one, after the lock
        res = self.run_on([("no screen", -1200, 0, 100)], now=4000, horizon=2 * H)
        self.assertEqual(self.starts(res, "5min break")[0], Pos(4000, 1))  # not locked: right of the chip

    def test_a_20s_break_is_not_placed_while_locked(self):
        lock = [(k, 1000, 2000, 100) for k in LOCKED]
        res = self.run_on([("20s break", -100, -80, 100)] + lock, horizon=H)
        self.assertEqual(self.starts(res, "20s break")[1], 2000)
        forever = [(k, 1000, float("inf"), 100) for k in LOCKED]
        res = self.run_on([("20s break", -100, -80, 100)] + forever, horizon=H)
        self.assertEqual(len(self.starts(res, "20s break")), 1)  # no t: nothing placed

    def test_user_edits_are_not_contradicted(self):
        claims = [Claim("5min break", co(3500, 3700))]
        res = self.run_on([("no screen", -1200, 0, 100)], claims, horizon=H + 10 * MIN)
        five = self.line(res, "5min break")
        self.assertFalse(five & co(3500, 3700))
        self.assertEqual(res.contradictions, [])

    def test_the_hour_before_bed(self):
        res = self.run_on([("sleep", 10000, 30000, 100)], [Claim("1h before bed", co(7000, 8000))], horizon=H)
        self.assertEqual(str(self.line(res, "1h before bed")), "[6400, 7000) U [8000, 10000)")
        res = self.run_on([("sleep", 10000, 30000, 100)], now=8000, horizon=9000)
        self.assertEqual(str(self.line(res, "1h before bed")), "(8000, 10000)")  # where possible: right of the chip

    def test_no_screen_is_locked_by_its_leftmost_operand(self):
        res = self.run_on([("sleep", 100, 200, 100)], horizon=10)
        self.assertTrue(co(100, 200).issubset(self.line(res, "no computer unlocked")))
        self.assertFalse(self.line(res, "not on computer"))
        # where the user said the computer is unlocked, the other operand
        res = self.run_on([("sleep", 100, 200, 100)], [Claim("no computer unlocked", co(150, 160))], horizon=10)
        self.assertEqual(str(self.line(res, "not on computer")), "[150, 160)")
        self.assertFalse(self.line(res, "no computer unlocked") & co(150, 160))

    def test_a_result_reads_the_same_twice(self):
        items = [("20s break", -300, -280, 100), ("5min break", -900, -600, 100), ("sleep", 9000, 20000, 100)]
        self.assertEqual(show_result(self.run_on(items)), show_result(self.run_on(items)))


class Formal(unittest.TestCase):
    def test_errors(self):
        for left, right, why in [
            ("A", '"x" at p', "not a name"),
            ('"a" & no "b" on (p, p + 1h)', '"c"', "met at points"),
            ('"a"', '"c" from x', "x is not defined"),
            ('not -∞', '"c"', "operand of the left side"),
            ('"a"', 'first', "not a name"),
        ]:
            with self.assertRaisesRegex(TimedError, why, msg=f"{left} → {right}"):
                parse_formal_rule("R1", left, right, {})

    def test_conditions_and_positions(self):
        r = parse_formal_rule("R1", 'end of "a"', 'let t = first x ≥ p + 10s for "b" from x where not "c" at x; '
                                                  'if "c" at t − ε then nothing else "b" from (if "d" at t then l("d", t) else t)', {})
        self.assertEqual(str(r), '(R1) end of ("a") → let t = first x >= p + 10s for "b" 100% from x where not "c" at x; '
                                 'if "c" at t - ε then nothing else "b" 100% from (if "d" at t then l("d", t) else t)')


class Language(unittest.TestCase):
    def test_errors(self):
        for text, why in [
            ('A \u2192 B 0% at p', "does not remove"),
            ('A & (no (B) in (r, r + 1h) or C) \u2192 D at p', "conjunct of the whole left side"),
            ('A & no (B) in (p, p + 1h) \u2192 D at p', "relative to l, r or now"),
            ('A \u2192 first t >= r where B at u: C on [t, t + 1s)', "read at t"),
            ('A \u2192 C on [x, x + 1s)', "x is not defined"),
            ('A B', "an arrow"),
        ]:
            with self.assertRaisesRegex(TimedError, why, msg=text):
                parse_timed_rule(text)

    def test_present_window_and_minimum_duration(self):
        r = parse_timed_rule('(Q1) A & (B) in [l - 10s, l) \u2192 C 50% on [r, r + 5s)')
        rs = TimedRules([r], {"C": ("minimum", F(5))})
        res = evaluate(rs, line_of([("A", 0, 10, 100), ("B", -5, -1, 100), ("A", 30, 40, 100)]), (), 0, 100)
        self.assertEqual(show_result(res)["placed"], ["(Q1) \"C\" 50%: [10, 15)"])  # only the A with a B just before


if __name__ == "__main__":
    unittest.main()
