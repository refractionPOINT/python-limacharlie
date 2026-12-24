"""Render a compiled plan as a graph model or Mermaid, offline.

The model is the same one the console canvas draws: one node per step with
its kind, scope and source location, a plain edge to the step that comes
next, edges labelled ``then``/``else`` for branches, ``denied``, ``timed_out`` and ``error`` for the handlers of a ``try``, and one
container per ``map`` or ``spawn`` scope. Mermaid output (``flowchart TD``) renders in GitHub PRs.
"""

from __future__ import annotations

from typing import Any, Mapping

from .contract import sha256

# Mermaid shapes by node kind: (open, close).
_SHAPES = {
    "branch": ("{", "}"),
    "python": ("[[", "]]"),
    "read": ("[/", "/]"),
    "ask": ("[/", "/]"),
    "signal": ("[\\", "\\]"),
    "collect": ("[\\", "\\]"),
    "sleep": ("([", "])"),
    "sleep_until": ("([", "])"),
    "reference": ("[\\", "\\]"),
    "claim": ("[\\", "\\]"),
    "table_read": ("[(", ")]"),
    "table_write": ("[(", ")]"),
    "intent": ("{{", "}}"),
    "approval": ("{{", "}}"),
    "effect": ("{{", "}}"),
    "restore": ("{{", "}}"),
    "on_cancel": ("{{", "}}"),
    "subflow": ("[[", "]]"),
    "map": ("[", "]"),
    "spawn": ("[", "]"),
    "join": ("[", "]"),
    "return": ("((", "))"),
    "value": ("(", ")"),
    "pick": ("(", ")"),
    "caught": ("(", ")"),
    "raise": ("((", "))"),
}


def _literal(value: Any) -> Any:
    if isinstance(value, Mapping) and "literal" in value:
        return value["literal"]
    return None


def _use(node: Mapping[str, Any]) -> str:
    """What a step does, in the word of the flow: in a plan a ``w.ask`` is a read with the one argument ``data``"""
    args = node.get("with", {}).get("args", {}).get("args", [])
    return "ask" if node["use"] == "read" and len(args) == 2 and _literal(args[0]) == "data" else node["use"]


def _detail(node: Mapping[str, Any]) -> str:
    use = _use(node)
    w = node.get("with", {})
    if use == "python":
        return f"activity {node.get('activity', '')}"
    if use == "read" and "every_s" in w:
        return f"poll {_literal(w.get('alias'))} every {_literal(w['every_s'])}s"
    if use in ("read", "ask", "subflow"):
        name = _literal(w.get("alias")) or _literal(w.get("child"))
        return f"{use} {name}" if name else use
    if use == "signal":
        return f"signal {_literal(w.get('name')) or ''}".strip()
    if use == "collect":
        return f"collect ≤{_literal(w.get('max_items'))}"
    if use == "sleep" and _literal(w.get("seconds")) is not None:
        return f"sleep {_literal(w['seconds'])}s"
    if use == "reference":
        return f"reference {_literal(w.get('kind')) or ''}".strip()
    if use in ("table_read", "table_write"):
        tables = set()
        operand = w.get("keys") or w.get("ops")
        items = operand.get("args", []) if isinstance(operand, Mapping) else []
        for item in items:
            args = item.get("args", []) if isinstance(item, Mapping) else []
            for i in range(0, len(args) - 1, 2):
                if _literal(args[i]) == "table" and _literal(args[i + 1]) is not None:
                    tables.add(str(_literal(args[i + 1])))
        return f"{use} {', '.join(sorted(tables))}".strip()
    if use == "intent":
        return f"intent {_literal(w.get('operation')) or ''}".strip()
    if use == "map":
        return f"map ×{_literal(w.get('concurrency'))}"
    return use


def _lines(files: Mapping[str, bytes] | None, span: Mapping[str, Any] | None) -> str | None:
    if not span or not files or span["path"] not in files:
        return None
    data = files[span["path"]]
    if sha256(data) != span.get("file_sha256"):
        return None
    line = data.count(b"\n", 0, span["start_byte"]) + 1
    return f"{span['path']}:{line}"


def model(plan: Mapping[str, Any], source_map: Mapping[str, Any] | None = None,
          files: Mapping[str, bytes] | None = None) -> dict[str, Any]:
    """Build ``{entry, nodes, edges, scopes}`` from a plan and optional source map"""
    locations = {(loc["step_id"], tuple(loc["scope"])): loc for loc in (source_map or {}).get("nodes", [])}
    nodes = []
    edges = []
    scopes: dict[str, dict[str, Any]] = {}
    first: dict[tuple, str] = {}
    for n in plan["nodes"]:
        scope = tuple(n.get("scope", []))
        first.setdefault(scope, n["id"])
        entry = {
            "id": n["id"],
            "use": _use(n),
            "scope": list(scope),
            "label": _detail(n),
        }
        location = locations.get((n["id"], scope), {})
        if "description" in location:
            entry["description"] = location["description"]
        source = _lines(files, location.get("span"))
        if source:
            entry["source"] = source
        if "retry" in n:
            entry["retry"] = n["retry"]
        nodes.append(entry)
        for label, target in sorted(n.get("next", {}).items()):
            edges.append({"from": n["id"], "to": target, "label": "" if label == "next" else label})
        if n["use"] in ("map", "spawn"):
            scopes[n["id"]] = {"owner": n["id"], "scope": [*scope, n["id"]]}
    # A step without an edge of its own goes on to the next one of its scope, in the order of the plan.
    for n, following in _following(plan["nodes"]):
        edges.append({"from": n["id"], "to": following["id"], "label": ""})
    for owner, info in scopes.items():
        child = first.get(tuple(info["scope"]))
        if child:
            edges.append({"from": owner, "to": child, "label": "each" if any(
                x["id"] == owner and x["use"] == "map" for x in nodes) else "spawn"})
    return {"entry": plan["entry"], "nodes": nodes, "edges": edges, "scopes": list(scopes.values())}


def _following(nodes: list[dict[str, Any]]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Each step that goes on to the step after it, with that step"""
    after: dict[tuple, dict[str, Any]] = {}
    out = []
    for n in reversed(nodes):
        scope = tuple(n.get("scope", []))
        if scope in after and n["use"] not in ("return", "raise", "branch") and "next" not in n.get("next", {}):
            out.append((n, after[scope]))
        after[scope] = n
    return out[::-1]


def _escape(text: str) -> str:
    return text.replace('"', "#quot;")


def mermaid(graph: Mapping[str, Any]) -> str:
    """Render a graph model as a Mermaid ``flowchart TD``"""
    ids = {n["id"]: f"n{i}" for i, n in enumerate(graph["nodes"])}
    by_scope: dict[tuple, list] = {}
    for n in graph["nodes"]:
        by_scope.setdefault(tuple(n["scope"]), []).append(n)
    out = ["flowchart TD", "  start((start))"]

    def emit(scope: tuple, indent: str):
        for n in by_scope.get(scope, []):
            open_, close = _SHAPES.get(n["use"], ("[", "]"))
            label = f"{n['id']}<br/>{n['label']}"
            if n.get("source"):
                label += f"<br/><i>{n['source']}</i>"
            out.append(f'{indent}{ids[n["id"]]}{open_}"{_escape(label)}"{close}')
            child = (*scope, n["id"])
            if child in by_scope:
                out.append(f'{indent}subgraph s_{ids[n["id"]]}["{_escape(n["id"])} scope"]')
                emit(child, indent + "  ")
                out.append(f"{indent}end")

    emit((), "  ")
    out.append(f"  start --> {ids[graph['entry']]}")
    for e in graph["edges"]:
        if e["to"] not in ids:
            continue
        arrow = f"-- {e['label']} -->" if e["label"] else "-->"
        out.append(f"  {ids[e['from']]} {arrow} {ids[e['to']]}")
    return "\n".join(out) + "\n"
