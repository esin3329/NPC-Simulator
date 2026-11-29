using System;
using System.Collections.Generic;
using System.Globalization;
using System.Text;

namespace NpcSim.Json
{
    /// <summary>
    /// A small strict JSON reader. JsonUtility cannot read values whose type varies
    /// (a variable default is a number, a bool or a string) or tell a missing field from an
    /// empty one, so the importer reads documents with this instead.
    /// Objects become <see cref="Dictionary{TKey,TValue}"/>, arrays <see cref="List{T}"/>,
    /// integers without a fraction or exponent <see cref="long"/>, other numbers
    /// <see cref="double"/>.
    /// </summary>
    internal static class MiniJson
    {
        public static object Parse(string text)
        {
            if (text == null) throw new ArgumentNullException(nameof(text));
            var reader = new Reader(text);
            reader.SkipWhitespace();
            var value = reader.ReadValue(0);
            reader.SkipWhitespace();
            if (!reader.AtEnd) throw reader.Error("unexpected text after the JSON value");
            return value;
        }

        private sealed class Reader
        {
            private const int MaxDepth = 64;
            private readonly string text;
            private int position;

            public Reader(string text)
            {
                this.text = text;
                // A UTF-8 byte order mark may survive File.ReadAllText on some paths.
                if (text.Length > 0 && text[0] == '﻿') position = 1;
            }

            public bool AtEnd => position >= text.Length;

            public FormatException Error(string message)
            {
                int line = 1, column = 1;
                for (int i = 0; i < position && i < text.Length; i++)
                {
                    if (text[i] == '\n') { line++; column = 1; }
                    else column++;
                }
                return new FormatException($"invalid JSON at line {line}, column {column}: {message}");
            }

            public void SkipWhitespace()
            {
                while (position < text.Length)
                {
                    char c = text[position];
                    if (c == ' ' || c == '\t' || c == '\n' || c == '\r') position++;
                    else break;
                }
            }

            public object ReadValue(int depth)
            {
                if (depth > MaxDepth) throw Error("nested too deeply");
                if (AtEnd) throw Error("unexpected end of input");
                char c = text[position];
                switch (c)
                {
                    case '{': return ReadObject(depth);
                    case '[': return ReadArray(depth);
                    case '"': return ReadString();
                    case 't': ReadLiteral("true"); return true;
                    case 'f': ReadLiteral("false"); return false;
                    case 'n': ReadLiteral("null"); return null;
                    default:
                        if (c == '-' || (c >= '0' && c <= '9')) return ReadNumber();
                        throw Error($"unexpected character '{c}'");
                }
            }

            private void ReadLiteral(string literal)
            {
                if (string.CompareOrdinal(text, position, literal, 0, literal.Length) != 0)
                    throw Error($"expected '{literal}'");
                position += literal.Length;
            }

            private Dictionary<string, object> ReadObject(int depth)
            {
                var result = new Dictionary<string, object>(StringComparer.Ordinal);
                position++; // {
                SkipWhitespace();
                if (!AtEnd && text[position] == '}') { position++; return result; }
                while (true)
                {
                    SkipWhitespace();
                    if (AtEnd || text[position] != '"') throw Error("expected a property name");
                    string key = ReadString();
                    SkipWhitespace();
                    if (AtEnd || text[position] != ':') throw Error("expected ':'");
                    position++;
                    SkipWhitespace();
                    result[key] = ReadValue(depth + 1); // the last duplicate wins, as in Python
                    SkipWhitespace();
                    if (AtEnd) throw Error("unexpected end of input in an object");
                    char c = text[position++];
                    if (c == '}') return result;
                    if (c != ',') { position--; throw Error("expected ',' or '}'"); }
                }
            }

            private List<object> ReadArray(int depth)
            {
                var result = new List<object>();
                position++; // [
                SkipWhitespace();
                if (!AtEnd && text[position] == ']') { position++; return result; }
                while (true)
                {
                    SkipWhitespace();
                    result.Add(ReadValue(depth + 1));
                    SkipWhitespace();
                    if (AtEnd) throw Error("unexpected end of input in an array");
                    char c = text[position++];
                    if (c == ']') return result;
                    if (c != ',') { position--; throw Error("expected ',' or ']'"); }
                }
            }

            private string ReadString()
            {
                position++; // opening quote
                var builder = new StringBuilder();
                while (true)
                {
                    if (AtEnd) throw Error("unterminated string");
                    char c = text[position++];
                    if (c == '"') return builder.ToString();
                    if (c < ' ') { position--; throw Error("control character in a string"); }
                    if (c != '\\') { builder.Append(c); continue; }
                    if (AtEnd) throw Error("unterminated escape");
                    char escape = text[position++];
                    switch (escape)
                    {
                        case '"': builder.Append('"'); break;
                        case '\\': builder.Append('\\'); break;
                        case '/': builder.Append('/'); break;
                        case 'b': builder.Append('\b'); break;
                        case 'f': builder.Append('\f'); break;
                        case 'n': builder.Append('\n'); break;
                        case 'r': builder.Append('\r'); break;
                        case 't': builder.Append('\t'); break;
                        case 'u':
                            if (position + 4 > text.Length) throw Error("short \\u escape");
                            if (!int.TryParse(text.Substring(position, 4), NumberStyles.AllowHexSpecifier,
                                    CultureInfo.InvariantCulture, out int code))
                                throw Error("invalid \\u escape");
                            builder.Append((char)code);
                            position += 4;
                            break;
                        default:
                            position--;
                            throw Error($"invalid escape '\\{escape}'");
                    }
                }
            }

            private object ReadNumber()
            {
                int start = position;
                bool isInteger = true;
                if (text[position] == '-') position++;
                if (AtEnd) throw Error("invalid number");
                if (text[position] == '0') position++;
                else if (text[position] >= '1' && text[position] <= '9')
                    while (!AtEnd && text[position] >= '0' && text[position] <= '9') position++;
                else throw Error("invalid number");

                if (!AtEnd && text[position] == '.')
                {
                    isInteger = false;
                    position++;
                    int digits = position;
                    while (!AtEnd && text[position] >= '0' && text[position] <= '9') position++;
                    if (position == digits) throw Error("expected digits after '.'");
                }
                if (!AtEnd && (text[position] == 'e' || text[position] == 'E'))
                {
                    isInteger = false;
                    position++;
                    if (!AtEnd && (text[position] == '+' || text[position] == '-')) position++;
                    int digits = position;
                    while (!AtEnd && text[position] >= '0' && text[position] <= '9') position++;
                    if (position == digits) throw Error("expected digits in the exponent");
                }

                string literal = text.Substring(start, position - start);
                if (isInteger && long.TryParse(literal, NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out long integer))
                    return integer;
                if (double.TryParse(literal, NumberStyles.Float, CultureInfo.InvariantCulture, out double number))
                    return number;
                throw Error("invalid number");
            }
        }
    }
}
