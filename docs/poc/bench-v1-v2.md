# T13 실측 보고서: v1 vs v2 20컨셉 생성 비교 (`gemini-3.5-flash-lite`)

**실측일:** 2026-12-03
**코드 기준:** `main` `d892b5c`(PR #17·#18 병합 후), `scripts/bench_v1_v2.py --live --mode both --limit 20 --out outputs/bench_v1_v2`
**원본 데이터:** `outputs/bench_v1_v2/report.md`, `results.json`(저장소 밖, `outputs/`는 git 제외). 아래 수치는 `results.json`의 `records`(40건)와 `summary`를 직접 대조했다. API 키, 시크릿, 로컬 경로는 이 문서에 넣지 않았다.

이 문서는 `docs/design-v2.md` 6절 T13의 결과물이다. 같은 컨셉 20개를 v1(`Orchestrator.execute_pipeline`, LLM이 설계와 C#을 생성하고 self-healing)과 v2(`run_generate_npc_pipeline`, JSON 문서 생성 + 결정적 검증 + Unity zip export)로 각각 한 번씩 생성해 비교했다.

## 1. 실행 조건

| 항목 | 값 |
| --- | --- |
| 종료 상태 | `stopped: "completed"` (중단 없이 계획 전부 실행) |
| 실행 | 40/40 (v1 20 + v2 20) |
| 컨셉 수 | 20 (T0의 컨셉 8개로 시작하는 서로 다른 한국어 컨셉) |
| 모델 | `gemini-3.5-flash-lite` (v1·v2 모두) |
| v2 확정 기본값 | `DEFAULT_ENUM_BASELINE = 500`, `DEFAULT_MAX_OUTPUT_TOKENS = 4096` (T0 38회 실측으로 확정, PR #17) |
| 요금 가정 | 입력 $0.30 / 1M 토큰, 출력(thinking 포함) $2.50 / 1M 토큰 |
| 총 추정 비용 | **$0.263606** (v1 $0.228904 + v2 $0.034702) |
| 아티팩트 | v1 C# 20건(`v1_cs/<slug>.cs`), v2 Unity zip 20건(`v2_exports/<slug>.zip`). 모두 `outputs/` 아래라 git에 없다 |

## 2. 요약 비교

| 항목 | v1 | v2 | 변화 |
| --- | --- | --- | --- |
| 실행 수 | 20 | 20 | |
| 성공(오류 없이 완료) | 20/20 | 20/20 | 오류·이상 종료 0건 |
| readiness | `NEEDS_UNITY_COMPILE` 20/20 | **`READY` 20/20 (100%)** | 아래 주의 참고 |
| `NEEDS_REVIEW` / `FAILED` 또는 오류 | 0 / 0 | 0 / 0 | |
| C# 생성 / Unity zip export | C# 20건 | zip 20건 | |
| v2 `issue_count = 0` / `budget_overrun = 0` | - | 20/20 / 20/20 | |
| 평균 LLM 호출 수 | **3.85회** (3~5회) | **1.0회** | **-74.0%** |
| 재시도 / self-healing | self-healing 14/20건(총 15회 루프) | 재시도 **0/20** | |
| 평균 입력 토큰 | 4,701.4 | 348.8 | **-92.6%** |
| 평균 출력 토큰 | 4,013.9 | 652.1 | **-83.8%** |
| 평균 thinking 토큰 | 0.0 | 0.0 | 응답에 thinking이 기록되지 않음 |
| 중앙 지연 | 11.38s | 2.38s | **-79.1%** (4.78배 빠름) |
| NPC당 평균 추정 비용 | $0.011445 | $0.001735 | **-84.8%** (약 6.6배 저렴) |

**두 `READY`는 같은 보증이 아니다.**
- v1의 최고 등급 `NEEDS_UNITY_COMPILE`은 "정적 QA는 통과했고 Unity에서 컴파일·동작 확인이 필요하다"는 뜻이다. v1 20건은 모두 이 등급이고, 실제 Unity 컴파일은 하지 않았다.
- v2의 `READY`는 서버의 결정적 검증(스키마, 그래프, 조건, 시뮬레이션)을 통과했다는 뜻이다. `issue_count = 0`이고 Unity zip export까지 20/20 성공했지만, Unity Editor에서 임포트한 것은 아니다.
- 이 표는 "서버 측 생성 비용과 검증 결과"를 견준다. 생성물의 Unity 쪽 동작을 견준 것이 아니다.

### 2.1 호출 수와 self-healing

- v1 호출 수는 3회 6건, 4회 11건, 5회 3건이며 평균 3.85회다(합 77회).
- v1 self-healing은 20건 중 14건에서 발생했고 총 15회 루프였다(1회 13건, 2회 1건). v1 호출 수는 self-healing 횟수와 1:1이 아니다(12번 `stubborn_smith`와 4번 `ruin_gatekeeper`는 self-healing 1회에 호출 5회).
- **v1 내부의 JSON 파싱·형태 오류 재시도만 따로 집계하지 않았다.** 위 수치는 self-healing 전체와 호출 수이며, 완료 기준 2("파싱·형태 오류 재시도 비율")를 v1 단독 수치로 분리한 값이 아니다.
- v2는 20건 모두 호출 1회이고 재시도가 없었다(`retries = 0`, 20/20). 검증의 critical 결과로 `previous_error` 재시도가 일어난 건이 없었다.

## 3. D4(요금제) 비용 근거와 scope별 모델 배정

- 생성 1회 평균 비용은 v2 **$0.001735**(입력 348.8 + 출력 652.1 토큰), v1 $0.011445다. 20건 합계는 v2 $0.034702, v1 $0.228904다.
- v2의 NPC당 비용 범위는 $0.000968(`parts_merchant`)~$0.004152(`fortune_teller`, 출력 1,618 토큰)다. 출력 최대 1,618은 `max_output_tokens = 4096`의 약 40%다.
- thinking 토큰은 두 모드 모두 응답에 기록되지 않아(`0`) 비용에는 출력 토큰만 반영되었다. thinking을 쓰지 않았는지 보고만 하지 않았는지는 구분하지 못했다. 응답에 thinking이 포함되면 v2·v1 비용 모두 이 값보다 커질 수 있다.
- **scope별 모델 배정 결론:** 1단계 v2 생성은 20컨셉 전건이 호출 `1.0회`, 재시도 0건으로 `READY`를 달성했으므로 기본 모델 `gemini-3.5-flash-lite` 하나로 충분하다. 2단계의 `subtree` 재생성과 복잡한 조건 분기에 상위 모델을 쓸지는 이 실측으로 정하지 않고, 2단계 `/regenerations` 실측에서 품질과 비용을 본 뒤 평가한다. 모델 이름은 설정값이고 scope별로 바꿀 수 있는 구조는 그대로다.

## 4. 미실측

| 항목 | 상태 |
| --- | --- |
| v1 C# 20건의 실제 Unity 컴파일 성공률 | **미실측.** 아티팩트(`v1_cs/<slug>.cs`)는 저장했다. Unity Editor 또는 T11 CI의 일괄 컴파일을 실행한 뒤 채울 항목이다 |
| v2 zip 20건의 실제 Unity Editor 임포트 성공률 | **미실측.** 아티팩트(`v2_exports/<slug>.zip`)는 저장했다. Unity Editor 임포트를 실행한 뒤 채울 항목이다 |
| Unity 2022.3 / Unity 6 컴파일·PlayMode, T11 CI | 실행하지 않았다(`unity-runtime` 워크플로가 Unity 라이선스 secret을 요구) |
| 컨셉 품질 | 비교하지 않았다. 이 실측은 호출 수·토큰·지연·비용·검증 결과이며, 대화의 재미나 일관성은 보지 않았다 |

## 5. 이 실측의 한계

- 표본이 작다. 컨셉 20개를 모드당 1회씩만 돌렸다. "0건"은 "이 표본에서는 관측되지 않았다"는 뜻이며 확률의 상한이 아니다.
- 지연은 단일 시점과 단일 네트워크 조건이다. v1과 v2를 순서대로 실행했고 서버 부하 영향은 통제하지 않았다.
- 컨셉은 실측용으로 만든 한국어 문장이며 사용자 데이터가 아니다.
- v1 `READY`(정적 QA 최고 등급)와 v2 `READY`(검증 통과)는 같은 보증이 아니다(2절).
- 실제 사용자 키·대시보드 경유가 아니라 스크립트가 서버 함수를 직접 호출한 결과다. 대시보드 브라우저 생성은 확인하지 않았다.

## 6. 실행별 결과 (40건)

토큰은 입력/출력/thinking 순서이고, 비용은 추정 USD다. 모든 실행의 상태는 `ok`, 오류 코드는 없다(`-`). v1의 점수는 전부 100이고 readiness는 `NEEDS_UNITY_COMPILE`, v2의 점수는 전부 100이고 readiness는 `READY`다.

| # | 모드 | slug | 상태 | readiness | 점수 | 호출 | 토큰(입력/출력/thinking) | 지연(s) | 비용(USD) | 오류 코드 |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | v1 | memory_collector | ok | NEEDS_UNITY_COMPILE | 100 | 3 | 2397/2667/0 | 8.79 | 0.007387 | - |
| 1 | v2 | memory_collector | ok | READY | 100 | 1 | 341/357/0 | 1.64 | 0.000995 | - |
| 2 | v1 | parts_merchant | ok | NEEDS_UNITY_COMPILE | 100 | 4 | 5985/5079/0 | 14.25 | 0.014493 | - |
| 2 | v2 | parts_merchant | ok | READY | 100 | 1 | 342/346/0 | 1.71 | 0.000968 | - |
| 3 | v1 | missing_quest_giver | ok | NEEDS_UNITY_COMPILE | 100 | 4 | 5377/4379/0 | 13.07 | 0.012561 | - |
| 3 | v2 | missing_quest_giver | ok | READY | 100 | 1 | 344/849/0 | 2.99 | 0.002226 | - |
| 4 | v1 | ruin_gatekeeper | ok | NEEDS_UNITY_COMPILE | 100 | 5 | 6600/5913/0 | 17.09 | 0.016762 | - |
| 4 | v2 | ruin_gatekeeper | ok | READY | 100 | 1 | 346/416/0 | 2.0 | 0.001144 | - |
| 5 | v1 | scout_companion | ok | NEEDS_UNITY_COMPILE | 100 | 3 | 3008/3308/0 | 10.02 | 0.009172 | - |
| 5 | v2 | scout_companion | ok | READY | 100 | 1 | 344/647/0 | 2.69 | 0.001721 | - |
| 6 | v1 | incinerator_keeper | ok | NEEDS_UNITY_COMPILE | 100 | 3 | 2780/2897/0 | 8.75 | 0.008077 | - |
| 6 | v2 | incinerator_keeper | ok | READY | 100 | 1 | 344/705/0 | 2.44 | 0.001866 | - |
| 7 | v1 | librarian | ok | NEEDS_UNITY_COMPILE | 100 | 4 | 5178/4085/0 | 12.11 | 0.011766 | - |
| 7 | v2 | librarian | ok | READY | 100 | 1 | 341/828/0 | 2.72 | 0.002172 | - |
| 8 | v1 | debt_collector | ok | NEEDS_UNITY_COMPILE | 100 | 4 | 5306/4379/0 | 12.8 | 0.012539 | - |
| 8 | v2 | debt_collector | ok | READY | 100 | 1 | 349/379/0 | 1.85 | 0.001052 | - |
| 9 | v1 | ferry_pilot | ok | NEEDS_UNITY_COMPILE | 100 | 4 | 5064/3095/0 | 9.77 | 0.009257 | - |
| 9 | v2 | ferry_pilot | ok | READY | 100 | 1 | 352/593/0 | 2.31 | 0.001588 | - |
| 10 | v1 | herbalist_novice | ok | NEEDS_UNITY_COMPILE | 100 | 3 | 3088/3375/0 | 10.13 | 0.009364 | - |
| 10 | v2 | herbalist_novice | ok | READY | 100 | 1 | 348/736/0 | 2.75 | 0.001944 | - |
| 11 | v1 | double_agent | ok | NEEDS_UNITY_COMPILE | 100 | 3 | 3113/3203/0 | 10.35 | 0.008941 | - |
| 11 | v2 | double_agent | ok | READY | 100 | 1 | 349/566/0 | 1.98 | 0.00152 | - |
| 12 | v1 | stubborn_smith | ok | NEEDS_UNITY_COMPILE | 100 | 5 | 5878/4936/0 | 15.96 | 0.014103 | - |
| 12 | v2 | stubborn_smith | ok | READY | 100 | 1 | 350/669/0 | 2.64 | 0.001778 | - |
| 13 | v1 | orphan_boy | ok | NEEDS_UNITY_COMPILE | 100 | 4 | 5379/4230/0 | 12.13 | 0.012189 | - |
| 13 | v2 | orphan_boy | ok | READY | 100 | 1 | 353/1083/0 | 3.31 | 0.002813 | - |
| 14 | v1 | arena_host | ok | NEEDS_UNITY_COMPILE | 100 | 4 | 4631/4056/0 | 11.49 | 0.011529 | - |
| 14 | v2 | arena_host | ok | READY | 100 | 1 | 349/374/0 | 1.75 | 0.00104 | - |
| 15 | v1 | ruin_priest | ok | NEEDS_UNITY_COMPILE | 100 | 4 | 5609/4165/0 | 11.28 | 0.012095 | - |
| 15 | v2 | ruin_priest | ok | READY | 100 | 1 | 355/682/0 | 2.84 | 0.001811 | - |
| 16 | v1 | bounty_clerk | ok | NEEDS_UNITY_COMPILE | 100 | 4 | 5502/4512/0 | 12.76 | 0.012931 | - |
| 16 | v2 | bounty_clerk | ok | READY | 100 | 1 | 350/493/0 | 2.16 | 0.001338 | - |
| 17 | v1 | lost_android | ok | NEEDS_UNITY_COMPILE | 100 | 4 | 5002/3985/0 | 10.88 | 0.011463 | - |
| 17 | v2 | lost_android | ok | READY | 100 | 1 | 356/624/0 | 2.19 | 0.001667 | - |
| 18 | v1 | checkpoint_guard | ok | NEEDS_UNITY_COMPILE | 100 | 3 | 2512/2791/0 | 9.46 | 0.007731 | - |
| 18 | v2 | checkpoint_guard | ok | READY | 100 | 1 | 352/442/0 | 1.89 | 0.001211 | - |
| 19 | v1 | fortune_teller | ok | NEEDS_UNITY_COMPILE | 100 | 5 | 7185/5734/0 | 15.78 | 0.016491 | - |
| 19 | v2 | fortune_teller | ok | READY | 100 | 1 | 357/1618/0 | 4.36 | 0.004152 | - |
| 20 | v1 | smuggler_fence | ok | NEEDS_UNITY_COMPILE | 100 | 4 | 4435/3489/0 | 10.81 | 0.010053 | - |
| 20 | v2 | smuggler_fence | ok | READY | 100 | 1 | 354/636/0 | 2.54 | 0.001696 | - |
