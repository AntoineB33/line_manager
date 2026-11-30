"""Timed rules (scripts/timed.py): OmniApp's default rules read and evaluated as written.

The rules come from OmniApp's docs/scheduler/default_scheduler_rules.md (OMNIAPP_RULES, or
its usual path); the few rules written here use \\u2192 for the arrow, so that the golden
files' scan of the rules written in the tests does not read them."""

import os
import sys
import unittest
from fractions import Fraction as F
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

from intervals import Interval, IntervalSet  # noqa: E402
from timed import Claim, TimedError, TimedRules, evaluate, line_of, parse_document, parse_timed_rule, rule_texts, show_result  # noqa: E402
from timed import _document  # noqa: E402

DOC = Path(os.environ.get("OMNIAPP_RULES", r"C:\Users\antoi\Documents\Home\code\kotlin\OmniApp\docs\scheduler\default_scheduler_rules.md"))
H, MIN = 3600, 60
SHUT = [("all computer shut", 100), ("all phone shut", 100)]


def co(a, b):
    return IntervalSet.of(Interval(a, b, True, False))


@unittest.skipUnless(DOC.exists(), "OmniApp's default_scheduler_rules.md is not there")
class DefaultRules(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # R1-R7 (the rules after them may use constructs the language does not read yet)
        text = DOC.read_text(encoding="utf-8")
        _, durations, restricted = _document(text)
        rules = [parse_timed_rule(t) for label, t in rule_texts(text) if label in {f"R{i}" for i in range(1, 8)}]
        cls.rules = TimedRules(rules, durations, restricted)

    def run_on(self, items, claims=(), now=0, horizon=4 * H):
        return evaluate(self.rules, line_of(items), claims, now, horizon)

    def placed(self, res, kind):
        out = IntervalSet()
        for _, k, _, s in res.placed:
            if k == kind:
                out = out | s
        return out

    def test_reads_r1_to_r7_as_written(self):
        self.assertEqual([r.label for r in self.rules.rules], [f"R{i}" for i in range(1, 8)])
        for r in self.rules.rules:
            again = parse_timed_rule(str(r))
            self.assertEqual(str(again), str(r))
        self.assertEqual(self.rules.durations["20s break"], ("exact", F(20)))
        self.assertEqual(self.rules.durations["15min break"], ("exact", F(15 * MIN)))
        self.assertEqual(self.rules.restricted["sleep"], ())
        self.assertEqual(self.rules.restricted["5min break"], ("R5",))
        self.assertEqual([r.label for r in self.rules.closure], ["R1", "R2", "R3", "R7"])

    def test_chains_from_the_last_breaks(self):
        res = self.run_on([("20s break", -300, -280, 100), ("5min break", -900, -600, 100),
                           ("15min break", -2000, -1100, 100), ("no screen", -2000, -1100, 100), ("no screen", -900, -600, 100)])
        twenty = self.placed(res, "20s break")
        self.assertEqual(twenty.intervals[0], Interval(920, 940, True, False))  # 20 minutes after the last one
        self.assertEqual(twenty.intervals[1], Interval(2140, 2160, True, False))
        self.assertEqual(str(self.placed(res, "5min break")), "[3000, 3300) U [10600, 10900)")  # an hour; reset by the 15 min
        self.assertEqual(str(self.placed(res, "15min break")), "[6100, 7000) U [14200, 15100)")  # two hours after 15 min of no screen
        self.assertTrue(co(3000, 3300).issubset(self.placed(res, "no screen")))  # R2
        self.assertEqual(res.contradictions, [])

    def test_a_break_due_while_everything_is_shut_moves_to_the_start_of_it(self):
        shut = [(k, 3300, 4200, v) for k, v in SHUT]
        res = self.run_on([("5min break", -300, 0, 100), ("20s break", 2000, 2020, 100)] + shut, horizon=2 * H)
        five = self.placed(res, "5min break")
        self.assertEqual(five.intervals[0], Interval(3300, 3600, True, False))  # l of the shut period, not 3600
        self.assertEqual(five.intervals[1], Interval(3600 + H, 3900 + H, True, False))  # then an hour after it
        # the 20s break due at 3220 is outside; the next one, due at 4420, is not moved
        self.assertTrue(self.placed(res, "20s break").intervals[0] == Interval(3220, 3240, True, False))
        only_phone = self.run_on([("5min break", -300, 0, 100), ("all phone shut", 3300, 4200, 100)], horizon=H)
        self.assertEqual(str(self.placed(only_phone, "5min break")), "[3600, 3900)")  # not everything is shut

    def test_a_20s_break_is_not_placed_while_everything_is_shut(self):
        shut = [(k, 1000, 2000, v) for k, v in SHUT]
        res = self.run_on([("20s break", -100, -80, 100)] + shut, horizon=H)
        self.assertEqual(self.placed(res, "20s break").intervals[0], Interval(2000, 2020, True, False))
        forever = [(k, 1000, float("inf"), v) for k, v in SHUT]
        res = self.run_on([("20s break", -100, -80, 100)] + forever, horizon=H)
        self.assertEqual(str(self.placed(res, "20s break")), "{}")  # no t: nothing placed

    def test_user_edits_are_not_contradicted(self):
        claims = [Claim("5min break", co(3500, 3700))]
        res = self.run_on([("5min break", -300, 0, 100)], claims, horizon=H)
        self.assertEqual(str(self.placed(res, "5min break")), "[3700, 4000)")
        # through the rules: a 5min break brings "no screen", which the user refused at 3800
        claims = [Claim("no screen", co(3800, 3810))]
        res = self.run_on([("5min break", -300, 0, 100)], claims, horizon=H)
        self.assertEqual(str(self.placed(res, "5min break")), "[3810, 4110)")
        self.assertEqual(res.contradictions, [])

    def test_a_rule_without_clipping_reports_what_it_contradicts(self):
        # the user said "screen" (no "no screen") where they put a 5min break themselves: R2 still holds
        res = self.run_on([("5min break", 600, 900, 100)], [Claim("no screen", co(700, 800))], horizon=H // 2)
        self.assertEqual([(lab, k, str(s)) for lab, k, s in res.contradictions], [("R2", "no screen", "[700, 800)")])

    def test_only_the_last_break_before_the_chip_is_still_owed(self):
        res = self.run_on([("20s break", -5000, -4980, 100), ("20s break", -3000, -2980, 100)], horizon=10 * MIN)
        self.assertEqual(str(self.placed(res, "20s break")), "[0, 20)")  # overdue: now, once
        res = self.run_on([("20s break", -5000, -4980, 100), ("20s break", -300, -280, 100)], horizon=30 * MIN)
        self.assertEqual(str(self.placed(res, "20s break")), "[920, 940)")  # the older one is history

    def test_exact_duration_is_kept(self):
        res = self.run_on([("20s break", -300, -280, 100), ("20s break", 940, 960, 100)], horizon=H // 2)
        # 920 would touch the user's [940, 960): a 40 s break; nothing is in the window, so a
        # position after it, with a gap of one point
        self.assertNotIn(Interval(920, 940, True, False), self.placed(res, "20s break").intervals)

    def test_the_hour_before_bed(self):
        res = self.run_on([("sleep", 10000, 30000, 100)], [Claim("1h before bed", co(7000, 8000))], horizon=H)
        self.assertEqual(str(self.placed(res, "1h before bed")), "[6400, 7000) U [8000, 10000)")
        res = self.run_on([("sleep", 10000, 30000, 100)], now=8000, horizon=9000)
        self.assertEqual(str(self.placed(res, "1h before bed")), "[8000, 10000)")

    def test_a_restricted_kind_is_placed_only_by_its_rules(self):
        extra = parse_timed_rule('(R9) A \u2192 "20s break" 100% at p')
        with self.assertRaisesRegex(TimedError, "only \\(R4\\) may place"):
            TimedRules(self.rules.rules + [extra], self.rules.durations, self.rules.restricted)
        never = parse_timed_rule('(R9) A \u2192 sleep 100% at p')
        with self.assertRaisesRegex(TimedError, "may never place"):
            TimedRules(self.rules.rules + [never], self.rules.durations, self.rules.restricted)

    def test_a_result_reads_the_same_twice(self):
        items = [("20s break", -300, -280, 100), ("5min break", -900, -600, 100), ("sleep", 9000, 20000, 100)]
        self.assertEqual(show_result(self.run_on(items)), show_result(self.run_on(items)))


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
        self.assertEqual(show_result(res)["placed"], ["(Q1) C 50%: [10, 15)"])  # only the A with a B just before


if __name__ == "__main__":
    unittest.main()
