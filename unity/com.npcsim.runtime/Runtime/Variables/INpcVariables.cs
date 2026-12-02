using System;

namespace NpcSim
{
    /// <summary>
    /// Variables that conditions read and set_variable effects write. Values are int, double
    /// (for "float" variables), bool or string. <see cref="Get"/> returns null for an unknown key.
    /// Implement it to back dialogue variables with your own save data.
    /// </summary>
    public interface INpcVariables
    {
        object Get(string key);
        void Set(string key, object value);
    }

    /// <summary>
    /// Optional: lets the condition evaluator and set_variable use the declared type instead of
    /// guessing it from the current value. <see cref="NpcVariableStore"/> implements it.
    /// </summary>
    public interface ITypedNpcVariables
    {
        bool TryGetType(string key, out NpcVariableType type);
    }

    public static class NpcVariablesExtensions
    {
        /// <summary>The declared type of <paramref name="key"/>, or the type of its current value.</summary>
        public static bool TryGetType(this INpcVariables variables, string key, out NpcVariableType type)
        {
            if (variables is ITypedNpcVariables typed && typed.TryGetType(key, out type)) return true;
            return NpcValues.TryInferType(variables.Get(key), out type);
        }

        public static int GetInt(this INpcVariables variables, string key, int fallback = 0) =>
            variables.Get(key) is int value ? value : fallback;

        public static double GetFloat(this INpcVariables variables, string key, double fallback = 0) =>
            variables.Get(key) switch
            {
                double d => d,
                float f => f,
                int i => i,
                _ => fallback,
            };

        public static bool GetBool(this INpcVariables variables, string key, bool fallback = false) =>
            variables.Get(key) is bool value ? value : fallback;

        public static string GetString(this INpcVariables variables, string key, string fallback = null) =>
            variables.Get(key) is string value ? value : fallback;

        /// <summary>Parses <paramref name="raw"/> as the variable's type and sets it, as a set_variable effect does.</summary>
        public static void SetFromText(this INpcVariables variables, string key, string raw)
        {
            if (variables == null) throw new ArgumentNullException(nameof(variables));
            if (!variables.TryGetType(key, out NpcVariableType type))
                throw new ArgumentException($"variable '{key}' is not declared, so the type of '{raw}' is unknown", nameof(key));
            if (!NpcValues.TryParse(raw, type, out object value))
                throw new ArgumentException($"'{raw}' is not a valid {NpcValues.TypeName(type)} value for variable '{key}'", nameof(raw));
            variables.Set(key, value);
        }
    }
}
