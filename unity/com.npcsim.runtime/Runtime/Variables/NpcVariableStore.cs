using System;
using System.Collections.Generic;
using UnityEngine;

namespace NpcSim
{
    /// <summary>
    /// The default <see cref="INpcVariables"/>: an in-memory table that knows each variable's
    /// type. Values passed to <see cref="Set"/> are converted to the declared type (an int into
    /// a float variable becomes a double) and a value of the wrong type throws.
    /// </summary>
    public sealed class NpcVariableStore : INpcVariables, ITypedNpcVariables
    {
        private struct Entry
        {
            public NpcVariableType Type;
            public object Value;
            public object Default;
        }

        private readonly Dictionary<string, Entry> entries = new Dictionary<string, Entry>(StringComparer.Ordinal);

        /// <summary>key, old value, new value.</summary>
        public event Action<string, object, object> Changed;

        public NpcVariableStore() { }

        public NpcVariableStore(WorldSpecData world)
        {
            if (world != null) DeclareAll(world);
        }

        public IEnumerable<string> Keys => entries.Keys;

        public bool Contains(string key) => key != null && entries.ContainsKey(key);

        /// <summary>Declares every variable of <paramref name="world"/> that is not declared yet.</summary>
        public void DeclareAll(WorldSpecData world)
        {
            if (world == null) throw new ArgumentNullException(nameof(world));
            foreach (var variable in world.variables)
                if (!entries.ContainsKey(variable.key))
                    Declare(variable.key, variable.type, variable.DefaultValue());
        }

        /// <summary>Declares (or redeclares) a variable and sets it to its default.</summary>
        public void Declare(string key, NpcVariableType type, object defaultValue)
        {
            if (string.IsNullOrEmpty(key)) throw new ArgumentException("key is empty", nameof(key));
            if (!NpcValues.TryCoerce(defaultValue, type, out object value))
                throw new ArgumentException($"default of '{key}' is not a {NpcValues.TypeName(type)}", nameof(defaultValue));
            entries[key] = new Entry { Type = type, Value = value, Default = value };
        }

        public bool TryGetType(string key, out NpcVariableType type)
        {
            if (key != null && entries.TryGetValue(key, out Entry entry))
            {
                type = entry.Type;
                return true;
            }
            type = NpcVariableType.String;
            return false;
        }

        public object Get(string key) =>
            key != null && entries.TryGetValue(key, out Entry entry) ? entry.Value : null;

        /// <summary>Sets a variable. An undeclared key is declared with the type of <paramref name="value"/>.</summary>
        public void Set(string key, object value)
        {
            if (string.IsNullOrEmpty(key)) throw new ArgumentException("key is empty", nameof(key));
            if (!entries.TryGetValue(key, out Entry entry))
            {
                if (!NpcValues.TryInferType(value, out NpcVariableType inferred))
                    throw new ArgumentException($"cannot store a {value?.GetType().Name ?? "null"} in variable '{key}'", nameof(value));
                NpcValues.TryCoerce(value, inferred, out object stored);
                entries[key] = new Entry { Type = inferred, Value = stored, Default = stored };
                Changed?.Invoke(key, null, stored);
                return;
            }
            if (!NpcValues.TryCoerce(value, entry.Type, out object coerced))
                throw new ArgumentException(
                    $"variable '{key}' is {NpcValues.TypeName(entry.Type)}, not {value?.GetType().Name ?? "null"}", nameof(value));
            object old = entry.Value;
            entry.Value = coerced;
            entries[key] = entry;
            if (!Equals(old, coerced)) Changed?.Invoke(key, old, coerced);
        }

        /// <summary>Puts every variable back to its default.</summary>
        public void ResetToDefaults()
        {
            foreach (var key in new List<string>(entries.Keys))
            {
                var entry = entries[key];
                if (Equals(entry.Value, entry.Default)) continue;
                object old = entry.Value;
                entry.Value = entry.Default;
                entries[key] = entry;
                Changed?.Invoke(key, old, entry.Default);
            }
        }

        // --- One store per project ----------------------------------------------------------

        private static readonly Dictionary<string, NpcVariableStore> shared =
            new Dictionary<string, NpcVariableStore>(StringComparer.Ordinal);

        /// <summary>
        /// The store every NPC of a project uses unless it is given another one, keyed by
        /// project_id. Variables such as "player.reputation" are project-wide, so all
        /// NpcControllers share it. Cleared when play mode starts.
        /// </summary>
        public static NpcVariableStore Shared(WorldSpecData world)
        {
            if (world == null) throw new ArgumentNullException(nameof(world));
            string id = world.projectId ?? "";
            if (!shared.TryGetValue(id, out NpcVariableStore store))
            {
                store = new NpcVariableStore();
                shared[id] = store;
            }
            store.DeclareAll(world);
            return store;
        }

        /// <summary>Forgets every shared store (as when play mode starts).</summary>
        public static void ClearShared() => shared.Clear();

        [RuntimeInitializeOnLoadMethod(RuntimeInitializeLoadType.SubsystemRegistration)]
        private static void ResetStatics() => shared.Clear();
    }
}
