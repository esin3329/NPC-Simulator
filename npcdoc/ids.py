"""Deterministic ids, loc keys, and C# / Yarn names (design-v2.md T4).

Everything here is a pure function of its input: the same input gives the same output in
every process, so a re-export keeps asset references and translation links.
"""

import copy
import hashlib
import re
from collections.abc import Collection, Iterable
from typing import Any

from npcdoc.models import ID_PATTERN, NpcDocument


MAX_ID_LENGTH = 128
_HASH_LENGTH = 8

# Members every C# type inherits. Declaring one of these names hides it (warning CS0108).
_INHERITED_CSHARP_MEMBERS = frozenset(
    {"Equals", "Finalize", "GetHashCode", "GetType", "MemberwiseClone", "ReferenceEquals", "ToString"}
)


def _digest(text: str) -> str:
    # hashlib, not hash(): hash() of a str changes between Python processes.
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:_HASH_LENGTH]


def _with_suffix(base: str, suffix: str) -> str:
    return f"{base[: MAX_ID_LENGTH - len(suffix) - 1]}_{suffix}"


def normalize_id(raw: str, fallback: str) -> str:
    """Turn any string into a valid id. Valid ids are returned unchanged. When characters had
    to be replaced or cut, a hash of the original keeps different inputs apart."""
    text = raw.strip()
    if re.fullmatch(ID_PATTERN, text):
        return text
    slug = re.sub(r"[^A-Za-z0-9_]+", "_", text).strip("_")
    return _with_suffix(slug or fallback, _digest(text))


# Windows cannot create these names, with or without an extension.
_WINDOWS_RESERVED_RE = re.compile(r"(con|prn|aux|nul|com[1-9]|lpt[1-9])", re.IGNORECASE)


def is_windows_reserved(identifier: str) -> bool:
    return _WINDOWS_RESERVED_RE.fullmatch(identifier) is not None


def shorten_id(identifier: str, max_length: int) -> str:
    """Cut an over-long id to `max_length`, keeping different ids apart with a hash."""
    if len(identifier) <= max_length:
        return identifier
    return f"{identifier[: max_length - _HASH_LENGTH - 1]}_{_digest(identifier)}"


def _next_free(prefix: str, start: int, taken: set[str]) -> str:
    number = start
    while f"{prefix}_{number}" in taken:
        number += 1
    return f"{prefix}_{number}"


def _raw_id(item: Any) -> str:
    value = item.get("id") if isinstance(item, dict) else None
    return value.strip() if isinstance(value, str) else ""


def _assign(items: list, prefix: str, reserved: set[str]) -> dict[str, str]:
    """Give every dict in `items` a valid id in place and return {raw id: new id}.

    Valid ids are kept. Identical raw ids stay identical, so that the model still reports
    them as duplicates. Ids created here never equal an existing or referenced one."""
    raw_ids = [_raw_id(item) for item in items]
    taken = {raw for raw in raw_ids if re.fullmatch(ID_PATTERN, raw)} | reserved
    mapping: dict[str, str] = {}
    for position, (item, raw) in enumerate(zip(items, raw_ids), start=1):
        if not isinstance(item, dict):
            continue
        if not raw:
            new_id = _next_free(prefix, position, taken)
        elif re.fullmatch(ID_PATTERN, raw):
            new_id = raw
        elif raw in mapping:
            new_id = mapping[raw]
        else:
            new_id = normalize_id(raw, prefix)
            if new_id in taken:
                new_id = _with_suffix(new_id, _digest(f"collision:{raw}"))
        taken.add(new_id)
        item["id"] = new_id
        if raw:
            mapping[raw] = new_id
    return mapping


def _as_list(value: Any) -> list:
    return value if isinstance(value, list) else []


def assign_ids(data: dict) -> dict:
    """Return a copy of a raw NPC document with valid node, option and ambient line ids, with
    root_node and next_node_id rewritten to match. Shape errors are left for the model."""
    result = copy.deepcopy(data)
    nodes = _as_list(result.get("nodes"))
    options = [
        option
        for node in nodes
        if isinstance(node, dict)
        for option in _as_list(node.get("options"))
        if isinstance(option, dict)
    ]
    references = [result.get("root_node"), *(option.get("next_node_id") for option in options)]
    # A broken link must stay broken, so no generated id may take the name it points at.
    reserved = {reference.strip() for reference in references if isinstance(reference, str)}
    node_ids = _assign(nodes, "node", reserved)

    def rewrite(reference: Any) -> Any:
        if not isinstance(reference, str):
            return reference
        text = reference.strip()
        if text in node_ids:
            return node_ids[text]
        if not text:
            return reference
        target = normalize_id(text, "node")
        # Normalizing a broken link must not make it hit an unrelated node.
        return _with_suffix(target, "missing") if target != text and target in node_ids.values() else target

    if "root_node" in result:
        result["root_node"] = rewrite(result["root_node"])
    for node in nodes:
        if not isinstance(node, dict):
            continue
        node_options = _as_list(node.get("options"))
        _assign(node_options, "opt", set())
        for option in node_options:
            if isinstance(option, dict) and "next_node_id" in option:
                option["next_node_id"] = rewrite(option["next_node_id"])
    _assign(_as_list(result.get("ambient_lines")), "amb", set())
    return result


# --- Localization keys -----------------------------------------------------------------


def node_loc_key(npc_id: str, node_id: str) -> str:
    return f"npc.{npc_id}.{node_id}"


def option_loc_key(npc_id: str, node_id: str, option_id: str) -> str:
    return f"{node_loc_key(npc_id, node_id)}.{option_id}"


def ambient_loc_key(npc_id: str, line_id: str) -> str:
    # A separate root, so no node and option ids can ever produce the same key.
    return f"bark.{npc_id}.{line_id}"


def assign_loc_keys(document: NpcDocument) -> NpcDocument:
    """Return a copy in which every line has a loc key. An existing key is never changed,
    whoever set it: translations are attached to it. Empty ones get the key derived from the
    ids, with _2, _3, ... if the document already uses it. Existing duplicates are left for
    the validator to report."""
    result = document.model_copy(deep=True)
    lines = []  # (line, key derived from the ids), in document order
    for node in result.nodes:
        lines.append((node, node_loc_key(result.npc_id, node.id)))
        lines.extend((option, option_loc_key(result.npc_id, node.id, option.id)) for option in node.options)
    lines.extend((line, ambient_loc_key(result.npc_id, line.id)) for line in result.ambient_lines)

    used = {line.loc_key for line, _ in lines if line.loc_key}
    for line, derived in lines:
        if line.loc_key:
            continue
        key, number = derived, 2
        while key in used:
            key = f"{derived}_{number}"
            number += 1
        used.add(key)
        line.loc_key = key
    return result


# --- C# identifiers --------------------------------------------------------------------


def csharp_base_identifier(name: str) -> str:
    """PascalCase ASCII identifier, e.g. "player.reputation" -> "PlayerReputation".

    The result starts with an uppercase letter or "_", so it can never be a C# keyword
    (all of which are lowercase)."""
    parts = re.split(r"[^A-Za-z0-9]+", name)
    identifier = "".join(part[0].upper() + part[1:] for part in parts if part)
    # C# would accept Korean letters, but the output stays ASCII. Characters that cannot be
    # kept are represented by a hash so that different names stay different.
    if any(char.isalnum() and not char.isascii() for char in name):
        identifier = f"{identifier or 'Id'}_{_digest(name)}"
    identifier = identifier or f"Id_{_digest(name)}"
    if identifier[0].isdigit():
        identifier = f"_{identifier}"
    return identifier[:MAX_ID_LENGTH]


def csharp_identifiers(names: Iterable[str], reserved: Collection[str] = ()) -> dict[str, str]:
    """Map names to unique identifiers for one C# scope.

    `reserved` holds names the scope cannot use, such as the enclosing class name. When names
    collide, each of them gets a hash of its original, so the result does not depend on the
    order of `names`."""
    unique = sorted(set(names))
    bases = {name: csharp_base_identifier(name) for name in unique}
    blocked = _INHERITED_CSHARP_MEMBERS | set(reserved)
    counts: dict[str, int] = {}
    for base in bases.values():
        counts[base] = counts.get(base, 0) + 1

    result = {
        name: base for name, base in bases.items() if counts[base] == 1 and base not in blocked
    }
    taken = set(result.values()) | blocked
    for name in unique:
        if name in result:
            continue
        candidate = _with_suffix(bases[name], _digest(name))
        while candidate in taken:
            candidate = _with_suffix(candidate, _digest(candidate))
        result[name] = candidate
        taken.add(candidate)
    return {name: result[name] for name in unique}


# --- Yarn names ------------------------------------------------------------------------


def yarn_node_titles(node_keys: Iterable[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """Map (npc_id, node_id) to Yarn node titles that are unique across a project.

    Titles use only ASCII letters, digits and "_". Because ids may contain "_", two pairs can
    join to the same text; those get a hash suffix."""
    keys = sorted(set(node_keys))
    bases = {key: f"npc_{key[0]}_{key[1]}" for key in keys}
    counts: dict[str, int] = {}
    for base in bases.values():
        counts[base] = counts.get(base, 0) + 1
    return {
        key: base if counts[base] == 1 else f"{base}_{_digest(f'{key[0]}.{key[1]}')}"
        for key, base in bases.items()
    }


_HASHED_LINE_TAG_LENGTH = 12


def _require_loc_key(loc_key: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_]+(\.[A-Za-z0-9_]+)*", loc_key):
        raise ValueError(f"'{loc_key}' is not a valid loc key")
    return loc_key


def yarn_line_tag(loc_key: str) -> str:
    """The #line tag for a loc key. A tag may not contain whitespace or "#". Whether ysc
    accepts dots in a hand-written tag still has to be checked (design-v2.md 3.2). If it
    does not, use hashed_yarn_line_tags instead."""
    return f"#line:{_require_loc_key(loc_key)}"


def hashed_yarn_line_tags(loc_keys: Iterable[str]) -> dict[str, str]:
    """Fallback tags without dots (design-v2.md 1.3.2): "#line:" plus the first 12 hex digits
    of the loc key's sha256. Returns {loc_key: tag}; the export puts this table in its
    manifest. Dots are not replaced with "_", which would merge npc.a_b.c with npc.a.b_c."""
    result: dict[str, str] = {}
    owners: dict[str, str] = {}
    for loc_key in sorted(set(loc_keys)):
        digest = hashlib.sha256(_require_loc_key(loc_key).encode("ascii")).hexdigest()
        tag = f"#line:{digest[:_HASHED_LINE_TAG_LENGTH]}"
        if tag in owners:
            # 48 bits make this practically impossible, but a shared tag would mix translations.
            raise ValueError(f"loc keys '{owners[tag]}' and '{loc_key}' share the tag {tag}")
        owners[tag] = loc_key
        result[loc_key] = tag
    return result
