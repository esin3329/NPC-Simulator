using System.Collections.Generic;
using System.Linq;
using System.Text.RegularExpressions;
using NUnit.Framework;
using UnityEngine;
using UnityEngine.TestTools;

namespace NpcSim.Tests
{
    public sealed class NpcControllerTests
    {
        private readonly List<Object> created = new List<Object>();

        [TearDown]
        public void TearDown()
        {
            foreach (var item in created)
                if (item != null) Object.DestroyImmediate(item);
            created.Clear();
            NpcVariableStore.ClearShared();
            NpcActionRegistry.Clear();
        }

        private NpcController Create(string npcId, NpcVariableStore variables = null)
        {
            var definition = Fixtures.Npc(npcId);
            created.Add(definition);
            var gameObject = new GameObject(npcId);
            created.Add(gameObject);
            var npc = gameObject.AddComponent<NpcController>();
            npc.definition = definition;
            npc.Variables = variables ?? new NpcVariableStore(definition.world);
            return npc;
        }

        private static string[] OptionIds(DialogueView view) => view.Options.Select(o => o.Id).ToArray();

        [Test]
        public void StartDialogue_EntersRootWithOnlyOpenOptions()
        {
            var npc = Create("guard_kim");
            DialogueView entered = null;
            npc.NodeEntered += view => entered = view;

            npc.StartDialogue();

            Assert.IsTrue(npc.IsInDialogue);
            Assert.AreSame(npc.CurrentNode, entered);
            Assert.AreEqual("root", entered.NodeId);
            Assert.AreEqual("npc", entered.Speaker);
            Assert.AreEqual("root 대사", entered.Text);
            CollectionAssert.AreEqual(new[] { "opt_greet" }, OptionIds(entered)); // the key quest is not done
        }

        [Test]
        public void ChooseOption_ProgressesToAnEndNodeAndEndsTheDialogue()
        {
            var npc = Create("guard_kim");
            var entered = new List<string>();
            int ended = 0;
            npc.NodeEntered += view => entered.Add(view.NodeId);
            npc.DialogueEnded += () => ended++;

            npc.StartDialogue();
            npc.ChooseOption(0);

            CollectionAssert.AreEqual(new[] { "root", "bye" }, entered);
            Assert.AreEqual(1, ended);
            Assert.IsFalse(npc.IsInDialogue);
            Assert.IsNull(npc.CurrentNode);
            Assert.AreEqual("Idle", npc.CurrentState);
        }

        [Test]
        public void Condition_OpensTheBranchAndSetStateChangesTheState()
        {
            var npc = Create("guard_kim");
            npc.Variables.Set("quest.incinerator_key", true);
            var changes = new List<(string, string)>();
            npc.StateChanged += (from, to) => changes.Add((from, to));

            npc.StartDialogue();
            CollectionAssert.AreEqual(new[] { "opt_greet", "opt_key" }, OptionIds(npc.CurrentNode));
            DialogueView last = null;
            npc.NodeEntered += view => last = view;
            npc.ChooseOption(1);

            Assert.AreEqual("trust", last.NodeId);
            Assert.AreEqual("Trusting", npc.CurrentState);
            CollectionAssert.AreEqual(new[] { ("Idle", "Trusting") }, changes);
            Assert.IsFalse(npc.IsInDialogue);
        }

        [Test]
        public void InitialState_DefaultsToTheRootStateContext()
        {
            var npc = Create("guard_kim");
            Assert.AreEqual("Idle", npc.CurrentState);
            Assert.IsTrue(npc.CanStartDialogue);
        }

        [Test]
        public void SetState_RaisesStateChangedAndRejectsUndeclaredStates()
        {
            var npc = Create("guard_kim");
            var changes = new List<(string, string)>();
            npc.StateChanged += (from, to) => changes.Add((from, to));

            npc.SetState("Guarded");
            npc.SetState("Guarded"); // no change, no event

            Assert.AreEqual("Guarded", npc.CurrentState);
            CollectionAssert.AreEqual(new[] { ("Idle", "Guarded") }, changes);
            Assert.Throws<System.ArgumentException>(() => npc.SetState("Sleeping"));
            Assert.IsFalse(npc.CanStartDialogue);

            npc.ResetState();
            Assert.AreEqual("Idle", npc.CurrentState);
        }

        [Test]
        public void RootThatDoesNotOpenInTheInitialState_DoesNotStart()
        {
            var npc = Create("sleeper_choi");
            Assert.AreEqual("Guarded", npc.CurrentState);
            Assert.IsFalse(npc.CanStartDialogue);

            LogAssert.Expect(LogType.Warning, new Regex("root node opens only in 'Idle'"));
            npc.StartDialogue();

            Assert.IsFalse(npc.IsInDialogue);
        }

        [Test]
        public void OptionWhoseStateDoesNotMatchTheTarget_StaysClosed()
        {
            var npc = Create("warden_lee");
            npc.StartDialogue();

            // opt_no_state would leave the NPC in Idle, but "guarded" opens only in Guarded.
            CollectionAssert.AreEqual(new[] { "opt_set_state" }, OptionIds(npc.CurrentNode));
            npc.ChooseOption(0);
            Assert.AreEqual("Guarded", npc.CurrentState);
        }

        [Test]
        public void SetVariable_FeedsLaterConditionsAndOtherActionsGoToHandlers()
        {
            var npc = Create("merchant_park");
            var handler = new RecordingHandler("give_item");
            npc.RegisterActionHandler(handler);

            npc.StartDialogue();
            npc.ChooseOption(0); // opt_help

            Assert.AreEqual(10, npc.Variables.Get("player.reputation"));
            Assert.AreEqual("친구", npc.Variables.Get("player.title"));
            Assert.AreEqual(1, handler.Calls.Count);
            Assert.AreEqual("incinerator_key", handler.Calls[0].ItemId);
            Assert.AreEqual("root", handler.Calls[0].NodeId);
            Assert.AreEqual("opt_help", handler.Calls[0].OptionId);
            Assert.AreEqual("check", npc.CurrentNode.NodeId);
            CollectionAssert.AreEqual(new[] { "opt_high", "opt_titled" }, OptionIds(npc.CurrentNode));
        }

        [Test]
        public void WithoutTheEffects_TheOtherBranchOpens()
        {
            var npc = Create("merchant_park");
            npc.StartDialogue();
            npc.ChooseOption(1); // opt_ignore

            Assert.AreEqual(0, npc.Variables.Get("player.reputation"));
            CollectionAssert.AreEqual(new[] { "opt_low" }, OptionIds(npc.CurrentNode));
        }

        [Test]
        public void HandlerOnTheGameObjectAndGlobalHandlerAreFound()
        {
            var npc = Create("merchant_park");
            npc.gameObject.AddComponent<GiveItemComponent>();
            npc.StartDialogue();
            npc.ChooseOption(0);
            Assert.AreEqual(1, npc.GetComponent<GiveItemComponent>().Count);

            var global = new RecordingHandler("give_item");
            NpcActionRegistry.Register(global);
            var other = Create("merchant_park");
            other.StartDialogue();
            other.ChooseOption(0);
            Assert.AreEqual(1, global.Calls.Count);
        }

        [Test]
        public void MissingHandler_LogsAWarningAndTheDialogueGoesOn()
        {
            var npc = Create("merchant_park");
            npc.StartDialogue();
            LogAssert.Expect(LogType.Warning, new Regex("no IActionHandler for action 'give_item'"));
            npc.ChooseOption(0);
            Assert.AreEqual("check", npc.CurrentNode.NodeId);
        }

        [Test]
        public void BuiltInActionsCannotBeReplaced()
        {
            var npc = Create("guard_kim");
            Assert.Throws<System.ArgumentException>(() => npc.RegisterActionHandler(new RecordingHandler("set_state")));
            Assert.Throws<System.ArgumentException>(() => NpcActionRegistry.Register(new RecordingHandler("set_variable")));
        }

        [Test]
        public void ChooseOption_OutsideADialogueOrOutOfRange_Throws()
        {
            var npc = Create("guard_kim");
            Assert.Throws<System.InvalidOperationException>(() => npc.ChooseOption(0));
            npc.StartDialogue();
            Assert.Throws<System.ArgumentOutOfRangeException>(() => npc.ChooseOption(1));
        }

        [Test]
        public void ControllersOfOneProjectShareVariablesByDefault()
        {
            var first = Create("guard_kim");
            var second = Create("merchant_park");
            first.Variables = null; // back to the default
            second.Variables = null;

            first.Variables.Set("player.reputation", 3);

            Assert.AreSame(first.Variables, second.Variables);
            Assert.AreEqual(3, second.Variables.Get("player.reputation"));
        }

        private sealed class RecordingHandler : IActionHandler
        {
            public RecordingHandler(string actionId) => ActionId = actionId;
            public string ActionId { get; }
            public readonly List<ActionCall> Calls = new List<ActionCall>();
            public void Execute(ActionCall call, NpcController npc) => Calls.Add(call);
        }
    }
}
