using System;
using System.Collections.Generic;
using UnityEngine;

namespace NpcSim
{
    /// <summary>
    /// Action handlers every NpcController can use. A handler registered on a controller, or a
    /// component on its GameObject, is tried first. Cleared when play mode starts.
    /// </summary>
    public static class NpcActionRegistry
    {
        private static readonly Dictionary<string, IActionHandler> handlers =
            new Dictionary<string, IActionHandler>(StringComparer.Ordinal);

        /// <summary>Registers <paramref name="handler"/> for its ActionId, replacing an earlier one.</summary>
        public static void Register(IActionHandler handler)
        {
            if (handler == null) throw new ArgumentNullException(nameof(handler));
            CheckActionId(handler);
            handlers[handler.ActionId] = handler;
        }

        /// <summary>Removes <paramref name="handler"/> if it is the one registered for its ActionId.</summary>
        public static void Unregister(IActionHandler handler)
        {
            if (handler == null) return;
            if (handlers.TryGetValue(handler.ActionId ?? "", out IActionHandler current) && current == handler)
                handlers.Remove(handler.ActionId);
        }

        public static bool TryGet(string actionId, out IActionHandler handler) =>
            handlers.TryGetValue(actionId ?? "", out handler);

        public static void Clear() => handlers.Clear();

        internal static void CheckActionId(IActionHandler handler)
        {
            string id = handler.ActionId;
            if (string.IsNullOrEmpty(id)) throw new ArgumentException("handler has an empty ActionId", nameof(handler));
            if (Array.IndexOf(NpcBuiltinActions.All, id) >= 0)
                throw new ArgumentException($"'{id}' is a built-in action and cannot be replaced", nameof(handler));
        }

        [RuntimeInitializeOnLoadMethod(RuntimeInitializeLoadType.SubsystemRegistration)]
        private static void ResetStatics() => handlers.Clear();
    }
}
