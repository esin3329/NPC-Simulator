"""Structure of the dialogue graph: links, reachability, cycles and depth.

Ported from schemas.NpcBlueprint.validate_semantics, but every problem is reported instead of
stopping at the first one. Cycles are forbidden in phase 1 (design-v2.md 2.4).
"""

from typing import NamedTuple

from npcdoc.models import Node, NpcDocument


class Finding(NamedTuple):
    severity: str  # "critical", "major" or "minor"
    code: str
    location: str
    message: str


def _targets(nodes: dict[str, Node], node_id: str):
    return (option.next_node_id for option in nodes[node_id].options if option.next_node_id in nodes)


def reachable_ids(nodes: dict[str, Node], root: str) -> set[str]:
    reachable: set[str] = set()
    pending = [root] if root in nodes else []
    while pending:
        node_id = pending.pop()
        if node_id not in reachable:
            reachable.add(node_id)
            pending.extend(_targets(nodes, node_id))
    return reachable


def topological_order(nodes: dict[str, Node]) -> list[str]:
    """Kahn's algorithm. Nodes on a cycle, or reachable only through one, are left out."""
    indegree = dict.fromkeys(nodes, 0)
    for node_id in nodes:
        for target in _targets(nodes, node_id):
            indegree[target] += 1
    ready = [node_id for node_id, degree in indegree.items() if degree == 0]
    order = []
    while ready:
        node_id = ready.pop()
        order.append(node_id)
        for target in _targets(nodes, node_id):
            indegree[target] -= 1
            if indegree[target] == 0:
                ready.append(target)
    return order


def find_cycle(nodes: dict[str, Node]) -> list[str] | None:
    """One cycle as a path that starts and ends with the same node, or None."""
    done: set[str] = set()
    for start in nodes:
        if start in done:
            continue
        # Iterative depth-first search: 500 chained nodes would strain the recursion limit.
        path = [start]
        on_path = {start}
        stack = [_targets(nodes, start)]
        while stack:
            target = next(stack[-1], None)
            if target is None:
                stack.pop()
                finished = path.pop()
                on_path.remove(finished)
                done.add(finished)
            elif target in on_path:
                return path[path.index(target):] + [target]
            elif target not in done:
                path.append(target)
                on_path.add(target)
                stack.append(_targets(nodes, target))
    return None


def longest_depth(nodes: dict[str, Node], root: str) -> int:
    """Nodes on the longest path from root (root counts as 1). Requires an acyclic graph."""
    depth = {root: 1}
    for node_id in topological_order(nodes):
        if node_id not in depth:
            continue
        for target in _targets(nodes, node_id):
            depth[target] = max(depth.get(target, 0), depth[node_id] + 1)
    return max(depth.values())


def check_graph(document: NpcDocument, max_depth: int | None = None) -> list[Finding]:
    nodes = document.node_map()
    root = document.root_node
    findings = []
    if root not in nodes:
        findings.append(Finding("critical", "missing_root", "root_node", f"root node '{root}' does not exist"))

    for node in document.nodes:
        for option in node.options:
            if option.next_node_id not in nodes:
                findings.append(
                    Finding(
                        "critical",
                        "broken_link",
                        f"nodes.{node.id}.options.{option.id}.next_node_id",
                        f"points to missing node '{option.next_node_id}'",
                    )
                )

    if root in nodes:
        reachable = reachable_ids(nodes, root)
        findings.extend(
            Finding("critical", "unreachable_node", f"nodes.{node_id}", "cannot be reached from the root node")
            for node_id in nodes
            if node_id not in reachable
        )

    cycle = find_cycle(nodes)
    if cycle:
        findings.append(
            Finding("critical", "cycle", f"nodes.{cycle[0]}", f"dialogue must not loop: {' -> '.join(cycle)}")
        )
    elif root in nodes and max_depth is not None:
        depth = longest_depth(nodes, root)
        if depth > max_depth:
            findings.append(
                Finding("critical", "depth_exceeded", "nodes", f"depth {depth} exceeds the maximum of {max_depth}")
            )
    return findings
