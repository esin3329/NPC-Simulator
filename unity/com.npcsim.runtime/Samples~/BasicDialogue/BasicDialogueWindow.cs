using System.Collections.Generic;
using UnityEngine;
using UnityEngine.EventSystems;
using UnityEngine.UI;

namespace NpcSim.Samples
{
    /// <summary>
    /// A minimal uGUI dialogue window for an <see cref="NpcController"/>. It builds its own
    /// Canvas at startup, so it needs no prefab: add it next to an NpcController, assign the
    /// controller's definition, and press Play.
    /// </summary>
    [RequireComponent(typeof(NpcController))]
    public sealed class BasicDialogueWindow : MonoBehaviour
    {
        [Tooltip("Start the dialogue as soon as the scene plays.")]
        public bool startOnPlay = true;

        [Tooltip("A bool variable the 'toggle' button flips, to show conditions changing the options.")]
        public string toggleVariable = "quest.incinerator_key";

        private NpcController npc;
        private Text speakerText;
        private Text lineText;
        private Text stateText;
        private RectTransform optionList;
        private Font font;
        private readonly List<GameObject> optionButtons = new List<GameObject>();

        private void Awake()
        {
            npc = GetComponent<NpcController>();
            font = Resources.GetBuiltinResource<Font>("LegacyRuntime.ttf");
            BuildWindow();
            npc.NodeEntered += Show;
            npc.StateChanged += (from, to) => UpdateStatus();
            npc.DialogueEnded += ShowEnded;
        }

        private void Start()
        {
            UpdateStatus();
            if (startOnPlay) StartDialogue();
            else lineText.text = "Press \"Start\".";
        }

        private void OnDestroy()
        {
            if (npc == null) return;
            npc.NodeEntered -= Show;
            npc.DialogueEnded -= ShowEnded;
        }

        private void StartDialogue()
        {
            if (npc.IsInDialogue) return;
            if (!npc.CanStartDialogue)
            {
                ClearOptions();
                speakerText.text = "";
                lineText.text = $"The NPC is in state '{npc.CurrentState}', where its root node does not open. Press \"Reset state\".";
                return;
            }
            npc.StartDialogue();
        }

        private void Show(DialogueView view)
        {
            speakerText.text = view.Speaker;
            lineText.text = view.Text;
            ClearOptions();
            foreach (var option in view.Options)
            {
                int index = option.Index;
                optionButtons.Add(AddButton(optionList, option.Text, () => npc.ChooseOption(index)));
            }
            UpdateStatus();
        }

        private void ShowEnded()
        {
            ClearOptions();
            optionButtons.Add(AddButton(optionList, "(End of dialogue) Start again", StartDialogue));
        }

        private void ClearOptions()
        {
            foreach (var button in optionButtons) Destroy(button);
            optionButtons.Clear();
        }

        private void UpdateStatus()
        {
            string variable = string.IsNullOrEmpty(toggleVariable) ? "" : $"   {toggleVariable} = {NpcValues.Format(npc.Variables.Get(toggleVariable))}";
            stateText.text = $"State: {npc.CurrentState}{variable}";
        }

        private void ToggleVariable()
        {
            if (string.IsNullOrEmpty(toggleVariable)) return;
            npc.Variables.Set(toggleVariable, !npc.Variables.GetBool(toggleVariable));
            UpdateStatus();
        }

        private void ResetState()
        {
            npc.EndDialogue();
            npc.ResetState();
            UpdateStatus();
        }

        // --- Building the uGUI hierarchy ---------------------------------------------------

        private void BuildWindow()
        {
            if (FindAnyEventSystem() == null)
            {
                var events = new GameObject("EventSystem", typeof(EventSystem));
#if ENABLE_LEGACY_INPUT_MANAGER
                events.AddComponent<StandaloneInputModule>();
#else
                Debug.LogWarning("[NpcSim sample] Only the Input System package is active; add an InputSystemUIInputModule to the EventSystem to click the buttons.", events);
#endif
            }

            var canvasObject = new GameObject("Dialogue Canvas", typeof(Canvas), typeof(CanvasScaler), typeof(GraphicRaycaster));
            canvasObject.transform.SetParent(transform, false);
            canvasObject.GetComponent<Canvas>().renderMode = RenderMode.ScreenSpaceOverlay;
            var scaler = canvasObject.GetComponent<CanvasScaler>();
            scaler.uiScaleMode = CanvasScaler.ScaleMode.ScaleWithScreenSize;
            scaler.referenceResolution = new Vector2(1280, 720);

            var panel = AddPanel(canvasObject.transform, "Window", new Color(0.08f, 0.09f, 0.12f, 0.92f));
            panel.anchorMin = new Vector2(0.1f, 0.03f);
            panel.anchorMax = new Vector2(0.9f, 0.5f);
            var layout = panel.gameObject.AddComponent<VerticalLayoutGroup>();
            layout.padding = new RectOffset(24, 24, 18, 18);
            layout.spacing = 10;
            layout.childControlHeight = true;
            layout.childControlWidth = true;
            layout.childForceExpandHeight = false;

            stateText = AddText(panel, 18, new Color(0.6f, 0.7f, 0.8f));
            speakerText = AddText(panel, 22, new Color(1f, 0.85f, 0.45f));
            speakerText.fontStyle = FontStyle.Bold;
            lineText = AddText(panel, 26, Color.white);

            optionList = new GameObject("Options", typeof(RectTransform)).GetComponent<RectTransform>();
            optionList.SetParent(panel, false);
            var optionsLayout = optionList.gameObject.AddComponent<VerticalLayoutGroup>();
            optionsLayout.spacing = 6;
            optionsLayout.childControlHeight = true;
            optionsLayout.childControlWidth = true;
            optionsLayout.childForceExpandHeight = false;

            var toolbar = new GameObject("Toolbar", typeof(RectTransform)).GetComponent<RectTransform>();
            toolbar.SetParent(panel, false);
            var toolbarLayout = toolbar.gameObject.AddComponent<HorizontalLayoutGroup>();
            toolbarLayout.spacing = 8;
            toolbarLayout.childControlWidth = true;
            toolbarLayout.childControlHeight = true;
            AddButton(toolbar, "Start", StartDialogue);
            AddButton(toolbar, "Toggle " + toggleVariable, ToggleVariable);
            AddButton(toolbar, "Reset state", ResetState);
        }

        private static EventSystem FindAnyEventSystem()
        {
#if UNITY_2023_1_OR_NEWER
            return FindAnyObjectByType<EventSystem>();
#else
            return FindObjectOfType<EventSystem>();
#endif
        }

        private static RectTransform AddPanel(Transform parent, string name, Color color)
        {
            var rect = new GameObject(name, typeof(RectTransform), typeof(Image)).GetComponent<RectTransform>();
            rect.SetParent(parent, false);
            rect.offsetMin = rect.offsetMax = Vector2.zero;
            rect.GetComponent<Image>().color = color;
            return rect;
        }

        private Text AddText(Transform parent, int size, Color color)
        {
            var text = new GameObject("Text", typeof(RectTransform), typeof(Text)).GetComponent<Text>();
            text.transform.SetParent(parent, false);
            text.font = font;
            text.fontSize = size;
            text.color = color;
            text.horizontalOverflow = HorizontalWrapMode.Wrap;
            text.verticalOverflow = VerticalWrapMode.Overflow;
            return text;
        }

        private GameObject AddButton(Transform parent, string label, UnityEngine.Events.UnityAction onClick)
        {
            var rect = AddPanel(parent, "Button", new Color(0.2f, 0.24f, 0.32f));
            var element = rect.gameObject.AddComponent<LayoutElement>();
            element.minHeight = 40;
            var button = rect.gameObject.AddComponent<Button>();
            button.onClick.AddListener(onClick);
            var text = AddText(rect, 20, Color.white);
            text.alignment = TextAnchor.MiddleCenter;
            text.text = label;
            var textRect = text.rectTransform;
            textRect.anchorMin = Vector2.zero;
            textRect.anchorMax = Vector2.one;
            textRect.offsetMin = new Vector2(12, 0);
            textRect.offsetMax = new Vector2(-12, 0);
            return rect.gameObject;
        }
    }
}
