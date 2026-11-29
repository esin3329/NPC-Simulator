import io
import json
import os
import inspect
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from google.genai import errors

import bulk_generator
import design_agent
import developer_agent
import gemini_client
import orchestrator as orchestrator_module
import unity_export
from main import app, create_generation_job, generate_npc_assets, get_generation_job
from orchestrator import Orchestrator, load_env_file
from qa_agent import run_qa_agent, run_self_healing_agent
from schemas import GenerateNpcRequest, NPC_BLUEPRINT_RESPONSE_SCHEMA


SAMPLE_BLUEPRINT = {
    "npc_profile": {
        "system_name": "archive_memory_keeper",
        "display_name": "기억 수집가",
        "personality_tags": ["신중함", "집착"],
        "faction": "Archive Wardens",
        "base_states": ["Idle", "Trusting"],
    },
    "dialogue_system": {
        "root_node": "root",
        "nodes": {
            "root": {
                "speaker": "npc",
                "state_context": "Idle",
                "dialogue_text": "기록은 숨을 쉽니다.",
                "options": [
                    {
                        "option_text": "기억을 묻는다",
                        "next_node_id": "trust",
                        "required_conditions": {},
                    }
                ],
            },
            "trust": {
                "speaker": "npc",
                "state_context": "Trusting",
                "dialogue_text": "잃어버린 이름을 찾고 있군요.",
                "options": [],
            },
        },
    },
    "runtime_simulation_sandbox": {
        "validation_status": "READY",
        "agent_conversations": [
            {"turn": 1, "player_action": "인사", "npc_response": "쉿."},
            {"turn": 2, "player_action": "질문", "npc_response": "기록을 보세요."},
            {"turn": 3, "player_action": "설득", "npc_response": "따라오세요."},
        ],
    },
}

VALID_CODE = """```csharp
using UnityEngine;
public class ArchiveMemoryKeeperController : MonoBehaviour {
    enum State { Idle, Trusting }
    public void StartDialogue() {}
    public void ChooseOption(int index) {}
    bool CheckCondition(string key) { return true; }
}
```"""


class ProductRegressionTests(unittest.TestCase):
    def test_health_reports_missing_model_key_and_writable_storage(self):
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            orchestrator = Orchestrator(output_dir=Path(tmpdir))
            with patch.dict(os.environ, {"GEMINI_API_KEY": "", "GOOGLE_API_KEY": ""}, clear=False):
                status = orchestrator.health_status()

        self.assertEqual(status["status"], "degraded")
        self.assertFalse(status["checks"]["gemini_api_key"])
        self.assertTrue(status["checks"]["generation_storage_writable"])

    def test_health_reports_ok_when_model_key_is_configured(self):
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            orchestrator = Orchestrator(output_dir=Path(tmpdir))
            with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key", "GOOGLE_API_KEY": ""}, clear=False):
                status = orchestrator.health_status()

        self.assertEqual(status["status"], "ok")
        self.assertTrue(status["checks"]["gemini_api_key"])
        self.assertTrue(status["checks"]["generation_storage_writable"])

    def test_generate_returns_503_when_model_key_is_missing(self):
        request = GenerateNpcRequest(user_prompt="테스트 NPC")

        with patch("main.orchestrator.has_model_api_key", return_value=False):
            with self.assertRaises(HTTPException) as raised:
                generate_npc_assets(request)

        self.assertEqual(raised.exception.status_code, 503)
        self.assertIn("client_api_key", raised.exception.detail)

    def test_mocked_pipeline_saves_successful_generation(self):
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            orchestrator = Orchestrator(output_dir=Path(tmpdir))
            with patch.object(
                orchestrator_module,
                "run_design_agent",
                return_value=json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False),
            ), patch.object(
                orchestrator_module,
                "run_developer_agent",
                return_value=VALID_CODE,
            ), patch.object(
                orchestrator_module,
                "run_bulk_generator",
                return_value=["기록은 아직 젖어 있습니다."],
            ):
                result = orchestrator.execute_pipeline(GenerateNpcRequest(user_prompt="테스트 NPC"))
                saved = orchestrator.get_generation(result["generation_id"])
                listed = orchestrator.list_generations()

        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(result["qa_report"]["status"], "PASSED")
        self.assertEqual(result["qa_report"]["issue_count"], 0)
        self.assertEqual(result["summary"]["display_name"], "기억 수집가")
        self.assertEqual(result["summary"]["state_count"], 2)
        self.assertEqual(result["summary"]["dialogue_count"], 3)
        self.assertEqual(result["unity_metadata"]["recommended_filename"], "ArchiveMemoryKeeperController.cs")
        self.assertIsNotNone(saved)
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["summary"]["qa_status"], "PASSED")

    def test_generation_job_api_completes_and_exposes_result(self):
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            test_orchestrator = Orchestrator(output_dir=Path(tmpdir))
            with patch("main.orchestrator", test_orchestrator), patch.dict(
                os.environ,
                {"GEMINI_API_KEY": "test-key", "GOOGLE_API_KEY": ""},
                clear=False,
            ), patch.object(
                orchestrator_module,
                "run_design_agent",
                return_value=json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False),
            ), patch.object(
                orchestrator_module,
                "run_developer_agent",
                return_value=VALID_CODE,
            ), patch.object(
                orchestrator_module,
                "run_bulk_generator",
                return_value=["기록은 아직 젖어 있습니다."],
            ):
                job = create_generation_job(GenerateNpcRequest(user_prompt="테스트 NPC"))
                for _ in range(50):
                    current = get_generation_job(job["job_id"])
                    if current["status"] == "COMPLETED":
                        break
                    time.sleep(0.02)

        self.assertEqual(current["status"], "COMPLETED")
        self.assertEqual(current["stage"], "saved")
        self.assertEqual(current["result"]["status"], "SUCCESS")
        self.assertIsNotNone(current["generation_id"])

    def test_client_api_key_is_used_but_not_saved(self):
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            orchestrator = Orchestrator(output_dir=Path(tmpdir))
            request = GenerateNpcRequest(user_prompt="테스트 NPC", client_api_key="client-secret-key")
            with patch.dict(os.environ, {"GEMINI_API_KEY": "", "GOOGLE_API_KEY": ""}, clear=False), patch.object(
                orchestrator_module,
                "run_design_agent",
                return_value=json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False),
            ) as design, patch.object(
                orchestrator_module,
                "run_developer_agent",
                return_value=VALID_CODE,
            ) as developer, patch.object(
                orchestrator_module,
                "run_bulk_generator",
                return_value=["기록은 아직 젖어 있습니다."],
            ) as bulk:
                result = orchestrator.execute_pipeline(request)
                saved = orchestrator.get_generation(result["generation_id"])

        design.assert_called()
        developer.assert_called()
        bulk.assert_called()
        self.assertEqual(design.call_args.kwargs["api_key"], "client-secret-key")
        self.assertEqual(developer.call_args.kwargs["api_key"], "client-secret-key")
        self.assertEqual(bulk.call_args.kwargs["api_key"], "client-secret-key")
        serialized = json.dumps(saved)
        self.assertNotIn("client-secret-key", serialized)
        self.assertNotIn("client_api_key", serialized)

    def test_active_job_limit_returns_429(self):
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            test_orchestrator = Orchestrator(output_dir=Path(tmpdir))
            test_orchestrator.max_active_jobs = 0
            with patch("main.orchestrator", test_orchestrator), patch.dict(
                os.environ,
                {"GEMINI_API_KEY": "test-key", "GOOGLE_API_KEY": ""},
                clear=False,
            ):
                with self.assertRaises(HTTPException) as raised:
                    create_generation_job(GenerateNpcRequest(user_prompt="테스트 NPC"))

        self.assertEqual(raised.exception.status_code, 429)

    def test_generation_can_run_without_persistent_storage(self):
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            orchestrator = Orchestrator(output_dir=Path(tmpdir))
            orchestrator.persist_generations = False
            with patch.object(
                orchestrator_module,
                "run_design_agent",
                return_value=json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False),
            ), patch.object(
                orchestrator_module,
                "run_developer_agent",
                return_value=VALID_CODE,
            ), patch.object(
                orchestrator_module,
                "run_bulk_generator",
                return_value=["기록은 아직 젖어 있습니다."],
            ):
                result = orchestrator.execute_pipeline(GenerateNpcRequest(user_prompt="테스트 NPC"))

        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(orchestrator.list_generations(), [])

    def test_qa_agent_flags_invalid_assets(self):
        bad_blueprint = json.dumps(
            {
                "npc_profile": {},
                "dialogue_system": {"root_node": "missing", "nodes": {}},
                "runtime_simulation_sandbox": {"agent_conversations": []},
            }
        )
        report = run_qa_agent(bad_blueprint, "public class Broken {}")

        self.assertEqual(report["status"], "FAILED")
        self.assertGreater(report["issue_count"], 0)
        self.assertFalse(report["dialogue_tree_valid"])
        self.assertFalse(report["unity_code_valid"])

    def test_bulk_generator_parses_json_list_response(self):
        class Response:
            text = '["첫 번째 대사", "두 번째 대사"]'

        class Models:
            def generate_content(self, **kwargs):
                return Response()

        class Client:
            models = Models()

            def __init__(self, **kwargs):
                pass

        with patch.object(gemini_client.genai, "Client", Client):
            result = bulk_generator.run_bulk_generator("{}")

        self.assertEqual(result, ["첫 번째 대사", "두 번째 대사"])

    def test_dockerfile_uses_default_port_and_health_endpoint(self):
        dockerfile = Path("Dockerfile").read_text(encoding="utf-8")

        self.assertIn("EXPOSE 8080", dockerfile)
        self.assertIn("ENV PORT 8080", dockerfile)
        self.assertIn("HEALTHCHECK", dockerfile)
        self.assertIn("/api/v1/health", dockerfile)
        self.assertIn("${PORT:-8080}", dockerfile)

    def test_environment_example_documents_model_key_without_hiding_it(self):
        env_example = Path(".env.example").read_text(encoding="utf-8")
        gitignore = Path(".gitignore").read_text(encoding="utf-8")
        dockerignore = Path(".dockerignore").read_text(encoding="utf-8")

        self.assertIn("GEMINI_API_KEY=", env_example)
        self.assertIn("GOOGLE_API_KEY=", env_example)
        self.assertIn(".env.*", gitignore)
        self.assertIn("!.env.example", gitignore)
        self.assertIn(".env", dockerignore)
        self.assertIn(".venv", dockerignore)
        self.assertIn("outputs", dockerignore)

    def test_gemini_response_schema_avoids_unsupported_additional_properties(self):
        serialized_schema = json.dumps(NPC_BLUEPRINT_RESPONSE_SCHEMA)

        self.assertNotIn("additionalProperties", serialized_schema)

    def test_design_agent_uses_prompt_contract_for_dynamic_dialogue_nodes(self):
        source = inspect.getsource(design_agent.run_design_agent)

        self.assertNotIn("response_schema=", source)
        self.assertIn("dialogue_system.nodes must be a non-empty object", source)

    def test_env_file_loader_reads_model_key_without_overriding_existing_env(self):
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            env_path = Path(tmpdir) / ".env"
            env_path.write_text(
                "\n".join(
                    [
                        "# local secrets",
                        'GEMINI_API_KEY="from-env-file"',
                        "GOOGLE_API_KEY=from-google-file",
                    ]
                ),
                encoding="utf-8",
            )

            with patch.dict(os.environ, {"GOOGLE_API_KEY": "already-set"}, clear=True):
                load_env_file(env_path)
                self.assertEqual(os.environ["GEMINI_API_KEY"], "from-env-file")
                self.assertEqual(os.environ["GOOGLE_API_KEY"], "already-set")

    def test_generation_lookup_rejects_path_traversal_and_ignores_bad_json(self):
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            output_dir = Path(tmpdir)
            orchestrator = Orchestrator(output_dir=output_dir)
            valid_payload = {
                "generation_id": "valid-generation",
                "created_at": "2026-05-30T00:00:00+00:00",
                "status": "SUCCESS",
                "metrics": {},
                "input": {},
            }
            output_dir.mkdir(parents=True, exist_ok=True)
            (output_dir / "valid-generation.json").write_text(json.dumps(valid_payload), encoding="utf-8")
            (output_dir / "broken-generation.json").write_text("{not valid json", encoding="utf-8")

            self.assertIsNone(orchestrator.get_generation("../valid-generation"))
            self.assertIsNone(orchestrator.get_generation("nested/valid-generation"))
            self.assertIsNone(orchestrator.get_generation("nested\\valid-generation"))
            self.assertIsNone(orchestrator.get_generation("broken-generation"))
            self.assertEqual(orchestrator.get_generation("valid-generation")["status"], "SUCCESS")
            self.assertEqual(
                [item["generation_id"] for item in orchestrator.list_generations()],
                ["valid-generation"],
            )

    def test_qa_ignores_ellipsis_and_parens_inside_dialogue_strings(self):
        code = VALID_CODE.replace(
            "enum State { Idle, Trusting }",
            'enum State { Idle, Trusting }\n    string line = "그건... 잊혀진 기록이야 :)";\n    char open = \'(\';',
        )
        report = run_qa_agent(json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False), code)

        self.assertEqual(report["issues"], [])
        self.assertEqual(report["status"], "PASSED")

    def test_qa_still_flags_placeholder_comments_and_real_imbalance(self):
        todo_code = VALID_CODE.replace("public void StartDialogue() {}", "public void StartDialogue() { // TODO\n }")
        report = run_qa_agent(json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False), todo_code)
        self.assertIn("Generated C# code contains placeholder text.", report["issues"])

        broken_code = VALID_CODE.replace("public void ChooseOption(int index) {}", "public void ChooseOption(int index) {")
        report = run_qa_agent(json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False), broken_code)
        self.assertTrue(any(issue.startswith("Unbalanced delimiters") for issue in report["issues"]))

    def test_qa_handles_nested_strings_inside_interpolation_holes(self):
        from qa_agent import _strip_literals

        snippets = [
            'var s = $"{name}: {(ok ? "그건..." : "")}";',
            'var t = $"{F("(")}";',
            'var u = $@"C:\\{dir}\\{(a ? "x)" : "y")}";',
            'var v = $"{{literal}} {value:0.00}";',
            'var w = @"say ""hi..."" (";',
            "char c = '\"'; char d = '(';",
        ]
        for snippet in snippets:
            stripped = _strip_literals(snippet, keep_comments=False)
            self.assertNotIn("...", stripped, snippet)
            self.assertEqual(stripped.count("("), stripped.count(")"), f"{snippet} -> {stripped}")

        code = VALID_CODE.replace(
            "enum State { Idle, Trusting }",
            'enum State { Idle, Trusting }\n    string Line(bool ok) { return $"{name}: {(ok ? "그건..." : F("("))}"; }',
        )
        report = run_qa_agent(json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False), code)
        self.assertEqual(report["issues"], [])

    def test_qa_allows_doc_comments_with_ellipsis_but_flags_bare_ellipsis_comment(self):
        documented = VALID_CODE.replace(
            "public void StartDialogue() {}",
            "/// <summary>Waits for player...</summary>\n    public void StartDialogue() {}",
        )
        report = run_qa_agent(json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False), documented)
        self.assertEqual(report["issues"], [])

        stubbed = VALID_CODE.replace("public void StartDialogue() {}", "public void StartDialogue() {\n        // ...\n    }")
        report = run_qa_agent(json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False), stubbed)
        self.assertIn("Generated C# code contains placeholder text.", report["issues"])

    def test_strip_code_fence_prefers_unity_controller_block(self):
        from qa_agent import strip_code_fence

        wrapped = "Usage:\n```csharp\nnpc.StartDialogue();\n```\nController:\n" + VALID_CODE
        cleaned = strip_code_fence(wrapped)

        self.assertTrue(cleaned.startswith("using UnityEngine;"))

    def test_quota_and_key_errors_get_specific_safe_messages(self):
        from google.genai import errors as genai_errors

        from orchestrator import (
            API_KEY_REJECTED_MESSAGE,
            GENERATION_FAILED_MESSAGE,
            QUOTA_EXCEEDED_MESSAGE,
            public_error_message,
        )

        quota = genai_errors.ClientError(429, {"error": {"message": "secret quota detail"}})
        rejected = genai_errors.ClientError(403, {"error": {"message": "secret key detail"}})
        server = genai_errors.ServerError(500, {"error": {"message": "secret server detail"}})

        self.assertEqual(public_error_message(quota), QUOTA_EXCEEDED_MESSAGE)
        self.assertIn("429", public_error_message(quota))  # dashboard shows its quota hint on "429"
        self.assertEqual(public_error_message(rejected), API_KEY_REJECTED_MESSAGE.format(code=403))
        self.assertEqual(public_error_message(server), GENERATION_FAILED_MESSAGE)
        self.assertEqual(public_error_message(RuntimeError("boom")), GENERATION_FAILED_MESSAGE)

        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            test_orchestrator = Orchestrator(output_dir=Path(tmpdir))
            with patch("main.orchestrator", test_orchestrator), patch.dict(
                os.environ, {"GEMINI_API_KEY": "test-key", "GOOGLE_API_KEY": ""}, clear=False
            ), patch.object(orchestrator_module, "run_design_agent", side_effect=quota), self.assertLogs(
                "npc_simulator", level="ERROR"
            ):
                with self.assertRaises(HTTPException) as raised:
                    generate_npc_assets(GenerateNpcRequest(user_prompt="테스트 NPC"))

        self.assertEqual(raised.exception.status_code, 502)
        self.assertEqual(raised.exception.detail, QUOTA_EXCEEDED_MESSAGE)
        self.assertNotIn("secret", raised.exception.detail)

    def test_job_message_reflects_persistence_setting(self):
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            orchestrator = Orchestrator(output_dir=Path(tmpdir))
            orchestrator.persist_generations = False
            with patch.object(
                orchestrator_module, "run_design_agent", return_value=json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False)
            ), patch.object(orchestrator_module, "run_developer_agent", return_value=VALID_CODE), patch.object(
                orchestrator_module, "run_bulk_generator", return_value=[]
            ):
                job = orchestrator.create_generation_job(GenerateNpcRequest(user_prompt="테스트 NPC"))
                for _ in range(50):
                    current = orchestrator.get_generation_job(job["job_id"])
                    if current["status"] == "COMPLETED":
                        break
                    time.sleep(0.02)

        self.assertEqual(current["status"], "COMPLETED")
        self.assertEqual(current["stage"], "saved")
        self.assertNotIn("saved", current["message"].lower())

    def test_strip_code_fence_drops_prose_around_fenced_block(self):
        from qa_agent import strip_code_fence

        wrapped = f"Here is the controller:\n{VALID_CODE}\nHope this helps!"
        cleaned = strip_code_fence(wrapped)

        self.assertTrue(cleaned.startswith("using UnityEngine;"))
        self.assertNotIn("```", cleaned)
        self.assertNotIn("Hope this helps", cleaned)

    def test_blueprint_with_unknown_state_context_is_retried_with_feedback(self):
        bad_blueprint = json.loads(json.dumps(SAMPLE_BLUEPRINT))
        bad_blueprint["dialogue_system"]["nodes"]["trust"]["state_context"] = "Angry"
        responses = [json.dumps(bad_blueprint, ensure_ascii=False), json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False)]

        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            orchestrator = Orchestrator(output_dir=Path(tmpdir))
            with patch.object(orchestrator_module, "run_design_agent", side_effect=responses) as design, patch.object(
                orchestrator_module, "run_developer_agent", return_value=VALID_CODE
            ), patch.object(orchestrator_module, "run_bulk_generator", return_value=[]):
                result = orchestrator.execute_pipeline(GenerateNpcRequest(user_prompt="테스트 NPC"))

        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(design.call_count, 2)
        self.assertIsNone(design.call_args_list[0].kwargs["previous_error"])
        self.assertIn("Angry", design.call_args_list[1].kwargs["previous_error"])

    def test_self_healing_is_skipped_when_only_blueprint_issues_remain(self):
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            orchestrator = Orchestrator(output_dir=Path(tmpdir))
            blueprint_only_failure = run_qa_agent("{}", VALID_CODE)
            with patch.object(
                orchestrator_module, "run_design_agent", return_value=json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False)
            ), patch.object(orchestrator_module, "run_developer_agent", return_value=VALID_CODE), patch.object(
                orchestrator_module, "run_qa_agent", return_value=blueprint_only_failure
            ), patch.object(orchestrator_module, "run_self_healing_agent") as healer, patch.object(
                orchestrator_module, "run_bulk_generator", return_value=[]
            ):
                result = orchestrator.execute_pipeline(GenerateNpcRequest(user_prompt="테스트 NPC"))

        healer.assert_not_called()
        self.assertEqual(result["status"], "NEEDS_REVIEW")
        self.assertEqual(result["metrics"]["healing_attempts"], 0)

    def test_sync_generate_shares_active_job_limit(self):
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            test_orchestrator = Orchestrator(output_dir=Path(tmpdir))
            test_orchestrator.max_active_jobs = 0
            with patch("main.orchestrator", test_orchestrator), patch.dict(
                os.environ, {"GEMINI_API_KEY": "test-key", "GOOGLE_API_KEY": ""}, clear=False
            ), patch.object(orchestrator_module, "run_design_agent") as design:
                with self.assertRaises(HTTPException) as raised:
                    generate_npc_assets(GenerateNpcRequest(user_prompt="테스트 NPC"))

        self.assertEqual(raised.exception.status_code, 429)
        design.assert_not_called()
        self.assertEqual(test_orchestrator._active_sync_runs, 0)

    def test_sync_generate_hides_internal_error_details(self):
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            test_orchestrator = Orchestrator(output_dir=Path(tmpdir))
            with patch("main.orchestrator", test_orchestrator), patch.dict(
                os.environ, {"GEMINI_API_KEY": "test-key", "GOOGLE_API_KEY": ""}, clear=False
            ), patch.object(
                orchestrator_module, "run_design_agent", side_effect=RuntimeError("secret upstream detail")
            ), self.assertLogs("npc_simulator", level="ERROR"):
                with self.assertRaises(HTTPException) as raised:
                    generate_npc_assets(GenerateNpcRequest(user_prompt="테스트 NPC"))

        self.assertEqual(raised.exception.status_code, 500)
        self.assertNotIn("secret upstream detail", raised.exception.detail)
        self.assertEqual(test_orchestrator._active_sync_runs, 0)

    def test_finished_jobs_are_pruned(self):
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            orchestrator = Orchestrator(output_dir=Path(tmpdir))
        orchestrator.max_finished_jobs = 2
        for index in range(5):
            job_id = f"job-{index}"
            orchestrator._jobs[job_id] = {"job_id": job_id, "status": "RUNNING"}
            orchestrator._set_job(job_id, status="COMPLETED", result={"large": "payload"})
        orchestrator._jobs["running"] = {"job_id": "running", "status": "RUNNING"}

        with orchestrator._jobs_lock:
            orchestrator._prune_jobs_locked()

        self.assertEqual(sorted(orchestrator._jobs), ["job-3", "job-4", "running"])

        orchestrator.job_ttl_seconds = -1
        with orchestrator._jobs_lock:
            orchestrator._prune_jobs_locked()
        self.assertEqual(list(orchestrator._jobs), ["running"])

    def test_persistence_defaults_off_on_cloud_run(self):
        env = {key: value for key, value in os.environ.items() if key != "PERSIST_GENERATIONS"}
        with patch.dict(os.environ, {**env, "K_SERVICE": "npc-simulator"}, clear=True):
            self.assertFalse(Orchestrator(output_dir=Path("unused")).persist_generations)
        with patch.dict(os.environ, {**env, "K_SERVICE": "npc-simulator", "PERSIST_GENERATIONS": "true"}, clear=True):
            self.assertTrue(Orchestrator(output_dir=Path("unused")).persist_generations)
        env.pop("K_SERVICE", None)
        with patch.dict(os.environ, env, clear=True):
            self.assertTrue(Orchestrator(output_dir=Path("unused")).persist_generations)



class FakeGemini:
    """Stands in for genai.Client. Each outcome is returned as text, or raised if it is an exception."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes) or ["[]"]
        self.client_kwargs = []
        self.calls = []

    def __call__(self, **kwargs):
        self.client_kwargs.append(kwargs)
        return type("Client", (), {"models": self})()

    def generate_content(self, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(outcome, BaseException):
            raise outcome
        return type("Response", (), {"text": outcome})()


def api_error(code):
    return errors.APIError(code, {"error": {"code": code, "message": "upstream detail", "status": "X"}})


class GeminiClientTests(unittest.TestCase):
    def setUp(self):
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("GEMINI_") and key != "GOOGLE_GENAI_API_VERSION"
        }
        env_patch = patch.dict(os.environ, env, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        sleep_patch = patch.object(gemini_client.time, "sleep")
        self.sleep = sleep_patch.start()
        self.addCleanup(sleep_patch.stop)

    def call_every_agent(self, fake):
        with patch.object(gemini_client.genai, "Client", fake):
            design_agent.run_design_agent("컨셉", api_key="client-secret-key")
            developer_agent.run_developer_agent("{}", api_key="client-secret-key")
            run_self_healing_agent("{}", "code", {"issues": []}, api_key="client-secret-key")
            bulk_generator.run_bulk_generator("{}", api_key="client-secret-key")

    def test_all_agents_share_default_model_timeout_and_api_key(self):
        fake = FakeGemini()
        self.call_every_agent(fake)

        self.assertEqual([call["model"] for call in fake.calls], ["gemini-2.5-flash"] * 4)
        self.assertEqual([kwargs["api_key"] for kwargs in fake.client_kwargs], ["client-secret-key"] * 4)
        self.assertEqual([kwargs["http_options"].timeout for kwargs in fake.client_kwargs], [120_000] * 4)
        # SDK-level retries stay off so attempts are not multiplied.
        self.assertTrue(all(kwargs["http_options"].retry_options is None for kwargs in fake.client_kwargs))

    def test_all_agents_follow_model_and_timeout_environment(self):
        os.environ.update({"GEMINI_MODEL": "gemini-test-model", "GEMINI_TIMEOUT_SECONDS": "45"})
        fake = FakeGemini()
        self.call_every_agent(fake)

        self.assertEqual([call["model"] for call in fake.calls], ["gemini-test-model"] * 4)
        self.assertEqual([kwargs["http_options"].timeout for kwargs in fake.client_kwargs], [45_000] * 4)

    def test_agent_sources_do_not_call_the_sdk_directly(self):
        for name in ("design_agent.py", "developer_agent.py", "qa_agent.py", "bulk_generator.py"):
            source = Path(name).read_text(encoding="utf-8")
            self.assertNotIn("genai.Client", source, name)
            self.assertNotIn("gemini-2.5", source, name)

    def test_without_client_key_the_sdk_reads_the_environment(self):
        fake = FakeGemini("ok")
        with patch.object(gemini_client.genai, "Client", fake):
            gemini_client.generate_text("prompt", None)

        self.assertNotIn("api_key", fake.client_kwargs[0])

    def test_invalid_or_too_small_settings_fall_back_safely(self):
        with patch.dict(os.environ, {"GEMINI_TIMEOUT_SECONDS": "abc", "GEMINI_MAX_RETRIES": "nan"}):
            with self.assertLogs("npc_simulator", level="WARNING"):
                self.assertEqual(gemini_client.get_timeout_seconds(), 120.0)
                self.assertEqual(gemini_client.get_max_retries(), 2)
        with patch.dict(os.environ, {"GEMINI_TIMEOUT_SECONDS": "1", "GEMINI_MAX_RETRIES": "-3", "GEMINI_MODEL": "  "}):
            self.assertEqual(gemini_client.get_timeout_seconds(), gemini_client.MIN_TIMEOUT_SECONDS)
            self.assertEqual(gemini_client.get_max_retries(), 0)
            self.assertEqual(gemini_client.get_model_name(), "gemini-2.5-flash")

    def test_transient_errors_are_retried_with_exponential_backoff(self):
        os.environ["GEMINI_MAX_RETRIES"] = "4"
        fake = FakeGemini(
            api_error(429),
            api_error(503),
            gemini_client.httpx2.ReadTimeout("slow"),
            gemini_client.httpx2.RemoteProtocolError("server hung up"),
            "done",
        )
        with patch.object(gemini_client.genai, "Client", fake), patch.object(
            gemini_client.random, "uniform", return_value=0
        ), self.assertLogs("npc_simulator", level="WARNING") as logs:
            result = gemini_client.generate_text("prompt", None, api_key="client-secret-key")

        self.assertEqual(result, "done")
        self.assertEqual(len(fake.calls), 5)
        self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [1, 2, 4, 8])
        logged = "\n".join(logs.output)
        self.assertNotIn("client-secret-key", logged)
        self.assertNotIn("upstream detail", logged)

    def test_retries_stop_at_the_configured_maximum(self):
        for configured, expected_calls in (("0", 1), ("1", 2), ("", 3)):
            os.environ["GEMINI_MAX_RETRIES"] = configured
            fake = FakeGemini(api_error(500))
            with patch.object(gemini_client.genai, "Client", fake), patch.object(gemini_client.logger, "warning"):
                with self.assertRaises(errors.APIError):
                    gemini_client.generate_text("prompt", None)
            self.assertEqual(len(fake.calls), expected_calls, configured)

    def test_permanent_errors_are_not_retried(self):
        permanent = [api_error(code) for code in (400, 401, 403, 404)]
        permanent += [ValueError("bad config"), gemini_client.httpx2.LocalProtocolError("illegal header")]
        for error in permanent:
            fake = FakeGemini(error)
            with patch.object(gemini_client.genai, "Client", fake):
                with self.assertRaises(type(error)):
                    gemini_client.generate_text("prompt", None)
            self.assertEqual(len(fake.calls), 1, repr(error))
        self.sleep.assert_not_called()

    def test_api_version_stays_v1beta_unless_the_sdk_variable_is_set(self):
        fake = FakeGemini("ok")
        with patch.object(gemini_client.genai, "Client", fake):
            gemini_client.generate_text("prompt", None)
            os.environ["GOOGLE_GENAI_API_VERSION"] = "v1"
            gemini_client.generate_text("prompt", None)

        self.assertEqual(fake.client_kwargs[0]["http_options"].api_version, "v1beta")
        self.assertIsNone(fake.client_kwargs[1]["http_options"].api_version)

    def test_last_api_error_is_reraised_for_public_error_mapping(self):
        for code in (429, 403):
            error = api_error(code)
            with patch.object(gemini_client.genai, "Client", FakeGemini(error)), patch.object(
                gemini_client.logger, "warning"
            ):
                with self.assertRaises(errors.APIError) as raised:
                    gemini_client.generate_text("prompt", None)

            self.assertIs(raised.exception, error)
            self.assertIn(str(code), orchestrator_module.public_error_message(raised.exception))

    def test_empty_model_response_becomes_empty_text(self):
        with patch.object(gemini_client.genai, "Client", FakeGemini(None)):
            self.assertEqual(gemini_client.generate_text("prompt", None), "")


class PackagingTests(unittest.TestCase):
    def test_requirements_are_pinned_to_exact_versions(self):
        lines = [
            line.strip()
            for line in Path("requirements.txt").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")
        ]

        for line in lines:
            self.assertRegex(line, r"^[A-Za-z0-9._-]+==\d+(\.\d+)+$")
        names = {line.split("==")[0] for line in lines}
        self.assertEqual(names, {"google-genai", "pydantic", "fastapi", "uvicorn"})

    def test_dockerfile_does_not_install_a_compiler_toolchain(self):
        dockerfile = Path("Dockerfile").read_text(encoding="utf-8")

        self.assertNotIn("build-essential", dockerfile)
        self.assertNotIn("apt-get", dockerfile)

    def test_ci_runs_the_suite_on_the_docker_python_version(self):
        workflow = Path(".github/workflows/test.yml").read_text(encoding="utf-8")
        dockerfile = Path("Dockerfile").read_text(encoding="utf-8")

        self.assertIn('python-version: "3.11"', workflow)
        self.assertIn("FROM python:3.11", dockerfile)
        self.assertIn("pip install -r requirements.txt", workflow)
        self.assertIn("python -m unittest discover -s tests", workflow)

    def test_gemini_settings_and_export_are_documented(self):
        env_example = Path(".env.example").read_text(encoding="utf-8")
        readme = Path("README.md").read_text(encoding="utf-8")

        for name in ("GEMINI_MODEL", "GEMINI_TIMEOUT_SECONDS", "GEMINI_MAX_RETRIES"):
            self.assertIn(f"{name}=", env_example)
            self.assertIn(name, readme)
        self.assertIn("/export.zip", readme)


EXPORT_FILES = {
    "ArchiveMemoryKeeperController.cs",
    "blueprint.json",
    "bonus_dialogues.json",
    "qa_report.json",
    "README.txt",
}


def sample_bundle(**overrides):
    blueprint = json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False)
    bundle = {
        "generation_id": "sample",
        "code": VALID_CODE,
        "blueprint": blueprint,
        "qa_report": run_qa_agent(blueprint, VALID_CODE),
        "bonus_assets": ["기록은 아직 젖어 있습니다."],
    }
    bundle.update(overrides)
    return bundle


def unzip(content):
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return {name: archive.read(name).decode("utf-8") for name in archive.namelist()}


class UnityExportTests(unittest.TestCase):
    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(tmpdir.cleanup)
        self.orchestrator = Orchestrator(output_dir=Path(tmpdir.name))
        self.orchestrator.persist_generations = True
        orchestrator_patch = patch("main.orchestrator", self.orchestrator)
        orchestrator_patch.start()
        self.addCleanup(orchestrator_patch.stop)
        self.client = TestClient(app)

    def assert_unity_zip(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "application/zip")
        self.assertEqual(
            response.headers["content-disposition"],
            'attachment; filename="ArchiveMemoryKeeperController_unity.zip"',
        )
        files = unzip(response.content)
        self.assertEqual(set(files), EXPORT_FILES)
        return files

    def test_saved_generation_exports_as_unity_zip(self):
        self.orchestrator._save_generation("sample", {"input": {"user_prompt": "비공개 컨셉"}, **sample_bundle()})

        files = self.assert_unity_zip(self.client.get("/api/v1/generations/sample/export.zip"))

        code = files["ArchiveMemoryKeeperController.cs"]
        self.assertTrue(code.startswith("using UnityEngine;"))
        self.assertNotIn("```", code)
        self.assertEqual(json.loads(files["blueprint.json"]), SAMPLE_BLUEPRINT)
        self.assertEqual(json.loads(files["bonus_dialogues.json"]), ["기록은 아직 젖어 있습니다."])
        self.assertEqual(json.loads(files["qa_report.json"])["status"], "PASSED")
        self.assertIn("ArchiveMemoryKeeperController.cs", files["README.txt"])
        self.assertIn("StartDialogue()", files["README.txt"])
        self.assertNotIn("비공개 컨셉", "".join(files.values()))

    def test_export_of_unknown_generation_returns_404(self):
        response = self.client.get("/api/v1/generations/missing/export.zip")

        self.assertEqual(response.status_code, 404)

    def test_posted_bundle_exports_without_server_storage(self):
        self.orchestrator.persist_generations = False
        bundle = sample_bundle(client_api_key="client-secret-key", input={"user_prompt": "비공개 컨셉"})

        files = self.assert_unity_zip(self.client.post("/api/v1/export.zip", json=bundle))

        everything = "".join(files.values())
        self.assertNotIn("client-secret-key", everything)
        self.assertNotIn("비공개 컨셉", everything)
        self.assertEqual(list(self.orchestrator.output_dir.glob("*")), [])

    def test_posted_bundle_values_cannot_choose_zip_entry_names(self):
        blueprint = json.loads(json.dumps(SAMPLE_BLUEPRINT))
        blueprint["npc_profile"]["system_name"] = "../../evil"
        bundle = sample_bundle(
            blueprint=blueprint,
            code="using UnityEngine; // class ../../Evil",
            unity_metadata={"recommended_filename": "../../evil.cs", "class_name": "../../evil"},
        )

        response = self.client.post("/api/v1/export.zip", json=bundle)

        self.assertEqual(response.status_code, 200)
        expected = (EXPORT_FILES - {"ArchiveMemoryKeeperController.cs"}) | {"EvilController.cs"}
        self.assertEqual(set(unzip(response.content)), expected)

    def test_raw_text_bonus_dialogues_stay_valid_json(self):
        response = self.client.post("/api/v1/export.zip", json=sample_bundle(bonus_assets="대사 하나, 대사 둘"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            json.loads(unzip(response.content)["bonus_dialogues.json"]), {"raw_text": "대사 하나, 대사 둘"}
        )

    def test_export_readme_lists_unresolved_qa_issues(self):
        report = run_qa_agent(
            json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False), "public class Broken : MonoBehaviour {}"
        )

        response = self.client.post("/api/v1/export.zip", json=sample_bundle(qa_report=report))

        readme = unzip(response.content)["README.txt"]
        self.assertIn("FAILED", readme)
        self.assertIn("Missing UnityEngine import", readme)

    def test_unexportable_bundles_are_rejected(self):
        for overrides in ({"code": ""}, {"code": "```csharp\n```"}, {"blueprint": "{}"}, {"blueprint": "not json"}):
            response = self.client.post("/api/v1/export.zip", json=sample_bundle(**overrides))
            self.assertEqual(response.status_code, 422, overrides)

        # A failed design stage saves exactly this shape.
        self.orchestrator._save_generation("failed", {"code": "", "blueprint": "{}"})
        self.assertEqual(self.client.get("/api/v1/generations/failed/export.zip").status_code, 422)

        lone_surrogate = json.dumps(sample_bundle(code="class A {} // \ud800"))
        response = self.client.post(
            "/api/v1/export.zip", content=lone_surrogate, headers={"Content-Type": "application/json"}
        )
        self.assertIn(response.status_code, (400, 422))

    def test_oversized_bundle_is_rejected(self):
        with patch.object(unity_export, "MAX_EXPORT_BYTES", 100):
            response = self.client.post("/api/v1/export.zip", json=sample_bundle())

        self.assertEqual(response.status_code, 413)

    def test_monobehaviour_class_names_the_file_even_after_helper_classes(self):
        code = (
            "using UnityEngine;\n"
            "// class CommentedOut : MonoBehaviour\n"
            '[System.Serializable] public class DialogueNode { public string text = "class Fake : MonoBehaviour"; }\n'
            "public class KeeperController : UnityEngine.MonoBehaviour {}\n"
        )

        self.assertEqual(unity_export.resolve_class_name(code), "KeeperController")
        metadata = self.orchestrator._build_unity_metadata("{}", code)
        self.assertEqual(metadata["recommended_filename"], "KeeperController.cs")
        self.assertEqual(unity_export.resolve_class_name("", "3rd_guard"), "Npc3rdGuardController")
        self.assertEqual(unity_export.resolve_class_name("", None), "GeneratedNpcController")

    def test_dashboard_offers_unity_zip_download(self):
        html = Path("index.html").read_text(encoding="utf-8")

        self.assertIn('id="downloadUnityZipButton"', html)
        self.assertIn("/api/v1/export.zip", html)
        self.assertIn('downloadUnityZipButton.addEventListener("click", downloadUnityZip)', html)


if __name__ == "__main__":
    unittest.main()
