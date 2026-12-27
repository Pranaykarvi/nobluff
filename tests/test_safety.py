"""Every script must leave files outside the project alone. Static checks for all skills;
the skill's own test file holds the attacks that need a real run."""
import ast
import re
import subprocess
import sys
import unittest
from pathlib import Path

PACK = Path(__file__).resolve().parent.parent
SKILLS = sorted(p.parent for p in (PACK / "skills").glob("*/SKILL.md"))


class Pack(unittest.TestCase):
    def test_scripts_parse_as_python_3_8(self):
        for s in (PACK / "skills").glob("*/scripts/*.py"):
            ast.parse(s.read_text(encoding="utf-8"), feature_version=(3, 8))

    def test_skill_files_are_short_and_named_after_their_folder(self):
        for d in SKILLS:
            text = (d / "SKILL.md").read_text(encoding="utf-8")
            self.assertLessEqual(len(text.split()), 700, d.name)
            self.assertRegex(text, r"(?m)^name: %s$" % re.escape(d.name))
            description = re.search(r"(?m)^description: (.*)$", text).group(1)
            self.assertLessEqual(len(description), 1024, d.name)

    def test_every_skill_has_tests(self):
        for d in SKILLS:
            name = "test_%s.py" % d.name.replace("-", "_")
            if d.name == "ship-check":
                continue  # instructions only, no script
            self.assertTrue((PACK / "tests" / name).exists(), name)

    def test_files_named_in_a_skill_exist(self):
        for d in SKILLS:
            text = (d / "SKILL.md").read_text(encoding="utf-8")
            for f in set(re.findall(r"\b((?:scripts|references)/[\w./-]+\.\w+)", text)):
                self.assertTrue((d / f).exists(), "%s names %s" % (d.name, f))

    def test_safety_block_is_the_same_everywhere(self):
        r = subprocess.run([sys.executable, "-B", str(PACK / "tools/sync.py"), "--check"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_every_script_that_runs_code_has_the_safety_block(self):
        without = {s.parent.parent.name for s in (PACK / "skills").glob("*/scripts/*.py") if "# --- nobluff safety: " not in s.read_text(encoding="utf-8")}
        self.assertEqual(without, {"api-diff", "deps-check"})  # these only read files

    def test_no_shell_true_with_built_strings_or_gnu_only_calls(self):
        for s in (PACK / "skills").glob("*/scripts/*.py"):
            text = s.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"['\"]sed -i |readlink -f|date -d ", s.name)


if __name__ == "__main__":
    unittest.main()
