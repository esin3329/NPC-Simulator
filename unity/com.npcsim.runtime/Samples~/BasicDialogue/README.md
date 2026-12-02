# Basic Dialogue (uGUI)

이 샘플은 uGUI 대화창 하나를 보여 줍니다. 창은 코드로 만들기 때문에 프리팹이나 씬 파일이 없습니다.
씬 파일을 넣지 않은 이유는 Unity 버전마다 씬 직렬화 형식이 달라서입니다.

## 실행하기

1. Package Manager에서 NPC Simulator Runtime을 고르고 **Samples > Basic Dialogue > Import**를 누릅니다.
2. 빈 씬을 만들고 빈 GameObject를 하나 추가합니다.
3. 그 GameObject에 `NpcController`와 `BasicDialogueWindow`를 붙입니다.
4. `NpcController.definition`에 `Data/Npcs/guard_kim`을 넣습니다.
5. Play를 누릅니다.

## 해 볼 것

- **Toggle quest.incinerator_key**: 조건이 붙은 선택지 "opt_key 선택지"가 열립니다. 이 선택지를 고르면 `set_state` 효과로 상태가 `Trusting`이 됩니다.
- **Reset state**: 상태를 처음 상태로 되돌립니다. root 노드는 `Idle`에서만 열리기 때문에, `Trusting`에서는 대화를 다시 시작할 수 없습니다.
- `merchant_park`: `set_variable` 효과가 뒤의 조건에 영향을 줍니다. 이 NPC의 `give_item` 액션은 `IActionHandler`를 등록하지 않으면 경고만 남깁니다.

## 요구 사항

- uGUI(`com.unity.ugui`)가 필요합니다. 새 프로젝트에는 기본으로 들어 있습니다.
- 프로젝트가 Input System 패키지만 쓰면, 생성된 EventSystem에 `InputSystemUIInputModule`을 붙여야 버튼을 누를 수 있습니다.
- 대사는 `LegacyRuntime.ttf`로 표시합니다. 한글 글꼴이 OS 대체 글꼴로 나오지 않으면 `BasicDialogueWindow`의 글꼴을 바꿔 주세요.
