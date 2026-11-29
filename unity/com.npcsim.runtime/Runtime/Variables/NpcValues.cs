using System;
using System.Globalization;
using System.Text.RegularExpressions;

namespace NpcSim
{
    /// <summary>
    /// Converts condition and effect values (always text) to a variable's type, with the same
    /// rules as npcdoc.models.parse_value: bool is "true" or "false", int is up to 10 digits
    /// within Int32, float is digits with an optional fraction (no exponent). Values are held
    /// as int, double, bool and string.
    /// </summary>
    public static class NpcValues
    {
        private static readonly Regex IntPattern = new Regex(@"^-?[0-9]{1,10}$", RegexOptions.CultureInvariant);
        private static readonly Regex FloatPattern = new Regex(@"^-?[0-9]{1,18}(\.[0-9]{1,18})?$", RegexOptions.CultureInvariant);

        public static bool TryParse(string raw, NpcVariableType type, out object value)
        {
            value = null;
            if (raw == null) return false;
            if (type == NpcVariableType.String)
            {
                value = raw;
                return true;
            }
            string text = raw.Trim();
            switch (type)
            {
                case NpcVariableType.Bool:
                    if (text == "true" || text == "false")
                    {
                        value = text == "true";
                        return true;
                    }
                    return false;
                case NpcVariableType.Int:
                    if (IntPattern.IsMatch(text)
                        && long.TryParse(text, NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out long number)
                        && number >= int.MinValue && number <= int.MaxValue)
                    {
                        value = (int)number;
                        return true;
                    }
                    return false;
                case NpcVariableType.Float:
                    if (FloatPattern.IsMatch(text)
                        && double.TryParse(text, NumberStyles.AllowLeadingSign | NumberStyles.AllowDecimalPoint,
                            CultureInfo.InvariantCulture, out double real))
                    {
                        value = real;
                        return true;
                    }
                    return false;
                default:
                    return false;
            }
        }

        /// <summary>Converts a value a caller passes in (int, long, float, double, bool or string)
        /// to the stored form of <paramref name="type"/>. Numbers are widened, never truncated.</summary>
        public static bool TryCoerce(object input, NpcVariableType type, out object value)
        {
            value = null;
            switch (type)
            {
                case NpcVariableType.Bool:
                    if (input is bool flag) { value = flag; return true; }
                    return false;
                case NpcVariableType.String:
                    if (input is string text) { value = text; return true; }
                    return false;
                case NpcVariableType.Int:
                    switch (input)
                    {
                        case int i: value = i; return true;
                        case short s: value = (int)s; return true;
                        case byte b: value = (int)b; return true;
                        case long l when l >= int.MinValue && l <= int.MaxValue: value = (int)l; return true;
                        default: return false;
                    }
                case NpcVariableType.Float:
                    switch (input)
                    {
                        case double d when !double.IsNaN(d) && !double.IsInfinity(d): value = d; return true;
                        case float f when !float.IsNaN(f) && !float.IsInfinity(f): value = (double)f; return true;
                        case int i: value = (double)i; return true;
                        case long l: value = (double)l; return true;
                        case short s: value = (double)s; return true;
                        case byte b: value = (double)b; return true;
                        default: return false;
                    }
                default:
                    return false;
            }
        }

        /// <summary>The type a stored value belongs to, for variables without a declaration.</summary>
        public static bool TryInferType(object value, out NpcVariableType type)
        {
            switch (value)
            {
                case bool _: type = NpcVariableType.Bool; return true;
                case string _: type = NpcVariableType.String; return true;
                case int _:
                case long _:
                case short _:
                case byte _: type = NpcVariableType.Int; return true;
                case float _:
                case double _: type = NpcVariableType.Float; return true;
                default: type = NpcVariableType.String; return false;
            }
        }

        public static bool TryParseTypeName(string name, out NpcVariableType type)
        {
            switch (name)
            {
                case "int": type = NpcVariableType.Int; return true;
                case "float": type = NpcVariableType.Float; return true;
                case "bool": type = NpcVariableType.Bool; return true;
                case "string": type = NpcVariableType.String; return true;
                default: type = NpcVariableType.String; return false;
            }
        }

        public static string TypeName(NpcVariableType type)
        {
            switch (type)
            {
                case NpcVariableType.Int: return "int";
                case NpcVariableType.Float: return "float";
                case NpcVariableType.Bool: return "bool";
                default: return "string";
            }
        }

        /// <summary>Text form of a stored value, parseable again with <see cref="TryParse"/>.</summary>
        public static string Format(object value)
        {
            switch (value)
            {
                case bool flag: return flag ? "true" : "false";
                case double d: return d.ToString("R", CultureInfo.InvariantCulture);
                case float f: return ((double)f).ToString("R", CultureInfo.InvariantCulture);
                case IFormattable formattable: return formattable.ToString(null, CultureInfo.InvariantCulture);
                case null: return "";
                default: return value.ToString();
            }
        }
    }
}
