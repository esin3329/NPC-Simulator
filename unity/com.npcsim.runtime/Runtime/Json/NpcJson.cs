using System;
using System.Collections.Generic;
using System.Globalization;

namespace NpcSim.Json
{
    /// <summary>A document that cannot be imported: bad JSON, a missing field, or an unsupported schema_version.</summary>
    public sealed class NpcImportException : Exception
    {
        public NpcImportException(string message) : base(message) { }
        public NpcImportException(string message, Exception inner) : base(message, inner) { }
    }

    /// <summary>
    /// Reads v2 documents (npcdoc/models.py). Shape errors throw <see cref="NpcImportException"/>.
    /// Unknown fields are reported as warnings, since the server rejects them. Strings are
    /// trimmed, as the server model does (str_strip_whitespace).
    /// </summary>
    public static class NpcJson
    {
        public const string SupportedSchemaVersion = "2.0";

        private static readonly string[] WorldFields = { "schema_version", "project_id", "states", "variables", "factions", "actions" };
        private static readonly string[] VariableFields = { "key", "type", "default" };
        private static readonly string[] NpcFields = { "schema_version", "npc_id", "profile", "root_node", "nodes", "ambient_lines" };
        private static readonly string[] ProfileFields = { "system_name", "display_name", "personality_tags", "faction", "initial_state" };
        private static readonly string[] NodeFields = { "id", "speaker", "state_context", "text", "loc_key", "is_end", "options" };
        private static readonly string[] OptionFields = { "id", "text", "loc_key", "next_node_id", "conditions", "effects" };
        private static readonly string[] ConditionFields = { "var", "op", "value" };
        private static readonly string[] EffectFields = { "action", "key", "value", "state", "item_id" };
        private static readonly string[] AmbientFields = { "id", "text", "loc_key" };
        private static readonly string[] Operators = { "==", "!=", ">", ">=", "<", "<=" };

        public static WorldSpecData ParseWorldSpec(string json, List<string> warnings = null)
        {
            var root = ParseRoot(json);
            var reader = new Reader(warnings);
            CheckVersion(root);
            reader.Unknown(root, WorldFields, "");
            var world = new WorldSpecData
            {
                schemaVersion = SupportedSchemaVersion,
                projectId = reader.String(root, "project_id", "", required: true),
                states = reader.Strings(root, "states", "", required: true),
                factions = reader.Strings(root, "factions", "", required: false),
                actions = reader.Strings(root, "actions", "", required: false),
            };
            if (world.states.Count == 0) throw new NpcImportException("states: at least one state is required");
            var keys = new HashSet<string>(StringComparer.Ordinal);
            foreach (var (item, path) in reader.Objects(root, "variables", "", required: false))
            {
                reader.Unknown(item, VariableFields, path);
                var variable = new VariableDeclaration { key = reader.String(item, "key", path, required: true) };
                string typeName = reader.String(item, "type", path, required: true);
                if (!NpcValues.TryParseTypeName(typeName, out variable.type))
                    throw new NpcImportException($"{path}.type: unknown variable type '{typeName}'");
                if (!item.TryGetValue("default", out object raw) || raw == null)
                    throw new NpcImportException($"{path}.default: required");
                variable.defaultValue = DefaultText(raw, variable, path);
                if (!keys.Add(variable.key)) throw new NpcImportException($"{path}.key: duplicate variable key '{variable.key}'");
                world.variables.Add(variable);
            }
            return world;
        }

        /// <summary>Reads an NPC document into <paramref name="target"/>, replacing its contents.</summary>
        public static void PopulateDefinition(string json, NpcDefinition target, List<string> warnings = null)
        {
            if (target == null) throw new ArgumentNullException(nameof(target));
            var root = ParseRoot(json);
            var reader = new Reader(warnings);
            CheckVersion(root);
            reader.Unknown(root, NpcFields, "");

            string npcId = reader.String(root, "npc_id", "", required: true);
            var profileData = reader.Object(root, "profile", "", required: true);
            reader.Unknown(profileData, ProfileFields, "profile");
            var profile = new NpcProfile
            {
                systemName = reader.String(profileData, "system_name", "profile", required: true),
                displayName = reader.String(profileData, "display_name", "profile", required: true),
                personalityTags = reader.Strings(profileData, "personality_tags", "profile", required: false),
                faction = reader.String(profileData, "faction", "profile", required: true),
                initialState = reader.String(profileData, "initial_state", "profile", required: false),
            };
            string rootNode = reader.String(root, "root_node", "", required: true);

            var nodes = new List<DialogueNode>();
            var nodeIds = new HashSet<string>(StringComparer.Ordinal);
            foreach (var (item, path) in reader.Objects(root, "nodes", "", required: true))
            {
                reader.Unknown(item, NodeFields, path);
                var node = new DialogueNode
                {
                    id = reader.String(item, "id", path, required: true),
                    speaker = reader.String(item, "speaker", path, required: true),
                    stateContext = reader.String(item, "state_context", path, required: true),
                    text = reader.String(item, "text", path, required: true),
                    locKey = reader.String(item, "loc_key", path, required: false),
                    isEnd = reader.Bool(item, "is_end", path),
                };
                if (!nodeIds.Add(node.id)) throw new NpcImportException($"{path}.id: duplicate node id '{node.id}'");
                var optionIds = new HashSet<string>(StringComparer.Ordinal);
                foreach (var (optionItem, optionPath) in reader.Objects(item, "options", path, required: false))
                {
                    var option = ReadOption(reader, optionItem, optionPath);
                    if (!optionIds.Add(option.id))
                        throw new NpcImportException($"{optionPath}.id: duplicate option id '{option.id}' in node '{node.id}'");
                    node.options.Add(option);
                }
                nodes.Add(node);
            }
            if (nodes.Count == 0) throw new NpcImportException("nodes: at least one node is required");

            var ambient = new List<AmbientLine>();
            var lineIds = new HashSet<string>(StringComparer.Ordinal);
            foreach (var (item, path) in reader.Objects(root, "ambient_lines", "", required: false))
            {
                reader.Unknown(item, AmbientFields, path);
                var line = new AmbientLine
                {
                    id = reader.String(item, "id", path, required: true),
                    text = reader.String(item, "text", path, required: true),
                    locKey = reader.String(item, "loc_key", path, required: false),
                };
                if (!lineIds.Add(line.id)) throw new NpcImportException($"{path}.id: duplicate ambient line id '{line.id}'");
                ambient.Add(line);
            }

            // Assign only once everything parsed, so a failed parse leaves the target as it was.
            target.schemaVersion = SupportedSchemaVersion;
            target.npcId = npcId;
            target.profile = profile;
            target.rootNode = rootNode;
            target.nodes = nodes;
            target.ambientLines = ambient;
            target.InvalidateCache();
        }

        private static DialogueOption ReadOption(Reader reader, Dictionary<string, object> item, string path)
        {
            reader.Unknown(item, OptionFields, path);
            var option = new DialogueOption
            {
                id = reader.String(item, "id", path, required: true),
                text = reader.String(item, "text", path, required: true),
                locKey = reader.String(item, "loc_key", path, required: false),
                nextNodeId = reader.String(item, "next_node_id", path, required: true),
            };
            foreach (var (conditionItem, conditionPath) in reader.Objects(item, "conditions", path, required: false))
            {
                reader.Unknown(conditionItem, ConditionFields, conditionPath);
                var condition = new Condition
                {
                    var = reader.String(conditionItem, "var", conditionPath, required: true),
                    op = reader.String(conditionItem, "op", conditionPath, required: true),
                    value = reader.String(conditionItem, "value", conditionPath, required: true, allowEmpty: true),
                };
                if (Array.IndexOf(Operators, condition.op) < 0)
                    throw new NpcImportException($"{conditionPath}.op: unknown operator '{condition.op}'");
                option.conditions.Add(condition);
            }
            foreach (var (effectItem, effectPath) in reader.Objects(item, "effects", path, required: false))
            {
                reader.Unknown(effectItem, EffectFields, effectPath);
                var effect = new Effect
                {
                    action = reader.String(effectItem, "action", effectPath, required: true),
                    key = reader.String(effectItem, "key", effectPath, required: false),
                    state = reader.String(effectItem, "state", effectPath, required: false),
                    itemId = reader.String(effectItem, "item_id", effectPath, required: false),
                };
                if (effectItem.TryGetValue("value", out object value) && value != null)
                {
                    effect.value = reader.String(effectItem, "value", effectPath, required: true, allowEmpty: true);
                    effect.hasValue = true;
                }
                option.effects.Add(effect);
            }
            return option;
        }

        private static Dictionary<string, object> ParseRoot(string json)
        {
            if (json == null) throw new ArgumentNullException(nameof(json));
            object parsed;
            try
            {
                parsed = MiniJson.Parse(json);
            }
            catch (FormatException exc)
            {
                throw new NpcImportException(exc.Message, exc);
            }
            if (!(parsed is Dictionary<string, object> root)) throw new NpcImportException("the document must be a JSON object");
            return root;
        }

        private static void CheckVersion(Dictionary<string, object> root)
        {
            if (!root.TryGetValue("schema_version", out object version) || version == null)
                throw new NpcImportException("schema_version is missing; this runtime reads schema_version \"2.0\"");
            if (!(version is string text) || text.Trim() != SupportedSchemaVersion)
                throw new NpcImportException(
                    $"unsupported schema_version {Describe(version)}; this runtime (com.npcsim.runtime) reads \"{SupportedSchemaVersion}\"");
        }

        private static string DefaultText(object raw, VariableDeclaration variable, string path)
        {
            string fail = $"{path}.default: does not match type '{NpcValues.TypeName(variable.type)}' of variable '{variable.key}'";
            switch (variable.type)
            {
                case NpcVariableType.Bool:
                    if (raw is bool flag) return flag ? "true" : "false";
                    throw new NpcImportException(fail);
                case NpcVariableType.Int:
                    if (raw is long number && number >= int.MinValue && number <= int.MaxValue)
                        return number.ToString(CultureInfo.InvariantCulture);
                    throw new NpcImportException(fail);
                case NpcVariableType.Float:
                    if (raw is long whole) return whole.ToString(CultureInfo.InvariantCulture);
                    if (raw is double real && !double.IsInfinity(real) && !double.IsNaN(real))
                        return real.ToString("R", CultureInfo.InvariantCulture);
                    throw new NpcImportException(fail);
                default:
                    if (raw is string text) return text.Trim();
                    throw new NpcImportException(fail);
            }
        }

        private static string Describe(object value)
        {
            switch (value)
            {
                case string text: return $"\"{text}\"";
                case null: return "null";
                case bool flag: return flag ? "true" : "false";
                case IFormattable formattable: return formattable.ToString(null, CultureInfo.InvariantCulture);
                default: return value.GetType().Name;
            }
        }

        private sealed class Reader
        {
            private readonly List<string> warnings;

            public Reader(List<string> warnings) => this.warnings = warnings;

            private static string Join(string path, string key) => string.IsNullOrEmpty(path) ? key : $"{path}.{key}";

            public void Unknown(Dictionary<string, object> item, string[] allowed, string path)
            {
                if (warnings == null) return;
                foreach (var key in item.Keys)
                    if (Array.IndexOf(allowed, key) < 0)
                        warnings.Add($"{Join(path, key)}: unknown field (ignored)");
            }

            public string String(Dictionary<string, object> item, string key, string path, bool required, bool allowEmpty = false)
            {
                if (!item.TryGetValue(key, out object value) || value == null)
                {
                    if (required) throw new NpcImportException($"{Join(path, key)}: required");
                    return "";
                }
                if (!(value is string text)) throw new NpcImportException($"{Join(path, key)}: must be a string");
                text = text.Trim();
                if (required && !allowEmpty && text.Length == 0) throw new NpcImportException($"{Join(path, key)}: must not be empty");
                return text;
            }

            public bool Bool(Dictionary<string, object> item, string key, string path)
            {
                if (!item.TryGetValue(key, out object value) || value == null) return false;
                if (value is bool flag) return flag;
                throw new NpcImportException($"{Join(path, key)}: must be true or false");
            }

            public List<string> Strings(Dictionary<string, object> item, string key, string path, bool required)
            {
                var result = new List<string>();
                if (!item.TryGetValue(key, out object value) || value == null)
                {
                    if (required) throw new NpcImportException($"{Join(path, key)}: required");
                    return result;
                }
                if (!(value is List<object> list)) throw new NpcImportException($"{Join(path, key)}: must be an array");
                for (int i = 0; i < list.Count; i++)
                {
                    if (!(list[i] is string text)) throw new NpcImportException($"{Join(path, key)}.{i}: must be a string");
                    result.Add(text.Trim());
                }
                return result;
            }

            public Dictionary<string, object> Object(Dictionary<string, object> item, string key, string path, bool required)
            {
                if (item.TryGetValue(key, out object value) && value is Dictionary<string, object> result) return result;
                if (value != null || required) throw new NpcImportException($"{Join(path, key)}: must be an object");
                return new Dictionary<string, object>();
            }

            public IEnumerable<(Dictionary<string, object>, string)> Objects(
                Dictionary<string, object> item, string key, string path, bool required)
            {
                if (!item.TryGetValue(key, out object value) || value == null)
                {
                    if (required) throw new NpcImportException($"{Join(path, key)}: required");
                    yield break;
                }
                if (!(value is List<object> list)) throw new NpcImportException($"{Join(path, key)}: must be an array");
                for (int i = 0; i < list.Count; i++)
                {
                    if (!(list[i] is Dictionary<string, object> element))
                        throw new NpcImportException($"{Join(path, key)}.{i}: must be an object");
                    yield return (element, $"{Join(path, key)}.{i}");
                }
            }
        }
    }
}
