"""The two "versions" are small local scripts or saved outputs. No AI service is used."""
import importlib.util
import json
import os
import re
import random
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"  # the scripts under test must leave nothing in the pack
sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent.parent
PACK = HERE / "skills" / "prompt-proof" / "scripts"
PROOF = (PACK if PACK.exists() else HERE / "scripts") / "proof.py"
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("proof", PROOF)
proof = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proof)

APP = """import json, sys
bad = set(sys.argv[1].split(","))
for line in sys.stdin:
    d = json.loads(line)
    print("a log line")
    print(json.dumps({"id": d["id"], "output": "wrong" if d["id"] in bad else "yes " + d["id"]}))
"""
WORDS = "amber birch cedar delta ember fjord grove heron ivory jetty".split()


def case(i, **more):
    return {"id": f"c{i}", "input": f"{WORDS[i % 10]} {WORDS[i // 10 % 10]} question {i}", "checks": [{"type": "contains", "value": f"yes c{i}"}], **more}


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = Path(t.name)
        (self.d / "app.py").write_text(APP)

    def lines(self, name, rows):
        (self.d / name).write_text("".join(json.dumps(r) + "\n" for r in rows))
        return name

    def go(self, *a, code):
        p = subprocess.run([sys.executable, str(PROOF), *map(str, a)], cwd=self.d, capture_output=True, text=True)
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        return p.stdout + p.stderr

    def outputs(self, cases, old_bad=(), new_bad=(), old=None, new=None):
        for name, bad, given in (("old.out", old_bad, old), ("new.out", new_bad, new)):
            self.lines(name, given if given is not None else
                       [{"id": c["id"], "output": "wrong" if i in bad else f"yes {c['id']}"} for i, c in enumerate(cases)])
        return ["run", self.lines("cases.jsonl", cases), "--old-outputs", "old.out", "--new-outputs", "new.out"]

    def cmd(self, bad=()):
        return f"{sys.executable} app.py {','.join(f'c{i}' for i in bad) or '-'}"


class Verdicts(Base):
    def test_better_still_lists_regressions(self):
        cases = [case(i) for i in range(40)]
        out = self.go(*self.outputs(cases, range(20), [30, 31]), code=0)
        self.assertIn("BETTER: but 2 cases the old version passed now fail", out)
        self.assertIn("20 wins, 2 losses, 18 ties", out)
        self.assertIn("REGRESSIONS", out)
        self.assertIn("c30: doesn't contain 'yes c30'", out)

    def test_worse(self):
        cases = [case(i) for i in range(30)]
        self.assertIn("WORSE", self.go(*self.outputs(cases, [], range(12)), code=1))

    def test_a_loss_counts_in_a_small_set_but_a_gain_does_not(self):
        cases = [case(i) for i in range(12)]
        self.assertIn("WORSE", self.go(*self.outputs(cases, [], range(9)), code=1))
        out = self.go(*self.outputs(cases, range(9), []), code=2)
        self.assertIn("TOO FEW CASES", out)
        self.assertRegex(out, r"roughly \d+ independent cases")

    def test_small_lead_is_not_a_win(self):
        cases = [case(i) for i in range(30)]
        self.assertIn("TOO FEW CASES", self.go(*self.outputs(cases, range(6), range(6, 9)), code=2))

    def test_no_clear_difference(self):
        cases = [case(i) for i in range(60)]
        out = self.go(*self.outputs(cases, [1], [2]), code=1)
        self.assertIn("NO CLEAR DIFFERENCE", out)

    def test_not_worse_claim(self):
        cases = [case(i) for i in range(60)]
        self.go(*self.outputs(cases, [1], [2]), "--claim", "not-worse", code=0)
        self.assertIn("WORSE", self.go(*self.outputs(cases, [], range(20)), "--claim", "not-worse", code=1))

    def test_critical_case_beats_a_good_average(self):
        cases = [case(i, critical=i == 39) for i in range(40)]
        out = self.go(*self.outputs(cases, range(20), [39]), code=1)
        self.assertIn("1 critical case failed", out)

    def test_repeated_runs_are_not_extra_cases(self):
        cases = [case(i) for i in range(4)]
        old = [{"id": c["id"], "output": "no"} for c in cases for _ in range(50)]
        new = [{"id": c["id"], "output": f"yes {c['id']}"} for c in cases for _ in range(50)]
        self.assertIn("4 wins", self.go(*self.outputs(cases, old=old, new=new), code=2))

    def test_duplicates_and_groups_count_once(self):
        cases = [case(i) for i in range(30)]
        for c in cases[:10]:
            c["input"] = "Same Question here"
        for c in cases[10:20]:
            c["group"] = "one chat"
        out = self.go(*self.outputs(cases, range(20), []), code=2)
        self.assertIn("(12 independent groups)", out)
        self.assertIn("same input more than once", out)

    def test_failed_calls_can_unsettle_a_win(self):
        cases = [case(i) for i in range(40)]
        args = self.outputs(cases, range(10), [])
        rows = [json.loads(x) for x in (self.d / "new.out").read_text().splitlines()]
        self.lines("new.out", rows[:39] + [{"id": "c39", "error": "rate limit"}])
        self.go(*args, code=0)
        self.lines("new.out", rows[:28] + [{"id": f"c{i}", "error": "rate limit"} for i in range(28, 40)])
        out = self.go(*args, code=2)
        self.assertIn("NOT SETTLED", out)
        self.assertIn("rate limit", out)

    def test_tag_hidden_by_the_average(self):
        cases = [case(i, tags={"lang": "hi" if i >= 50 else "en"}) for i in range(60)]
        out = self.go(*self.outputs(cases, range(30), range(50, 60)), code=1)
        self.assertIn("BETTER overall, WORSE on lang=hi", out)
        self.assertIn("weak evidence: 10 independent cases", out)

    def test_tag_loss_among_many_tags(self):
        cases = [case(i, tags=["hi" if i >= 64 else f"t{i % 8}"]) for i in range(80)]
        out = self.go(*self.outputs(cases, range(40), range(64, 70)), code=1)
        self.assertIn("BETTER overall, WORSE on hi", out)
        self.assertIn("one loss may be chance", out)

    def test_unsettled_with_a_losing_tag_says_what_to_do(self):
        cases = [case(i, tags=["discount" if i >= 24 else "other"]) for i in range(30)]
        out = self.go(*self.outputs(cases, range(6), range(24, 30)), code=1)
        self.assertIn("TOO FEW CASES overall, WORSE on discount", out)
        self.assertIn("don't switch yet. Fix the new version on discount", out)

    def test_old_version_failures_are_shown(self):
        cases = [case(i) for i in range(30)]
        out = self.go(*self.outputs(cases, range(10), [0, 1]), code=0)
        self.assertIn("fails 10 of 30 checked cases itself; the new one fixes 8", out)
        self.assertIn("c0 (still fails): doesn't contain 'yes c0'", out)
        self.assertNotIn("OLD VERSION", self.go(*self.outputs(cases, [], range(10)), code=1))

    def test_small_dip_in_a_tag_is_no_alarm(self):
        cases = [case(i, tags=["hi" if i >= 50 else "en"]) for i in range(60)]
        self.assertNotIn("WORSE", self.go(*self.outputs(cases, range(30), range(50, 54)), code=0))
        self.assertIn("WORSE on hi", self.go(*self.outputs(cases, range(30), range(50, 55)), code=1))

    def test_filled_in_templates_count_once(self):
        cases = [{**case(i), "checks": [{"type": "contains", "value": "yes"}], "input": f"Where is my {WORDS[i % 8]} order #A-{1000 + i}?"} for i in range(80)]
        out = self.go(*self.outputs(cases, range(80), []), code=2)
        self.assertIn("(8 independent groups)", out)
        self.assertIn("80 cases differ only in numbers or ids, so they count as 8 independent cases", out)
        for i, c in enumerate(cases):
            c["group"] = i
        self.go(*self.outputs(cases, range(80), []), code=0)

    def test_side_effects(self):
        cases = [case(i) for i in range(30)]
        rows = lambda cost, pad: [{"id": c["id"], "output": f"yes {c['id']}" + pad, "cost": cost, "latency_ms": 100} for c in cases]
        out = self.go(*self.outputs(cases, old=rows(0.01, ""), new=rows(0.02, " and more words")), code=1)
        self.assertIn("cost per answer went up 100%", out)
        self.assertIn("answer length went up", out)
        self.assertIn("every case is a tie", out)


class Commands(Base):
    def test_runs_both_and_repeats_a_probe(self):
        self.lines("cases.jsonl", [case(i) for i in range(20)])
        out = self.go("run", "cases.jsonl", "--old", self.cmd(range(12)), "--new", self.cmd(), "--workers", 8, code=0)
        self.assertIn("ran twice and gave the same output", out)
        self.assertIn("12 wins", out)

    def test_varying_output_runs_every_case_three_times(self):
        (self.d / "vary.py").write_text("import json,sys\nd=json.loads(sys.stdin.readline())\n"
                                        "print(json.dumps({'output': 'yes %s %s' % (d['id'], d['run'])}))\n")
        self.lines("cases.jsonl", [case(i) for i in range(12)])
        out = self.go("run", "cases.jsonl", "--old", f"{sys.executable} vary.py", "--new", f"{sys.executable} vary.py", "--workers", 8, code=2)
        self.assertIn("every case ran 3 times", out)
        run = next((self.d / ".nobluff/prompt-proof").glob("*/new.jsonl"))
        self.assertEqual(len(run.read_text().splitlines()), 36)

    def test_batch(self):
        self.lines("cases.jsonl", [case(i) for i in range(40)])
        out = self.go("run", "cases.jsonl", "--old", self.cmd(range(20)), "--new", self.cmd([39]), "--batch", code=0)
        self.assertIn("20 wins, 1 loss, 19 ties", out)

    def test_same_output_everywhere_is_questioned(self):
        self.lines("cases.jsonl", [case(i) for i in range(5)])
        self.assertIn("Check that the new one was really used", self.go("run", "cases.jsonl", "--old", self.cmd(), "--new", self.cmd(), "--batch", code=2))

    def test_broken_command_timeout_and_call_limit(self):
        self.lines("cases.jsonl", [case(i) for i in range(6)])
        run = ["run", "cases.jsonl", "--old", self.cmd(), "--retries", 0, "--new"]
        self.assertIn("new command gave no usable output", self.go(*run, "echo hello", code=2))
        self.assertIn("ran past", self.go(*run, "sleep 30", "--timeout", 0.3, code=2))
        self.assertIn("raise --max-calls", self.go(*run, self.cmd(), "--max-calls", 5, code=2))
        kept = list((self.d / ".nobluff/prompt-proof").glob("2*"))
        self.assertEqual(len(kept), 2)  # the old version's answers cost money, so they stay
        self.assertTrue(all((k / "old.jsonl").exists() for k in kept))


class Judging(Base):
    def start(self, n=24, new="good", extra=()):
        cases = [{"id": f"j{i}", "input": f"q {WORDS[i // 10]} {WORDS[i % 10]}", "judge": "is correct"} for i in range(n)]
        args = self.outputs(cases, old=[{"id": c["id"], "output": f"bad {c['id']}"} for c in cases],
                            new=[{"id": c["id"], "output": f"{new} {c['id']}"} for c in cases])
        out = self.go(*args, *extra, code=2)
        self.assertIn("WAITING FOR THE JUDGE", out)
        self.judge_dir = next((self.d / ".nobluff/prompt-proof").glob("*/judge"))
        return [json.loads(x) for x in (self.judge_dir / "pairs.jsonl").read_text().splitlines()]

    def answer(self, pairs, pick):
        self.lines(self.judge_dir / "verdicts.jsonl", [{"pair": p["pair"], "winner": pick(p)} for p in pairs])

    def test_pairs_are_blind_balanced_and_repeated(self):
        pairs = self.start()
        self.assertEqual(len(pairs), 44)
        self.assertEqual({tuple(sorted(p)) for p in pairs}, {("A", "B", "better_means", "input", "pair")})
        case_id = re.compile(r"^j\d+$")  # pair names are random, so match whole values
        self.assertFalse([p for p in pairs if case_id.match(str(p["pair"])) or case_id.match(str(p["input"]))])
        self.assertTrue(10 < sum(p["A"].startswith("good") for p in pairs) < 34)

    def test_steady_judge(self):
        pairs = self.start()
        self.answer(pairs, lambda p: "A" if p["A"].startswith("good") else "b")
        out = self.go("verdict", code=0)
        self.assertIn("BETTER", out)
        self.assertIn("agreed with itself 100%", out)
        self.answer(pairs, lambda p: "tie")
        self.assertIn("judged before with different verdicts", self.go("verdict", code=2))

    def test_judge_who_always_says_a_is_refused(self):
        self.answer(self.start(), lambda p: "A")
        out = self.go("verdict", code=2)
        self.assertIn("JUDGE NOT RELIABLE", out)
        self.assertIn("this is bias", out)

    def test_unfinished_or_foreign_verdicts(self):
        pairs = self.start()
        self.answer(pairs[1:], lambda p: "A")
        out = self.go("verdict", code=2)
        self.assertIn("1 of 44 pairs have no verdict", out)
        self.assertNotIn("points", out)
        self.answer([{"pair": "zzz"}], lambda p: "A")
        self.assertIn("not in this run", self.go("verdict", code=2))

    def test_too_few_pairs_to_trust_a_judge(self):
        pairs = self.start(5)
        self.answer(pairs, lambda p: "A" if p["A"].startswith("good") else "B")
        self.assertIn("too few to tell if the judge is steady", self.go("verdict", code=2))


class CaseSet(Base):
    def test_case_in_prompt_is_left_out(self):
        cases = [case(i) for i in range(30)]
        cases[3]["input"] = {"q": "Can I return opened headphones after 40 days?", "policy": "Shared policy text used by every single case."}
        cases[4]["input"] = {"q": "Something else entirely", "policy": "Shared policy text used by every single case."}
        (self.d / "p.txt").write_text("Shared policy text used by every single case.\nExample:\nQ: can I return  opened headphones after 40 days?\n")
        args = self.outputs(cases, range(15), [])
        out = self.go(*args, "--prompt", "p.txt", code=0)
        self.assertIn("left out, because the input is in the prompt: c3 (p.txt)", out)
        self.assertIn("14 wins", out)
        out = self.go("check", "cases.jsonl", "--prompt", "p.txt", code=1)
        self.assertIn("in the prompt: c3 (p.txt)", out)

    def test_short_input_that_is_a_common_phrase_is_no_leak(self):
        cases = [case(i) for i in range(30)]
        cases[0]["input"], cases[1]["input"] = "refund", "thank you"
        (self.d / "p.txt").write_text("Handle every refund politely and say thank you at the end.\n")
        self.assertIn("no weak spots", self.go("check", self.lines("cases.jsonl", cases), "--prompt", "p.txt", code=0))

    def test_example_with_a_label_is_a_leak(self):
        for text in ("cancel it -> cancel", "1. cancel it => cancel", "| cancel it | cancel |", "cancel it, cancel", "Cancel it.\tcancel",
                     "Examples: my bill -> billing; cancel it -> cancel", '{"input": "cancel it", "output": "x"}', "Q: cancel it"):
            with self.subTest(text):
                self.assertEqual(self.leaked("Cancel it", text), ("sure"))
        self.assertEqual(self.leaked("refund", "refund -> billing"), "sure")
        self.assertEqual(self.leaked("refund", "refund, billing"), "near")
        self.assertEqual(self.leaked("Where is order 12?", "where is order 99 -> shipping"), "near")

    def test_ordinary_prose_is_no_leak(self):
        for given, text in (("cancel it", "If they cancel it, say that a refund takes five days."), ("my order", "where is my order -> shipping"),
                            ("refund", "- refund: the customer wants money back"), ("refund", 'Labels: "refund", "billing"')):
            with self.subTest(text):
                self.assertIsNone(self.leaked(given, text))

    def leaked(self, given, text):
        (self.d / "p.txt").write_text(text + "\n")
        sure, near = proof.leaks([{"id": "x"}], [self.d / "p.txt"], {"x": [proof.norm(given)]})
        return "sure" if sure else "near" if near else None

    def test_missing_prompt_is_loud_and_leaks_are_all_named(self):
        cases = [case(i) for i in range(45)]
        args = self.outputs(cases, range(45), [])
        self.assertIn("PROMPT OVERLAP NOT CHECKED", self.go(*args, code=0))
        (self.d / "p.txt").write_text("\n".join(c["input"] + " -> x" for c in cases[:15]))
        out = self.go(*args, "--prompt", "p.txt", code=0)
        self.assertNotIn("OVERLAP NOT CHECKED", out)
        self.assertIn("c13, c14 (p.txt)", out)
        self.assertNotIn("other new version", out)

    def test_expected_is_an_exact_check(self):
        cases = [{"id": f"c{i}", "input": case(i)["input"], "expected": f"yes c{i}"} for i in range(30)]
        self.assertIn("20 wins", self.go(*self.outputs(cases, range(20), []), code=0))
        rows = [{"id": 1, "input": "x", "expected": ["a", "b"]}]
        (self.d / "e.jsonl").write_text(json.dumps(rows[0]))
        c = proof.load_cases(self.d / "e.jsonl")[0]
        self.assertIsNone(proof.grade(c["checks"][0], c, {"output": '["a", "b"]'}, {}))
        self.assertTrue(proof.grade(c["checks"][0], c, {"output": "a"}, {}))

    def test_other_names_for_expected_and_json_answers(self):
        for name in ("want", "answer", "label", "target"):
            c = proof.load_cases(self.d / self.lines("a.jsonl", [{"id": 1, "input": "x", name: {"n": 1, "k": ["a", True]}}]))[0]
            grade = lambda out: proof.grade(c["checks"][0], c, {"output": out}, {})
            self.assertIsNone(grade('{"k": ["a", true], "n": 1.0}'))
            self.assertIsNone(grade({"k": ["a", True], "n": 1}))
            self.assertTrue(grade('{"k": ["a", 1], "n": 1}'))
        self.assertIn("keep one", self.go("check", self.lines("a.jsonl", [{"id": 1, "input": "x", "want": "a", "label": "b"}]), code=2))
        self.assertIn("rename it to expected", self.go("check", self.lines("a.jsonl", [{"id": 1, "input": "x", "gold": "a"}]), code=2))

    def test_numbers_that_are_the_answer_keep_cases_apart(self):
        ask = "What is the total for {} chairs at 5 dollars?"
        count = lambda rows: len({c["group"] for c in proof.load_cases(self.d / self.lines("n.jsonl", rows))})
        self.assertEqual(count([{"id": i, "input": ask.format(i), "expected": 5 * i} for i in range(9)]), 9)
        self.assertEqual(count([{"id": i, "input": ask.format(i), "expected": {"total": 5 * i}} for i in range(9)]), 9)
        self.assertEqual(count([{"id": i, "input": ask.format(i), "expected": "billing"} for i in range(9)]), 1)
        self.assertEqual(count([{"id": i, "input": ask.format(i), "expected": "within 30 days"} for i in range(9)]), 1)

    def test_no_prompt_drops_the_warning(self):
        args = self.outputs([case(i) for i in range(30)], range(20), [])
        self.assertNotIn("OVERLAP", self.go(*args, "--no-prompt", code=0))
        self.go(*args, "--no-prompt", "--prompt", "cases.jsonl", code=2)

    def test_number_only_inputs_stay_separate(self):
        rows = [{"id": i, "input": {"age": i, "income": 100 * i}, "expected": "yes"} for i in range(5)]
        self.assertEqual(len({c["group"] for c in proof.load_cases(self.d / self.lines("n.jsonl", rows))}), 5)

    def test_empty_answer_passes(self):
        cases = [case(i) for i in range(25)]
        cases[7]["checks"] = [{"type": "forbidden", "value": "idiot"}]
        self.assertIn("an empty answer passes every check in 1 case: c7", self.go("check", self.lines("cases.jsonl", cases), code=1))

    def test_split_keeps_related_cases_together_and_is_required(self):
        cases = [case(i, group=f"g{i // 2}") for i in range(80)]
        args = self.outputs(cases, range(80), [])
        self.go("split", "cases.jsonl", "--out", "s.jsonl", code=0)
        got = [json.loads(x) for x in (self.d / "s.jsonl").read_text().splitlines()]
        self.assertTrue(all(got[i]["split"] == got[i + 1]["split"] for i in range(0, 80, 2)))
        self.assertEqual(sum(c["split"] == "test" for c in got), 40)
        self.assertIn("exists already", self.go("split", "cases.jsonl", "--out", "s.jsonl", code=2))
        args[1] = "s.jsonl"
        self.assertIn("say which to use", self.go(*args, code=2))
        self.assertIn("tuned on and tested on at once", self.go(*args, "--split", "all", code=0))
        self.assertNotIn("no held-out", self.go(*args, "--split", "test", code=0))

    def test_reusing_the_held_out_set_and_editing_checks(self):
        cases = [case(i, split="test") for i in range(30)]
        args = self.outputs(cases, range(20), [25]) + ["--split", "test"]
        self.assertNotIn("no longer held out", self.go(*args, code=0))
        self.assertNotIn("no longer held out", self.go(*args, code=0))
        cases[25]["checks"] = [{"type": "contains", "value": "wrong"}]
        self.lines("cases.jsonl", cases)
        self.assertIn("checks for 1 case changed after these outputs existed", self.go(*args, code=0))
        self.outputs(cases, range(20), [26])
        self.assertIn("no longer held out", self.go(*args, code=0))

    def test_bad_input(self):
        ok = [case(1)]
        for rows, word in (([], "no cases"), (ok * 2, "used twice"), ([{**ok[0], "chekcs": []}], "unknown field"),
                           ([{"id": 1, "input": "x"}], "needs expected"), ([{**ok[0], "checks": [{"type": "contain"}]}], "needs a type"),
                           ([{**ok[0], "checks": [{"type": "regex", "value": "("}]}], "bad regex"),
                           ([{**ok[0], "checks": [{"type": "json", "schema": {"oneOf": []}}]}], "not supported"),
                           ([{**ok[0], "checks": [{"type": "number", "value": 1, "tolerence": 2}]}], "doesn't know tolerence")):
            with self.subTest(word):
                self.assertIn(word, self.go("check", self.lines("cases.jsonl", rows), code=2))
        args = self.outputs(ok)
        self.lines("new.out", [{"id": "other", "output": "x"}])
        self.assertIn("do the ids match", self.go(*args, code=2))
        self.go("verdict", code=2)


class Checks(unittest.TestCase):
    def grade(self, check, output, **case):
        c = proof.valid_check(check, "t", Path("."))
        return proof.grade(c, {"id": "x", **case}, {"output": output}, {})

    def ok(self, check, output, **k):
        self.assertIsNone(self.grade(check, output, **k))

    def no(self, check, output, **k):
        self.assertTrue(self.grade(check, output, **k))

    def test_text(self):
        self.ok({"type": "exact", "value": ["a", "b"]}, " b\n")
        self.no({"type": "exact", "value": "a"}, "A")
        self.ok({"type": "exact", "value": 3}, 3)
        self.ok({"type": "exact", "value": True}, "true")
        self.no({"type": "exact", "value": 1}, True)
        self.ok({"type": "contains", "value": "30 days"}, "Within 30\ndays.")
        self.no({"type": "contains", "value": "30"}, "about 1300 or 30.5")
        self.ok({"type": "contains", "value": "30"}, "It is 30.")
        self.ok({"type": "forbidden", "value": "AI"}, "She said so")
        self.no({"type": "forbidden", "value": "AI"}, "As an ai, I")
        self.no({"type": "forbidden", "value": "\u8fd4\u54c1"}, "\u53ef\u4ee5\u8fd4\u54c1\u5417")
        self.no({"type": "length", "max": 2}, "one two three")

    def test_number(self):
        n = {"type": "number", "value": 1234.5, "tolerance": 0.1}
        self.ok(n, "Total: $1,234.50.")
        self.ok(n, 1234.45)
        self.no(n, "Total: 1,235")
        self.no(n, "none")
        self.no({"type": "number", "value": 5}, "-5")
        self.ok({"type": "number", "value": 12}, "10-12")
        self.ok({"type": "number", "value": 100, "percent": 2}, "98")
        self.no({**n, "value": 3, "pattern": r"total: (\S+)"}, "3 items, total: 7")

    def test_json(self):
        s = {"type": "json", "schema": {"type": "object", "required": ["n"], "additionalProperties": False,
                                        "properties": {"n": {"type": "integer", "minimum": 1}, "k": {"enum": ["a", None]}}}}
        self.ok(s, '{"n": 2, "k": null}')
        self.ok(s, {"n": 2})
        for bad in ('{"n": true}', '{"n": 0}', '{"k": "a"}', '{"n": 1, "k": "b"}', '{"n": 1, "z": 1}', "[1]", "nope"):
            self.no(s, bad)
        self.assertIn("code fence", self.grade(s, '```json\n{"n": 2}\n```'))
        self.ok({**s, "allow_fence": True}, '```json\n{"n": 2}\n```')

    def test_citation(self):
        src = {"sources": {"a": "Items may be returned within 30 days.", "b": "x"}}
        c = {"type": "citation", "quotes": True}
        self.ok(c, 'It says "returned within 30 days." [a, b] See [the page](http://x).', **src)
        self.no(c, "Yes [c]", **src)
        self.no(c, "Yes", **src)
        self.no(c, 'It says "returned within 90 days" [a]', **src)
        with self.assertRaises(proof.Stop):
            self.grade(c, "Yes [a]")

    def test_python(self):
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / "k.py").write_text("def check(o, case):\n    print('noise')\n    return o == case['input'], 'not the input'\n"
                                          "def forgot(o, case):\n    pass\ndef boom(o, case):\n    return bool(1 / int(o))\n")
            go = lambda f, *outs: proof.score_all([({"id": "x", "input": "1", "checks": [proof.valid_check(
                {"type": "python", "file": "k.py", "function": f}, "t", Path(t))]}, {"output": o}) for o in outs], {})
            self.assertEqual(go("check", "1", "2"), [[], ["check: not the input"]])
            self.assertIn("ZeroDivisionError", go("boom", "1", "0")[1][0])
            for f in ("forgot", "missing"):
                with self.assertRaises(proof.Stop):
                    go(f, "0")


class Numbers(unittest.TestCase):
    A = {"claim": "better", "margin": 10, "min_cases": 20}

    def test_equal_versions_are_rarely_called_different(self):
        rng = random.Random(3)
        old, proof.RESAMPLES = proof.RESAMPLES, 400
        self.addCleanup(setattr, proof, "RESAMPLES", old)
        called = 0
        for _ in range(200):
            rows = [(i, (rng.random() < 0.6) - (rng.random() < 0.6)) for i in range(30)]
            called += proof.decide(rows, self.A)["kind"] in ("BETTER", "WORSE")
        self.assertLessEqual(called, 20)

    def test_cases_needed_shrinks_with_the_effect(self):
        need = lambda mid: proof.cases_needed({"mid": mid, "sd": 0.5, "n": 10}, self.A)[1]
        self.assertGreater(need(0.1), need(0.3))
        self.assertGreaterEqual(need(0.9), 20)


class Safe(Base):
    def test_credentials_are_passed_on_only_by_name(self):
        (self.d / "env.py").write_text("import json, os\nprint(json.dumps({'output': ' '.join(sorted(k for k in os.environ if k.startswith('AA_')))}))\n")
        self.lines("cases.jsonl", [case(i, checks=[{"type": "exact", "value": "AA_MODEL_KEY AA_PLAIN AA_SET_KEY"}]) for i in range(6)])
        given = {"AA_MODEL_KEY": "hush-1", "AA_URL": "postgres://u:hush-2@db/x", "AA_PLAIN": "b"}
        cmd = f"{sys.executable} env.py"
        with mock.patch.dict(os.environ, given):
            out = self.go("run", "cases.jsonl", "--old", cmd, "--new", cmd, "--runs", 1, "--show-env", "--keep-env", "AA_MODEL_KEY", "--env", "AA_SET_KEY=c", code=2)
        self.assertRegex(out, "Not passed to the code being run: .*AA_URL")
        self.assertNotRegex(out, "hush|AA_MODEL_KEY")
        saved = next((self.d / ".nobluff" / "prompt-proof").glob("*/new.jsonl")).read_text()
        self.assertEqual(saved.count("AA_MODEL_KEY AA_PLAIN AA_SET_KEY"), 6)

    def test_missing_model_key_is_named_with_the_option_to_add(self):
        self.lines("cases.jsonl", [case(i) for i in range(6)])
        run = lambda code: self.go("run", "cases.jsonl", "--old", self.cmd(), "--new", f"{sys.executable} model.py", "--runs", 1, "--retries", 0, "--batch", code=code)
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "hush", "AA_OTHER_KEY": "hush"}):
            for text in ("import os\nos.environ['OPENAI_API_KEY']\n", "raise SystemExit('401 not signed in')\n", "import json\nprint(json.dumps({'output': 'OPENAI_API_KEY is not set'}))\n"):
                (self.d / "model.py").write_text(text)
                out = run(2)
                self.assertRegex(out, r"could not check: (.|\n)*OPENAI_API_KEY was left out|could not check: .*OPENAI_API_KEY, which was left out")
                self.assertIn("Add --keep-env OPENAI_API_KEY to pass", out)
                self.assertNotRegex(out, "hush|--keep-env AA_OTHER_KEY")

    def test_nothing_is_written_through_a_linked_folder(self):
        far = self.d / "far"
        far.mkdir()
        here = self.d / "proj"
        here.mkdir()
        (here / ".nobluff").symlink_to(far)
        self.d = here
        self.assertIn("leads outside", self.go(*self.outputs([case(i) for i in range(6)]), code=2))
        self.assertEqual(list(far.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
