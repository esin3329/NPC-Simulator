import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from main import app


INDEX_HTML = Path(__file__).resolve().parents[1] / "index.html"
# Inline <script> blocks only (index.html loads no external script).
SCRIPT_BLOCK = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", re.DOTALL)
FORBIDDEN_V2_APIS = (
    ("innerHTML", re.compile(r"\binnerHTML\b")),
    ("outerHTML", re.compile(r"\bouterHTML\b")),
    ("insertAdjacentHTML", re.compile(r"\binsertAdjacentHTML\b")),
    ("eval", re.compile(r"\beval\b")),
    ("new Function", re.compile(r"\bnew\s+Function\b")),
)
DASHBOARD_CSS = INDEX_HTML.parent / "static" / "dashboard.css"
CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
)

# Class tokens: every class="..." attribute (HTML and the HTML strings in scripts), plus JS string literals made
# only of class-shaped words that contain at least one utility such as "text-xs" or "hover:bg-pink-500".
HTML_CLASS_ATTRIBUTE = re.compile(r'\bclass="([^"]*)"')
JS_STRING = re.compile(r'"((?:[^"\\\n]|\\.)*)"|\'((?:[^\'\\\n]|\\.)*)\'|`((?:[^`\\]|\\.)*)`')
TEMPLATE_PART = re.compile(r"\$\{[^}]*\}")
CLASS_SHAPE = re.compile(r"(?:[a-z0-9]+:)*!?-?[a-z][a-z0-9]*(?:-[a-z0-9.]+)*(?:-?\[[^\]\s]+\])?(?:/[0-9]+)?")
UTILITY = re.compile(
    r"(?:[a-z]+:)*(?:bg|text|border|ring|gap|px|py|mt|mb|ml|mr|w|h|min|max|font|grid|rounded|shadow|opacity|flex"
    r"|items|justify|space|p|m|underline|truncate|col|row|tracking|leading|overflow|whitespace|cursor)-.+"
)
BARE_UTILITIES = {"underline", "grid", "flex", "block", "hidden", "truncate", "border", "rounded", "antialiased"}


def class_tokens() -> set[str]:
    html = INDEX_HTML.read_text(encoding="utf-8")
    tokens: set[str] = set()
    for match in HTML_CLASS_ATTRIBUTE.finditer(html):
        tokens.update(TEMPLATE_PART.sub(" ", match.group(1)).split())
    for match in JS_STRING.finditer(html):
        words = TEMPLATE_PART.sub(" ", next(group for group in match.groups() if group is not None)).split()
        if words and all(CLASS_SHAPE.fullmatch(word) for word in words):
            tokens.update(word for word in words if UTILITY.fullmatch(word) or word in BARE_UTILITIES)
    return tokens


def css_selector_pattern(token: str) -> re.Pattern:
    escaped = "".join(char if char.isalnum() or char in "-_" else "\\" + char for char in token)
    return re.compile(r"\." + re.escape(escaped) + r"(?![A-Za-z0-9_\\-])")


def script_blocks() -> list[str]:
    return SCRIPT_BLOCK.findall(INDEX_HTML.read_text(encoding="utf-8"))


def v2_script() -> str:
    blocks = [block for block in script_blocks() if 'byId("v2Content")' in block]
    assert len(blocks) == 1, "expected exactly one v2 script block"
    return blocks[0]


def lucide_script() -> str:
    blocks = [block for block in script_blocks() if "window.lucide" in block]
    assert len(blocks) == 1, "expected exactly one local lucide script block"
    assert 'byId("v2Content")' not in blocks[0] and "lucide.createIcons()" not in blocks[0]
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
        self.assertGreaterEqual(len(blocks), 3)
        self.assertTrue(any("window.lucide" in block for block in blocks), "the local lucide script must be checked too")
        with tempfile.TemporaryDirectory() as directory:
            for number, block in enumerate(blocks):
                path = Path(directory) / f"block{number}.js"
                path.write_text(block, encoding="utf-8")
                with self.subTest(block=number):
                    result = subprocess.run([node, "--check", str(path)], capture_output=True, text=True, timeout=60)
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_page_loads_nothing_from_external_hosts(self):
        html = INDEX_HTML.read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"<script\b[^>]*\bsrc\s*=", html, re.IGNORECASE), "no <script src>, local or remote")
        self.assertIsNone(re.search(r"<link\b[^>]*\bhref\s*=\s*[\"']?(?:https?:)?//", html, re.IGNORECASE))
        self.assertIsNone(re.search(r"(?:src|href)\s*=\s*[\"']?(?:https?:)?//", html, re.IGNORECASE))
        for host in ("cdn.tailwindcss.com", "unpkg.com", "tailwind.config"):
            with self.subTest(host=host):
                self.assertNotIn(host, html)
        self.assertIn('<link rel="stylesheet" href="./static/dashboard.css" />', html)

    def test_local_lucide_renders_every_icon_the_page_uses_with_safe_dom_apis(self):
        html = INDEX_HTML.read_text(encoding="utf-8")
        used = set(re.findall(r'data-lucide="([^"]+)"', html))
        script = lucide_script()
        defined = {a or b for a, b in re.findall(r'^\s*(?:"([a-z-]+)"|([a-z]+)): \[\[', script, re.MULTILINE)}
        self.assertEqual(len(used), 14, sorted(used))
        self.assertLessEqual(used, defined, f"icons without a local definition: {sorted(used - defined)}")
        for name, pattern in FORBIDDEN_V2_APIS:
            with self.subTest(api=name):
                self.assertIsNone(pattern.search(script), f"{name} must not be used in the lucide script")
        for expected in (
            "createElementNS",
            "createIcons()",
            'stroke", "currentColor"',
            'stroke-width", "2"',
            'viewBox", "0 0 24 24"',
            'aria-hidden", "true"',
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, script)
        # v1 asks for icons through the global and needs the renderer to be defined first.
        self.assertLess(html.index("window.lucide"), html.index("lucide.createIcons()"))

    def test_every_utility_class_the_page_uses_is_defined_in_the_local_stylesheet(self):
        css = DASHBOARD_CSS.read_text(encoding="utf-8")
        tokens = class_tokens()
        # Guards the extractor itself: classes that only appear in script strings (STYLE, BADGES, tones).
        self.assertGreater(len(tokens), 150)
        for sentinel in ("bg-cyan/15", "border-rose/60", "focus:ring-cyan/40", "underline-offset-2", "md:max-h-[520px]",
                         "lg:grid-cols-[400px_minmax(0,1fr)]", "text-[11px]", "w-[min(32rem,92vw)]", "glass"):
            self.assertIn(sentinel, tokens)
        for token in sorted(tokens):
            with self.subTest(token=token):
                self.assertRegex(css, css_selector_pattern(token))

    def test_stylesheet_defines_the_theme_and_the_reset(self):
        css = DASHBOARD_CSS.read_text(encoding="utf-8")
        for colour in ("#080a12", "#111725", "#162033", "#25324a", "#30dff2", "#fb4b9b", "#b9f24d", "#f7b955"):
            with self.subTest(colour=colour):
                self.assertIn(colour, css)
        for rule in ("box-sizing: border-box", "0 24px 80px rgba(0,0,0,0.36)", "0 0 32px rgba(48,223,242,0.14)"):
            with self.subTest(rule=rule):
                self.assertIn(rule, css)
        self.assertNotRegex(css, r"@import|url\(\s*[\"']?(?:https?:)?//")

    def test_stylesheet_cascade_lets_accent_and_state_classes_override_their_defaults(self):
        css = DASHBOARD_CSS.read_text(encoding="utf-8")

        def position(token: str) -> int:
            match = css_selector_pattern(token).search(css)
            self.assertIsNotNone(match, f"{token} is not defined")
            return match.start()

        # updateSteps() toggles border-cyan/50 and bg-cyan/5 on .step-item, which keeps border-line bg-void/75.
        self.assertLess(position("border-line"), position("border-cyan/50"))
        self.assertLess(position("bg-void/75"), position("bg-cyan/5"))
        # The same holds for every default theme colour against every accent colour (config order: void, panel,
        # panelSoft, line, then cyan, rose, acid, amber).
        tokens = class_tokens()
        for family in ("border", "bg", "text"):
            defaults = [t for t in tokens if re.fullmatch(rf"{family}-(?:void|panel|panelSoft|line)(?:/\d+)?", t)]
            accents = [t for t in tokens if re.fullmatch(rf"{family}-(?:cyan|rose|acid|amber)(?:/\d+)?", t)]
            for default in defaults:
                for accent in accents:
                    with self.subTest(default=default, accent=accent):
                        self.assertLess(position(default), position(accent))
        # Variants come after the plain utilities, and breakpoints grow: base < hover < focus < disabled < sm < md < lg < xl.
        ordered = [
            "px-3", "hover:text-cyan", "focus:outline-none", "disabled:opacity-50",
            "sm:px-4", "md:block", "lg:px-6", "xl:grid-cols-4",
        ]
        positions = [position(token) for token in ordered]
        self.assertEqual(positions, sorted(positions), ordered)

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

    def test_dashboard_opens_in_projects_and_keeps_legacy_code_generation(self):
        response = self.client.get("/dashboard")
        self.assertEqual(response.status_code, 200)
        html = response.text
        projects = re.search(r'<(?:main|section)\b[^>]*\bid="v2App"[^>]*>', html)
        legacy = re.search(r'<(?:main|section)\b[^>]*\bid="v1App"[^>]*>', html)
        self.assertIsNotNone(projects)
        self.assertIsNotNone(legacy)
        self.assertNotRegex(projects[0], r"\bhidden\b")
        self.assertRegex(legacy[0], r"\bhidden\b")
        self.assertIn('id="generatorForm"', html)
        self.assertIn("C# 코드 생성 (v1)", html)

    def test_project_add_flow_preserves_generation_status_and_actions(self):
        html = self.client.get("/dashboard").text
        for expected in (
            "NPC 추가",
            "v1 번들 가져오기",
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

    def test_dashboard_assets_are_served_locally_with_nosniff(self):
        css = self.client.get("/static/dashboard.css")
        self.assertEqual(css.status_code, 200)
        self.assertTrue(css.headers["content-type"].startswith("text/css"), css.headers["content-type"])
        self.assertEqual(css.headers["x-content-type-options"], "nosniff")
        self.assertIn(".glass", css.text)
        favicon = self.client.get("/favicon.svg")
        self.assertEqual(favicon.status_code, 200)
        self.assertEqual(favicon.headers["x-content-type-options"], "nosniff")

    def test_dashboard_page_carries_a_strict_content_security_policy(self):
        response = self.client.get("/dashboard")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-security-policy"], CSP)
        self.assertNotRegex(response.headers["content-security-policy"], r"https?:|\*")
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        self.assertEqual(response.headers["referrer-policy"], "no-referrer")
        self.assertEqual(response.headers["x-frame-options"], "DENY")


class LandingPageTests(unittest.TestCase):
    def test_home_links_to_the_dashboard_and_loads_same_origin_assets(self):
        with TestClient(app) as client:
            page = client.get("/")
            self.assertEqual(page.status_code, 200)
            self.assertIn('href="/dashboard"', page.text)
            self.assertNotIn('id="generatorForm"', page.text)
            self.assertIn("default-src 'none'", page.headers["content-security-policy"])
            self.assertNotIn("'unsafe-inline'", page.headers["content-security-policy"])

            for attribute, path, media_type in (
                ("href", "/static/landing.css", "text/css"),
                ("src", "/static/landing-hero.svg", "image/svg+xml"),
            ):
                with self.subTest(path=path):
                    self.assertIn(f'{attribute}="{path}"', page.text)
                    asset = client.get(path)
                    self.assertEqual(asset.status_code, 200)
                    self.assertEqual(asset.headers["content-type"].split(";")[0], media_type)
                    self.assertEqual(asset.headers["x-content-type-options"], "nosniff")


if __name__ == "__main__":
    unittest.main()
