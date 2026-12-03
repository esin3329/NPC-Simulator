# NPC Simulator Test Report

## `main` `d892b5c` (PR #17·#18 merged) + T13 20-concept live benchmark — 2026-12-03

Run on Windows with Python 3.11 (`UV_CONSTRAINT=constraints.txt uv run --no-project --python 3.11 --with-requirements requirements.txt python -m unittest discover -s tests`). The tree was `main` `d892b5c` (merge of PR #18 after PR #17) plus documentation changes only. The unit tests are offline and mock every model call. The T13 benchmark is the only part that called Gemini.

- `python -m unittest discover -s tests`: **564 tests passed** (`Ran 564 tests ... OK` in `27.355s` on this run, `25.424s` on the earlier run of the same tree; 0 failures, 0 errors). That is 1 more than the 563 on `0a52b93`: PR #17 fixed the T0 defaults (`DEFAULT_ENUM_BASELINE = 500`, `DEFAULT_MAX_OUTPUT_TOKENS = 4096`) with its test updates and one added test; PR #18 is documentation only.

### T13 live benchmark (`scripts/bench_v1_v2.py --live --mode both --limit 20`, 40 runs, `stopped: completed`)

The same 20 concepts were generated once by v1 (`Orchestrator.execute_pipeline`: LLM design, LLM C#, self-healing) and once by v2 (`run_generate_npc_pipeline` plus Unity zip export), both with `gemini-3.5-flash-lite`, v2 on the confirmed defaults `500`/`4096`. Prices assumed: $0.30 per 1M input tokens, $2.50 per 1M output tokens (thinking included; no thinking tokens were reported, `0`). Total estimated cost **$0.263606** (v1 $0.228904 + v2 $0.034702). Every one of the 40 runs finished without an error. Full per-run table (all 40 rows) and notes: [docs/poc/bench-v1-v2.md](docs/poc/bench-v1-v2.md).

| Metric | v1 | v2 | Change |
| --- | --- | --- | --- |
| Succeeded (no error) | 20/20 | 20/20 | |
| Readiness | `NEEDS_UNITY_COMPILE` 20/20 | **`READY` 20/20 (100%)**, `issue_count = 0` 20/20, `budget_overrun = 0` 20/20 | not the same assurance (see below) |
| Artifacts | C# 20 (`v1_cs/*.cs`) | Unity zip export 20/20 (`v2_exports/*.zip`) | stored under `outputs/`, git-ignored |
| Mean LLM calls | **3.85** (3-5; 14 of 20 runs self-healed, 15 loops in total: 13 runs once, 1 run twice) | **1.0** (retries 0/20) | **-74.0%** |
| Mean input tokens | 4,701.4 | 348.8 | -92.6% |
| Mean output tokens | 4,013.9 | 652.1 | -83.8% |
| Mean thinking tokens | 0.0 | 0.0 | not reported by the responses |
| Median latency | 11.38 s | 2.38 s | -79.1% (4.78x faster) |
| Mean estimated cost per NPC | $0.011445 | $0.001735 | -84.8% (about 6.6x cheaper) |

- v1 `NEEDS_UNITY_COMPILE` is the top grade of the static QA and means the C# still has to be compiled in Unity. v2 `READY` means the deterministic server validation passed. The two are **not the same assurance**; neither was exercised in Unity.
- The self-healing count is v1's whole repair loop, not only JSON parse retries; v1 parse-error retries were not counted separately.
- Small sample: 20 concepts, one run per mode; latency is a single point in time on one network. Concept quality was not compared.

### Not verified

- **Unity compile success rate of the 20 v1 `.cs` files:** not measured. The files are stored (`v1_cs/<slug>.cs`); they still have to be compiled in Unity Editor or the T11 CI.
- **Unity Editor import of the 20 v2 `.zip` files, PlayMode tests and the `unity-runtime` CI:** not executed (the workflow needs Unity license secrets that are not registered). No exported zip or runtime tarball was imported into a Unity project, and the 10-minute tester measurement was not done.
- **No real Docker daemon was used:** the image was not built and no container was started; the Dockerfile is checked only as text.
- **No browser generation on the dashboard v2 tab with a real Gemini key was run.** The benchmark script calls the pipeline functions directly, so the dashboard path and its job polling were not exercised against Gemini.
- GitHub Actions on `d892b5c` were not checked for this entry.

## `main` `0a52b93` (P2 merged) + T0 live measurement — 2026-12-03

Run on Windows with Python 3.11 (`UV_CONSTRAINT=constraints.txt uv run --no-project --python 3.11 --with-requirements requirements.txt python -m unittest discover -s tests`). The tree was `main` `0a52b93` (merge of P2 PR #16, after PR #13, #14 and #15) plus documentation changes only. The unit tests are offline and mock every model call. The T0 measurement is the only part that called Gemini.

- `python -m unittest discover -s tests`: **563 tests passed** (`Ran 563 tests ... OK`; 0 failures, 0 errors). That is 35 more than the 528 on `c7b643e`: PR #13 Dockerfile 7, PR #15 T13 benchmark 21, PR #16 dashboard and CSP 7. The T0 setting change (`DEFAULT_ENUM_BASELINE = 500`, `DEFAULT_MAX_OUTPUT_TOKENS = 4096`) and its test updates/addition land separately in a parallel PR (PR #17, 564 tests) that touches no file of this one; the 563-test run above is on `main` `0a52b93` before that PR.
- `python scripts/poc_gemini_schema.py` and `python scripts/bench_v1_v2.py` without `--live`: both **exit 0** and sent nothing (dry run; the key file is not read).

### T0 live measurement (`scripts/poc_gemini_schema.py --live --out outputs/t0`, 38 calls, `stopped: completed`)

Model `gemini-3.5-flash-lite` for all 38 calls (`requested_model = model_version`). No sampling parameter was sent and nothing was retried automatically. The schema has no `maxItems` (only `minItems: 1` on the top-level `nodes`). Prices assumed: $0.30 per 1M input tokens, $2.50 per 1M output tokens (thinking included). Full tables and the decisions are in [docs/poc/gemini-schema.md](docs/poc/gemini-schema.md). The result file is under `outputs/`, which git ignores, so it is not in the repository.

| Group | Calls | HTTP 200 / 400 | Parsed / valid | Validation `READY` | Notes |
| --- | --- | --- | --- | --- | --- |
| `baseline` (14 enum values) | 24 | 24 / 0 | 24 / 24 | **24/24** | `enum_violations` 0, `budget_overrun_calls` 0, `auto_set_state` 0, `finish_reason` `STOP` 24; 3-5 nodes (mean 3.88); median 2.0 s (1.39-4.41); mean input 345, mean output 683 (352-1,333) tokens; $0.00181065 per call |
| `max_world_spec` (50 states, 200 variables, 100 actions, 100 factions + 2 built-in actions = 452 enum values, `enum_baseline` 10,000) | 6 | **6 / 0** | 6 / 6 | 5/6 | `enum_violations` 0; the one `FAILED` (call 30, 6 nodes) is `depth_exceeded`, a content finding the real pipeline sends back with `previous_error`, not a schema rejection; median 2.35 s; mean input 6,668, mean output 735 (509-1,062) tokens; $0.00383722 per call |
| `max_output_tokens` (16384, 4096, 1536, 512, two calls each) | 8 | 8 / 0 | 7 / 7 | 7/8 | `over_max_output_tokens` **0**; 16384, 4096 and 1536 are 6/6 `STOP` + `READY`; at 512 one call stopped at `MAX_TOKENS` (496 tokens, JSON cut, `parsed=False`) and the other finished with `STOP` + `READY` (370 tokens); $0.00168213 per call |

- Total estimated cost: **$0.079936** (24 × $0.00181065 + 6 × $0.00383722 + 8 × $0.00168213).
- Thinking tokens were not reported in any response (`None`), so the cost estimate counts output tokens only.
- Settings fixed by this run: `V2_SCHEMA_ENUM_BASELINE = 500`, `V2_GENERATE_MAX_OUTPUT_TOKENS = 4096` (minimum 256), generation budget check stays a soft check (0 overruns in 37 parsed calls).
- Small sample: 8 distinct concepts in 38 calls. This measures schema acceptance and stability, not generation quality, and not v1 against v2.

### What the tests cover (added since `c7b643e`)

| Area | Covered by mock or offline tests |
| --- | --- |
| Dockerfile hardening (PR #13, `tests/test_dockerfile.py`) | 7 tests read the `Dockerfile`: runs as the numeric non-root user `10001:10001`; the system account is created with fixed ids; only `outputs/` is writable by that user; `CMD` is `exec uvicorn` with a `PORT` default; Python runtime environment variables; the health check targets `/api/v1/health`; no risky or interactive install commands. These are static checks of the file; no image was built |
| T13 benchmark harness (PR #15, `tests/test_v2_bench_script.py`) | 21 offline tests with Gemini, `Orchestrator` and the v2 generation mocked: 20 distinct concepts starting with the T0 ones, the limit clamped to 1-20, nothing sent, read or written without `--live`, a missing key exits 2, the key from the env file, results saved after every run, the first 429 or rejection stops the run, key masking in outputs and generated C#, v1 runs in a temporary directory, the cost counts thinking tokens at the output price, the report states what was not measured. The script never ran against Gemini |
| Dashboard without CDN and CSP (PR #16, `tests/test_v2_dashboard.py`, 15 tests in total, 7 added) | The page loads nothing from external hosts; the local icon renderer draws every icon the page uses with safe DOM APIs; every utility class the page uses is defined in `static/dashboard.css`; the stylesheet defines the theme and the reset; the cascade order lets accent and state classes override their defaults; dashboard assets are served locally with `X-Content-Type-Options: nosniff`; the page carries a strict `Content-Security-Policy` (`frame-ancestors 'none'`, `object-src 'none'`, `connect-src 'self'`). These are static and header checks; no browser rendered the page for this entry |

### Not verified

- **The T13 comparison on 20 concepts (`scripts/bench_v1_v2.py --live`, v1 against v2) has not been run.** There is no live pipeline success rate, no calls-per-generation average, and no v1 Unity compile rate. T0 is a schema acceptance measurement with no retries; its 24/24 `READY` is not the acceptance criterion 3 result.
- **No Unity Editor and no Unity CI run.** The Unity 2022.3 LTS and Unity 6 compile and PlayMode tests (T11) have not been executed (the `unity-runtime` workflow needs license secrets that are not registered), and no exported zip or runtime tarball was imported into a Unity project.
- **No real Docker daemon was used.** The image was not built and no container was started; the Dockerfile is checked only as text.
- **No browser generation with a real Gemini key has been run**, and the dashboard was not opened in a browser after the PR #16 change for this entry.
- GitHub Actions on `0a52b93` were not checked for this entry.

## P0, P1 Wave 1 and Wave 2 merged: verification on `main` `c7b643e` — 2026-12-03

Run on Windows with Python 3.11 (`UV_CONSTRAINT=constraints.txt uv run --no-project --python 3.11 --with-requirements requirements.txt python -m unittest discover -s tests`). The tree was `main` `c7b643e` (merge of PR #12, which follows PR #11) plus this documentation change only. No Gemini key was configured and **no external Gemini request was made**; every model call in these tests is mocked.

- `python -m unittest discover -s tests`: **528 tests passed** (`Ran 528 tests ... OK`; 0 failures, 0 errors).
- Merged since the 2026-12-01 report: P0 PR #7 (root `LICENSE` and repo hygiene tests) and PR #8 (documentation sync, no code); P1 Wave 1 PR #9 (T0 script revision) and PR #10 (v2 generation pipeline and API); Wave 2: PR #11 (documentation update for the v2 generation API, no code) and PR #12 (dashboard v2 NPC generation screen, `index.html` and `tests/test_v2_dashboard.py`). PR #6 (`maxItems` removal and the generation agent, T1b/T2) was merged earlier the same day.

### What the tests cover

| Area | Covered by mock or offline tests |
| --- | --- |
| Repo hygiene (PR #7, `tests/test_repo_hygiene.py`) | Root `LICENSE` is MIT and equals the Unity runtime package's license text. `.gitignore` is evaluated with `git check-ignore` (secrets, history and outputs ignored; `.env.example`, the license and the runtime package not ignored). `.dockerignore` is evaluated with a semantic matcher (last matching rule wins, negation, wildcards): secrets, history and outputs stay out of the image, while the example file, license and Unity runtime reach it; later negations that would unprotect `.env` and wildcards that would swallow the runtime package are detected |
| T0 script (PR #9, `tests/test_v2_t0_script.py`) | The plan is 38 calls, all on the main model (baseline 24 + `max_world_spec` 6 + adaptive 8). The max World Spec has 50 states, 200 variables, 100 actions and 100 factions with every enum kept. A 400 on it leads to enum demotion; no 400 leads to the `max_output_tokens` check; a schema without enums that is still refused stops the stage. No sampling parameter is sent. Hard call limit, stop on the first 429 or a rejected key, and the key is masked in every output (also a key-shaped string that is not the key in use). Without `--live` nothing is sent and no key is read |
| Generation agent (PR #6/#10, `tests/test_v2_generate.py`) | Schema without `maxItems`; budget stated in the prompt; over-budget documents kept with an info finding; reference errors (undeclared variable, action, faction), broken links, cycles, unreachable nodes and depth over the limit are sent back with `previous_error`, at most 2 retries, then `GenerationFailed`; quota errors are not retried here; input, output and thinking tokens are summed over attempts |
| Pipeline and jobs (PR #10, `tests/test_v2_pipeline.py`) | Job runs to a stored revision `r1`; stage reporting; timeout (`error_code: "timeout"`) from the job deadline; Gemini and storage errors map to codes with fixed messages; v1 and v2 share `MAX_ACTIVE_JOBS` and the hourly limit; slots are given back after failures, startup failures and shutdown races; shutdown waits for running jobs and refuses new ones; restart recovery (`outputs/v2/.jobs/`: unfinished jobs become `interrupted`, completed jobs are kept only while their exact revision exists, otherwise `result_missing`); retention; two jobs generating the same NPC name at once both complete under different ids; the client key appears in no log, response or job file |
| v2 routes (PR #10, `tests/test_v2_api.py`) | `POST /api/v2/projects/{pid}/npcs` answers 202 with `Location: /api/v2/jobs/{job_id}`, in file and memory mode; `GET /api/v2/jobs/{job_id}` is invisible to other sessions (404); 404, 409, 422, 413, 503 (no key) and 429 with `Retry-After`; a running v1 job blocks v2 and the reverse; a padded `client_api_key` is trimmed and a whitespace-only one is refused (422) without echoing it; a taken explicit `npc_id` is 409 and a case twin 422; sequential automatic `npc_id` collisions get a numeric suffix, and a racing explicit `npc_id` (taken at save time after the 202) fails the job with `error_code: "conflict"` (concurrent automatic collisions are covered in `tests/test_v2_pipeline.py`, row above) |
| Dashboard v2 tab & generation UI (PR #12, `tests/test_v2_dashboard.py`) | 8 tests. The v1 markup is kept (`v1App`, `generatorForm`) next to `v2App`, and the page offers the NPC generation screen and no longer says generation is unavailable. The v2 script has none of the forbidden DOM APIs (`innerHTML`, `outerHTML`, `insertAdjacentHTML`, `eval`, `new Function`). Every inline `<script>` passes `node --check` (skipped when `node` is missing). `client_api_key` is cleared from the input before the request is sent and is never put in a message or node. Generation requests bypass the CPU queue (`mayCompute`). A `POST` still in flight cannot start polling after the user left for v1 (tracking epoch and hidden-tab check). All 9 server `error_code` values (`timeout`, `quota_exceeded`, `api_rejected`, `generation_failed`, `conflict`, `storage_error`, `interrupted`, `result_missing`, `internal_error`) have a message. These are static checks of `index.html`; they do not run the page |

### Not verified

- **No live Gemini call was made.** `scripts/poc_gemini_schema.py --live` (the 38-call T0 re-measurement) has not been run, so the schema acceptance of `gemini-3.5-flash-lite` on the current schema, the enum baseline (`V2_SCHEMA_ENUM_BASELINE`, default 100 is a placeholder), `V2_GENERATE_MAX_OUTPUT_TOKENS`, token and cost figures, and generation quality on 20 concepts are unmeasured. "Average model calls per generation ≤ 2" holds only for the mocked scripts.
- **No Unity Editor and no Unity CI run.** The Unity 2022.3 LTS and Unity 6 compile and PlayMode tests have not been executed (as recorded in `docs/design-v2.md`, the `unity-runtime` workflow stops at its license-secret check because the secrets are not registered), and no exported zip or runtime tarball was imported into a Unity project.
- **No browser generation with a real Gemini key has been run.** The dashboard generation screen (T12b, PR #12) is covered by the offline tests above and by a mock-server browser smoke; it has never produced an NPC from a live model.
- GitHub Actions on `c7b643e` were not checked for this entry.

## Dashboard v2 tab (design-v2 T12) — 2026-11-29

Run on Windows with Python 3.11 (`-c constraints.txt`) against a local Uvicorn server in the desktop app's built-in Chromium browser. No Gemini key was set and no live model call was made. The tab uses the v2 API plus the existing `/api/v1/health`. The first version needed no server change; two follow-ups did (below). In `index.html` the only change to the v1 markup is `id="v1App"` on its `<main>`.

- `python -m unittest discover -s tests`: 375 tests passed.
- `node --check` passed for all 3 inline scripts. The v2 script has no `innerHTML`, `eval`, or similar sink.

### Scenario: memory and file mode (40/40 checks in each, on `18bdd59`)

A script run inside the page clicked the real buttons. It put files into the file inputs with `DataTransfer`, caught download links so nothing was saved to disk, and recorded the requests the page sent.

| Step | Checked | memory | file |
| --- | --- | --- | --- |
| Banner | Shown in memory mode only; v1 screen hidden while v2 is open | Passed | Passed |
| Create project | Reserved name, 49 characters, and an id differing from the JSON's are not sent; a bad id in the JSON gets the server's 422; a chosen `project_id` is kept through `POST /api/v2/projects` with no import request; a taken id is refused and the project keeps its name; a blank id gets a server-made one | Passed | Passed |
| v1 import | One lost condition with its original text; conversion warnings and dropped fields | Passed | Passed |
| NPC detail and list | Issues by severity with location; warnings, info, simulation, document JSON; readiness badges, loss counts, revision times. With cached reports the list reads no NPC detail. On `18bdd59` it also read each uncached NPC once; that changed afterwards (below) | Passed | Passed |
| Export | Skipped FAILED NPC previewed; zip keeps the server's file name; `include_runtime` adds the runtime tarball | Passed | Passed |
| Bundle | Holds both NPCs and the import loss | Passed | Passed |
| World Spec | `If-Match` conflict keeps the edit and says to reload; saving after reload re-validates both NPCs; a 422 is shown as a sentence | Passed | Passed |
| Delete project | Dialog warns it cannot be undone and focuses Cancel; Cancel deletes nothing; bundle download inside the dialog; deleted revision count shown | Passed | Passed |
| Restore | "2개 NPC 확인 필요" with links; restoring onto an existing project is refused and the earlier result stays | Passed | Passed |
| After restore | Unity zip downloads | Passed | Passed |
| Safety | A name containing markup stays text; no password or API key input; switching back shows v1 | Passed | Passed |

In file mode the projects were still listed after a server restart.

### Other checks

These were run on the first version (`2c8a068`) and not repeated after the follow-ups.

| Check | How | Result |
| --- | --- | --- |
| Delete one NPC | Real server, memory mode: dialog names the NPC, revision count shown, NPC returns 404, project stays | Passed |
| List row | `npc_id`, display name, badge, loss count, revision and update time | Passed |
| `truncated` simulation | Detail response altered in the page | Passed |
| Duplicate NPC on import | Real 409; the message says to enter another `npc_id` and that nothing changed | Passed |
| 429 | Real v2 import limit (10 per hour) with its `Retry-After`. The minute wording for waits of 120 seconds or more, added after that run, was checked with `fetch` replaced | Passed |
| 409 count limit, 413, owner quota, 422 list, 503, server unreachable | `fetch` replaced in the page | Passed |
| Keyboard only | Real key presses: open v2, Tab through the project links to the new project form and submit it with Enter, reach delete with Tab; the dialog focuses Cancel; Esc and Cancel delete nothing; Tab then Enter on confirm sends exactly one DELETE | Passed |
| Console | Errors are only the HTTP responses the checks provoked. The `package-down` icon warning predates this change | Passed |

The first browser run found one defect, now fixed and covered by the scenario: a refused second restore erased the earlier restore result and showed the server's English message.

### Not verified

- Keyboard-only operation was checked on the flow above, not on every screen. File selection uses the browser's native picker and was not exercised.
- Errors, banners, and status lines carry `role="alert"` or `role="status"`; no screen reader was run.
- The 501 message (runtime package missing on the server) was not triggered.
- The downloaded zip was not imported into a Unity project. Browsers other than Chromium were not tried.

### Server follow-ups (changed after the first version)

1. `POST /api/v2/projects` replaced a client-supplied `project_id` with its own. It now keeps it, answers 422 for a bad format, more than 48 characters, or a Windows reserved name, and 409 for a taken id, and names the project itself only when the id is omitted. An id with surrounding spaces or a line break, which the model would have trimmed, is also 422. The tab no longer creates projects by restoring an empty bundle, so creating does not count against the import limit.
2. The NPC list now has `readiness` (from the cached report only, `null` when not computed; listing never validates) and `latest_revision_at`, which replaces `updated_at`. `import_loss_count` was already there. The list shows a `null` readiness as "확인 전" and reads no detail; opening the NPC computes it. Only the export preview, which has to name every skipped NPC, reads the details of those that are `null`.
3. A `project_id` differing only in letter case from another of the same owner's projects is 422 on create and on bundle restore, naming the existing id. Another owner may use it. The Unity export answers 409 for such pairs saved before this rule; their bundles can still be downloaded. The 413 of the create route says to send a large World Spec with `PUT world-spec` (2MB) after creating.

### Scenario after follow-up 3: memory and file mode (19/19 checks in each)

A shorter run on the final code; the 40-check run above was not repeated in full. It covered: the large-spec 413 guidance; a chosen id and the refusal of its other spelling; v1 import with its lost condition; cached readiness in the list; after a World Spec change, "확인 전" with no detail read, one NPC computed by opening it, and the export preview reading only the other; Unity zip; bundle; delete; restore; refusal of a restore under another spelling; export after restore; switching back to v1. The export 409 wording was checked with a replaced response, because the API can no longer create such a pair; the 409 itself is covered by unit tests on both storage backends.

## v2 review follow-up: five findings (reviewed range `ab65240..b7fde5e`) — 2026-12-01

Each finding had a failing test before its fix. No Gemini call was made.

| # | Reproduced | Fix | Commit |
|---|---|---|---|
| 1 Uncached report reads | Yes: two parallel GETs of one session took both CPU slots and another session got 503; near the owner quota every GET validated again | One CPU slot per session; reads that compute count against 120 a minute (`V2_REPORT_COMPUTES_PER_MINUTE`); the dashboard sends computing requests one at a time | `87cf67e` |
| 2 Restore killed part way | Yes (a child process ended with `os._exit`): NPCs stayed under the old WorldSpec and the retry failed | A marker lists what the restore writes; startup cleanup or the retry removes only NPCs still exactly as written. Removing any of the three guards makes a test fail | `8480673` |
| 3 Same `loc_key` in two NPCs | Yes: both were exported as READY | Keys unchanged; each NPC that shares one gets a major `duplicate_loc_key` issue in the export and is `NEEDS_REVIEW` | `119ae30` |
| 5 Unbounded import bodies | Yes: eight bodies were being received at once | Four in progress, one per session; 408 after 120 seconds (`V2_MAX_CONCURRENT_UPLOADS`, `V2_UPLOAD_TIMEOUT_SECONDS`) | `8d2ebdb` |
| 4 Actions by tag | Yes: all nine `uses:` named a tag. The Unity test runner also downloads `game-ci/cli`, the latest release by default | Pinned to the commits the tags pointed to, and `cliVersion: v0.1.77` | `3ef9399` |

- `python -m unittest discover -s tests`, without Gemini keys: 396 tests passed.
- Local server in memory mode, each report computation slowed by 0.6s: two direct parallel reads of one session gave 200 and 503. In the dashboard, downloading the Unity zip while the export preview was reading, and opening an NPC during the preview, both succeeded with at most one computing request at a time. File mode was not run in the browser.
- The same real server: a second import of a session got 503 with `Retry-After: 2` (20 bytes and 5MB bodies), a stalled upload got 408 at the 10 seconds set for this run, and the next import was handled.
- Not verified: the GitHub workflows were not run (and no YAML parser was available; the change was read by eye). `game-ci/cli` is downloaded without a checksum and the `unityci/editor` image is chosen by tag.
- Remaining limits: several browser sessions can still take every CPU slot or upload place (a cookie costs nothing); near the owner quota reports are still computed on every read, within the limit; `/validate` and `PUT world-spec` bodies (2MB) have no concurrency cap; the dashboard's per-NPC grade does not include keys shared between NPCs.

## Earlier reports

Date: 2026-10-09

## Latest implementation verification

- `python -m unittest discover -s tests -v`: 43 tests passed (after merging PR #1 with the main-checkout work); no live Gemini request was made.
- Job lifecycle coverage verifies completed-job recovery from saved bundles, interrupted-job failure on restart, memory/disk retention cleanup, and client API-key redaction in failure state.
- API regression coverage verifies request-body 413 limits, session cookie ownership, private no-store responses, shared sync/async concurrency, per-session rate limits, and `Retry-After`.
- Live Uvicorn HTTP smoke: `GET /` and `/api/v1/health` returned 200; session cookie flags and API `private, no-store` were present; history returned 200; missing model key returned 503; a 1,500-byte request against a 1,024-byte cap returned 413.
- Browser smoke on the live FastAPI dashboard: missing-key health was shown; submitting a prompt returned the expected configuration error, cleared stale `RUNNING`/stage indicators, marked `FAILED`, and restored idle output placeholders. Earlier 390 CSS-pixel smoke covered bundle import/rejection, download contents, and reset cancellation behavior.
- QA remains static: Unity compilation and game runtime were not exercised. Cloud Run configuration was documented, not deployed; instance-based CPU/minimum instances reduce background-job risk but do not guarantee durability.

## Historical report (2026-05-30)

The claims below describe the earlier product check and do not establish Unity compilation, game runtime behavior, current UI reliability, or public-deployment security.

## Verified Behavior

| Area | Evidence | Result |
| --- | --- | --- |
| Python syntax/import health | `python -m py_compile main.py schemas.py orchestrator.py design_agent.py developer_agent.py qa_agent.py bulk_generator.py` | Passed |
| Automated regression suite | `python -m unittest discover -s tests -v` | 43 tests passed |
| Default local port | `uvicorn main:app --host 127.0.0.1 --port 8000` | Server started |
| Dashboard | `GET /` on port `8000` | `200 OK` |
| Dashboard preflight status | Frontend calls `/api/v1/health` on load | Shows missing API key before generation |
| Health endpoint | `GET /api/v1/health` | `200 OK`, reports current dependency state |
| Docker container health signal | Dockerfile `HEALTHCHECK` calls `/api/v1/health` | Configured |
| Environment setup guidance | `.env.example` and `.gitignore` regression test | Example key file is trackable, real env files ignored |
| Local env file loading | Regression test for `.env` parser | `.env` key loaded without overriding existing env |
| Missing model API key handling | `POST /api/v1/generate` without a key | `503 Service Unavailable` |
| Bad request validation | `POST /api/v1/generate` without `user_prompt` | `422 Unprocessable Content` |
| Mocked successful pipeline | Regression test with mocked Gemini calls | `SUCCESS`, QA `PASSED`, generation saved and listed |
| Live Gemini pipeline | `POST /api/v1/generate` with configured `.env` key | `SUCCESS`, QA `PASSED`, saved and listed |
| Generation lookup safety | Regression test with path traversal and bad JSON files | Unsafe IDs rejected, bad JSON ignored |
| Gemini schema compatibility | Regression tests for schema/prompt contract | Avoids unsupported `additionalProperties` and dynamic-node schema trap |
| QA failure detection | Regression test with invalid blueprint/code | QA `FAILED` with issues |
| Bonus dialogue parsing | Regression test with JSON list response | Parsed to Python list |

## Issues Found

1. Missing Gemini API key originally surfaced as a generic `500 Internal Server Error`.
   - Impact: Operators and users could not distinguish deployment misconfiguration from an application failure.
   - Fix applied: `/api/v1/generate` now returns `503 Service Unavailable` with a specific configuration message when neither `GEMINI_API_KEY` nor `GOOGLE_API_KEY` is configured.

2. There was no health endpoint for deployment checks.
   - Impact: Cloud Run or local operators had no simple preflight check for model key and generation storage.
   - Fix applied: Added `GET /api/v1/health`, returning `status` plus `gemini_api_key` and `generation_storage_writable` checks.

3. Bonus dialogue generation could return raw JSON text instead of structured data.
   - Impact: Frontend/download consumers could receive inconsistent `bonus_assets` shapes.
   - Fix applied: `run_bulk_generator` now parses a JSON list response and falls back to raw text if parsing fails or the payload is not a list.

4. There was no repeatable regression test suite.
   - Impact: Fixes could regress without a fast local signal.
   - Fix applied: Added `tests/test_product_regression.py` using only the standard `unittest` framework.

5. The dashboard only surfaced API key problems after a generation attempt.
   - Impact: Users could spend time entering a prompt before learning the backend was not ready.
   - Fix applied: The dashboard now calls `/api/v1/health` on load and after reset, then displays whether Gemini API key setup is required.

6. The Docker image had no container-level health signal.
   - Impact: Container platforms could not use the app's health endpoint to detect readiness/degraded states.
   - Fix applied: Added a Docker `HEALTHCHECK` that uses Python's standard library to call `/api/v1/health` on the configured `PORT`.

7. The README recommended `.env`, but the app did not load `.env` automatically.
   - Impact: Users could place a key in `.env` and still see health as degraded.
   - Fix applied: Added a small standard-library `.env` loader that reads project-root `.env` on orchestrator startup without overriding existing environment variables.

8. Gemini Developer API rejected `additionalProperties` in the response schema.
   - Impact: The first live generation attempt failed with `500 Internal Server Error`.
   - Fix applied: Removed unsupported `additionalProperties` from the Gemini response schema and added a regression test.

9. Removing `additionalProperties` made `dialogue_system.nodes` too weakly constrained for Gemini's structured output.
   - Impact: A live generation returned `NEEDS_REVIEW` because `nodes` was `{}` after three design attempts.
   - Fix applied: Moved the dynamic dialogue-node contract into the design prompt and stopped passing `response_schema` to the design call. The follow-up live generation returned `SUCCESS` with QA `PASSED`.

10. The QA validator treated dialogue text inside C# strings as code.
   - Impact: Lines such as `"그건... 잊혀진 기록이야"` were flagged as placeholders and `":)"` as unbalanced delimiters, so correct code burned self-healing calls and still ended as `NEEDS_REVIEW`.
   - Fix applied: String/char literals are blanked before checks (comments are kept for the TODO/placeholder check), and prose around a fenced code block is dropped before validation and storage.

11. Self-healing could not fix blueprint issues, and design retries resampled blindly.
   - Impact: A blueprint whose `state_context` was not in `base_states` passed Pydantic validation, failed QA, and then wasted every healing attempt because healing only rewrites C#.
   - Fix applied: `NpcBlueprint` now enforces the same rule as QA, the validation error is passed back to the design agent on retry, and healing stops when the remaining issues are not in the code.

12. In-memory jobs grew without bound and Cloud Run constraints were undocumented.
   - Impact: Every finished job kept its full result in memory forever; multi-instance or CPU-throttled Cloud Run deployments could lose or stall background jobs.
   - Fix applied: Finished jobs are pruned by `JOB_TTL_SECONDS` and `MAX_FINISHED_JOBS`; README documents `--max-instances 1` and `--no-cpu-throttling`.

13. Cost and exposure gaps in the public API.
   - Impact: `/api/v1/generate` ignored `MAX_ACTIVE_JOBS`, 500 responses echoed raw SDK errors, and the default `PERSIST_GENERATIONS=true` exposed all results via `/api/v1/generations`.
   - Fix applied: Sync and async generation share one concurrency budget (`429` when full), errors are logged server-side and returned generically, and persistence defaults to off when `K_SERVICE` (Cloud Run) is set.

## Live Verification Result

With a configured local `.env` key, the final live test returned:

- `GET /api/v1/health`: `status: ok`
- `POST /api/v1/generate`: `status: SUCCESS`
- `generation_id`: `75ef4303eabe4f5a80db5601075ed500`
- QA: `PASSED`, `issue_count: 0`
- Metrics: `latency_ms: 127954`, `healing_attempts: 1`, `model_calls: 4`
- Assets: blueprint generated, Unity C# generated, 10 bonus dialogues generated
- Storage: generation saved under `outputs/generations/` and listed by `GET /api/v1/generations`

## Improvement Backlog

- Durable background execution and multi-instance job/result recovery require Cloud Tasks plus shared durable storage; the current executor and `.jobs/` files are process/local-filesystem best effort.
- Cookie-session rate limits are bypassable and process-local, not account quotas or hard spend limits. Public deployments using a server Gemini key need real authentication and provider/cloud budget controls.
- Run a live Gemini smoke with a controlled test credential after deployment; no live model call was made during this verification.
- Compile generated C# in a representative Unity project and exercise runtime dialogue/state transitions.
- Add explicit model-call timeouts and structured operational logging for generation ID, status, latency, and model-call count.
