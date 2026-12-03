import re
import unittest
from pathlib import Path

DOCKERFILE = Path(__file__).resolve().parent.parent / "Dockerfile"


def instructions(text):
    """Return (INSTRUCTION, argument) pairs, joining line continuations, skipping comments."""
    joined = re.sub(r"\\\s*\n", " ", text)
    result = []
    for line in joined.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        keyword, _, rest = line.partition(" ")
        result.append((keyword.upper(), rest.strip()))
    return result


class DockerfileHardeningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = DOCKERFILE.read_text(encoding="utf-8")
        cls.steps = instructions(cls.text)

    def index_of(self, keyword, predicate=lambda arg: True):
        for index, (name, arg) in enumerate(self.steps):
            if name == keyword and predicate(arg):
                return index
        self.fail(f"no {keyword} instruction matching predicate")

    def test_runs_as_numeric_non_root_user(self):
        users = [arg for name, arg in self.steps if name == "USER"]

        self.assertEqual(users, ["10001:10001"])
        self.assertNotIn(users[-1].split(":")[0], {"root", "0"})
        user_index = self.index_of("USER")
        self.assertLess(user_index, self.index_of("HEALTHCHECK"))
        self.assertLess(user_index, self.index_of("CMD"))
        # Everything that needs root must happen before dropping privileges.
        self.assertLess(self.index_of("RUN", lambda a: "useradd" in a), user_index)
        self.assertLess(self.index_of("RUN", lambda a: "chown" in a), user_index)
        self.assertLess(self.index_of("RUN", lambda a: a.startswith("pip install")), user_index)

    def test_creates_system_account_with_fixed_ids(self):
        group = next(a for n, a in self.steps if n == "RUN" and "groupadd" in a)

        self.assertRegex(group, r"groupadd\s+-r\s+-g\s+10001\s+app")
        useradd = next(a for n, a in self.steps if n == "RUN" and "useradd" in a)
        self.assertRegex(useradd, r"useradd\s+-r\b")
        self.assertRegex(useradd, r"-u\s+10001\b")
        self.assertRegex(useradd, r"-g\s+10001\b")
        self.assertIn("-s /usr/sbin/nologin", useradd)

    def test_only_outputs_directory_is_writable_by_app_user(self):
        run = next(a for n, a in self.steps if n == "RUN" and "/app/outputs" in a)

        self.assertIn("mkdir -p /app/outputs", run)
        self.assertIn("chown 10001:10001 /app/outputs", run)
        self.assertRegex(run, r"chmod 0?7[05]0 /app/outputs")
        self.assertNotRegex(self.text, r"chown\s+(-\w*R\w*|--recursive)")
        for name, arg in self.steps:
            if name == "COPY":
                self.assertNotIn("--chown=10001", arg)
                self.assertNotIn("--chown=app", arg)

    def test_cmd_execs_uvicorn_with_port_default(self):
        cmd = next(a for n, a in self.steps if n == "CMD")

        self.assertIn("exec uvicorn main:app", cmd)
        self.assertIn("${PORT:-8080}", cmd)
        self.assertIn("--host 0.0.0.0", cmd)
        self.assertTrue(cmd.startswith('["sh", "-c"'))

    def test_python_runtime_environment(self):
        env = " ".join(a for n, a in self.steps if n == "ENV")

        for setting in ("PYTHONDONTWRITEBYTECODE=1", "PYTHONUNBUFFERED=1", "PIP_DISABLE_PIP_VERSION_CHECK=1"):
            self.assertIn(setting, env)
        self.assertIn("ENV PORT 8080", self.text)
        self.assertIn("EXPOSE 8080", self.text)

    def test_healthcheck_targets_health_endpoint(self):
        health = next(a for n, a in self.steps if n == "HEALTHCHECK")

        self.assertIn("/api/v1/health", health)

    def test_no_risky_or_interactive_install_commands(self):
        for forbidden in ("sudo", "apt-get", "apt install", "build-essential"):
            self.assertNotIn(forbidden, self.text)
        self.assertNotRegex(self.text, r"(curl|wget)[^\n]*\|\s*(sh|bash)")


if __name__ == "__main__":
    unittest.main()
