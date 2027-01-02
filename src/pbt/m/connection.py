"""Connection expressions: splitting them into steps and fitting them on one line.

A connection such as Fabric's ``Lakehouse.Contents`` needs a few navigation
steps (workspace, then lakehouse) before it reaches any tables. pbt stores the
whole path as one M expression::

    Lakehouse.Contents([]){[workspaceId = "..."]}[Data]{[lakehouseId = "..."]}[Data]
"""

from __future__ import annotations

from . import ast as m
from .parser import MParseError, Parser, parse


def split_connection(connection: str) -> tuple[str, list[m.RecordExpr]]:
    """Split a stored connection into the connector call and its navigation keys, in order."""
    node = parse(connection)
    keys: list[m.RecordExpr] = []
    while (isinstance(node, m.FieldAccess) and node.name == "Data"
           and isinstance(node.target, m.ItemAccess) and isinstance(node.target.key, m.RecordExpr)):
        keys.insert(0, node.target.key)
        node = node.target.target
    return node.raw, keys


def binding_names(bindings: list[str]) -> list[str]:
    """The step names defined by raw ``name = expr`` texts."""
    if not bindings:
        return []
    try:
        tree = parse("let " + ",\n".join(bindings) + "\nin 0")
    except MParseError:
        return []
    return [b.name for b in tree.bindings] if isinstance(tree, m.Let) else []


def one_line(src: str) -> str:
    """The same M on a single line: line breaks between tokens go, comments too."""
    if "\n" not in src and "\r" not in src and "//" not in src:
        return src.strip()
    p = Parser(src)
    out = ""
    end = 0
    try:
        while True:
            tok = p.next()
            gap = src[end:tok.start]
            if tok.kind == "eof":
                return out
            text = src[tok.start:tok.end]
            if tok.kind in ("text", "qident"):
                # A text value may span lines; M's own escapes say the same thing on one line.
                text = text.replace("\r\n", "#(cr,lf)").replace("\n", "#(lf)").replace("\r", "#(cr)")
            if gap.strip() or "\n" in gap or "\r" in gap:
                gap = "" if not out or out[-1] in "([{" or text in (")", "]", "}", ",") else " "
            out += gap + text
            end = tok.end
    except MParseError:
        return " ".join(line.strip() for line in src.splitlines() if line.strip())
