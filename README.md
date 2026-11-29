# NPC Simulator

Gemini 기반 멀티 에이전트가 게임 NPC 설계서, Unity C# FSM 컨트롤러, QA 리포트, 보너스 대사를 생성하고 저장하는 제품형 MVP입니다.

## 대상 고객

인디 게임 스튜디오, 소규모 콘텐츠 제작팀, Unity 프로토타이핑 팀처럼 반복적인 NPC 설계와 구현 검증에 많은 시간을 쓰는 소규모 게임 개발 조직을 대상으로 합니다.

## 핵심 문제와 해결

NPC 제작은 기획 문서, 대화 트리, 런타임 코드, QA 검증이 분리되어 있어 작은 변경도 반복 비용이 큽니다. NPC Simulator는 하나의 컨셉 입력에서 구조화된 JSON blueprint, Unity용 C# FSM 코드, QA 리포트, 저장 가능한 generation bundle을 한 번에 생성해 반복 제작 시간을 줄입니다.

## 주요 기능

- Gemini 기반 NPC design agent (기본 모델 Gemini 2.5 Flash, 환경 변수로 변경 가능)
- Gemini 호출 timeout과 일시 오류 자동 재시도
- Unity 프로젝트에 옮겨 넣을 수 있는 zip export
- Unity C# FSM controller를 생성하는 developer agent
- schema, dialogue tree, Unity code를 확인하는 QA agent
- self-healing loop를 통한 코드 재생성
- `generation_id` 기반 결과 저장 및 조회 API
- 모바일 companion UI를 고려한 컨셉 입력, 요약 확인, 출력 접힘 보기
- 대시보드에서 generation history 조회, blueprint, C# code, QA report, full bundle 다운로드
- job 기반 비동기 생성 API와 단계별 진행 상태 조회
- QA 요약, Unity C# 파일명/클래스명 메타데이터 제공
- 사용자 Gemini API 키를 저장하지 않고 1회 job에만 사용하는 비용 방어 모드
- Full bundle JSON 다운로드 및 업로드 복원 중심의 서버 저장 최소화 흐름
- Google Cloud Run 배포를 고려한 FastAPI 서버와 Dockerfile

## 아키텍처

```text
Browser dashboard
  -> FastAPI /api/v1/generation-jobs
    -> Design Agent: Gemini blueprint JSON 생성
    -> Python json.loads + Pydantic blueprint 검증
    -> Developer Agent: Unity C# FSM 생성
    -> QA Agent: schema/dialogue/code readiness 평가
    -> Self-Healing Agent: QA 실패 시 코드 보정
    -> Bulk Generator: 보너스 대사 생성
    -> Full bundle JSON 다운로드
    -> local dev에서는 outputs/generations/{generation_id}.json 임시 저장 가능
```

## 로컬 실행법

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export GEMINI_API_KEY="YOUR_API_KEY"
uvicorn main:app --reload --host 0.0.0.0 --port 8000
```

환경 변수 예시는 `.env.example`에 있습니다. 실제 비밀 값은 `.env`처럼 git에 포함되지 않는 파일이나 배포 환경 변수로 관리하세요. 앱은 시작 시 프로젝트 루트의 `.env`를 자동으로 읽되, 이미 설정된 환경 변수는 덮어쓰지 않습니다.

브라우저에서 `http://127.0.0.1:8000`을 열면 대시보드를 사용할 수 있습니다.

서버와 필수 설정 상태는 health endpoint로 확인할 수 있습니다.

```bash
curl http://127.0.0.1:8000/api/v1/health
```

`status`가 `degraded`이고 `gemini_api_key`가 `false`이면 서버 데모 키가 없다는 뜻입니다. 대시보드에서 사용자 Gemini API 키를 입력하거나 서버에 `GEMINI_API_KEY` 또는 `GOOGLE_API_KEY`를 설정해야 NPC 생성 API를 사용할 수 있습니다.

## 운영 환경 변수

```bash
GEMINI_API_KEY=optional_demo_key
GOOGLE_API_KEY=optional_demo_key
GEMINI_MODEL=gemini-2.5-flash
GEMINI_TIMEOUT_SECONDS=120 # 호출 1회당 timeout(초). 최소 10
GEMINI_MAX_RETRIES=2       # 첫 호출 뒤 추가 재시도 횟수. 0이면 재시도 안 함
MAX_ACTIVE_JOBS=2
MAX_HEALING_ATTEMPTS=3
BONUS_DIALOGUE_COUNT=10
PERSIST_GENERATIONS=true   # Cloud Run(K_SERVICE 설정 시) 기본값은 false
JOB_TTL_SECONDS=3600       # 완료된 job 결과를 메모리에 보관하는 시간
MAX_FINISHED_JOBS=50       # 메모리에 보관하는 완료 job 최대 개수
CORS_ORIGINS=*
```

Gemini API 버전은 `v1beta`를 사용합니다(`google-genai` 3.x의 SDK 기본값은 `v1`). 바꾸려면 SDK 환경 변수 `GOOGLE_GENAI_API_VERSION=v1`을 설정하세요.

네 에이전트(design, developer, self-healing, bonus dialogue)의 Gemini 호출은 모두 `gemini_client.py`를 거칩니다. 재시도는 HTTP 408, 429, 5xx와 timeout, 연결 끊김 같은 일시 오류에만 적용하며, 대기 시간은 약 1초, 2초, 4초로 늘어납니다(최대 30초). 잘못된 API 키처럼 다시 보내도 결과가 같은 오류는 바로 실패합니다. timeout은 시도마다 적용되므로 호출 하나가 최대 `timeout x (1 + 재시도 횟수)`에 대기 시간을 더한 만큼 걸릴 수 있습니다. 동기 `/api/v1/generate`는 이 시간이 Cloud Run의 요청 timeout을 넘을 수 있습니다. 응답의 `model_calls`는 재시도를 세지 않으며, 재시도한 요청은 API 사용량이 추가될 수 있습니다.

배포 공개 모드에서는 비용 방어를 위해 `PERSIST_GENERATIONS=false`, `MAX_ACTIVE_JOBS=6`, `CORS_ORIGINS=https://your-domain.example`처럼 환경별로 조정하세요. 사용자 API 키는 요청 본문에만 포함되며 response, log, saved bundle에는 저장하지 않습니다.

## 테스트

외부 Gemini 호출 없이 핵심 검증 로직, 저장/조회 흐름, 설정 오류 응답을 확인하는 회귀 테스트를 실행할 수 있습니다.

```bash
python -m unittest discover -s tests -v
```

GitHub Actions(`.github/workflows/test.yml`)는 push와 pull request마다 Python 3.11에서 같은 테스트를 실행합니다.

상세 테스트 결과, 발견된 문제, 적용한 개선, 남은 live Gemini 검증 절차는 `TEST_REPORT.md`에 정리되어 있습니다.

## API 예시

NPC 생성:

```bash
curl -X POST http://127.0.0.1:8000/api/v1/generate \
  -H "Content-Type: application/json" \
  -d '{
    "world_setting": {
      "genre": "RPG",
      "lore_summary": "Distopian Incinerator Zone"
    },
    "user_prompt": "폐쇄된 기록 보관소를 지키는 기억 수집가",
    "max_dialogue_depth": 3
  }'
```

응답에는 기존 `blueprint`, `code`, `qa_report`, `self_healing`, `bonus_assets`, `logs`와 함께 `generation_id`, `created_at`, `metrics`, `summary`, `unity_metadata`가 포함됩니다.

비동기 생성 job 시작:

```bash
curl -X POST http://127.0.0.1:8000/api/v1/generation-jobs \
  -H "Content-Type: application/json" \
  -d '{
    "world_setting": {
      "genre": "RPG",
      "lore_summary": "Distopian Incinerator Zone"
    },
    "user_prompt": "폐쇄된 기록 보관소를 지키는 기억 수집가",
    "max_dialogue_depth": 3,
    "client_api_key": "USER_GEMINI_API_KEY_OPTIONAL"
  }'
```

job 상태 조회:

```bash
curl http://127.0.0.1:8000/api/v1/generation-jobs/{job_id}
```

저장된 결과 목록:

```bash
curl http://127.0.0.1:8000/api/v1/generations
```

특정 결과 조회:

```bash
curl http://127.0.0.1:8000/api/v1/generations/{generation_id}
```

## Unity export

대시보드의 **Unity ZIP** 버튼은 화면에 열려 있는 결과(새로 생성했거나 업로드한 bundle)를 zip으로 저장합니다. 서버 저장을 끈 환경에서도 동작합니다.

| 파일 | 내용 |
| --- | --- |
| `{ClassName}.cs` | NPC FSM 컨트롤러. 파일명은 `MonoBehaviour`를 상속한 클래스 이름을 따릅니다. |
| `blueprint.json` | NPC 설계서 |
| `bonus_dialogues.json` | 보너스 대사 |
| `qa_report.json` | QA 결과 |
| `README.txt` | Unity 적용 방법, QA 상태, 남은 이슈 |

서버에 저장된 결과:

```bash
curl -OJ http://127.0.0.1:8000/api/v1/generations/{generation_id}/export.zip
```

서버에 저장하지 않은 결과는 내려받아 둔 bundle JSON을 그대로 보냅니다. 서버는 `code`, `blueprint`, `qa_report`, `bonus_assets`만 읽고 저장하지 않습니다.

```bash
curl -OJ -X POST http://127.0.0.1:8000/api/v1/export.zip \
  -H "Content-Type: application/json" \
  --data-binary @generation-bundle.json
```

C# 코드나 blueprint가 없는 결과(설계 단계 실패 등)는 `422`, 압축 전 내용이 2MB를 넘으면 `413`을 반환합니다. QA가 `NEEDS_REVIEW`인 결과도 export할 수 있으며 남은 이슈는 `README.txt`에 적힙니다. 자동 QA는 Unity 컴파일 검증이 아니므로 Unity Editor Console에서 직접 확인해야 합니다.

## Docker / Cloud Run 배포 개요

1. Google Cloud 프로젝트에서 Artifact Registry와 Cloud Run API를 활성화합니다.
2. 공개 비용 방어를 위해 기본은 사용자 API 키 입력 방식으로 운영합니다.
3. Docker 이미지를 빌드하고 Artifact Registry에 푸시합니다.
4. Cloud Run 서비스로 배포하고 컨테이너 포트 `8080`을 노출합니다.
5. Docker 이미지의 health check는 `/api/v1/health`를 호출해 컨테이너 상태를 확인합니다.
6. 운영 환경에서는 서버 저장을 장기 보관으로 보지 말고 Full bundle JSON 다운로드를 기본 저장 방식으로 둡니다.

로컬 Docker 실행:

```bash
docker build -t npc-simulator .
docker run --rm -p 8080:8080 -e PORT=8080 -e PERSIST_GENERATIONS=false npc-simulator
```

Cloud Run 배포 예시:

```bash
gcloud run deploy npc-simulator \
  --image REGION-docker.pkg.dev/PROJECT/REPOSITORY/npc-simulator:latest \
  --region REGION \
  --allow-unauthenticated \
  --port 8080 \
  --timeout 300 \
  --concurrency 6 \
  --max-instances 1 \
  --set-env-vars PERSIST_GENERATIONS=false,MAX_ACTIVE_JOBS=6,MAX_HEALING_ATTEMPTS=3,BONUS_DIALOGUE_COUNT=10
```

Cloud Run 주의 사항:

- 생성 job은 인스턴스 메모리와 백그라운드 스레드에서 실행됩니다. `--max-instances 1`이 아니면 job 상태 조회가 다른 인스턴스로 라우팅되어 404가 날 수 있습니다. 여러 인스턴스로 확장하려면 Cloud Tasks/Firestore 같은 외부 큐와 저장소가 필요합니다.
- Cloud Run 기본 설정은 응답 후 CPU를 제한하므로 약 2분 걸리는 백그라운드 생성이 멈출 수 있습니다. `--no-cpu-throttling`(CPU always allocated)을 사용하세요.
- `K_SERVICE` 환경 변수가 있으면(Cloud Run) `PERSIST_GENERATIONS`의 기본값은 `false`입니다. 저장을 켜면 `/api/v1/generations`가 인증 없이 모든 생성 결과를 노출하므로 공개 배포에서는 켜지 마세요.
- 동기 `/api/v1/generate`와 비동기 job은 같은 `MAX_ACTIVE_JOBS` 한도를 공유하며, 한도를 넘으면 `429`를 반환합니다.
- 저장이 꺼진 상태에서는 완료된 job 결과가 메모리에만 있습니다. `JOB_TTL_SECONDS`가 지나거나 완료 job이 `MAX_FINISHED_JOBS`를 넘으면 결과가 사라지고 job 조회는 `404`를 반환하므로, 결과는 완료 직후 Full bundle로 다운로드하세요.
- 사용자에게는 Gemini 할당량 초과(429)와 API 키/요청 거부(400/401/403)만 구체적인 고정 메시지로 보여 주고, 그 밖의 오류 상세는 서버 로그에만 남깁니다.

## Cloudflare 도입 단계

초기 공개는 Cloud Run의 `*.run.app` URL만으로 충분합니다. 외부 브랜딩 단계에서 도메인을 구매해 Cloudflare DNS에 연결하고, 이후 필요하면 `app.example.com`은 Cloudflare Pages, `api.example.com`은 Cloud Run으로 분리합니다. 공개 전에는 `CORS_ORIGINS`를 실제 앱 도메인으로 제한하세요.

## XPRIZE 카테고리 추천

추천 카테고리: **Small Business Services**

NPC Simulator는 소규모 게임 제작팀이 NPC 콘텐츠 제작과 검증을 빠르게 제품화하도록 돕는 업무 자동화 서비스에 가깝습니다.

## Gemini/Google Cloud 사용 지점

- Gemini 2.5 Flash: NPC blueprint 생성, Unity C# 코드 생성, self-healing, 보너스 대사 생성
- FastAPI on Google Cloud Run: 서버리스 API 및 대시보드 호스팅
- Google Secret Manager 권장: Gemini API 키 관리
- Artifact Registry 권장: Cloud Run 배포용 컨테이너 이미지 저장
