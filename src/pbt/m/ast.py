"""Syntax tree for the subset of the Power Query M language that pbt understands.

Every node keeps the slice of source text it came from (``raw``), so steps pbt
cannot translate can be carried through untouched.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Node:
    raw: str = field(default="", repr=False, compare=False, kw_only=True)


@dataclass
class Ident(Node):
    name: str


@dataclass
class Literal(Node):
    value: object
    kind: str  # "number" | "text" | "bool" | "null"


@dataclass
class ListExpr(Node):
    items: list[Node]


@dataclass
class RecordExpr(Node):
    fields: list[tuple[str, Node]]


@dataclass
class FieldAccess(Node):
    """``target[name]``; target is None for the implicit ``_`` inside ``each``."""

    target: Node | None
    name: str
    optional: bool = False


@dataclass
class Projection(Node):
    """``target[[a], [b]]``."""

    target: Node | None
    names: list[str]


@dataclass
class ItemAccess(Node):
    """``target{key}``."""

    target: Node
    key: Node
    optional: bool = False


@dataclass
class Invoke(Node):
    func: Node
    args: list[Node]


@dataclass
class Each(Node):
    body: Node


@dataclass
class Func(Node):
    params: list[str]
    body: Node


@dataclass
class BinOp(Node):
    op: str
    left: Node
    right: Node


@dataclass
class Unary(Node):
    op: str
    operand: Node


@dataclass
class If(Node):
    cond: Node
    then: Node
    else_: Node


@dataclass
class TypeExpr(Node):
    """``type number`` etc. ``name`` is the normalised primitive type name."""

    name: str
    nullable: bool = False


@dataclass
class Binding:
    name: str
    expr: Node
    raw: str  # source text of the whole ``name = expr`` binding


@dataclass
class Let(Node):
    bindings: list[Binding]
    body: Node


@dataclass
class Opaque(Node):
    """A construct pbt parses past but does not model (try/otherwise, error, meta...)."""

    kind: str
