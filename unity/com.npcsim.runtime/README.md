# NPC Simulator Runtime (`com.npcsim.runtime`)

NPC Simulator v2가 만든 NPC 데이터를 Unity에서 재생하는 런타임 패키지입니다. 데이터는 `*.npc.json`과 `*.npcworld.json` 두 가지입니다.
LLM이나 서버는 C# 코드를 만들지 않습니다. 데이터를 이 고정 패키지가 읽어서 실행합니다.

- 임포터: 두 JSON 파일을 ScriptableObject(`NpcDefinition`, `WorldSpecAsset`)로 가져옵니다.
- `NpcController`: 대화 진행, 조건(AND), NPC 상태, `set_state`/`set_variable` 효과를 처리합니다.
- 그 밖의 액션(`give_item`, `start_quest`, 프로젝트 고유 액션)은 직접 만든 `IActionHandler`에 넘깁니다.
- UI는 패키지에 들어 있지 않습니다. 이벤트만 제공합니다. uGUI 대화창은 샘플로 제공합니다.

요구 사항: Unity 2022.3 LTS 이상. 외부 의존성은 없습니다. 라이선스: MIT ([LICENSE.md](LICENSE.md))

## 설치

Package Manager에서 **+ > Add package from git URL...**을 누르고 아래 주소를 입력합니다.

```
https://github.com/esin3329/NPC-Simulator.git?path=/unity/com.npcsim.runtime#runtime-v0.1.0
```

또는 `Packages/manifest.json`에 직접 넣습니다.

```json
"com.npcsim.runtime": "https://github.com/esin3329/NPC-Simulator.git?path=/unity/com.npcsim.runtime#runtime-v0.1.0"
```

`#runtime-v0.1.0`은 버전을 고정하는 태그입니다. **이 태그는 아직 만들어지지 않았습니다.** 릴리스할 때 만들며, 그 전에는 위 주소로 설치할 수 없습니다. 태그가 생기기 전에는 `#runtime-v0.1.0` 대신 `#main`을 쓰세요. 이 경우 버전이 고정되지 않아, 저장소가 바뀌면 설치되는 내용도 바뀝니다.

태그를 만들면 CI가 `.tgz`를 만들어 아티팩트로 올립니다. 이 파일은 **Add package from tarball...**로 설치할 수 있습니다. 서버의 Unity export에서 **런타임 패키지(tgz) 함께 담기**를 켜면 같은 패키지가 zip의 `Packages/`에 들어 있어서, `Packages/manifest.json`의 `dependencies`에 `"com.npcsim.runtime": "file:com.npcsim.runtime-0.1.0.tgz"`를 넣어 설치할 수도 있습니다.

## 빠른 시작

NPC 데이터를 만들어 export zip을 받는 과정(서버 실행, 프로젝트 만들기, v1 가져오기)은 [저장소 README의 v2 빠른 시작](../../README.md#v2-빠른-시작-unity에서-대화를-보기까지)에 있습니다. 서버 없이 패키지만 먼저 써 보려면 아래 "샘플로 먼저 보기"를 따르세요.

### zip을 받은 뒤 (약 5분)

1. **프로젝트 경로는 짧게(100자 이하 권장)** 합니다. Windows의 경로 길이 제한(260자) 때문입니다.
2. 위 방법으로 패키지를 설치합니다.
3. export zip을 **Unity 프로젝트 루트**(`Assets`와 `Packages`가 있는 폴더)에 풉니다. `Assets/NpcSim/{project_id}/`가 생기며 그 안에 `WorldSpec.npcworld.json`과 `Npcs/*.npc.json`이 들어 있습니다. 기존 파일은 덮어쓰지 않습니다.
4. NPC GameObject에 `NpcController`를 붙이고 `definition`에 `Npcs/{npc_id}` 에셋을 넣습니다. 게임 코드에서 NPC를 가리킬 때는 에셋 이름이 아니라 `NpcDefinition`의 `npc_id` 필드를 쓰세요. Unity가 임포트한 에셋 이름을 파일 이름(`guard_kim.npc`)으로 바꾸기 때문입니다.
5. 이벤트를 받아 UI를 그립니다.

### 샘플로 먼저 보기 (약 3분)

Package Manager에서 NPC Simulator Runtime을 고르고 **Samples > Basic Dialogue (uGUI) > Import**를 누릅니다. 빈 씬의 빈 GameObject에 `NpcController`와 `BasicDialogueWindow`를 붙이고, `NpcController.definition`에 샘플의 `Data/Npcs/guard_kim`을 넣은 뒤 Play를 누릅니다. 자세한 내용은 샘플 폴더의 `README.md`에 있습니다.

> **확인 상태:** 이 단계들은 Unity가 없는 환경에서 문서를 쓰며 **직접 실행해 보지 못했습니다.** 패키지 테스트(EditMode, PlayMode)를 Unity에서 실행한 결과도 이 저장소에는 없습니다. CI는 Unity 라이선스 secret이 등록되지 않아 테스트 단계 전에 실패하는 상태입니다. "README만 보고 10분 안에 끝낼 수 있는가"는 측정하지 않았습니다.

이벤트로 UI를 그리는 예:

```csharp
using NpcSim;
using UnityEngine;

public class MyDialogueUI : MonoBehaviour
{
    public NpcController npc;

    void Start()
    {
        npc.NodeEntered += view =>
        {
            Debug.Log($"{view.Speaker}: {view.Text}");
            foreach (var option in view.Options) Debug.Log($"  [{option.Index}] {option.Text}");
        };
        npc.StateChanged += (from, to) => Debug.Log($"state {from} -> {to}");
        npc.DialogueEnded += () => Debug.Log("dialogue ended");
        npc.StartDialogue();
    }

    public void OnOptionClicked(int index) => npc.ChooseOption(index);
}
```

## 동작 규칙

이 규칙들은 서버 검증기(`validation/rules.py`, `validation/simulate.py`)와 같습니다. 그래서 검증기가 "도달 가능"이라고 한 경로가 게임에서도 그대로 열립니다.

- **시작 상태**는 `profile.initial_state`입니다. 없으면 root 노드의 `state_context`를 씁니다. 상태는 대화가 끝나도 유지됩니다. 처음 상태로 돌리려면 `ResetState()`를 부릅니다.
- **`StartDialogue()`**는 현재 상태가 root 노드의 `state_context`와 같을 때만 대화를 시작합니다. 다르면 경고만 남깁니다. 시작할 수 있는지는 `CanStartDialogue`로 미리 확인합니다.
- **선택지가 열리는 조건**은 세 가지를 모두 만족할 때입니다.
  - 다음 노드가 존재합니다.
  - 모든 조건이 참입니다.
  - 효과를 적용한 뒤의 상태가 다음 노드의 `state_context`와 같습니다. 이 상태는 마지막 `set_state` 값이고, `set_state`가 없으면 현재 노드의 `state_context`입니다.
- `NodeEntered`가 받는 `DialogueView.Options`에는 열린 선택지만 들어 있습니다. `ChooseOption(index)`의 `index`는 이 목록의 위치입니다.
- **`ChooseOption`**은 효과를 순서대로 실행한 다음 다음 노드로 들어갑니다. 액션 핸들러가 상태를 바꿔서 다음 노드에 들어갈 수 없게 되면, 경고를 남기고 대화를 끝냅니다.
- 열린 선택지가 없는 노드에 들어가면 `NodeEntered` 다음에 바로 `DialogueEnded`가 옵니다. 이 노드가 `is_end`가 아니면 경고도 남깁니다.
- **조건 값**은 문자열입니다. 변수 타입에 맞게 변환하며, 규칙은 `npcdoc.models.parse_value`와 같습니다.
  - bool은 `true`와 `false`만 받습니다.
  - int는 Int32 범위만 받습니다.
  - float는 지수 표기를 받지 않습니다.
  - 변환할 수 없는 값, 선언되지 않은 변수, bool이나 string 변수에 쓴 `>`·`<` 같은 크기 비교는 모두 거짓입니다.
- **변수**의 기본 저장소는 `NpcVariableStore.Shared(world)`입니다. 같은 `project_id`를 쓰는 NPC들은 이 저장소를 함께 씁니다. 세이브 데이터와 연결하려면 `NpcController.Variables`에 직접 만든 `INpcVariables`를 넣습니다. 값의 타입은 int, double(`float` 변수), bool, string입니다.

## 액션 핸들러

```csharp
public class GiveItem : MonoBehaviour, IActionHandler
{
    public string ActionId => "give_item";
    public void Execute(ActionCall call, NpcController npc) => Inventory.Add(call.ItemId);
}
```

핸들러는 아래 순서로 찾습니다.

1. `npc.RegisterActionHandler(handler)`로 등록한 핸들러
2. NPC GameObject에 붙은 `IActionHandler` 컴포넌트
3. `NpcActionRegistry.Register(handler)`로 등록한 전역 핸들러

핸들러를 찾지 못하면 경고를 남기고 다음 효과로 넘어갑니다. 내장 액션 `set_state`와 `set_variable`은 핸들러로 바꿀 수 없습니다.

## 임포트

- 지원하지 않는 `schema_version`, 깨진 JSON, 필수 필드 누락, id 중복은 **임포트 오류**입니다. 이때는 에셋이 만들어지지 않습니다.
- 모르는 필드와 WorldSpec에 선언되지 않은 상태·변수·액션·팩션은 **임포트 경고**입니다.
- NPC는 가장 가까운 `*.npcworld.json`을 찾아 그 내용을 자기 안에 복사합니다. 먼저 같은 폴더를 보고, 없으면 상위 폴더로 올라갑니다. 같은 폴더에 여러 개 있으면 이름순으로 첫 번째를 씁니다. WorldSpec을 고치면 그 WorldSpec을 쓰는 NPC가 다시 임포트됩니다. WorldSpec을 나중에 추가했다면 NPC를 직접 Reimport해야 합니다.
- 같은 경로에 JSON을 덮어써서 다시 임포트하면 GUID와 file ID가 그대로입니다. 그래서 씬과 프리팹의 참조가 유지됩니다. export zip에는 `.meta`를 넣지 않습니다. 기존 `.meta`가 그대로 남기 때문입니다.
- 런타임에 JSON을 직접 읽으려면 `NpcDefinition.FromJson(json, WorldSpecAsset.FromJson(worldJson).data)`를 씁니다.

## 개발

### 테스트 데이터 다시 만들기

테스트 입력은 Python 쪽 fixture(`tests/v2_fixtures.py`)에서 만듭니다. 저장소 루트에서 아래 명령을 실행합니다.

```
uv run --no-project --with pydantic==2.14.4 python unity/export_test_fixtures.py
```

`requirements.txt`를 설치한 가상환경이 있으면 `python unity/export_test_fixtures.py`도 됩니다.

이 스크립트는 다음을 다시 씁니다.

- `Tests/Runtime/Fixtures/*.json`: 문서, `validation.simulate` 결과(`simulation_expected.json`), 지원하지 않는 버전 문서
- `Samples~/BasicDialogue/Data/`: 샘플 데이터

`SimulationParityTests`는 모든 선택 경로를 `NpcController`로 직접 걸어 봅니다. 그 결과(도달한 노드, 끝 노드, 경로 수)가 시뮬레이터와 같은지 확인합니다.

### 테스트 실행

1. 아무 Unity 프로젝트의 `Packages/manifest.json`에 아래 두 항목을 넣습니다.
   - `"com.npcsim.runtime": "file:<이 폴더의 절대 경로>"`
   - `"testables": ["com.npcsim.runtime"]`
2. Test Runner 창에서 EditMode와 PlayMode 테스트를 실행합니다.

CLI로도 실행할 수 있습니다.

```
unity test <project> --mode EditMode
unity test <project> --mode PlayMode
```

CI(`.github/workflows/unity-runtime.yml`)는 Unity 2022.3과 Unity 6에서 테스트를 돌립니다. 지금은 Unity 라이선스 secret이 없어 **수동 실행만** 되도록 해 두었습니다(자동 실행으로 되돌리는 방법은 워크플로 파일 위쪽 주석). 이때 모든 asmdef에 `-warnaserror+`를 걸어 경고를 오류로 처리합니다. `runtime-v*` 태그를 push하면 `.tgz`를 만들고, 태그 버전이 `package.json`의 `version`과 같아야 합니다. CI에 필요한 secret은 `UNITY_LICENSE`, `UNITY_EMAIL`, `UNITY_PASSWORD`입니다.
