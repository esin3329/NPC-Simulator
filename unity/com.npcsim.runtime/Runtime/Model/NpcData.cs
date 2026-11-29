using System;
using System.Collections.Generic;

namespace NpcSim
{
    // Serializable copies of the v2 document (npcdoc/models.py). Field names follow the JSON
    // names in lowerCamelCase. Unity serializes a null string as "", so "" means "absent" for
    // every optional string field except Effect.value, which has its own hasValue flag.

    [Serializable]
    public sealed class NpcProfile
    {
        public string systemName = "";
        public string displayName = "";
        public List<string> personalityTags = new List<string>();
        public string faction = "";
        /// <summary>State the NPC starts in. "" means the root node's state_context.</summary>
        public string initialState = "";
    }

    [Serializable]
    public sealed class Condition
    {
        /// <summary>Variable key, e.g. "player.reputation" (JSON "var").</summary>
        public string var = "";
        /// <summary>One of ==, !=, &gt;, &gt;=, &lt;, &lt;=.</summary>
        public string op = "==";
        /// <summary>Always text; converted to the variable's type when evaluated.</summary>
        public string value = "";

        public override string ToString() => $"{var} {op} {value}";
    }

    [Serializable]
    public sealed class Effect
    {
        public string action = "";
        public string key = "";
        /// <summary>Text value. Check <see cref="hasValue"/>: "" is a valid value for a string variable.</summary>
        public string value = "";
        public bool hasValue;
        public string state = "";
        public string itemId = "";

        /// <summary><see cref="value"/>, or null when the JSON had no value.</summary>
        public string Value => hasValue ? value : null;

        public override string ToString() => action;
    }

    [Serializable]
    public sealed class DialogueOption
    {
        public string id = "";
        public string text = "";
        public string locKey = "";
        public string nextNodeId = "";
        public List<Condition> conditions = new List<Condition>();
        public List<Effect> effects = new List<Effect>();
    }

    [Serializable]
    public sealed class DialogueNode
    {
        public string id = "";
        public string speaker = "";
        /// <summary>Entry requirement: the node opens only while the NPC is in this state.</summary>
        public string stateContext = "";
        public string text = "";
        public string locKey = "";
        public bool isEnd;
        public List<DialogueOption> options = new List<DialogueOption>();
    }

    [Serializable]
    public sealed class AmbientLine
    {
        public string id = "";
        public string text = "";
        public string locKey = "";
    }

    public enum NpcVariableType
    {
        Int,
        Float,
        Bool,
        String,
    }

    [Serializable]
    public sealed class VariableDeclaration
    {
        public string key = "";
        public NpcVariableType type;
        /// <summary>The default in its text form ("0", "true", "1.5", or the string itself).</summary>
        public string defaultValue = "";

        /// <summary>The default as int, double, bool or string.</summary>
        public object DefaultValue()
        {
            // A float default comes from a JSON number, so it may use an exponent ("1E+20"),
            // which condition values may not.
            if (type == NpcVariableType.Float
                && double.TryParse(defaultValue, System.Globalization.NumberStyles.Float,
                    System.Globalization.CultureInfo.InvariantCulture, out double real)
                && !double.IsInfinity(real) && !double.IsNaN(real))
                return real;
            if (NpcValues.TryParse(defaultValue, type, out object value)) return value;
            throw new InvalidOperationException($"default '{defaultValue}' of variable '{key}' is not a valid {NpcValues.TypeName(type)}");
        }
    }

    /// <summary>The project-wide vocabulary (*.npcworld.json).</summary>
    [Serializable]
    public sealed class WorldSpecData
    {
        public string schemaVersion = "";
        public string projectId = "";
        public List<string> states = new List<string>();
        public List<VariableDeclaration> variables = new List<VariableDeclaration>();
        public List<string> factions = new List<string>();
        public List<string> actions = new List<string>();

        public VariableDeclaration FindVariable(string key)
        {
            foreach (var variable in variables)
                if (variable.key == key) return variable;
            return null;
        }

        public bool AllowsAction(string action) =>
            Array.IndexOf(NpcBuiltinActions.All, action) >= 0 || actions.Contains(action);
    }

    /// <summary>The actions the runtime implements itself. Every other action goes to an IActionHandler.</summary>
    public static class NpcBuiltinActions
    {
        public const string SetVariable = "set_variable";
        public const string SetState = "set_state";
        public static readonly string[] All = { SetVariable, SetState };
    }
}
