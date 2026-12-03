"""Repository hygiene: licence, and files that must never be committed or sent to the image.

Standard library only, so it runs without installing the project requirements.
"""

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent


def _read(relative):
    # Compare text, not bytes: a checkout may convert line endings.
    return (ROOT / relative).read_text(encoding="utf-8").replace("\r\n", "\n")


def _rules(relative):
    return [
        line.strip()
        for line in _read(relative).splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


class LicenseTests(unittest.TestCase):
    def test_root_license_is_mit(self):
        self.assertTrue((ROOT / "LICENSE").is_file())
        text = _read("LICENSE")
        self.assertTrue(text.lstrip().startswith("MIT License"))
        self.assertRegex(text, r"Copyright \(c\) \d{4} NPC Simulator contributors")
        self.assertIn("Permission is hereby granted, free of charge", text)
        self.assertIn('THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND', text)

    def test_root_license_matches_the_runtime_package_license(self):
        def normalized(relative):
            return re.sub(r"\s+", " ", _read(relative)).strip()

        self.assertEqual(
            normalized("LICENSE"), normalized("unity/com.npcsim.runtime/LICENSE.md")
        )


class GitignoreTests(unittest.TestCase):
    def test_env_files_are_ignored_but_the_example_is_kept(self):
        rules = _rules(".gitignore")
        for rule in (".env", ".env.*", "!.env.example"):
            self.assertIn(rule, rules)
        # The exception must come after the pattern it carves out of.
        self.assertGreater(rules.index("!.env.example"), rules.index(".env.*"))


class DockerignoreTests(unittest.TestCase):
    def test_secrets_history_and_outputs_stay_out_of_the_image(self):
        rules = _rules(".dockerignore")
        for rule in (".env", ".env.*", "!.env.example", ".git", "outputs"):
            self.assertIn(rule, rules)
        self.assertGreater(rules.index("!.env.example"), rules.index(".env.*"))

    def test_unity_runtime_is_not_excluded(self):
        # include_runtime=true copies unity/com.npcsim.runtime into the export zip.
        for rule in _rules(".dockerignore"):
            if rule.startswith("!"):
                continue
            first = rule.lstrip("/").replace("\\", "/").split("/")[0]
            self.assertNotIn(first, {"unity", "unity*", "*unity*", "**"}, rule)
            self.assertNotRegex(rule, r"^/?(\*\*/)?unity(/|\*|$)", rule)


if __name__ == "__main__":
    unittest.main()
