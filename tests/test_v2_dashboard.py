import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from main import app


INDEX_HTML = Path(__file__).resolve().parents[1] / "index.html"
# Inline <script> blocks only; the CDN scripts have a src and no body.
SCRIPT_BLOCK = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", re.DOTALL)
FORBIDDEN_V2_APIS = (
    ("innerHTML", re.compile(r"\binnerHTML\b")),
    ("outerHTML", re.compile(r"\bouterHTML\b")),
    ("insertAdjacentHTML", re.compile(r"\binsertAdjacentHTML\b")),
    ("eval", re.compile(r"\beval\b")),
    ("new Function", re.compile(r"\bnew\s+Function\b")),
)


def script_blocks() -> list[str]:
    return SCRIPT_BLOCK.findall(INDEX_HTML.read_text(encoding="utf-8"))


def v2_script() -> str:
    blocks = [block for block in script_blocks() if 'byId("v2Content")' in block]
    assert len(blocks) == 1, "expected exactly one v2 script block"
    return blocks[0]


class V2DashboardScriptTests(unittest.TestCase):
    def test_v2_script_builds_the_page_without_html_strings_or_dynamic_code(self):
        script = v2_script()
        for name, pattern in FORBIDDEN_V2_APIS:
            with self.subTest(api=name):
                self.assertIsNone(pattern.search(script), f"{name} must not be used in the v2 script")

    def test_every_inline_script_passes_node_check(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        blocks = script_blocks()
        self.assertGreaterEqual(len(blocks), 2)
        with tempfile.TemporaryDirectory() as directory:
            for number, block in enumerate(blocks):
                path = Path(directory) / f"block{number}.js"
                path.write_text(block, encoding="utf-8")
                with self.subTest(block=number):
                    result = subprocess.run([node, "--check", str(path)], capture_output=True, text=True, timeout=60)
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_api_key_is_cleared_from_the_input_before_the_request_is_sent(self):
        script = v2_script()
        cleared = script.index('const apiKey = keyInput.value.trim(); keyInput.value = "";')
        sent = script.index('getJson("POST", `${projectPath(project)}/npcs`')
        self.assertLess(cleared, sent)
        # Neither a message nor a node may be built from the key.
        self.assertNotRegex(script, r"(textContent|say|showError|fail)\([^;\n]*\bapiKey\b")

    def test_generation_requests_do_not_wait_in_the_cpu_queue(self):
        script = v2_script()
        self.assertIn("startsJob", script)
        self.assertRegex(script, r"mayCompute = \(method, path\) =>\s*!startsJob\(method, path\)")

    def test_a_start_request_in_flight_cannot_begin_polling_after_leaving_for_v1(self):
        script = v2_script()
        # cancelTracking() counts every call, also when no job is being polled yet.
        cancel = script[script.index("function cancelTracking()"):]
        cancel = cancel[: cancel.index("\n        }\n")]
        self.assertLess(cancel.index("trackingEpoch += 1"), cancel.index("if (!run) return;"))
        # The submit handler remembers the epoch before the request and checks it, and the tab, after the reply.
        remembered = script.index("const submitEpoch = trackingEpoch;")
        sent = script.index('getJson("POST", `${projectPath(project)}/npcs`')
        checked = script.index('if (byId("v2App").hidden || trackingEpoch !== submitEpoch)')
        started = script.index("watch(job);", checked)
        self.assertLess(remembered, sent)
        self.assertLess(sent, checked)
        self.assertLess(checked, started)
        # trackJob itself refuses a hidden dashboard and never leaves a second loop running.
        track = script[script.index("function trackJob("):]
        track = track[: track.index("tracking = run;")]
        self.assertIn("cancelTracking();", track)
        self.assertIn('stale(token) || byId("v2App").hidden', track)


class V2DashboardPageTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_page_keeps_v1_and_offers_v2_generation(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        html = response.text
        for expected in ('id="v1App"', 'id="generatorForm"', 'id="v2App"'):
            with self.subTest(v1=expected):
                self.assertIn(expected, html)
        for expected in (
            '["generate", "NPC 생성"]',
            "generate: generateScreen",
            "/jobs/",
            "client_api_key",
            "type: \"password\"",
            "제출 시 이 입력 칸에서 즉시 지워지며 서버·번들에 저장하지 않고 1회 생성에만 사용됩니다",
            "화면 추적 중단",
            "서버가 이미 접수한 작업은 계속 실행될 수 있습니다",
            "생성된 NPC 열기",
            "NPC 목록 보기",
            "health.checks?.gemini_api_key",
        ):
            with self.subTest(v2=expected):
                self.assertIn(expected, html)

    def test_page_no_longer_says_generation_is_unavailable(self):
        html = self.client.get("/").text
        self.assertNotIn("새 NPC 생성은 아직", html)
        self.assertIn("'NPC 생성'에서 컨셉으로 NPC를 만들거나", html)
        self.assertIn("'NPC 생성'에서 컨셉으로 만들거나 'v1 가져오기'로 v1 번들을 추가할 수 있습니다.", html)

    def test_every_failure_code_the_server_reports_has_a_message(self):
        script = v2_script()
        for code in (
            "timeout",
            "quota_exceeded",
            "api_rejected",
            "generation_failed",
            "conflict",
            "storage_error",
            "interrupted",
            "result_missing",
            "internal_error",
        ):
            with self.subTest(code=code):
                self.assertRegex(script, rf"\b{code}: \"")


if __name__ == "__main__":
    unittest.main()
