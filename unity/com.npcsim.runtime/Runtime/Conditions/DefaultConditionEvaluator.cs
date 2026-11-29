using System;

namespace NpcSim
{
    /// <summary>
    /// Compares a variable with the condition's value converted to the variable's type
    /// (validation/simulate.py does the same). An unknown variable, a value that does not
    /// convert, or an ordering operator on a bool or string variable makes the condition false;
    /// the server validator reports those documents as critical, so they should not reach a game.
    /// </summary>
    public sealed class DefaultConditionEvaluator : IConditionEvaluator
    {
        public static readonly DefaultConditionEvaluator Instance = new DefaultConditionEvaluator();

        public bool Evaluate(Condition c, INpcVariables vars)
        {
            if (c == null || vars == null) return false;
            object current = vars.Get(c.var);
            if (current == null) return false;
            if (!vars.TryGetType(c.var, out NpcVariableType type)) return false;
            if (!NpcValues.TryParse(c.value, type, out object expected)) return false;

            switch (type)
            {
                case NpcVariableType.Int:
                case NpcVariableType.Float:
                    return CompareNumbers(current, expected, c.op);
                case NpcVariableType.Bool:
                    if (!(current is bool flag)) return false;
                    return CompareEquality(flag == (bool)expected, c.op);
                default:
                    if (!(current is string text)) return false;
                    return CompareEquality(string.Equals(text, (string)expected, StringComparison.Ordinal), c.op);
            }
        }

        private static bool CompareEquality(bool equal, string op)
        {
            switch (op)
            {
                case "==": return equal;
                case "!=": return !equal;
                default: return false; // ordering on bool or string
            }
        }

        private static bool CompareNumbers(object current, object expected, string op)
        {
            int order;
            if (current is int left && expected is int right)
            {
                order = left.CompareTo(right);
            }
            else
            {
                if (!TryToDouble(current, out double a) || !TryToDouble(expected, out double b)) return false;
                order = a.CompareTo(b);
            }
            switch (op)
            {
                case "==": return order == 0;
                case "!=": return order != 0;
                case ">": return order > 0;
                case ">=": return order >= 0;
                case "<": return order < 0;
                case "<=": return order <= 0;
                default: return false;
            }
        }

        private static bool TryToDouble(object value, out double result)
        {
            switch (value)
            {
                case int i: result = i; return true;
                case long l: result = l; return true;
                case float f: result = f; return true;
                case double d: result = d; return true;
                default: result = 0; return false;
            }
        }
    }
}
