import asyncio
import inspect
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import HTTPException
from google.genai import errors
from starlette.requests import Request

import bulk_generator
import design_agent
import developer_agent
import gemini_client
import orchestrator as orchestrator_module
from api_security import RequestBodyLimitMiddleware, SessionCookieMiddleware
from main import MAX_REQUEST_BODY_BYTES, app, create_generation_job, generate_npc_assets, get_generation_job
from orchestrator import Orchestrator, load_env_file
from qa_agent import run_qa_agent, run_self_healing_agent
from schemas import GenerateNpcRequest


def api_request(owner_id: str = "test-owner") -> Request:
    request = Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "root_path": "",
            "headers": [],
            "client": ("127.0.0.1", 1234),
            "server": ("testserver", 80),
        }
    )
    request.state.owner_id = owner_id
    return request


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
        "validation_status": "EXAMPLE_ONLY",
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
    private string currentNodeId;
    public void StartDialogue() { currentNodeId = "root"; }
    public void ChooseOption(int index) { currentNodeId = nodes[index].nextNodeId; }
    private NodeData[] nodes;
    bool CheckCondition(string key) { return key == "trust"; }
}
```"""

START_DIALOGUE_LINE = 'public void StartDialogue() { currentNodeId = "root"; }'
CHOOSE_OPTION_LINE = "public void ChooseOption(int index) { currentNodeId = nodes[index].nextNodeId; }"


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
                generate_npc_assets(request, api_request())

        self.assertEqual(raised.exception.status_code, 503)
        self.assertIn("client_api_key", raised.exception.detail)

    def test_sync_generation_error_redacts_client_key(self):
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            orchestrator = Orchestrator(output_dir=Path(tmpdir))
            secret = "client-secret-key"
            request = GenerateNpcRequest(user_prompt="테스트 NPC", client_api_key=secret)
            with patch("main.orchestrator", orchestrator), patch.object(
                orchestrator,
                "has_model_api_key",
                return_value=True,
            ), patch.object(
                orchestrator,
                "try_acquire_generation",
                return_value=None,
            ), patch.object(
                orchestrator,
                "execute_pipeline",
                side_effect=RuntimeError(f"provider rejected key {secret}"),
            ), patch.object(orchestrator, "release_generation_slot"):
                with self.assertRaises(HTTPException) as raised:
                    generate_npc_assets(request, api_request())

        self.assertEqual(raised.exception.status_code, 500)
        self.assertEqual(raised.exception.detail, orchestrator_module.GENERATION_FAILED_MESSAGE)
        self.assertNotIn(secret, raised.exception.detail)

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
        self.assertEqual(result["qa_report"]["production_readiness"], "NEEDS_UNITY_COMPILE")
        self.assertFalse(result["qa_report"]["unity_compile_validated"])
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
                owner_request = api_request()
                job = create_generation_job(GenerateNpcRequest(user_prompt="테스트 NPC"), owner_request)
                for _ in range(50):
                    current = get_generation_job(job["job_id"], owner_request)
                    if current["status"] == "COMPLETED":
                        break
                    time.sleep(0.02)

        self.assertEqual(current["status"], "COMPLETED")
        self.assertEqual(current["stage"], "saved")
        self.assertEqual(current["result"]["status"], "SUCCESS")
        self.assertIsNotNone(current["generation_id"])

    def test_completed_job_state_is_recovered_after_restart_without_client_key(self):
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            output_dir = Path(tmpdir)
            settings = {
                "PERSIST_GENERATIONS": "true",
                "PERSIST_GENERATION_JOBS": "true",
                "MAX_ACTIVE_JOBS": "2",
                "MAX_GENERATIONS_PER_HOUR": "10",
                "GEMINI_API_KEY": "",
                "GOOGLE_API_KEY": "",
            }
            with patch.dict(os.environ, settings, clear=False):
                orchestrator = Orchestrator(output_dir=output_dir)
                request = GenerateNpcRequest(
                    user_prompt="테스트 NPC",
                    client_api_key="client-secret-key",
                )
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
                    job = orchestrator.create_generation_job(request, owner_id="owner-hash")
                    for _ in range(100):
                        current = orchestrator.get_generation_job(job["job_id"], owner_id="owner-hash")
                        if current and current["status"] == "COMPLETED":
                            break
                        time.sleep(0.02)

                state_path = orchestrator._job_state_path(job["job_id"])
                state_text = state_path.read_text(encoding="utf-8")
                restored_orchestrator = Orchestrator(output_dir=output_dir)
                restored = restored_orchestrator.get_generation_job(job["job_id"], owner_id="owner-hash")
                other_owner = restored_orchestrator.get_generation_job(job["job_id"], owner_id="another-owner")

        self.assertEqual(current["status"], "COMPLETED")
        self.assertEqual(restored["status"], "COMPLETED")
        self.assertEqual(restored["result"]["status"], "SUCCESS")
        self.assertNotIn("input", restored["result"])
        self.assertIsNone(other_owner)
        self.assertNotIn("client-secret-key", state_text)
        self.assertNotIn('"result"', state_text)
        self.assertNotIn("_owner_id", json.dumps(restored))

    def test_running_job_is_failed_after_restart(self):
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            output_dir = Path(tmpdir)
            settings = {
                "PERSIST_GENERATIONS": "true",
                "PERSIST_GENERATION_JOBS": "true",
                "MAX_ACTIVE_JOBS": "2",
                "GEMINI_API_KEY": "",
                "GOOGLE_API_KEY": "",
            }
            with patch.dict(os.environ, settings, clear=False):
                orchestrator = Orchestrator(output_dir=output_dir)
                started = threading.Event()
                allow_finish = threading.Event()

                def pause_pipeline(request, progress_callback=None, owner_id=None):
                    progress_callback("design", "Design Agent is building the NPC blueprint.")
                    started.set()
                    allow_finish.wait(10)
                    return {"generation_id": "interrupted-job-result", "status": "SUCCESS"}

                with patch.object(orchestrator, "execute_pipeline", side_effect=pause_pipeline):
                    job = orchestrator.create_generation_job(
                        GenerateNpcRequest(user_prompt="테스트 NPC"),
                        owner_id="owner-hash",
                    )
                    started_ok = started.wait(2)
                    try:
                        if started_ok:
                            restored_orchestrator = Orchestrator(output_dir=output_dir)
                            restored = restored_orchestrator.get_generation_job(
                                job["job_id"],
                                owner_id="owner-hash",
                            )
                    finally:
                        allow_finish.set()

                    for _ in range(500):
                        current = orchestrator.get_generation_job(job["job_id"], owner_id="owner-hash")
                        if current and current["status"] in {"COMPLETED", "FAILED"}:
                            break
                        time.sleep(0.02)

        self.assertTrue(started_ok)

        self.assertEqual(restored["status"], "FAILED")
        self.assertIn("worker stopped", restored["error"])
        self.assertEqual(current["status"], "COMPLETED")

    def test_finished_job_expires_from_memory_and_disk(self):
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            with patch.dict(
                os.environ,
                {
                    "PERSIST_GENERATIONS": "false",
                    "PERSIST_GENERATION_JOBS": "true",
                    "MAX_ACTIVE_JOBS": "2",
                    "GEMINI_API_KEY": "",
                    "GOOGLE_API_KEY": "",
                },
                clear=False,
            ):
                orchestrator = Orchestrator(output_dir=Path(tmpdir))
                orchestrator.job_retention_seconds = 0
                with patch.object(
                    orchestrator,
                    "execute_pipeline",
                    return_value={"generation_id": "expired-job-result", "status": "SUCCESS"},
                ):
                    job = orchestrator.create_generation_job(
                        GenerateNpcRequest(user_prompt="테스트 NPC"),
                        owner_id="owner-hash",
                    )
                    state_path = orchestrator._job_state_path(job["job_id"])
                    for _ in range(100):
                        current = orchestrator.get_generation_job(job["job_id"], owner_id="owner-hash")
                        if current is None and not state_path.exists():
                            break
                        time.sleep(0.02)

        self.assertIsNone(current)
        self.assertFalse(state_path.exists())

    def test_failed_job_state_redacts_client_key(self):
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            with patch.dict(
                os.environ,
                {
                    "PERSIST_GENERATIONS": "true",
                    "PERSIST_GENERATION_JOBS": "true",
                    "MAX_ACTIVE_JOBS": "2",
                    "GEMINI_API_KEY": "",
                    "GOOGLE_API_KEY": "",
                },
                clear=False,
            ):
                orchestrator = Orchestrator(output_dir=Path(tmpdir))
                secret = "client-secret-key"
                with patch.object(
                    orchestrator,
                    "execute_pipeline",
                    side_effect=RuntimeError(f"provider rejected key {secret}"),
                ):
                    job = orchestrator.create_generation_job(
                        GenerateNpcRequest(user_prompt="테스트 NPC", client_api_key=secret),
                        owner_id="owner-hash",
                    )
                    for _ in range(100):
                        current = orchestrator.get_generation_job(job["job_id"], owner_id="owner-hash")
                        if current and current["status"] == "FAILED":
                            break
                        time.sleep(0.02)
                    state_text = orchestrator._job_state_path(job["job_id"]).read_text(encoding="utf-8")

        self.assertEqual(current["status"], "FAILED")
        self.assertEqual(current["error"], orchestrator_module.GENERATION_FAILED_MESSAGE)
        self.assertNotIn(secret, current["error"])
        self.assertNotIn(secret, state_text)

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
            test_orchestrator.max_active_generations = 0
            with patch("main.orchestrator", test_orchestrator), patch.dict(
                os.environ,
                {"GEMINI_API_KEY": "test-key", "GOOGLE_API_KEY": ""},
                clear=False,
            ):
                with self.assertRaises(HTTPException) as raised:
                    create_generation_job(GenerateNpcRequest(user_prompt="테스트 NPC"), api_request())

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

    def test_qa_rejects_empty_methods_obvious_syntax_errors_and_constant_conditions(self):
        empty_method_code = VALID_CODE.replace(
            'public void StartDialogue() { currentNodeId = "root"; }',
            "public void StartDialogue() {}",
        )
        empty_report = run_qa_agent(json.dumps(SAMPLE_BLUEPRINT), empty_method_code)
        self.assertEqual(empty_report["status"], "FAILED")
        self.assertTrue(any("StartDialogue method has an empty body" in issue for issue in empty_report["issues"]))

        invalid_code = VALID_CODE.replace('currentNodeId = "root";', "currentNodeId = ;")
        invalid_report = run_qa_agent(json.dumps(SAMPLE_BLUEPRINT), invalid_code)
        self.assertTrue(any("no right-hand expression" in issue for issue in invalid_report["issues"]))

        constant_condition_code = VALID_CODE.replace('return key == "trust";', "return true;")
        condition_report = run_qa_agent(json.dumps(SAMPLE_BLUEPRINT), constant_condition_code)
        self.assertTrue(any("returns a constant" in issue for issue in condition_report["issues"]))

    def test_qa_ignores_delimiters_inside_strings_and_reports_compile_boundary(self):
        code_with_brace_in_string = VALID_CODE.replace('"root"', '"{ root"')
        report = run_qa_agent(json.dumps(SAMPLE_BLUEPRINT), code_with_brace_in_string)

        self.assertEqual(report["status"], "PASSED")
        self.assertEqual(report["production_readiness"], "NEEDS_UNITY_COMPILE")
        self.assertEqual(report["validation_level"], "STATIC_STRUCTURE_ONLY")
        self.assertFalse(report["unity_compile_validated"])
        self.assertTrue(any("not been validated" in warning for warning in report["warnings"]))

    def test_blueprint_semantics_reject_invalid_states_links_cycles_or_depth(self):
        orchestrator = Orchestrator()
        cases = [
            ("unknown state", lambda data: data["dialogue_system"]["nodes"]["root"].update(state_context="Unknown")),
            ("empty target", lambda data: data["dialogue_system"]["nodes"]["root"]["options"][0].update(next_node_id="")),
            ("depth overflow", lambda data: data, 1),
            (
                "unreachable node",
                lambda data: data["dialogue_system"]["nodes"].update(
                    {
                        "orphan": {
                            "speaker": "npc",
                            "state_context": "Idle",
                            "dialogue_text": "고립된 대사",
                            "options": [],
                        }
                    }
                ),
            ),
            (
                "cycle",
                lambda data: data["dialogue_system"]["nodes"]["trust"].update(
                    options=[{"option_text": "돌아간다", "next_node_id": "root", "required_conditions": {}}]
                ),
            ),
        ]

        for case in cases:
            label, mutate, *depth = case
            with self.subTest(label=label):
                blueprint = json.loads(json.dumps(SAMPLE_BLUEPRINT))
                mutate(blueprint)
                parsed, error = orchestrator._validate_blueprint(
                    json.dumps(blueprint),
                    max_dialogue_depth=depth[0] if depth else 3,
                )
                self.assertIsNone(parsed)
                self.assertIsNotNone(error)

    def test_invalid_blueprint_never_reaches_code_or_code_healing(self):
        invalid_blueprint = json.loads(json.dumps(SAMPLE_BLUEPRINT))
        invalid_blueprint["dialogue_system"]["nodes"]["root"]["state_context"] = "Unregistered"
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            orchestrator = Orchestrator(output_dir=Path(tmpdir))
            with patch.object(
                orchestrator_module,
                "run_design_agent",
                return_value=json.dumps(invalid_blueprint),
            ), patch.object(orchestrator_module, "run_developer_agent") as developer, patch.object(
                orchestrator_module,
                "run_self_healing_agent",
            ) as healer:
                result = orchestrator.execute_pipeline(GenerateNpcRequest(user_prompt="잘못된 blueprint"))

        self.assertEqual(result["status"], "NEEDS_REVIEW")
        self.assertFalse(developer.called)
        self.assertFalse(healer.called)
        self.assertTrue(any("state_context" in issue for issue in result["qa_report"]["issues"]))

    def test_design_retry_includes_previous_validation_feedback(self):
        class Response:
            text = "{}"

        class Models:
            request = None

            def generate_content(self, **kwargs):
                self.request = kwargs
                return Response()

        class Client:
            def __init__(self):
                self.models = Models()

        client = Client()
        with patch.object(gemini_client.genai, "Client", return_value=client):
            result = design_agent.run_design_agent(
                "concept",
                validation_errors=["dialogue_system exceeds max_dialogue_depth (2)"],
            )

        self.assertEqual(result, "{}")
        self.assertIn("dialogue_system exceeds max_dialogue_depth (2)", client.models.request["contents"])
        self.assertEqual(client.models.request["config"].response_mime_type, "application/json")

    def test_unity_filename_follows_the_monobehaviour_class_not_the_first_class(self):
        code = (
            "using UnityEngine;\n"
            "// class CommentedOut : MonoBehaviour\n"
            '[System.Serializable] public class DialogueNode { public string text = "class Fake : MonoBehaviour"; }\n'
            "public class KeeperController : UnityEngine.MonoBehaviour {}\n"
        )
        orchestrator = Orchestrator(output_dir=Path("unused"))
        blueprint = json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False)

        for source in (code, f"```csharp\n{code}```"):
            metadata = orchestrator._build_unity_metadata(blueprint, source)
            self.assertEqual(metadata["recommended_filename"], "KeeperController.cs")
        # Without a MonoBehaviour the first real class is still reported, as before.
        plain = orchestrator._build_unity_metadata(blueprint, "// class Ignored\npublic class Plain {}")
        self.assertEqual(plain["class_name"], "Plain")
        empty = orchestrator._build_unity_metadata(blueprint, "")
        self.assertEqual(empty["class_name"], "ArchiveMemoryKeeperController")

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
        self.assertIn("SESSION_SECRET=", env_example)
        self.assertIn("MAX_GENERATIONS_PER_HOUR=", env_example)
        self.assertIn("MAX_REQUEST_BODY_BYTES=", env_example)
        self.assertIn("npc-cookies.txt", gitignore)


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
            self.assertIsNone(orchestrator.get_generation("valid-generation", owner_id="new-owner"))
            self.assertEqual(orchestrator.list_generations(owner_id="new-owner"), [])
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
        todo_code = VALID_CODE.replace(START_DIALOGUE_LINE, START_DIALOGUE_LINE[:-1] + "// TODO\n }")
        report = run_qa_agent(json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False), todo_code)
        self.assertIn("Generated C# code contains placeholder text.", report["issues"])

        broken_code = VALID_CODE.replace(CHOOSE_OPTION_LINE, CHOOSE_OPTION_LINE[:-1])
        report = run_qa_agent(json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False), broken_code)
        self.assertTrue(any("unclosed" in issue or "mismatched" in issue for issue in report["issues"]), report)

    def test_qa_handles_nested_strings_inside_interpolation_holes(self):
        from qa_agent import _mask_csharp_non_code

        snippets = [
            'var s = $"{name}: {(ok ? "그건..." : "")}";',
            'var t = $"{F("(")}";',
            'var u = $@"C:\\{dir}\\{(a ? "x)" : "y")}";',
            'var v = $"{{literal}} {value:0.00}";',
            'var w = @"say ""hi..."" (";',
            "char c = '\"'; char d = '('; char e = '\\u0041';",
        ]
        for snippet in snippets:
            masked, unterminated = _mask_csharp_non_code(snippet)
            self.assertEqual(unterminated, [], snippet)
            self.assertNotIn("...", masked, snippet)
            self.assertEqual(masked.count("("), masked.count(")"), f"{snippet} -> {masked}")
            self.assertEqual(len(masked), len(snippet))

        code = VALID_CODE.replace(
            "enum State { Idle, Trusting }",
            'enum State { Idle, Trusting }\n    string Line(bool ok) { return $"{name}: {(ok ? "그건..." : F("("))}"; }',
        )
        report = run_qa_agent(json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False), code)
        self.assertEqual(report["issues"], [])

    def test_qa_allows_doc_comments_with_ellipsis_but_flags_elided_code_comments(self):
        documented = VALID_CODE.replace(
            START_DIALOGUE_LINE,
            "/// <summary>Waits for player...</summary>\n    " + START_DIALOGUE_LINE,
        )
        report = run_qa_agent(json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False), documented)
        self.assertEqual(report["issues"], [])

        for elided in ("// ...", "// ... existing code ...", "/* ... */"):
            stubbed = VALID_CODE.replace(START_DIALOGUE_LINE, START_DIALOGUE_LINE[:-1] + elided + "\n }")
            report = run_qa_agent(json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False), stubbed)
            self.assertIn("Generated C# code contains placeholder text.", report["issues"], elided)

    def test_strip_code_fence_prefers_unity_controller_block(self):
        from qa_agent import strip_code_fence

        wrapped = "Usage:\n```csharp\nnpc.StartDialogue();\n```\nController:\n" + VALID_CODE
        cleaned = strip_code_fence(wrapped)

        self.assertTrue(cleaned.startswith("using UnityEngine;"))

    def test_strip_code_fence_drops_prose_around_fenced_block(self):
        from qa_agent import strip_code_fence

        wrapped = f"Here is the controller:\n{VALID_CODE}\nHope this helps!"
        cleaned = strip_code_fence(wrapped)

        self.assertTrue(cleaned.startswith("using UnityEngine;"))
        self.assertNotIn("```", cleaned)
        self.assertNotIn("Hope this helps", cleaned)

    def test_quota_and_key_errors_get_specific_safe_messages(self):
        from google.genai import errors as genai_errors

        from orchestrator import (
            API_REQUEST_REJECTED_MESSAGE,
            GENERATION_FAILED_MESSAGE,
            QUOTA_EXCEEDED_MESSAGE,
            public_error_message,
        )

        quota = genai_errors.ClientError(429, {"error": {"message": "secret quota detail"}})
        rejected = genai_errors.ClientError(403, {"error": {"message": "secret key detail"}})
        server = genai_errors.ServerError(500, {"error": {"message": "secret server detail"}})

        self.assertEqual(public_error_message(quota), QUOTA_EXCEEDED_MESSAGE)
        self.assertIn("429", public_error_message(quota))
        self.assertEqual(public_error_message(rejected), API_REQUEST_REJECTED_MESSAGE.format(code=403))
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
                    generate_npc_assets(GenerateNpcRequest(user_prompt="테스트 NPC"), api_request())

        self.assertEqual(raised.exception.status_code, 429)
        self.assertEqual(raised.exception.detail, QUOTA_EXCEEDED_MESSAGE)
        self.assertNotIn("secret", raised.exception.detail)
        self.assertEqual(test_orchestrator._active_generations, 0)

    def test_sync_generate_hides_internal_error_details(self):
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            test_orchestrator = Orchestrator(output_dir=Path(tmpdir))
            with patch("main.orchestrator", test_orchestrator), patch.dict(
                os.environ, {"GEMINI_API_KEY": "test-key", "GOOGLE_API_KEY": ""}, clear=False
            ), patch.object(
                orchestrator_module, "run_design_agent", side_effect=RuntimeError("secret upstream detail")
            ), self.assertLogs("npc_simulator", level="ERROR"):
                with self.assertRaises(HTTPException) as raised:
                    generate_npc_assets(GenerateNpcRequest(user_prompt="테스트 NPC"), api_request())

        self.assertEqual(raised.exception.status_code, 500)
        self.assertNotIn("secret upstream detail", raised.exception.detail)
        self.assertEqual(test_orchestrator._active_generations, 0)

    def test_job_message_reflects_persistence_setting(self):
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            orchestrator = Orchestrator(output_dir=Path(tmpdir))
            orchestrator.persist_generations = False
            orchestrator.persist_job_state = False
            with patch.object(
                orchestrator_module, "run_design_agent", return_value=json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False)
            ), patch.object(orchestrator_module, "run_developer_agent", return_value=VALID_CODE), patch.object(
                orchestrator_module, "run_bulk_generator", return_value=[]
            ):
                job = orchestrator.create_generation_job(GenerateNpcRequest(user_prompt="테스트 NPC"))
                for _ in range(100):
                    current = orchestrator.get_generation_job(job["job_id"])
                    if current["status"] in {"COMPLETED", "FAILED"}:
                        break
                    time.sleep(0.02)

        self.assertEqual(current["status"], "COMPLETED")
        self.assertEqual(current["stage"], "saved")
        self.assertNotIn("saved", current["message"].lower())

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
        feedback = design.call_args_list[1].kwargs["validation_errors"]
        self.assertTrue(any("state_context" in error for error in feedback), feedback)

    def test_self_healing_is_skipped_when_only_blueprint_issues_remain(self):
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            orchestrator = Orchestrator(output_dir=Path(tmpdir))
            blueprint_only_failure = run_qa_agent("{}", VALID_CODE)
            self.assertTrue(blueprint_only_failure["unity_code_valid"])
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

    def test_client_api_key_never_reaches_server_logs(self):
        secret = "client-secret-key-for-logs"
        failure = RuntimeError(f"provider rejected key {secret}")
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            test_orchestrator = Orchestrator(output_dir=Path(tmpdir))
            test_orchestrator.persist_job_state = False
            with patch("main.orchestrator", test_orchestrator), patch.object(
                orchestrator_module, "run_design_agent", side_effect=failure
            ):
                with self.assertLogs("npc_simulator", level="ERROR") as sync_logs:
                    with self.assertRaises(HTTPException):
                        generate_npc_assets(
                            GenerateNpcRequest(user_prompt="테스트 NPC", client_api_key=secret), api_request()
                        )

                with self.assertLogs("npc_simulator", level="ERROR") as job_logs:
                    job = test_orchestrator.create_generation_job(
                        GenerateNpcRequest(user_prompt="테스트 NPC", client_api_key=secret)
                    )
                    for _ in range(100):
                        current = test_orchestrator.get_generation_job(job["job_id"])
                        if current["status"] == "FAILED":
                            break
                        time.sleep(0.02)

        for output in (sync_logs.output, job_logs.output):
            text = "\n".join(output)
            self.assertIn("[REDACTED]", text)
            self.assertIn("Traceback", text)
            self.assertNotIn(secret, text)

    def test_persistence_defaults_off_on_cloud_run(self):
        env = {key: value for key, value in os.environ.items() if key != "PERSIST_GENERATIONS"}
        with patch.dict(os.environ, {**env, "K_SERVICE": "npc-simulator"}, clear=True):
            self.assertFalse(Orchestrator(output_dir=Path("unused")).persist_generations)
        with patch.dict(os.environ, {**env, "K_SERVICE": "npc-simulator", "PERSIST_GENERATIONS": "true"}, clear=True):
            self.assertTrue(Orchestrator(output_dir=Path("unused")).persist_generations)
        env.pop("K_SERVICE", None)
        with patch.dict(os.environ, env, clear=True):
            self.assertTrue(Orchestrator(output_dir=Path("unused")).persist_generations)

class ApiSecurityRegressionTests(unittest.IsolatedAsyncioTestCase):
    def _client(self, base_url: str = "http://testserver"):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=base_url,
        )

    async def test_session_cookie_is_signed_http_only_lax_and_secure_over_https(self):
        async with self._client("https://testserver") as client:
            response = await client.get("/api/v1/health")

        cookie = response.headers["set-cookie"].lower()
        self.assertIn("npcsim_session=", cookie)
        self.assertIn("httponly", cookie)
        self.assertIn("samesite=lax", cookie)
        self.assertIn("secure", cookie)
        self.assertNotIn("owner_id", response.text)

    def test_short_configured_session_secret_is_rejected(self):
        with patch.dict(os.environ, {"SESSION_SECRET": "short"}, clear=False):
            with self.assertRaisesRegex(ValueError, "at least 32 bytes"):
                SessionCookieMiddleware(lambda scope, receive, send: None)

    async def test_declared_oversized_request_body_returns_413(self):
        async with self._client() as client:
            response = await client.post(
                "/api/v1/generate",
                content=b"x" * (MAX_REQUEST_BODY_BYTES + 1),
                headers={"Content-Type": "application/json"},
            )

        self.assertEqual(response.status_code, 413)
        self.assertIn("limit", response.json()["detail"])

    async def test_streamed_request_body_is_limited_without_content_length(self):
        messages = [
            {"type": "http.request", "body": b"1234", "more_body": True},
            {"type": "http.request", "body": b"5678", "more_body": False},
        ]
        sent = []
        downstream_called = False

        async def receive():
            return messages.pop(0)

        async def send(message):
            sent.append(message)

        async def downstream(scope, limited_receive, downstream_send):
            nonlocal downstream_called
            downstream_called = True
            while (await limited_receive()).get("more_body", False):
                pass

        middleware = RequestBodyLimitMiddleware(downstream, max_bytes=6)
        await middleware(
            {"type": "http", "method": "POST", "headers": []},
            receive,
            send,
        )

        response_start = next(message for message in sent if message["type"] == "http.response.start")
        self.assertTrue(downstream_called)
        self.assertEqual(response_start["status"], 413)

    async def test_job_and_saved_generation_are_private_to_the_issuing_session(self):
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            test_orchestrator = Orchestrator(output_dir=Path(tmpdir))
            test_orchestrator.persist_generations = True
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
                async with self._client() as owner_client, self._client() as other_client:
                    await owner_client.get("/api/v1/health")
                    await other_client.get("/api/v1/health")
                    created = await owner_client.post(
                        "/api/v1/generation-jobs",
                        json={"user_prompt": "테스트 NPC"},
                    )
                    self.assertEqual(created.status_code, 202)
                    job_id = created.json()["job_id"]
                    for _ in range(100):
                        owner_job = await owner_client.get(f"/api/v1/generation-jobs/{job_id}")
                        if owner_job.json()["status"] in {"COMPLETED", "FAILED"}:
                            break
                        await asyncio.sleep(0.01)

                    result_id = owner_job.json()["generation_id"]
                    other_job = await other_client.get(f"/api/v1/generation-jobs/{job_id}")
                    owner_result = await owner_client.get(f"/api/v1/generations/{result_id}")
                    other_result = await other_client.get(f"/api/v1/generations/{result_id}")
                    owner_history = await owner_client.get("/api/v1/generations")
                    other_history = await other_client.get("/api/v1/generations")

        self.assertEqual(owner_job.status_code, 200)
        self.assertEqual(owner_job.json()["status"], "COMPLETED")
        self.assertNotIn("_owner_id", owner_job.json())
        self.assertEqual(other_job.status_code, 404)
        self.assertEqual(owner_result.status_code, 200)
        self.assertNotIn("_owner_id", owner_result.json())
        self.assertEqual(other_result.status_code, 404)
        self.assertIn("no-store", owner_history.headers["cache-control"])
        self.assertEqual(
            [item["generation_id"] for item in owner_history.json()["generations"]],
            [result_id],
        )
        self.assertEqual(other_history.json()["generations"], [])

    async def test_sync_and_async_routes_share_the_active_generation_limit(self):
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            test_orchestrator = Orchestrator(output_dir=Path(tmpdir))
            test_orchestrator.max_active_generations = 1
            started = threading.Event()
            release = threading.Event()

            def blocked_pipeline(*args, **kwargs):
                started.set()
                if not release.wait(timeout=3):
                    raise TimeoutError("test generation was not released")
                return {"generation_id": "blocked", "status": "SUCCESS"}

            with patch("main.orchestrator", test_orchestrator), patch.dict(
                os.environ,
                {"GEMINI_API_KEY": "test-key", "GOOGLE_API_KEY": ""},
                clear=False,
            ), patch.object(test_orchestrator, "execute_pipeline", side_effect=blocked_pipeline):
                async with self._client() as client:
                    sync_request = asyncio.create_task(
                        client.post("/api/v1/generate", json={"user_prompt": "blocking NPC"})
                    )
                    self.assertTrue(await asyncio.to_thread(started.wait, 2))
                    rejected = await client.post(
                        "/api/v1/generation-jobs",
                        json={"user_prompt": "second NPC"},
                    )
                    release.set()
                    sync_response = await sync_request

        self.assertEqual(rejected.status_code, 429)
        self.assertEqual(rejected.headers["retry-after"], "2")
        self.assertEqual(sync_response.status_code, 200)

    async def test_hourly_limit_is_shared_across_routes_and_scoped_to_session(self):
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            test_orchestrator = Orchestrator(output_dir=Path(tmpdir))
            test_orchestrator.max_generations_per_hour = 1
            with patch("main.orchestrator", test_orchestrator), patch.dict(
                os.environ,
                {"GEMINI_API_KEY": "test-key", "GOOGLE_API_KEY": ""},
                clear=False,
            ), patch.object(
                test_orchestrator,
                "execute_pipeline",
                return_value={"generation_id": "rate-smoke", "status": "SUCCESS"},
            ):
                async with self._client() as first_client, self._client() as second_client:
                    first = await first_client.post(
                        "/api/v1/generate",
                        json={"user_prompt": "first NPC"},
                    )
                    limited = await first_client.post(
                        "/api/v1/generation-jobs",
                        json={"user_prompt": "same session"},
                    )
                    separate_session = await second_client.post(
                        "/api/v1/generation-jobs",
                        json={"user_prompt": "different session"},
                    )
                    separate_job_id = separate_session.json()["job_id"]
                    for _ in range(100):
                        separate_job = await second_client.get(f"/api/v1/generation-jobs/{separate_job_id}")
                        if separate_job.json()["status"] in {"COMPLETED", "FAILED"}:
                            break
                        await asyncio.sleep(0.01)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(limited.status_code, 429)
        self.assertGreater(int(limited.headers["retry-after"]), 0)
        self.assertLessEqual(int(limited.headers["retry-after"]), 3600)
        self.assertEqual(separate_session.status_code, 202)
        self.assertEqual(separate_job.json()["status"], "COMPLETED")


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

        self.assertEqual([call["model"] for call in fake.calls], ["gemini-3.5-flash-lite"] * 4)
        self.assertEqual([kwargs["api_key"] for kwargs in fake.client_kwargs], ["client-secret-key"] * 4)
        self.assertEqual([kwargs["http_options"].timeout for kwargs in fake.client_kwargs], [120_000] * 4)
        # SDK-level retries are switched off explicitly so attempts are not multiplied.
        self.assertEqual([kwargs["http_options"].retry_options.attempts for kwargs in fake.client_kwargs], [1] * 4)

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
            self.assertNotIn("gemini-", source.replace("gemini_client", ""), name)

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
            self.assertEqual(gemini_client.get_model_name(), "gemini-3.5-flash-lite")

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

    def fake_clock(self, seconds_per_call):
        """Advance a fake clock on each Gemini call and each backoff sleep."""
        now = [1000.0]
        self.sleep.side_effect = lambda delay: now.__setitem__(0, now[0] + delay)
        clock = type("Clock", (), {"monotonic": staticmethod(lambda: now[0]), "sleep": self.sleep})
        clock_patch = patch.object(gemini_client, "time", clock)
        clock_patch.start()
        self.addCleanup(clock_patch.stop)

        class SlowGemini(FakeGemini):
            def generate_content(self, **kwargs):
                now[0] += seconds_per_call
                return super().generate_content(**kwargs)

        return SlowGemini

    def test_deadline_is_shared_by_calls_and_shortens_their_timeout(self):
        fake = self.fake_clock(seconds_per_call=100)("ok")
        with patch.object(gemini_client.genai, "Client", fake), gemini_client.deadline(240):
            gemini_client.generate_text("prompt", None)
            gemini_client.generate_text("prompt", None)
            gemini_client.generate_text("prompt", None)
            with self.assertRaises(gemini_client.GenerationDeadlineExceeded):
                gemini_client.generate_text("prompt", None)

        self.assertEqual(len(fake.calls), 3)
        self.assertEqual([kwargs["http_options"].timeout for kwargs in fake.client_kwargs], [120_000, 120_000, 40_000])

    def test_deadline_skips_retries_that_cannot_fit(self):
        slow_gemini = self.fake_clock(seconds_per_call=55)
        cases = (
            (gemini_client.httpx2.ReadTimeout("slow"), gemini_client.GenerationDeadlineExceeded),
            # An HTTP error already received keeps its type so the 429 message still applies.
            (api_error(429), errors.APIError),
        )
        for error, expected in cases:
            fake = slow_gemini(error)
            with patch.object(gemini_client.genai, "Client", fake), gemini_client.deadline(60):
                with self.assertRaises(expected):
                    gemini_client.generate_text("prompt", None)
            self.assertEqual(len(fake.calls), 1, repr(error))

    def test_no_deadline_applies_outside_the_block_or_when_disabled(self):
        fake = self.fake_clock(seconds_per_call=1000)("ok")
        with patch.object(gemini_client.genai, "Client", fake):
            with gemini_client.deadline(0):
                gemini_client.generate_text("prompt", None)
                gemini_client.generate_text("prompt", None)
            with gemini_client.deadline(30):
                pass
            gemini_client.generate_text("prompt", None)

        self.assertEqual([kwargs["http_options"].timeout for kwargs in fake.client_kwargs], [120_000] * 3)

    def test_sync_deadline_setting(self):
        for name, getter, default in (
            ("SYNC_GENERATION_DEADLINE_SECONDS", gemini_client.get_sync_deadline_seconds, 240),
            ("GENERATION_JOB_DEADLINE_SECONDS", gemini_client.get_job_deadline_seconds, 300),
        ):
            os.environ.pop(name, None)
            self.assertEqual(getter(), default)
            for configured, expected in (("0", 0), ("3", 30), ("90", 90)):
                with patch.dict(os.environ, {name: configured}):
                    self.assertEqual(getter(), expected, (name, configured))

    def test_smallest_deadline_still_allows_a_call(self):
        with patch.object(gemini_client.genai, "Client", FakeGemini("ok")), gemini_client.deadline(
            gemini_client.MIN_DEADLINE_SECONDS
        ):
            self.assertEqual(gemini_client.generate_text("prompt", None), "ok")

    def test_timeout_status_that_spends_the_budget_counts_as_the_deadline(self):
        slow_gemini = self.fake_clock(seconds_per_call=55)
        for code, expected in ((504, gemini_client.GenerationDeadlineExceeded), (429, errors.APIError)):
            with patch.object(gemini_client.genai, "Client", slow_gemini(api_error(code))), gemini_client.deadline(60):
                with self.assertRaises(expected):
                    gemini_client.generate_text("prompt", None)

    def quota_error(self, retry_delay):
        details = [
            {"@type": "type.googleapis.com/google.rpc.QuotaFailure"},
            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": retry_delay},
        ]
        return errors.APIError(429, {"error": {"code": 429, "message": "quota", "details": details}})

    def test_429_asking_to_wait_past_the_budget_is_not_retried(self):
        slow_gemini = self.fake_clock(seconds_per_call=1)
        for retry_delay, expected_calls in (("90s", 1), ("5.5s", 3), ("soon", 3)):
            error = self.quota_error(retry_delay)
            fake = slow_gemini(error)
            with patch.object(gemini_client.genai, "Client", fake), patch.object(
                gemini_client.logger, "warning"
            ), gemini_client.deadline(60):
                with self.assertRaises(errors.APIError) as raised:
                    gemini_client.generate_text("prompt", None)
            self.assertIs(raised.exception, error)
            self.assertEqual(len(fake.calls), expected_calls, retry_delay)

    def test_429_retry_waits_as_long_as_the_response_asks(self):
        fake = FakeGemini(self.quota_error("20s"), self.quota_error("0.2s"), "ok")
        with patch.object(gemini_client.genai, "Client", fake), patch.object(gemini_client.logger, "warning"):
            self.assertEqual(gemini_client.generate_text("prompt", None), "ok")

        first, second = [call.args[0] for call in self.sleep.call_args_list]
        self.assertEqual(first, 20)
        # A shorter request never shortens our own backoff (2s plus up to 1s of jitter).
        self.assertGreaterEqual(second, 2)
        self.assertLessEqual(second, 3)

    def test_429_asking_to_wait_past_the_longest_backoff_is_not_retried(self):
        # With no deadline either: retrying sooner than asked would only fail again.
        error = self.quota_error("90s")
        fake = FakeGemini(error)
        with patch.object(gemini_client.genai, "Client", fake):
            with self.assertRaises(errors.APIError) as raised:
                gemini_client.generate_text("prompt", None)

        self.assertIs(raised.exception, error)
        self.assertEqual(len(fake.calls), 1)
        self.sleep.assert_not_called()

    def test_429_wait_that_leaves_no_time_to_call_again_is_not_retried(self):
        slow_gemini = self.fake_clock(seconds_per_call=1)
        # 25s fits in the 30s budget, but not with the 10s the next call needs.
        error = self.quota_error("25s")
        fake = slow_gemini(error)
        with patch.object(gemini_client.genai, "Client", fake), gemini_client.deadline(30):
            with self.assertRaises(errors.APIError) as raised:
                gemini_client.generate_text("prompt", None)

        self.assertIs(raised.exception, error)
        self.assertEqual(len(fake.calls), 1)
        self.sleep.assert_not_called()

    def run_job(self, orchestrator):
        job = create_generation_job(
            GenerateNpcRequest(user_prompt="테스트 NPC", client_api_key="client-secret-key"), api_request()
        )
        orchestrator._job_executor.shutdown(wait=True)
        return orchestrator.get_generation_job(job["job_id"], owner_id="test-owner")

    def test_job_over_its_total_budget_fails_with_fixed_message_and_frees_the_slot(self):
        # Design answers after 200s; the code request is still unanswered when 300s have passed.
        slow_gemini = self.fake_clock(seconds_per_call=200)
        fake = slow_gemini(json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False), gemini_client.httpx2.ReadTimeout("slow"))
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            orchestrator = Orchestrator(output_dir=Path(tmpdir))
            orchestrator.max_active_generations = 1
            with patch("main.orchestrator", orchestrator), patch.object(
                gemini_client.genai, "Client", fake
            ), self.assertLogs("npc_simulator", level="ERROR") as logs:
                job = self.run_job(orchestrator)

        self.assertEqual(job["status"], "FAILED")
        self.assertEqual(job["stage"], "failed")
        self.assertEqual(job["error"], "Generation exceeded the 5-minute limit. Please retry.")
        self.assertIsNone(job["result"])
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual([kwargs["http_options"].timeout for kwargs in fake.client_kwargs], [120_000, 100_000])
        self.assertEqual(orchestrator._active_generations, 0)
        self.assertIsNone(orchestrator.try_acquire_generation("test-owner"))
        self.assertNotIn("client-secret-key", "\n".join(logs.output))

    def run_pipeline_job(self, seconds_per_call, *outcomes):
        fake = self.fake_clock(seconds_per_call)(json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False), *outcomes)
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            orchestrator = Orchestrator(output_dir=Path(tmpdir))
            orchestrator.persist_generations = True
            with patch("main.orchestrator", orchestrator), patch.object(
                gemini_client.genai, "Client", fake
            ), patch.object(orchestrator_module.logger, "error") as error_log, patch.object(
                gemini_client.logger, "warning"
            ):
                job = self.run_job(orchestrator)
                saved = orchestrator.get_generation(job["generation_id"]) if job["generation_id"] else None
        self.assertEqual(orchestrator._active_generations, 0)
        self.assertNotIn("client-secret-key", str(error_log.call_args_list))
        return job, saved, fake

    def assert_bonus_skipped(self, job, saved, reason):
        self.assertEqual(job["status"], "COMPLETED", job.get("error"))
        for result in (job["result"], saved):
            self.assertEqual(result["bonus_assets"], [])
            self.assertEqual(result["bonus_assets_skipped"], reason)
            self.assertTrue(result["code"])
        self.assertTrue(any("Bonus ambient dialogues skipped" in line for line in job["result"]["logs"]))

    def test_bonus_is_not_started_when_little_time_is_left(self):
        # Design 140s + code 140s leaves 20s, under the 30s needed to start the optional step.
        job, saved, fake = self.run_pipeline_job(140, VALID_CODE)

        self.assert_bonus_skipped(job, saved, "deadline")
        self.assertEqual(job["result"]["status"], "SUCCESS")
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(job["result"]["metrics"]["model_calls"], 2)

    def test_deadline_during_bonus_keeps_the_generated_result(self):
        job, saved, fake = self.run_pipeline_job(100, VALID_CODE, gemini_client.httpx2.ReadTimeout("slow"))

        self.assert_bonus_skipped(job, saved, "deadline")
        self.assertEqual(job["result"]["status"], "SUCCESS")
        self.assertEqual(len(fake.calls), 3)

    def test_exhausted_transient_error_during_bonus_keeps_the_generated_result(self):
        job, saved, fake = self.run_pipeline_job(1, VALID_CODE, api_error(503))

        self.assert_bonus_skipped(job, saved, "error")
        self.assertEqual(job["result"]["status"], "SUCCESS")
        self.assertEqual(len(fake.calls), 5)

    def test_permanent_error_during_bonus_still_fails_the_job(self):
        job, saved, _ = self.run_pipeline_job(1, VALID_CODE, api_error(403))

        self.assertEqual(job["status"], "FAILED")
        self.assertIn("403", job["error"])
        self.assertIsNone(saved)

    def test_successful_bonus_has_no_skipped_marker(self):
        job, saved, _ = self.run_pipeline_job(1, VALID_CODE, '["대사"]')

        self.assertEqual(saved["bonus_assets"], ["대사"])
        self.assertNotIn("bonus_assets_skipped", saved)
        self.assertNotIn("healing_interrupted", saved)

    def test_deadline_during_self_healing_returns_the_last_code_for_review(self):
        broken_code = "using UnityEngine;\npublic class Broken : MonoBehaviour {}"
        job, saved, fake = self.run_pipeline_job(100, broken_code, gemini_client.httpx2.ReadTimeout("slow"))

        self.assert_bonus_skipped(job, saved, "deadline")
        self.assertEqual(job["result"]["status"], "NEEDS_REVIEW")
        self.assertEqual(job["result"]["code"], broken_code)
        self.assertEqual(job["result"]["qa_report"]["status"], "FAILED")
        self.assertEqual(job["result"]["metrics"]["healing_attempts"], 0)
        self.assertEqual(len(fake.calls), 3)  # design, code, one healing attempt; no bonus call
        self.assertEqual(saved["healing_interrupted"], "deadline")

    def test_exhausted_transient_error_during_self_healing_returns_the_last_code(self):
        broken_code = "using UnityEngine;\npublic class Broken : MonoBehaviour {}"
        for code in (429, 503):
            with self.subTest(code=code):
                job, saved, fake = self.run_pipeline_job(1, broken_code, api_error(code))

                self.assert_bonus_skipped(job, saved, "error")
                self.assertEqual(saved["healing_interrupted"], "error")
                self.assertEqual(job["result"]["status"], "NEEDS_REVIEW")
                self.assertEqual(job["result"]["code"], broken_code)
                self.assertEqual(job["result"]["qa_report"]["status"], "FAILED")
                self.assertEqual(job["result"]["metrics"]["model_calls"], 3)
                # design, code, then three attempts at healing; no bonus call
                self.assertEqual(len(fake.calls), 5)
                self.assertTrue(any("Self-healing stopped" in line for line in job["result"]["logs"]))

    def test_permanent_error_during_self_healing_still_fails_the_job(self):
        broken_code = "using UnityEngine;\npublic class Broken : MonoBehaviour {}"
        job, saved, fake = self.run_pipeline_job(1, broken_code, api_error(403))

        self.assertEqual(job["status"], "FAILED")
        self.assertIn("403", job["error"])
        self.assertIsNone(saved)
        self.assertEqual(len(fake.calls), 3)

    def test_synchronous_route_returns_the_partial_result_instead_of_504(self):
        fake = self.fake_clock(100)(
            json.dumps(SAMPLE_BLUEPRINT, ensure_ascii=False), VALID_CODE, gemini_client.httpx2.ReadTimeout("slow")
        )
        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            orchestrator = Orchestrator(output_dir=Path(tmpdir))
            os.environ["GEMINI_API_KEY"] = "test-key"
            with patch("main.orchestrator", orchestrator), patch.object(
                gemini_client.genai, "Client", fake
            ), patch.object(orchestrator_module.logger, "error"):
                result = generate_npc_assets(GenerateNpcRequest(user_prompt="테스트 NPC"), api_request())

        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(result["bonus_assets_skipped"], "deadline")
        self.assertEqual(orchestrator._active_generations, 0)

    def test_job_deadline_can_be_disabled(self):
        os.environ["GENERATION_JOB_DEADLINE_SECONDS"] = "0"
        observed = []

        def pipeline(*args, **kwargs):
            observed.append(gemini_client.remaining_seconds())
            return {"generation_id": "done", "status": "SUCCESS"}

        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            orchestrator = Orchestrator(output_dir=Path(tmpdir))
            with patch("main.orchestrator", orchestrator), patch.object(
                orchestrator, "execute_pipeline", side_effect=pipeline
            ):
                job = self.run_job(orchestrator)

        self.assertEqual(job["status"], "COMPLETED")
        self.assertEqual(observed, [None])
        self.assertEqual(orchestrator._active_generations, 0)

    def test_synchronous_route_runs_under_its_own_deadline_and_returns_504(self):
        observed = []

        def pipeline(request, *args, **kwargs):
            observed.append(gemini_client.remaining_seconds())
            cause = RuntimeError(f"transport echoed {request.client_api_key}")
            raise gemini_client.GenerationDeadlineExceeded("out of time") from cause

        with tempfile.TemporaryDirectory(dir=".") as tmpdir:
            test_orchestrator = Orchestrator(output_dir=Path(tmpdir))
            request = GenerateNpcRequest(user_prompt="테스트 NPC", client_api_key="client-secret-key")
            with patch("main.orchestrator", test_orchestrator), patch.object(
                test_orchestrator, "execute_pipeline", side_effect=pipeline
            ), self.assertLogs("npc_simulator", level="ERROR") as logs:
                with self.assertRaises(HTTPException) as raised:
                    generate_npc_assets(request, api_request())

        self.assertEqual(raised.exception.status_code, 504)
        self.assertIn("generation-jobs", raised.exception.detail)
        self.assertEqual(test_orchestrator._active_generations, 0)
        self.assertTrue(0 < observed[0] <= 240)
        self.assertIsNone(gemini_client.remaining_seconds())
        logged = "\n".join(logs.output)
        self.assertIn("[REDACTED]", logged)
        self.assertNotIn("client-secret-key", logged)

    def test_empty_model_response_becomes_empty_text(self):
        with patch.object(gemini_client.genai, "Client", FakeGemini(None)):
            self.assertEqual(gemini_client.generate_text("prompt", None), "")


class SdkCompatibilityTests(unittest.TestCase):
    """The other Gemini tests replace the SDK, so check the real one still takes these arguments."""

    def test_installed_sdk_accepts_the_arguments_gemini_client_passes(self):
        constructor = inspect.signature(gemini_client.genai.Client.__init__).parameters
        for name in ("api_key", "http_options"):
            self.assertIn(name, constructor)

        # Building a real client makes no network request.
        with patch.dict(os.environ, {"GOOGLE_GENAI_USE_VERTEXAI": "", "GOOGLE_GENAI_USE_ENTERPRISE": ""}):
            client = gemini_client.genai.Client(
                api_key="not-a-real-key", http_options=gemini_client._http_options(30)
            )
        self.addCleanup(client.close)
        signature = inspect.signature(client.models.generate_content)
        signature.bind(model="model", contents="contents", config=None)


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
        self.assertEqual(names, {"google-genai", "pydantic", "fastapi", "httpx", "uvicorn"})

    def test_constraints_pin_every_dependency_consistently(self):
        def pins(path):
            result = {}
            for line in Path(path).read_text(encoding="utf-8").splitlines():
                if line.strip() and not line.startswith("#"):
                    self.assertRegex(line, r"^[A-Za-z0-9._-]+==\d+(\.\d+)+$")
                    name, version = line.split("==")
                    result[name.lower().replace("_", "-")] = version
            return result

        constraints = pins("constraints.txt")
        for name, version in pins("requirements.txt").items():
            self.assertEqual(constraints.get(name), version, name)
        # Transitive dependencies are listed too.
        self.assertIn("starlette", constraints)
        for path in ("Dockerfile", ".github/workflows/test.yml"):
            self.assertIn("-r requirements.txt -c constraints.txt", Path(path).read_text(encoding="utf-8"))
        self.assertIn("COPY requirements.txt constraints.txt ./", Path("Dockerfile").read_text(encoding="utf-8"))

    def test_dockerfile_does_not_install_a_compiler_toolchain(self):
        dockerfile = Path("Dockerfile").read_text(encoding="utf-8")

        self.assertNotIn("build-essential", dockerfile)
        self.assertNotIn("apt-get", dockerfile)

    def test_ci_runs_the_suite_on_the_docker_python_version(self):
        workflow = Path(".github/workflows/test.yml").read_text(encoding="utf-8")
        dockerfile = Path("Dockerfile").read_text(encoding="utf-8")

        self.assertIn('python-version: "3.11"', workflow)
        self.assertRegex(workflow, r"push:\n\s+branches: \[main\]\n\s+pull_request:")
        self.assertIn("FROM python:3.11", dockerfile)
        self.assertIn("pip install -r requirements.txt", workflow)
        self.assertIn("python -m unittest discover -s tests", workflow)

    def test_gemini_settings_are_documented(self):
        env_example = Path(".env.example").read_text(encoding="utf-8")
        readme = Path("README.md").read_text(encoding="utf-8")

        for name in ("GEMINI_MODEL", "GEMINI_TIMEOUT_SECONDS", "GEMINI_MAX_RETRIES"):
            self.assertIn(f"{name}=", env_example)
            self.assertIn(name, readme)


if __name__ == "__main__":
    unittest.main()
