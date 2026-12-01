"""CI workflows may only run actions fixed to a commit.

A tag can be moved to other code, and these actions run with the repository token (and, in
unity-runtime, the Unity licence secrets).
"""

import re
import unittest
from pathlib import Path


WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
_USES = re.compile(r"^[ \t]*(?:-[ \t]+)?uses:[ \t]*(\S+)(.*)$", re.MULTILINE)


class PinnedActionTests(unittest.TestCase):
    def test_every_action_is_pinned_to_a_commit_with_its_release_noted(self):
        found = []
        for path in sorted(WORKFLOWS.glob("*.y*ml")):
            for action, rest in _USES.findall(path.read_text(encoding="utf-8")):
                if action.startswith("./"):
                    continue  # part of this repository, at the commit being built
                found.append(action)
                with self.subTest(workflow=path.name, action=action):
                    self.assertRegex(action, r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
                    self.assertRegex(rest.strip(), r"^# v\d+\.\d+\.\d+$")
        self.assertTrue(found)

    def test_the_unity_test_runner_installs_a_fixed_cli_release(self):
        # Its cliVersion input defaults to "latest": the pinned action would still download
        # and run new code in the step that holds the Unity licence secrets.
        text = (WORKFLOWS / "unity-runtime.yml").read_text(encoding="utf-8")
        steps = re.split(r"\n(?=      - )", text)
        runners = [step for step in steps if "uses: game-ci/unity-test-runner@" in step]

        self.assertTrue(runners)
        for step in runners:
            self.assertRegex(step, r"\n {10}cliVersion: v\d+\.\d+\.\d+\n")


if __name__ == "__main__":
    unittest.main()
