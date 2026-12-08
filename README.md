# NPC Simulator

Gemini 기반 멀티 에이전트가 게임 NPC 설계서, Unity C# FSM 컨트롤러, QA 리포트, 보너스 대사를 생성하고 저장하는 제품형 MVP입니다.

이 저장소에는 두 가지 방식이 함께 있습니다.

- **v1**(`/api/v1/*`, 대시보드의 보조 화면 **C# 코드 생성 (v1)**): LLM이 NPC 설계와 C# 코드를 만듭니다. 지금도 쓸 수 있습니다.
- **v2**(`/api/v2/*`, 대시보드의 기본 화면 **NPC 프로젝트**): NPC를 JSON 데이터로 다루고, 서버가 결정적으로 검증한 뒤 Unity 패키지 `com.npcsim.runtime`이 읽는 파일로 내보냅니다. C# 코드는 만들지 않습니다. 설계는 [docs/design-v2.md](docs/design-v2.md)에 있습니다. **v2 API로 NPC를 새로 생성하는 기능(`POST /api/v2/projects/{pid}/npcs`)과 job 조회(`GET /api/v2/jobs/{job_id}`), 그리고 대시보드의 NPC 생성 화면(T12b)은 구현·병합되어 있고, Gemini를 mock한 자동 테스트와 모의 서버 브라우저 스모크(화면 통합 전 기준)를 통과했습니다. 2026-12-03에 실제 Gemini 키로 T0 실측(38회)과 T13 20컨셉 v1 vs v2 실측(40회, 모델 `gemini-3.5-flash-lite`)을 마쳤습니다. T13에서 v2는 20/20이 검증 `READY`였고(`issue_count` 0, Unity zip export 20/20) 생성 1회 평균 LLM 호출 `1.0회`·NPC당 추정 비용 `$0.001735`로, v1(평균 `3.85회`, `$0.011445`) 대비 호출 -74.0%, 비용 -84.8%, 중앙 지연 2.38초 대 11.38초였습니다([docs/poc/bench-v1-v2.md](docs/poc/bench-v1-v2.md)). 다만 v1 C#의 실제 Unity 컴파일 성공률, v2 zip의 Unity Editor 임포트, Unity CI 실행, 실제 Docker 빌드·실행은 아직 하지 않았습니다(미확인).** 대시보드에서는 프로젝트의 **NPC 추가**에서 컨셉으로 NPC를 만들거나(**NPC 생성**) v1 번들을 가져와(**v1 번들 가져오기**) 검증하고 Unity로 내보낼 수 있으며, API는 [v2 API](#v2-api-개발-중)로 직접 호출할 수도 있습니다.

v2를 쓰는 방법은 바로 아래 빠른 시작에, v1의 앞으로의 일정은 [v1 deprecated 일정](#v1-deprecated-일정)에 있습니다.

## v2 빠른 시작 (Unity에서 대화를 보기까지)

Python 3.11과 Unity 2022.3 이상이 필요합니다. 이 과정에는 **Gemini 키가 필요 없습니다.** 샘플 v1 번들 [docs/samples/v1-bundle-sample.json](docs/samples/v1-bundle-sample.json)을 쓰기 때문입니다. 시간은 어림값입니다.

> **확인 상태:** 1~4단계(서버, 프로젝트 만들기, 가져오기, export)는 실제 서버로 확인했고, 자동 테스트(`tests/test_docs.py`)가 같은 순서를 매번 실행합니다. 5단계(Unity)는 이 문서를 쓴 환경에 Unity가 없어서 **직접 실행해 보지 못했습니다.** "10분 안에 끝낼 수 있는가"는 아직 측정하지 않았습니다([1단계 완료 기준 판정](docs/design-v2.md#1단계-완료-기준-판정-t14)).

1. **서버를 실행합니다 (약 2분).**

   ```bash
   python -m venv .venv
   source .venv/bin/activate        # Windows: .venv\Scripts\activate
   pip install -r requirements.txt -c constraints.txt
   uvicorn main:app --host 127.0.0.1 --port 8000
   ```

   `http://127.0.0.1:8000`에서 **대시보드 열기**를 선택하거나 `http://127.0.0.1:8000/dashboard`로 바로 이동합니다. 대시보드는 **NPC 프로젝트** 화면으로 열립니다. 키를 설정하지 않았으므로 `/api/v1/health`의 `status`가 `degraded`로 보이지만, v2 샘플 가져오기·검증·내보내기는 키 없이 동작합니다.

2. **프로젝트를 만듭니다 (약 1분).** **NPC 프로젝트** 화면에서 이름을 적고 **프로젝트 만들기**를 누릅니다. 프로젝트 ID(선택)와 World Spec은 접혀 있는 **고급 설정**에 있으며, 여기서는 기본값 그대로 둡니다. 프로젝트는 NPC들이 함께 쓰는 상태, 변수, 팩션, 액션의 목록(World Spec)을 가집니다.

3. **NPC를 가져옵니다 (약 1분).** 만든 프로젝트를 열고 **NPC 추가 > v1 번들 가져오기**에서 `docs/samples/v1-bundle-sample.json`을 골라 가져옵니다. NPC 목록에 `archive_memory_keeper`가 `READY`로 나타납니다. 직접 만든 NPC를 쓰려면 **C# 코드 생성 (v1)** 결과에서 [바로 가져오거나](#v1-결과를-프로젝트로-옮기기), 전에 저장한 Full bundle JSON 파일을 여기서 고릅니다. 샘플 대신 컨셉으로 만들려면 **NPC 추가 > NPC 생성**을 쓰며, 이때는 Gemini 키가 필요합니다. 번들이 쓰는 상태 이름이 프로젝트의 World Spec에 없으면 가져올 때 World Spec에 추가되고 응답에 `world_spec_changed: true`가 담깁니다.

4. **Unity용 zip을 받습니다 (약 1분).** **번들과 Unity export**에서 **Unity zip 내려받기**를 눌러 zip을 저장합니다. 안에는 `Assets/NpcSim/{project_id}/` 아래 `WorldSpec.npcworld.json`, `Npcs/*.npc.json`, `Localization/strings.ko.csv`, `Reports/validation-report.json`, `npcsim-manifest.json`, 그리고 zip 안의 `README.md`가 들어 있습니다. 검증이 `FAILED`인 NPC는 기본으로 빠지고 manifest의 `skipped`에 사유가 적힙니다.

5. **Unity에서 재생합니다 (약 5분).**
   1. 새 Unity 프로젝트(2022.3 이상)를 만듭니다. **프로젝트 경로는 짧게(100자 이하 권장)** 하세요. Windows의 경로 길이 제한 때문입니다.
   2. Package Manager에서 [런타임 패키지를 설치](#unity-런타임-설치)합니다.
   3. zip을 **Unity 프로젝트 루트**(`Assets`와 `Packages`가 있는 폴더)에 풉니다. 기존 파일은 덮어쓰지 않습니다.
   4. Package Manager의 NPC Simulator Runtime에서 **Samples > Basic Dialogue (uGUI) > Import**를 누릅니다.
   5. 빈 씬의 빈 GameObject에 `NpcController`와 `BasicDialogueWindow`를 붙이고, `NpcController.definition`에 `Assets/NpcSim/{project_id}/Npcs/archive_memory_keeper`를 넣은 뒤 Play를 누릅니다.

   직접 UI를 만들려면 [런타임 패키지 README](unity/com.npcsim.runtime/README.md)의 이벤트(`NodeEntered`, `DialogueEnded`)를 쓰세요.

같은 NPC를 고쳐서 다시 export한 zip을 같은 위치에 풀면 파일이 덮어써집니다. 경로가 같으므로 Unity는 같은 에셋(GUID)으로 인식하고, 씬의 `NpcController.definition` 참조가 유지될 것으로 설계했습니다. 서버 쪽 경로 안정성은 테스트로 확인했지만, **Unity에서 참조가 유지되는지는 아직 실행해 보지 못했습니다.** 다시 export할 때 빠진 NPC 파일은 자동으로 지워지지 않으니 `npcsim-manifest.json`의 `npcs[]`와 비교해 직접 지우세요.

### Unity 런타임 설치

Package Manager에서 **+ > Add package from git URL...**을 누르고 아래 주소를 입력합니다.

```text
https://github.com/esin3329/NPC-Simulator.git?path=/unity/com.npcsim.runtime#runtime-v0.1.0
```

`#runtime-v0.1.0`은 버전을 고정하는 태그입니다. **이 태그는 아직 만들어지지 않았습니다.** 릴리스할 때 만들며, 그 전에 위 주소로 설치하면 실패합니다. 태그가 생기기 전에는 `#runtime-v0.1.0` 대신 `#main`을 쓰세요. 이 경우 버전이 고정되지 않아 저장소가 바뀌면 설치되는 내용도 바뀝니다.

```text
https://github.com/esin3329/NPC-Simulator.git?path=/unity/com.npcsim.runtime#main
```

서버가 내려주는 export zip의 `README.md`와 `npcsim-manifest.json`에도 태그가 붙은 주소가 적혀 있습니다. 대시보드의 **런타임 패키지(tgz) 함께 담기**를 켜고 받으면 `Packages/com.npcsim.runtime-0.1.0.tgz`가 zip에 들어 있어 git 없이 설치할 수 있습니다. `Packages/manifest.json`의 `dependencies`에 `"com.npcsim.runtime": "file:com.npcsim.runtime-0.1.0.tgz"`를 추가하세요. 서버가 이 저장소의 `unity/com.npcsim.runtime/` 폴더를 찾을 수 있어야 하고, 없으면 `501`입니다. 서버가 tgz를 zip에 담는 것까지는 확인했지만, 그 tgz를 Unity에서 설치해 보지는 못했습니다. 사용법 전체는 [unity/com.npcsim.runtime/README.md](unity/com.npcsim.runtime/README.md)에 있습니다.

## v1 deprecated 일정

v2 설계의 원칙은 "v1은 1단계 동안 유지하고 이후 deprecated로 표시한다"입니다. **날짜는 아직 정해지지 않았습니다.** 아래 표는 조건으로 적었고, 날짜가 정해지면 이 표에 먼저 적습니다.

| 시점 | v1 (`/api/v1/*`, v1 화면, LLM이 만든 C#) | v2 (`/api/v2/*`) |
| --- | --- | --- |
| 1단계 (지금) | API와 C# 생성 기능을 유지합니다. 대시보드에서는 보조 화면 **C# 코드 생성 (v1)**입니다. deprecated 표시는 없습니다 | 프로젝트, 검증, v1 가져오기, 번들, Unity export를 쓸 수 있고, API와 대시보드 NPC 생성 화면으로 NPC 생성 job을 시작하고 조회할 수 있습니다(자동 테스트는 mock). 실제 Gemini 실측은 T0 38회([docs/poc/gemini-schema.md](docs/poc/gemini-schema.md))와 T13 20컨셉 v1 vs v2 40회([docs/poc/bench-v1-v2.md](docs/poc/bench-v1-v2.md))를 마쳤고, v2는 20/20 `READY`, 평균 `1.0회`·`$0.001735`(v1 `3.85회`·`$0.011445`)였습니다. v1 C#의 Unity 컴파일 성공률, v2 zip의 Unity Editor 임포트와 10분 테스터 측정, Unity CI 실행은 아직 하지 않았습니다 |
| 1단계 완료 기준을 통과한 뒤 | deprecated로 표시합니다. 표시 방법(문서, 화면, 응답 헤더)은 그때 정합니다 | v1 C#의 Unity 컴파일 성공률과 v2 임포트 성공률 측정, Unity CI 통과까지 갖춥니다. 컨셉 20개 v1 vs v2 서버 측 실측(T13 `--live`)과 T0 재측정은 끝났고, 대시보드의 NPC 생성 화면은 이미 있습니다 |
| 제거 | 날짜 없음. 정하기 전에는 제거하지 않습니다 | |

### v1 결과를 프로젝트로 옮기기

지금 v1 NPC를 v2로 옮기는 방법은 두 가지이며, 둘 다 Gemini 키가 필요 없습니다.

- **C# 코드 생성 (v1)** 결과에서 **NPC 프로젝트로 가져오기**를 누르고, 대상 프로젝트를 고르거나 새로 만든 뒤 가져오기를 확인합니다. 파일을 내려받아 다시 올리지 않아도 됩니다.
- 프로젝트의 **NPC 추가 > v1 번들 가져오기**에서 전에 저장한 Full bundle JSON 파일이나 샘플 파일을 고릅니다.

v1 번들의 조건 중 변환하지 못한 것은 `import_losses`로 남고, 사용자가 조건을 새로 넣거나 그 선택지를 지우기 전까지 `READY`가 되지 않습니다. v1이 만든 C# 코드는 v2로 옮겨지지 않습니다(v2는 C#을 만들지 않습니다). 1단계 완료 기준의 현재 판정은 [docs/design-v2.md](docs/design-v2.md#1단계-완료-기준-판정-t14)에 있고, 8개 중 통과 3개(3·7·8번), 일부 확인 3개(2·4·6번), 미확인 2개(1·5번)입니다.

## 대상 고객

인디 게임 스튜디오, 소규모 콘텐츠 제작팀, Unity 프로토타이핑 팀처럼 반복적인 NPC 설계와 구현 검증에 많은 시간을 쓰는 소규모 게임 개발 조직을 대상으로 합니다.

## 핵심 문제와 해결

NPC 제작은 기획 문서, 대화 트리, 런타임 코드, QA 검증이 분리되어 있어 작은 변경도 반복 비용이 큽니다. NPC Simulator는 하나의 컨셉 입력에서 구조화된 JSON blueprint, Unity용 C# FSM 코드, QA 리포트, 저장 가능한 generation bundle을 한 번에 생성해 반복 제작 시간을 줄입니다.

## 주요 기능

- Gemini 기반 NPC design agent (기본 모델 Gemini 3.5 Flash-Lite, 환경 변수로 변경 가능)
- Gemini 호출 timeout과 일시 오류 자동 재시도
- Unity C# FSM controller를 생성하는 developer agent
- blueprint 상태·노드 연결·도달성·순환·요청 깊이를 검증하는 QA agent
- C# 정적 구조 검사와 self-healing loop를 통한 코드 재생성
- `generation_id` 기반 결과 저장 및 조회 API
- 모바일 companion UI를 고려한 컨셉 입력, 요약 확인, 출력 접힘 보기
- 대시보드에서 generation history 조회, blueprint, C# code, QA report, full bundle 다운로드
- job 기반 비동기 생성 API와 단계별 진행 상태 조회
- QA 요약, Unity C# 파일명/클래스명 메타데이터 제공
- 사용자 Gemini API 키를 저장하지 않고 1회 job에만 사용하는 비용 방어 모드
- Full bundle JSON 다운로드 및 업로드 복원 중심의 서버 저장 최소화 흐름
- Google Cloud Run 배포를 고려한 FastAPI 서버와 Dockerfile

## 대시보드 동작

- `/dashboard`는 **NPC 프로젝트** 화면으로 열립니다. 코드 생성은 별도의 보조 선택지 **C# 코드 생성 (v1)**에 있고, `/dashboard#v1`로 바로 열 수 있습니다.
- 프로젝트 안의 **NPC 추가**에서 **NPC 생성**(Gemini 키 필요: 서버 키 또는 직접 입력)과 **v1 번들 가져오기**(키 불필요) 중 하나를 고릅니다.

아래는 **C# 코드 생성 (v1)** 화면의 동작입니다.

- API 키 입력은 제출 시 브라우저 필드에서 지우며, 생성 bundle에는 저장하지 않습니다.
- 초기화는 브라우저의 요청과 화면 추적을 중단합니다. 서버가 이미 접수한 job은 계속 실행될 수 있고 화면에서 그 가능성을 알립니다.
- 복사와 다운로드는 유효한 결과가 있을 때만 활성화됩니다. 개별 다운로드는 선택한 JSON/C#/QA/대사와 일치하고, 전체 저장은 bundle을 내보냅니다.
- JSON bundle 업로드는 10 MiB 이하이며 필수 결과 구조를 검증합니다. 잘못된 파일은 현재 화면의 결과를 덮어쓰지 않습니다.

## 검증 범위

QA는 blueprint 구조와 대화 그래프를 검증하고, 생성된 C#의 필수 구조·기본 구문 오류를 정적으로 검사합니다. **Unity 컴파일이나 게임 런타임 동작은 확인하지 않으므로**, `PASSED`는 정적 검증 통과, `NEEDS_UNITY_COMPILE`은 Unity 프로젝트에서 별도 컴파일·동작 검증이 필요하다는 뜻입니다. 생성된 대화 시뮬레이션은 실행 로그가 아니라 모델이 작성한 예시입니다.

## 아키텍처

```text
Browser dashboard: C# 코드 생성 (v1)
  -> FastAPI /api/v1/generation-jobs
    -> Design Agent: Gemini blueprint JSON 생성
    -> Pydantic JSON/schema/graph validation
    -> Developer Agent: Unity C# FSM generation
    -> Static C# structure QA (not Unity compilation/runtime validation)
    -> Self-healing for static C# issues
    -> Bonus dialogue generation
    -> Generation bundle storage/download
```

## 로컬 실행법

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt -c constraints.txt
export GEMINI_API_KEY="YOUR_API_KEY"
uvicorn main:app --reload --host 0.0.0.0 --port 8000
```

환경 변수 예시는 `.env.example`에 있습니다. 실제 비밀 값은 `.env`처럼 git에 포함되지 않는 파일이나 배포 환경 변수로 관리하세요. 앱은 시작 시 프로젝트 루트의 `.env`를 자동으로 읽되, 이미 설정된 환경 변수는 덮어쓰지 않습니다.

브라우저에서 `http://127.0.0.1:8000`을 열면 소개 페이지가 표시됩니다. 작업 화면은 **대시보드 열기** 또는 `http://127.0.0.1:8000/dashboard`로 이동하면 됩니다. 대시보드는 **NPC 프로젝트** 화면으로 열립니다.

서버와 필수 설정 상태는 health endpoint로 확인할 수 있습니다.

```bash
curl http://127.0.0.1:8000/api/v1/health
```

`status`가 `degraded`이고 `gemini_api_key`가 `false`이면 서버 데모 키가 없다는 뜻입니다. 대시보드에서 사용자 Gemini API 키를 입력하거나 서버에 `GEMINI_API_KEY` 또는 `GOOGLE_API_KEY`를 설정해야 NPC 생성 API를 사용할 수 있습니다. v1 번들 가져오기, 검증, Unity export는 키 없이 동작합니다.

의존성 버전은 직접 의존성은 `requirements.txt`, 전이 의존성까지는 `constraints.txt`에 고정합니다. 갱신할 때는 `requirements.txt`의 버전을 바꾼 뒤, 새 Python 3.11 venv에서 `pip install -r requirements.txt`를 실행하고 `pip freeze` 결과로 `constraints.txt`를 교체하세요(파일 위 주석은 유지).

## 운영 환경 변수

```bash
GEMINI_API_KEY=optional_demo_key
GOOGLE_API_KEY=optional_demo_key
GEMINI_MODEL=gemini-3.5-flash-lite
GEMINI_TIMEOUT_SECONDS=120 # 호출 1회당 timeout(초). 최소 10
GEMINI_MAX_RETRIES=2       # 첫 호출 뒤 추가 재시도 횟수. 0이면 재시도 안 함
SYNC_GENERATION_DEADLINE_SECONDS=240 # 동기 /generate 전체 시간 제한(초). 0이면 제한 없음
GENERATION_JOB_DEADLINE_SECONDS=300  # 비동기 job 하나의 전체 시간 제한(초). 0이면 제한 없음
MAX_ACTIVE_JOBS=2
MAX_GENERATIONS_PER_HOUR=10
MAX_REQUEST_BODY_BYTES=65536
MAX_HEALING_ATTEMPTS=3
BONUS_DIALOGUE_COUNT=10
PERSIST_GENERATIONS=true   # Cloud Run(K_SERVICE 설정 시) 기본값은 false
PERSIST_GENERATION_JOBS=true
JOB_RETENTION_SECONDS=3600
MAX_RETAINED_JOBS=100
# Set SESSION_SECRET to 64 random hex characters in production.
# Generate once: python -c "import secrets; print(secrets.token_hex(32))"
CORS_ORIGINS=*
```

기본 모델은 `gemini-3.5-flash-lite`입니다. Google의 [지원 중단 안내](https://ai.google.dev/gemini-api/docs/deprecations)에 따르면 2026-12-01부터 `gemini-2.5-flash` 요청은 이 모델로 연결됩니다. 기존 `.env`에 `GEMINI_MODEL=gemini-2.5-flash`가 남아 있다면 바꾸세요. 새 모델에서는 `temperature`가 무시되므로 에이전트는 이 값을 보내지 않습니다. 실제 API 호출·스키마 수용·토큰·비용은 T0(38회, [docs/poc/gemini-schema.md](docs/poc/gemini-schema.md))와 T13(20컨셉, [docs/poc/bench-v1-v2.md](docs/poc/bench-v1-v2.md))으로 확인했으나, 사람이 체감하는 대사 품질과 Unity 실행은 아직 별도 평가가 필요합니다.

`MAX_ACTIVE_JOBS`는 동기 API와 비동기 job을 합친 프로세스별 동시 생성 상한입니다. `MAX_GENERATIONS_PER_HOUR`는 서명된 브라우저 세션당 시간당 생성 상한이며, `MAX_REQUEST_BODY_BYTES`는 API 본문 크기 상한입니다. Cloud Run 인스턴스별 메모리 제한이므로 전체 서비스의 절대 비용 한도는 아닙니다. 쿠키를 지우면 새 세션이 발급되므로 인증 계정 기반 과금 제한으로 간주하면 안 됩니다.

브라우저는 서명된 `HttpOnly`, `SameSite=Lax` 세션 쿠키로 job과 저장 결과를 격리합니다. 이 쿠키는 로그인 계정이 아니라 같은 브라우저 세션을 구분하는 capability입니다. `SESSION_SECRET`을 32바이트 이상의 무작위 값으로 설정하면 세션 소유자 식별자가 안정적으로 검증됩니다. 비워 두면 프로세스마다 임의 키를 사용하므로 재시작이나 다른 인스턴스에서 기존 세션으로 접근할 수 없습니다. **고정된 secret은 identity만 보존하며 job/result 파일을 공유하거나 복구하지 않습니다.** 이전 세션 소유자 정보가 없는 저장 파일은 안전을 위해 API 목록/조회에서 숨깁니다.

`PERSIST_GENERATION_JOBS=true`는 `outputs/generations/.jobs/`에 제한된 job 상태만 원자적으로 기록합니다. 재시작 시 완료된 job은 결과 bundle이 저장되어 있을 때만 복구하고, 실행 중이던 job은 실패 상태로 바꿉니다. `JOB_RETENTION_SECONDS`(최소 60초)와 `MAX_RETAINED_JOBS`가 완료 job을 정리합니다. 클라이언트 API 키는 상태 파일에 기록하지 않으며 실패 메시지에서도 제거합니다. `PERSIST_GENERATION_JOBS` 기본값은 `PERSIST_GENERATIONS`를 따릅니다.

이 파일 저장은 단일 로컬 프로세스용 best effort입니다. Cloud Run 컨테이너 파일시스템은 durable/shared storage가 아니며 instance restart 후 보존을 보장하지 않습니다. 여러 instance의 job/result/rate-limit 상태도 공유되지 않습니다. durable background delivery와 복수 instance 운영에는 Cloud Tasks와 공유 durable storage가 필요합니다.

배포에서는 `PERSIST_GENERATIONS=false`, `PERSIST_GENERATION_JOBS=false`, 필요한 `SESSION_SECRET`, 명시적인 `CORS_ORIGINS`를 설정하세요. 사용자 API 키는 요청 본문으로만 전송되며 response, 로그, 저장 bundle에는 포함하지 않습니다. 세션 rate limit은 process-local best effort라서 강한 사용자별 quota 또는 결제 한도가 아닙니다.

`K_SERVICE` 환경 변수가 있으면(Cloud Run) `PERSIST_GENERATIONS` 기본값은 `false`입니다. 명시적으로 설정하면 그 값을 따릅니다. `PERSIST_GENERATION_JOBS` 기본값은 `PERSIST_GENERATIONS`를 따르므로 Cloud Run에서는 job 상태 영속화도 함께 꺼집니다(Cloud Run 파일시스템은 인스턴스별 메모리라 재시작 후 남지 않습니다).

사용자에게는 Gemini 할당량 초과(429)와 API 키/요청 거부(400/401/403)만 구체적인 고정 메시지로 보여 주고, 그 밖의 오류 상세는 서버 로그에만 남기며, 로그에 남길 때도 사용자 API 키는 `[REDACTED]`로 치환합니다.

본문이 `MAX_REQUEST_BODY_BYTES`를 넘으면 API가 `413`을 반환합니다. 동시 생성 또는 세션 시간당 제한은 `429`와 `Retry-After` 헤더로 반환됩니다.

Gemini API 버전은 `v1beta`를 사용합니다(`google-genai` 3.x의 SDK 기본값은 `v1`). 바꾸려면 SDK 환경 변수 `GOOGLE_GENAI_API_VERSION=v1`을 설정하세요.

네 에이전트(design, developer, self-healing, bonus dialogue)의 Gemini 호출은 모두 `gemini_client.py`를 거칩니다. 재시도는 HTTP 408, 429, 5xx와 timeout, 연결 끊김 같은 일시 오류에만 적용하며, 대기 시간은 약 1초, 2초, 4초로 늘어납니다(최대 30초). 429 응답이 대기 시간을 알려 주면 그보다 일찍 재시도하지 않으며, 그 시간이 30초를 넘거나 남은 전체 시간 안에 다시 호출할 수 없으면 재시도하지 않고 429를 반환합니다. 잘못된 API 키처럼 다시 보내도 결과가 같은 오류는 바로 실패합니다. timeout은 시도마다 적용되므로 호출 하나가 최대 `timeout x (1 + 재시도 횟수)`에 대기 시간을 더한 만큼 걸릴 수 있습니다. 응답의 `model_calls`는 재시도를 세지 않으며, 재시도한 요청은 API 사용량이 추가될 수 있습니다.

생성 한 번의 전체 시간에도 제한이 있습니다. 파이프라인은 Gemini를 여러 번 호출하므로 호출별 설정만으로는 전체 시간을 제한할 수 없습니다. 동기 `/api/v1/generate`는 `SYNC_GENERATION_DEADLINE_SECONDS`(기본 240초, Cloud Run 예시의 `--timeout 300`보다 짧게), 비동기 job은 `GENERATION_JOB_DEADLINE_SECONDS`(기본 300초, job 실행 시작부터)를 사용합니다. 0이면 해제하며 그 밖의 값은 최소 30초입니다. 남은 시간에 맞춰 각 시도의 timeout을 줄이고, 시간 안에 끝낼 수 없는 재시도는 건너뜁니다. 새 호출에 10초 미만이 남으면 동기 요청은 `504`를 반환하고, job은 `FAILED`와 `Generation exceeded the 5-minute limit. Please retry.` 같은 고정 메시지를 남깁니다(429처럼 이미 받은 HTTP 오류는 기존 메시지 그대로). 설계나 코드 생성 단계에서 넘기면 이렇게 실패합니다. 코드가 만들어진 뒤에는 결과를 버리지 않습니다. self-healing 도중에 시간 초과나 재시도를 다 쓴 일시 오류(429, 503 등)가 나면 마지막 코드와 QA 리포트를 `NEEDS_REVIEW`로 반환하고, `healing_interrupted`(`deadline` 또는 `error`)를 표시하며 보너스 대사는 건너뜁니다. 잘못된 API 키(403) 같은 영구 오류는 실패로 처리합니다. 보너스 대사는 남은 시간이 30초 미만이면 시작하지 않으며, 시간 초과나 재시도를 다 쓴 일시 오류가 나면 `bonus_assets`를 비우고 `bonus_assets_skipped`(`deadline` 또는 `error`)를 표시합니다. 이때 상태는 QA 결과를 따릅니다. 제한은 Gemini 호출에 적용되고 HTTP timeout은 연결·읽기 단계별이므로 근사치입니다.

## 테스트

외부 Gemini 호출 없이 핵심 검증 로직, 저장/조회 흐름, 설정 오류 응답을 확인하는 회귀 테스트를 실행할 수 있습니다.

```bash
python -m unittest discover -s tests -v
```

GitHub Actions(`.github/workflows/test.yml`)는 `main` push와 pull request마다 Python 3.11에서 같은 테스트를 실행합니다.

상세 테스트 결과, 발견된 문제, 적용한 개선, 남은 live Gemini 검증 절차는 `TEST_REPORT.md`에 정리되어 있습니다.

## API 예시

CLI 호출은 `npc-cookies.txt`에 서명 세션 쿠키를 보관하고 모든 API 요청에 재사용합니다. 이 파일은 capability token이므로 저장소에 커밋하지 마세요.

NPC 생성:

```bash
curl -c npc-cookies.txt -b npc-cookies.txt -X POST http://127.0.0.1:8000/api/v1/generate \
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
curl -c npc-cookies.txt -b npc-cookies.txt -X POST http://127.0.0.1:8000/api/v1/generation-jobs \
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
curl -b npc-cookies.txt http://127.0.0.1:8000/api/v1/generation-jobs/{job_id}
```

저장된 결과 목록:

```bash
curl -b npc-cookies.txt http://127.0.0.1:8000/api/v1/generations
```

특정 결과 조회:

```bash
curl -b npc-cookies.txt http://127.0.0.1:8000/api/v1/generations/{generation_id}
```

## v2 API (개발 중)

`/api/v2`는 NPC를 데이터 문서로 다룹니다(`docs/design-v2.md`). v1 API는 그대로이고 v1 코드 생성 화면은 대시보드의 **C# 코드 생성 (v1)**에 있습니다. 대시보드의 기본 화면 **NPC 프로젝트**에서 프로젝트, 검증 결과, v1 가져오기, 번들, Unity export, 삭제를 다룰 수 있습니다. 지금 있는 것은 프로젝트, World Spec, NPC 조회·삭제, 검증, v1 번들 가져오기, 프로젝트 번들 다운로드·복원, **NPC 생성 job과 job 조회**입니다. 생성은 API로 직접 호출하거나 프로젝트의 **NPC 추가 > NPC 생성** 화면(T12b)에서 할 수 있습니다. 이 화면은 컨셉(1~4000자)·`npc_id`(최대 64자)·`max_dialogue_depth`(1~8)를 보내기 전에 브라우저에서 검사하고, 1회성 `client_api_key`는 제출하는 즉시 입력 칸에서 지우며 저장하지 않습니다. 이어서 job을 폴링하고(`화면 추적 중단`을 누르거나 **C# 코드 생성 (v1)** 화면으로 나가면 추적만 멈추며, 서버가 이미 접수한 작업은 계속 실행될 수 있습니다), `COMPLETED`·`FAILED` 결과를 카드로 보여 줍니다. 이 화면은 mock 단위 테스트와 모의 서버 브라우저 스모크(화면 통합 전 기준)를 통과했고, 실제 Gemini 키로 한 생성은 시험하지 않았습니다. 모든 문서는 서명 세션 쿠키별로 분리됩니다.

| 라우트 | 설명 |
| --- | --- |
| `POST /api/v2/projects` | `{name, world_spec}`. `world_spec.project_id`를 지정하면 그대로 씁니다. 형식·길이(48자)·Windows 예약어 위반, 앞뒤 공백이나 줄바꿈, 내 다른 프로젝트와 대소문자만 다른 ID는 `422`, 이미 있으면 `409`입니다(대소문자 규칙은 번들 복원에도 적용). 생략하면 서버가 정합니다. 요청 본문은 64KB까지이며, 큰 World Spec은 생성 후 `PUT world-spec`(2MB)으로 넣습니다 |
| `GET /api/v2/projects`, `GET`·`DELETE /api/v2/projects/{pid}` | 목록, 조회, 삭제(**되돌릴 수 없음**) |
| `PUT /api/v2/projects/{pid}/world-spec` | `If-Match: "r1"` 필수. 저장 후 프로젝트의 모든 NPC를 다시 검증합니다. 리비전이 어긋나면 `412` |
| `GET /api/v2/projects/{pid}/npcs`, `GET`·`DELETE .../npcs/{npc_id}` | NPC 목록, 최신 리비전과 검증 리포트, 삭제(**모든 리비전, 되돌릴 수 없음**). 목록의 `readiness`는 저장된 리포트의 값이고, 아직 계산하지 않았으면 `null`입니다(목록 조회는 검증하지 않으며, NPC를 조회하면 계산됩니다). `latest_revision_at`, `import_loss_count`도 담깁니다 |
| `POST /api/v2/projects/{pid}/npcs` | NPC 하나를 생성하는 job을 시작합니다. `202`와 `Location: /api/v2/jobs/{job_id}`, job 본문을 반환합니다. 아래 "NPC 생성"을 보세요 |
| `GET /api/v2/jobs/{job_id}` | 생성 job의 상태. 다른 세션의 job이거나 없으면 `404` |
| `GET .../npcs/{npc_id}/revisions[/{rev}]` | 리비전 이력 |
| `POST /api/v2/validate` | `{world_spec, npc_document, max_depth?}`. 저장하지 않고 검사합니다 |
| `POST /api/v2/projects/{pid}/imports` | v1 번들을 기존 프로젝트에 가져오거나(`?npc_id=`로 이름 지정), v2 프로젝트 번들을 새 ID나 빈 프로젝트에 복원합니다. 기존 프로젝트에 복원하면 이름과 World Spec을 덮어쓰므로 `If-Match`가 필요합니다(`428`/`412`). 응답에 NPC별 readiness와 `failed_npcs`가 담깁니다 |
| `GET /api/v2/projects/{pid}/exports/unity.zip` | Unity 프로젝트 루트에 풀 zip. `include_runtime=true`면 런타임 tarball을 담고(서버에 패키지가 없으면 `501`), `include_failed=true`면 `FAILED` NPC도 담습니다. `npc_id`가 대소문자만 다르거나 Windows 예약어면 `409`이고, 예전에 저장한 `project_id`가 다른 프로젝트와 대소문자만 달라도 `409`입니다(번들을 내려받아 다른 ID로 복원한 뒤 원래 것을 삭제). zip에 담는 NPC끼리 `loc_key`가 겹치면 키는 바꾸지 않고, 겹치는 NPC를 export의 manifest·리포트·README에서 `NEEDS_REVIEW`로 표시합니다(대시보드의 NPC별 등급은 그대로) |
| `GET /api/v2/projects/{pid}/bundle` | World Spec과 NPC 최신 리비전, 가져오기 손실 기록을 담은 번들 |

v1 가져오기에서 버린 조건(`import_losses`)은 리비전과 번들에 함께 저장됩니다. 해당 선택지에 조건을 새로 넣거나 그 선택지를 지우기 전까지 검증 결과는 `READY`가 되지 않습니다.

**NPC 생성 (`POST /api/v2/projects/{pid}/npcs`).** 프로젝트의 World Spec에 맞는 NPC 하나를 Gemini로 만들어 리비전 `r1`로 저장합니다. 요청 본문(모르는 필드는 `422`)은 다음과 같습니다.

| 필드 | 설명 |
| --- | --- |
| `concept` | 필수. 앞뒤 공백을 제거한 뒤 1~4000자 |
| `npc_id` | 선택, 최대 64자. 생략하면 모델이 지은 이름을 쓰고, 프로젝트 안에서 겹치면(대소문자만 달라도) `_2`, `_3`을 붙입니다. 지정하면 그대로 씁니다. 형식 위반, Windows 예약어, 같은 프로젝트의 다른 id와 대소문자만 다른 경우는 `422`, 이미 있으면 `409`이며 둘 다 모델을 부르기 전에 거절합니다 |
| `max_dialogue_depth` | 선택, 기본 3, 1~8. 시작 노드에서 한 경로의 최대 노드 수로 프롬프트와 검증에 쓰입니다 |
| `client_api_key` | 선택. 앞뒤 공백을 제거한 뒤 8~256자. 서버에 `GEMINI_API_KEY`나 `GOOGLE_API_KEY`가 설정되어 있으면 생략할 수 있고, 서버 키도 이 키도 없으면 `503`입니다 |

```bash
curl -c npc-cookies.txt -b npc-cookies.txt -i -X POST http://127.0.0.1:8000/api/v2/projects/{project_id}/npcs \
  -H "Content-Type: application/json" \
  -d '{
    "concept": "폐쇄된 기록 보관소를 지키는 기억 수집가",
    "npc_id": "archive_keeper",
    "max_dialogue_depth": 3,
    "client_api_key": "USER_GEMINI_API_KEY_OPTIONAL"
  }'

curl -b npc-cookies.txt http://127.0.0.1:8000/api/v2/jobs/{job_id}
```

job의 `status`는 `QUEUED`, `RUNNING`, `COMPLETED`, `FAILED` 중 하나이고 `stage`는 `queued`, `generating`, `validating`, `saving`, `completed`, `failed`입니다. `COMPLETED`이면 `result_ref`(`project_id`, `npc_id`, `revision_id`), `validation_summary`, `metrics`(모델 호출 수, 재시도, 토큰, 지연)가 담기고, 저장된 NPC는 `GET /api/v2/projects/{pid}/npcs/{npc_id}`로 읽습니다. 서버 검증이 `FAILED`인 문서는 최대 2번 오류와 함께 모델에 되돌려 보내고, 그래도 안 되면 저장하지 않고 `FAILED`로 끝납니다. `FAILED`이면 고정된 `error`와 `error_code`(`generation_failed`, `quota_exceeded`, `api_rejected`, `conflict`, `storage_error`, `timeout`, `internal_error`, `interrupted`, `result_missing`)가 담깁니다. 모델 원문과 사용자 키는 응답에 넣지 않습니다.

- **한도는 v1과 공유합니다.** `MAX_ACTIVE_JOBS`(동시 생성)와 `MAX_GENERATIONS_PER_HOUR`(세션당 시간당)가 v1 `/generate`, `/generation-jobs`와 v2 생성을 합쳐서 적용됩니다. 넘으면 `429`와 `Retry-After`입니다. 끝난 job(성공, 실패, 시간 초과)은 동시 생성 슬롯을 돌려주며, 본문 검증이나 `404`·`409`·`422`·`503`로 거절된 요청은 슬롯과 시간당 횟수를 쓰지 않습니다.
- **시간 상한은 `GENERATION_JOB_DEADLINE_SECONDS`(기본 300초)입니다.** v1 job과 같은 값이며, 넘으면 job이 `FAILED`, `error_code: "timeout"`으로 끝납니다.
- **`client_api_key`는 저장하지 않습니다.** job, 응답, job 파일, 로그 어디에도 남기지 않으며 오류 로그에서는 `[REDACTED]`로 가립니다. 앞뒤 공백만 있는 키는 `422`입니다.
- **재시작 시 job 상태를 복구합니다.** 파일 저장 모드(`PERSIST_GENERATIONS`)이고 `PERSIST_GENERATION_JOBS=true`이면 job 상태를 `outputs/v2/.jobs/`에 기록합니다. 재시작하면 끝나지 않은 job은 `FAILED`, `error_code: "interrupted"`가 되고, `COMPLETED` job은 그 NPC 리비전이 아직 저장되어 있을 때만 남으며 없으면 `FAILED`, `error_code: "result_missing"`입니다. 메모리 모드나 `PERSIST_GENERATION_JOBS=false`에서는 파일을 쓰지 않아 재시작하면 job이 사라집니다. 보관 기간과 개수는 v1과 같은 `JOB_RETENTION_SECONDS`, `MAX_RETAINED_JOBS`를 씁니다.
- **생성 환경 변수** (둘 다 `.env.example`에 있습니다. 기본값은 2026-12-03 T0 38회 실측으로 확정했습니다, [docs/poc/gemini-schema.md](docs/poc/gemini-schema.md)): `V2_GENERATE_MAX_OUTPUT_TOKENS`(기본 `4096`, 최소 `256`)는 호출 1회의 출력 토큰(thinking 포함) 상한입니다. 실측에서 상한 없이 호출한 30회의 출력은 최대 1,333 토큰이었고, `4096`은 정상 출력에는 여유가 있으면서 출력이 폭주할 때의 상한 역할을 합니다(`512`에서는 1건이 `MAX_TOKENS`로 잘렸습니다). `V2_SCHEMA_ENUM_BASELINE`(기본 `500`)은 `response_schema`에 enum으로 담는 World Spec 이름(상태, 변수 키, 팩션, 액션)의 총수 기준선입니다. 문서 한도까지 큰 World Spec(enum 452개)이 400 없이 6/6 통과해 정했고, 기준선을 넘거나 낮게 덮어쓰면 변수, 팩션, 액션, 상태 순으로 enum을 일반 문자열로 바꾸고 허용 값은 프롬프트에 적습니다. 생성 예산 초과는 재시도하지 않고 info로만 남기는 방식을 유지합니다(실측 초과 0건).

**T0 실측으로 확인한 것(2026-12-03, `scripts/poc_gemini_schema.py --live`, `main` `0a52b93`):** `gemini-3.5-flash-lite`로 38/38 호출이 HTTP 200이었고(400 0건, 자동 재시도 없음, 샘플링 파라미터 미전송), 기본 스키마 24/24가 검증 `READY`였습니다(지연 중앙 2.0초, 호출당 약 $0.0018). 최대 크기 World Spec(enum 452)은 6/6 HTTP 200이고 5/6이 `READY`(1건은 `depth_exceeded`로 실제 파이프라인에서는 재시도 대상)였습니다. `max_output_tokens` 8회는 상한 초과가 0건이었고 `512`에서만 1건이 `MAX_TOKENS`로 잘렸습니다. 총 추정 비용은 $0.079936입니다. 표본이 작고(고유 컨셉 8개) 스키마 수용 PoC이므로 생성 품질 측정이 아닙니다. 수치 전체는 [docs/poc/gemini-schema.md](docs/poc/gemini-schema.md)에 있습니다.

**T13 20컨셉 v1 vs v2 실측으로 확인한 것(2026-12-03, `scripts/bench_v1_v2.py --live --mode both --limit 20`, `main` `d892b5c`):** 같은 컨셉 20개를 `gemini-3.5-flash-lite`로 v1과 v2에 한 번씩 생성해 40/40 실행이 끝까지 돌았습니다(`stopped: completed`, 총 추정 비용 $0.263606). v2는 **20/20이 검증 `READY`**(100%, `issue_count` 0, 예산 초과 0, Unity zip export 20/20, 재시도 0건)였고, 생성 1회 평균 LLM 호출은 v1 `3.85회`(3~5회, 20건 중 14건에서 self-healing 발생) 대비 v2 `1.0회`(-74.0%)였습니다. NPC당 평균 추정 비용은 v1 `$0.011445`, v2 `$0.001735`(-84.8%, 약 6.6배 저렴), 평균 입력 토큰은 4,701.4 대 348.8(-92.6%), 평균 출력 토큰은 4,013.9 대 652.1(-83.8%), 중앙 지연은 11.38초 대 2.38초(-79.1%)입니다. v1의 `NEEDS_UNITY_COMPILE` 20/20(정적 QA 최고 등급, Unity 컴파일 미검증)과 v2의 `READY` 20/20은 같은 보증이 아닙니다. 표본이 작고 컨셉 품질은 비교하지 않았습니다. 전체 40건 표는 [docs/poc/bench-v1-v2.md](docs/poc/bench-v1-v2.md)에 있습니다.

**아직 확인하지 못한 것:** v1이 만든 C# 20건(`v1_cs/*.cs`)의 실제 Unity 컴파일 성공률과 v2 zip 20건의 Unity Editor 임포트는 아티팩트만 저장했을 뿐 실행하지 못했습니다(미실측). 새 Unity 프로젝트에서 README만 보고 10분 안에 대화를 끝내는 사내 테스터 측정도 하지 않았습니다. Unity 2022.3 LTS와 Unity 6의 컴파일·PlayMode 실행과 Unity CI(T11, 라이선스 secret 필요)도 아직 실행하지 못했습니다. Docker 이미지 빌드와 컨테이너 실행, 실제 Gemini 키로 한 대시보드 브라우저 생성도 하지 않았습니다.

**P2에서 더한 것(자동 테스트로만 확인):** 대시보드는 외부 CDN 없이 로컬 CSS와 SVG 아이콘([static/dashboard.css](static/dashboard.css))만 쓰고, 응답에 Content-Security-Policy와 보안 헤더를 붙입니다(PR #16). Dockerfile은 비루트 사용자(`10001:10001`)로 실행하고 `exec uvicorn`으로 SIGTERM을 직접 받습니다(PR #13). T13 벤치마크 하네스 `scripts/bench_v1_v2.py`는 `--live` 없이는 아무것도 보내지 않습니다(PR #15). Docker 이미지를 실제로 빌드하거나 컨테이너를 실행해 보지는 않았습니다(Dockerfile 내용을 검사하는 테스트 `tests/test_dockerfile.py`만 있습니다).

저장 방식은 `PERSIST_GENERATIONS`를 따릅니다. 현재 방식은 `/api/v1/health`의 `v2_storage`(`file` 또는 `memory`)로 확인합니다.

| 한도 (환경 변수 `V2_*`로 변경) | file | memory |
| --- | --- | --- |
| 세션당 프로젝트 / 프로젝트당 NPC / NPC당 리비전 | 20 / 100 / 50 | 5 / 20 / 10 |
| 세션당 총량 / NPC 문서 1개 | 50MB / 2MB | 10MB / 2MB |

개수 한도를 넘으면 `409`, 크기 한도를 넘으면 `413`을 반환하며, 메시지에 무엇을 지울지 적습니다. 리비전이 넘치면 첫 리비전과 최신 리비전을 남기고 오래된 것부터 지웁니다. memory 모드는 24시간 동안 접근하지 않은 세션의 데이터를 지우고, 서버 전체 256MB를 넘으면 `503`을 반환합니다. 서버를 다시 시작하면 모두 사라지므로 번들을 내려받아 두세요. 본문 한도는 `/validate`와 `PUT world-spec`이 2MB, `/imports`가 해당 모드의 세션당 총량(file 50MB, memory 10MB, `V2_MAX_OWNER_BYTES`를 따름)이고 그 밖은 `MAX_REQUEST_BODY_BYTES`입니다. 세션당 총량을 넘으면 `413`과 `"reason": "owner_quota"`를 반환합니다. file 모드 서버의 큰 번들은 memory 모드 서버에 올릴 수 없습니다. `/imports` 본문은 끝날 때까지 메모리에 두므로 서버 전체에서 동시에 4개, 세션당 1개까지만 받고, 넘으면 본문을 받지 않고 `503`과 `Retry-After: 2`를 반환합니다(`V2_MAX_CONCURRENT_UPLOADS`). 본문 수신이 120초를 넘으면 `408`입니다(`V2_UPLOAD_TIMEOUT_SECONDS`).

CPU를 쓰는 라우트는 세션당 호출 한도가 있습니다: `/validate` 분당 30회, `/imports` 시간당 10회, `PUT world-spec` 분당 10회, Unity export 시간당 30회(`429`와 `Retry-After`). 이 작업은 서버 전체에서 동시에 2개까지만(`V2_MAX_CPU_TASKS`), 한 세션은 그중 1개까지만 실행하며, 넘으면 `503`과 `Retry-After: 2`를 반환합니다. 세션 쿠키는 새로 받을 수 있으므로 이 전역 상한이 실제 방어선입니다. export와 아래의 리포트 계산을 제외한 GET 조회에는 호출 한도가 없습니다. NPC 검증 리포트는 리비전을 쓸 때 계산해 저장해 두고 GET에서는 읽기만 합니다. World Spec이나 검증 규칙(`VALIDATOR_VERSION`)이 바뀌어 저장된 리포트가 없을 때만 GET이 계산하며, 이때는 CPU 동시 실행 상한과 세션당 분당 120회 한도(`V2_REPORT_COMPUTES_PER_MINUTE`)가 적용됩니다. 저장한 리포트는 세션당 총량에 포함되지만, 문서를 저장할 공간이 필요하면 리포트를 먼저 지웁니다. `If-Match`는 강한 비교를 하며(`W/` 태그는 불일치), `*`와 목록도 받습니다.

삭제하기 전에 번들을 내려받아 두세요. 삭제는 되돌릴 수 없습니다.

**두 저장 방식 모두 서버 프로세스 하나를 전제로 합니다.** Cloud Run에서는 `--max-instances=1`을 유지하고 uvicorn worker를 늘리지 마세요.

## Docker / Cloud Run 배포 개요

1. Google Cloud 프로젝트에서 Artifact Registry, Cloud Run, Secret Manager API를 활성화합니다.
2. Secret Manager에 32바이트 이상의 무작위 `SESSION_SECRET`을 저장하고 Cloud Run 서비스 계정에 secret 접근 권한을 부여합니다.
3. 공개 API 사용량 비용은 session cookie 제한으로 완전히 방어되지 않습니다. 초기 공개는 사용자 API 키 방식과 낮은 Cloud Run instance 상한으로 시작합니다.
4. Docker 이미지를 빌드하고 Artifact Registry에 푸시합니다.
5. Cloud Run 서비스로 배포하고 컨테이너 포트 `8080`을 노출합니다.
6. Docker 이미지의 health check는 `/api/v1/health`를 호출해 설정과 저장소 쓰기 상태를 확인합니다.
7. 서버 저장은 장기 보관이 아닙니다. 사용자가 Full bundle JSON을 다운로드하도록 안내합니다.

로컬 Docker 실행:

```bash
docker build -t npc-simulator .
docker run --rm -p 8080:8080 -e PORT=8080 -e PERSIST_GENERATIONS=false -e PERSIST_GENERATION_JOBS=false npc-simulator
```

Cloud Run 배포 예시:

```bash
gcloud run deploy npc-simulator \
  --image REGION-docker.pkg.dev/PROJECT/REPOSITORY/npc-simulator:latest \
  --region REGION \
  --allow-unauthenticated \
  --port 8080 \
  --memory 1Gi \
  --timeout 300 \
  --concurrency 6 \
  --min 1 \
  --max 1 \
  --no-cpu-throttling \
  --set-env-vars PERSIST_GENERATIONS=false,PERSIST_GENERATION_JOBS=false,MAX_ACTIVE_JOBS=6,MAX_HEALING_ATTEMPTS=3,BONUS_DIALOGUE_COUNT=10,CORS_ORIGINS=https://YOUR_APP_ORIGIN \
  --set-secrets SESSION_SECRET=npc-session-secret:latest
```

**메모리는 1GiB 이상으로 배포하세요.** v2 memory 모드는 저장하지 않는 작업을 서버 전체 256MB까지 메모리에 보관합니다(`V2_MEMORY_TOTAL_BYTES`). `--no-cpu-throttling`은 요청이 끝난 뒤에도 instance CPU를 할당하므로 in-process job이 실행될 수 있고, `--min 1`은 scale-to-zero 가능성을 낮추며 `--max 1`은 instance 확장을 한 개로 제한합니다. 이 설정은 idle CPU 비용을 발생시키며 Cloud Run은 instance를 재시작할 수 있으므로 job/result를 보장하지 않습니다. 비동기 API는 현재 best effort이며 durable background processing에는 Cloud Tasks와 공유 저장소가 필요합니다. `--timeout`은 HTTP 요청 제한이지 비동기 job의 보존/실행 보장이 아닙니다.

## Cloudflare 도입 단계

초기 공개는 Cloud Run의 `*.run.app` 또는 Cloud Run에 직접 연결한 동일 출처 도메인으로 충분합니다. 현재 dashboard는 same-origin API와 세션 쿠키를 전제로 합니다. `app.example.com`을 Cloudflare Pages로, `api.example.com`을 Cloud Run으로 분리하는 구성은 credentialed CORS, frontend `credentials: "include"`, 그리고 origin 간 쿠키 정책 설정이 필요하며 현재 지원하지 않습니다. 분리 전 해당 인증 경로를 구현하고 검증하세요.

## XPRIZE 카테고리 추천

추천 카테고리: **Small Business Services**

NPC Simulator는 소규모 게임 제작팀이 NPC 콘텐츠 제작과 검증을 빠르게 제품화하도록 돕는 업무 자동화 서비스에 가깝습니다.

## Gemini/Google Cloud 사용 지점

- Gemini 3.5 Flash-Lite(기본값): NPC blueprint 생성, Unity C# 코드 생성, self-healing, 보너스 대사 생성
- FastAPI on Google Cloud Run: 서버리스 API 및 대시보드 호스팅
- Google Secret Manager 권장: Gemini API 키 관리
- Artifact Registry 권장: Cloud Run 배포용 컨테이너 이미지 저장
