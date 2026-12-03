"""Repository hygiene: licence, and files that must never be committed or sent to the image.

Standard library only (plus the `git` executable for the .gitignore check), so it runs without
installing the project requirements.
"""

import posixpath
import re
import shutil
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent


def _read(relative):
    # Compare text, not bytes: a checkout may convert line endings.
    return (ROOT / relative).read_text(encoding="utf-8").replace("\r\n", "\n")


# --- .dockerignore semantics -------------------------------------------------------------
#
# Mirrors how Docker (moby/patternmatcher) evaluates .dockerignore: comments and blank lines are
# skipped, each pattern is cleaned and loses its leading "/", "*" "?" "[...]" never cross "/",
# "**" does, "!" re-includes, the LAST matching pattern wins, and a pattern that matches a parent
# directory also matches everything below it.


def _glob_to_regex(pattern):
    out = []
    i, n = 0, len(pattern)
    while i < n:
        c = pattern[i]
        if c == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                while i < n and pattern[i] == "*":
                    i += 1
                if i < n and pattern[i] == "/":
                    i += 1
                    out.append("(?:.*/)?")
                else:
                    out.append(".*")
                continue
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[":
            j = i + 1
            negate = j < n and pattern[j] in "!^"
            if negate:
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape(c))
            else:
                body = pattern[i + 1 + (1 if negate else 0) : j]
                body = body.replace("\\", "\\\\").replace("[", "\\[")
                out.append("[" + ("^" if negate else "") + body + "]")
                i = j
        elif c == "\\" and i + 1 < n:
            i += 1
            out.append(re.escape(pattern[i]))
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("^" + "".join(out) + "$")


def _parse_dockerignore(text):
    patterns = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        exclusion = line.startswith("!")
        if exclusion:
            line = line[1:].strip()
        line = posixpath.normpath(line).lstrip("/")
        if line in ("", "."):
            continue
        patterns.append((exclusion, _glob_to_regex(line)))
    return patterns


def dockerignore_excludes(text, path):
    """True if Docker would leave `path` (relative, "/" separated) out of the build context."""
    parts = path.strip("/").split("/")
    candidates = ["/".join(parts[: k + 1]) for k in range(len(parts))]  # parents, then the path
    excluded = False
    for exclusion, regex in _parse_dockerignore(text):
        if any(regex.match(candidate) for candidate in candidates):
            excluded = not exclusion
    return excluded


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


@unittest.skipUnless(shutil.which("git"), "git executable not available")
class GitignoreTests(unittest.TestCase):
    def _is_ignored(self, path):
        # --no-index: judge the rules alone, even for paths that are already tracked.
        result = subprocess.run(
            ["git", "check-ignore", "-q", "--no-index", "--", path],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertIn(result.returncode, (0, 1), result.stderr)
        return result.returncode == 0

    def test_secrets_and_outputs_are_ignored(self):
        for path in (
            ".env",
            ".env.local",
            ".env.txt",
            "outputs/generations/sample.json",
            "npc-cookies.txt",
        ):
            with self.subTest(path=path):
                self.assertTrue(self._is_ignored(path))

    def test_the_example_licence_and_runtime_package_are_not_ignored(self):
        for path in (".env.example", "LICENSE", "unity/com.npcsim.runtime/package.json"):
            with self.subTest(path=path):
                self.assertFalse(self._is_ignored(path))


class DockerignoreTests(unittest.TestCase):
    def test_secrets_history_and_outputs_stay_out_of_the_image(self):
        text = _read(".dockerignore")
        for path in (
            ".env",
            ".env.local",
            ".env.txt",
            ".git/config",
            "outputs/v2/sample.json",
            "npc-cookies.txt",
        ):
            with self.subTest(path=path):
                self.assertTrue(dockerignore_excludes(text, path))

    def test_example_licence_and_unity_runtime_reach_the_image(self):
        # include_runtime=true copies unity/com.npcsim.runtime into the export zip.
        text = _read(".dockerignore")
        for path in (
            ".env.example",
            "LICENSE",
            "unity/com.npcsim.runtime/package.json",
            "unity/com.npcsim.runtime/Runtime/NpcController.cs",
            "unity/com.npcsim.runtime/Editor/NpcJsonImporter.cs",
        ):
            with self.subTest(path=path):
                self.assertFalse(dockerignore_excludes(text, path))


class DockerignoreMatcherTests(unittest.TestCase):
    """The matcher must notice the mistakes the real checks above exist to catch."""

    def setUp(self):
        self.real = _read(".dockerignore")

    def test_a_later_negation_that_unprotects_env_files_is_detected(self):
        self.assertTrue(dockerignore_excludes(self.real, ".env.txt"))
        weakened = self.real + "\n!.env.*\n"
        self.assertFalse(dockerignore_excludes(weakened, ".env.txt"))
        self.assertFalse(dockerignore_excludes(weakened, ".env.local"))
        self.assertTrue(dockerignore_excludes(weakened, ".env"))

    def test_a_wildcard_that_swallows_the_unity_package_is_detected(self):
        package = "unity/com.npcsim.runtime/package.json"
        self.assertFalse(dockerignore_excludes(self.real, package))
        for rule in (
            "*",
            "uni*",
            "unity",
            "/unity/",
            "unity/**",
            "**/com.npcsim.runtime",
            "u?ity",
        ):
            with self.subTest(rule=rule):
                broken = self.real + "\n" + rule + "\n"
                self.assertTrue(dockerignore_excludes(broken, package))
                self.assertTrue(
                    dockerignore_excludes(broken, "unity/com.npcsim.runtime/Runtime/NpcController.cs")
                )

    def test_the_last_matching_rule_wins(self):
        self.assertTrue(dockerignore_excludes("a\n!a\na", "a"))
        self.assertFalse(dockerignore_excludes("a\n!a", "a"))
        self.assertTrue(dockerignore_excludes("!a\na", "a"))

    def test_a_negation_reincludes_below_an_excluded_parent(self):
        text = "unity\n!unity/pkg/x.cs"
        self.assertFalse(dockerignore_excludes(text, "unity/pkg/x.cs"))
        self.assertTrue(dockerignore_excludes(text, "unity/other.cs"))

    def test_slashes_and_wildcards(self):
        self.assertTrue(dockerignore_excludes("/outputs/", "outputs/a.json"))
        self.assertFalse(dockerignore_excludes("/outputs/", "x/outputs/a.json"))
        self.assertTrue(dockerignore_excludes("*.log", "a.log"))
        self.assertFalse(dockerignore_excludes("*.log", "dir/a.log"))
        self.assertTrue(dockerignore_excludes("**/*.log", "dir/sub/a.log"))
        self.assertTrue(dockerignore_excludes("**/*.log", "a.log"))
        self.assertTrue(dockerignore_excludes("file?.txt", "file1.txt"))
        self.assertFalse(dockerignore_excludes("file?.txt", "file12.txt"))
        self.assertTrue(dockerignore_excludes("*.py[cod]", "m.pyc"))
        self.assertFalse(dockerignore_excludes("*.py[cod]", "m.pyx"))
        self.assertTrue(dockerignore_excludes("*.py[!cod]", "m.pyx"))
        self.assertTrue(dockerignore_excludes("a/**/b", "a/b"))
        self.assertTrue(dockerignore_excludes("a/**/b", "a/x/y/b"))

    def test_comments_and_blank_lines_exclude_nothing(self):
        text = "# unity\n\n   \n# .env\n"
        self.assertFalse(dockerignore_excludes(text, "unity/x"))
        self.assertFalse(dockerignore_excludes(text, ".env"))

    def test_an_unrelated_double_star_is_judged_by_what_it_matches(self):
        # Not rejected for merely containing "**": it excludes only what it matches.
        text = "**/__pycache__"
        self.assertTrue(dockerignore_excludes(text, "a/__pycache__/m.pyc"))
        self.assertFalse(dockerignore_excludes(text, "unity/com.npcsim.runtime/package.json"))


if __name__ == "__main__":
    unittest.main()
