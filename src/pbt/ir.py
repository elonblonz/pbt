"""The shared query plan that every frontend parses into and every backend emits from.

A query is a list of named steps (mirroring Power Query's "Applied Steps").
Each step names its input step, so the plan is a small DAG: joins can refer to
any earlier step, another query, or a source table.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# --------------------------------------------------------------------------- types
# Canonical column types and how each language spells them.
TYPES = ("text", "number", "int", "decimal", "date", "datetime", "bool")


# --------------------------------------------------------------------- expressions
class Expr:
    pass


@dataclass(frozen=True)
class Col(Expr):
    name: str


@dataclass(frozen=True)
class Lit(Expr):
    value: object
    kind: str  # number | text | bool | null | date | datetime


@dataclass(frozen=True)
class Param(Expr):
    """A model parameter (M ``StartDate``, Spark SQL ``:StartDate``, PySpark ``params["StartDate"]``)."""

    name: str


@dataclass(frozen=True)
class Parameter:
    """What the model says about a parameter: its type and current value, when pbt can read them."""

    name: str
    type: str | None = None  # one of TYPES, or None for Any and types with no equivalent
    value: "Lit | None" = None  # None when the value isn't a plain literal


@dataclass(frozen=True)
class BinOp(Expr):
    op: str  # = <> < > <= >= and or + - * / concat
    left: Expr
    right: Expr


@dataclass(frozen=True)
class Not(Expr):
    operand: Expr


@dataclass(frozen=True)
class IsNull(Expr):
    operand: Expr
    negated: bool = False


@dataclass(frozen=True)
class Call(Expr):
    """A scalar function with a canonical name (see FUNCTIONS)."""

    name: str
    args: tuple[Expr, ...]


@dataclass(frozen=True)
class Case(Expr):
    cond: Expr
    then: Expr
    else_: Expr


@dataclass(frozen=True)
class InList(Expr):
    operand: Expr
    items: tuple[Expr, ...]


@dataclass(frozen=True)
class Cast(Expr):
    operand: Expr
    type: str


# Canonical scalar functions and their arity (None = variadic).
FUNCTIONS = {
    "upper": 1, "lower": 1, "trim": 1, "length": 1,
    "left": 2, "right": 2, "substr": 3,  # substr is 1-based like SQL
    "contains": 2, "startswith": 2, "endswith": 2, "replace": 3,
    "round": 2,   # half away from zero (SQL ROUND)
    "bround": 2,  # half to even (M Number.Round default, Spark bround)
    "abs": 1, "neg": 1,
    "year": 1, "month": 1, "day": 1, "date_add": 2,
    "coalesce": None,
    "concat_ws": None,  # separator first; skips nulls (M Text.Combine)
}

# Aggregate functions used by Group.
AGGREGATES = ("sum", "avg", "min", "max", "count", "count_star", "count_distinct")


# --------------------------------------------------------------------------- steps
class Op:
    pass


@dataclass
class SourceTable(Op):
    """A table reached through the query's connection.

    ``dbo.Orders`` on a SQL Server or Fabric connection, or ``main.sales.orders``
    on a Databricks (Unity Catalog) connection, where ``catalog`` is set and
    ``kind`` is the navigation kind ("Table" or "View"). ``schema`` is None for
    tables in a Fabric lakehouse that was created without schemas.
    """

    schema: str | None
    table: str
    catalog: str | None = None
    kind: str = "Table"

    @property
    def dotted(self) -> str:
        return ".".join(p for p in (self.catalog, self.schema, self.table) if p)


    @property
    def default_step_name(self) -> str:
        """What pbt calls the step that navigates to this table."""
        if self.catalog is not None:
            return f"{self.table}_{self.kind}"
        return f"{self.schema or DEFAULT_SCHEMA}_{self.table}"


# The schema a lakehouse without schemas shows its tables under in its SQL analytics endpoint.
DEFAULT_SCHEMA = "dbo"

DATABRICKS_CONNECTORS = ("Databricks.Catalogs", "DatabricksMultiCloud.Catalogs")

# Connectors that need navigation steps before they reach a database: for each step, the keys it may use.
CONTAINER_LEVELS: dict[str, tuple[tuple[str, ...], ...]] = {
    "Sql.Databases": (("Name",),),
    "Lakehouse.Contents": (("workspaceId", "workspaceName"), ("lakehouseId", "lakehouseName")),
    "Fabric.Warehouse": (("workspaceId", "workspaceName"), ("warehouseId", "warehouseName")),
}


def connector(connection: str | None) -> str | None:
    """The function a connection calls, e.g. "Sql.Database"."""
    return connection.split("(", 1)[0].strip() if connection else None


def container_levels(connection: str | None) -> tuple[tuple[str, ...], ...]:
    return CONTAINER_LEVELS.get(connector(connection) or "", ())


def is_databricks(connection: str | None) -> bool:
    """True for a Unity Catalog connection such as Databricks.Catalogs("host", "path", [...])."""
    return connector(connection) in DATABRICKS_CONNECTORS


def is_lakehouse(connection: str | None) -> bool:
    """True for a connection made with Fabric's Lakehouse connector."""
    return connector(connection) == "Lakehouse.Contents"


@dataclass
class SourceQuery(Op):
    """Another Power Query query in the same model, referenced by name."""

    name: str


@dataclass
class SourcePrelude(Op):
    """Source steps pbt keeps as raw M (Excel/CSV/SharePoint/native queries...).

    ``bindings`` are the raw ``name = expr`` texts; the step's own name is the
    last binding's name.
    """

    bindings: list[str]


@dataclass
class Filter(Op):
    predicate: Expr


@dataclass
class AddColumn(Op):
    name: str
    expr: Expr
    type: str | None = None  # declared column type (M's `type` argument / SQL CAST)


@dataclass
class ReplaceColumns(Op):
    """Transform existing columns in place: each expr may only use Col(its column)."""

    items: list[tuple[str, Expr]]


@dataclass
class SelectColumns(Op):
    columns: list[str]


@dataclass
class RemoveColumns(Op):
    columns: list[str]


@dataclass
class ReorderColumns(Op):
    """Put columns in a new order (M ``Table.ReorderColumns``); see ``reorder``."""

    columns: list[str]


def reorder(columns: list[str], order: list[str]) -> list[str]:
    """The column order ``Table.ReorderColumns(t, order)`` returns when ``t`` has ``columns``.

    The listed columns take the places the listed columns held, in the listed
    order; columns it doesn't list stay where they are. Listing every column
    simply gives that order.
    """
    listed = [c for c in order if c in columns]
    queue = iter(listed)
    return [next(queue) if c in listed else c for c in columns]


@dataclass
class RenameColumns(Op):
    pairs: list[tuple[str, str]]


@dataclass
class ChangeTypes(Op):
    pairs: list[tuple[str, str]]  # (column, canonical type)


@dataclass
class Aggregate:
    name: str
    func: str  # one of AGGREGATES
    column: str | None  # None only for count_star


@dataclass
class Group(Op):
    keys: list[str]
    aggregates: list[Aggregate]


@dataclass
class Sort(Op):
    keys: list[tuple[str, bool]]  # (column, descending)


@dataclass
class Limit(Op):
    count: int


@dataclass
class Distinct(Op):
    pass


@dataclass
class Join(Op):
    right: str  # step name of the right-hand input
    left_keys: list[str]
    right_keys: list[str]
    kind: str  # inner | left | right | full | left_anti | right_anti
    columns: list[tuple[str, str]]  # right-hand columns to keep: (column, new name)
    merge_step: str | None = None  # M only: name of the Table.NestedJoin step
    nested_column: str | None = None  # M only: name of the temporary nested column


@dataclass
class Combine(Op):
    """Append tables (M ``Table.Combine``, SQL ``UNION ALL``).

    The step's ``input`` is the first table; ``others`` are the step names of
    the rest, in order. M matches columns by name and fills missing ones with
    null; plain SQL ``UNION ALL`` matches them by position.
    """

    others: list[str]


@dataclass
class Unpivot(Op):
    """Turn columns into attribute/value rows (M ``Table.Unpivot``, Spark ``UNPIVOT``).

    Each row becomes one row per listed column whose value isn't null: the
    other columns, then ``attribute`` (the column's name) and ``value``. Both
    languages drop nulls (Spark's default is ``EXCLUDE NULLS``) and put the two
    new columns after the ones they keep.
    """

    columns: list[str]
    attribute: str
    value: str
    # Set for M's Table.UnpivotOtherColumns: the columns it keeps. ``columns`` are
    # then the others, as pbt saw them; M works them out again at each refresh.
    keep: list[str] | None = None


def unpivot(columns: list[str], op: Unpivot) -> list[str]:
    """The columns an unpivot returns when its input has ``columns``."""
    return [c for c in columns if c not in op.columns] + [op.attribute, op.value]


@dataclass
class AddIndex(Op):
    """Number the rows in sort order (M ``Table.AddIndexColumn`` straight after
    ``Table.Sort``, SQL ``ROW_NUMBER() OVER (ORDER BY …)``).

    The step's input is always a ``Sort`` by ``order``: M numbers rows in the
    order they arrive, so the plan keeps the sort that fixes it. The first row
    gets ``start``, and each next row ``increment`` more. ``type`` is the
    declared column type; None when the M declares none.
    """

    name: str
    order: list[tuple[str, bool]]  # (column, descending), as the Sort before it
    start: int = 1
    increment: int = 1
    type: str | None = "int"


# Column types an index column may declare: the numbers are whole numbers.
INDEX_TYPES = ("int", "number", "decimal")


@dataclass
class FillDown(Op):
    """Fill nulls from the nearest value above (M ``Table.FillDown``) or below (``up``,
    ``Table.FillUp``), in sort order.

    SQL: ``LAST_VALUE(c) IGNORE NULLS OVER (ORDER BY … ROWS BETWEEN UNBOUNDED PRECEDING
    AND CURRENT ROW)``, or ``FIRST_VALUE … ROWS BETWEEN CURRENT ROW AND UNBOUNDED
    FOLLOWING`` going up. M fills in the order rows arrive, so the step's input is
    always one whose order is ``order`` (see ``row_order``): a ``Sort`` by it, or an
    index or fill step straight after one.
    """

    columns: list[str]
    order: list[tuple[str, bool]]  # (column, descending), as the Sort before it
    up: bool = False


@dataclass
class DistinctBy(Op):
    """Keep the first row of each group of rows that share ``columns``, in sort order
    (M ``Table.Distinct(t, {"a", "b"})`` after a sort, SQL ``QUALIFY ROW_NUMBER() OVER
    (PARTITION BY a, b ORDER BY …) = 1``).

    M keeps the first row in the order rows arrive, so the step's input is always one
    whose order is ``order`` (see ``row_order``). Power Query may skip a sort it thinks
    Table.Distinct doesn't need, so the M pbt writes buffers the sorted rows first:
    ``Table.Distinct(Table.Buffer(#"Sorted Rows"), {"a", "b"})``.
    """

    columns: list[str]
    order: list[tuple[str, bool]]  # (column, descending), as the Sort before it


def row_order(q: "Query", step_name: str) -> list[tuple[str, bool]] | None:
    """The sort order step ``step_name``'s rows are in, when a step pbt can order by in SQL fixes it.

    That's a Sort, or an index, fill or remove-duplicates step whose own input is in
    that order: they keep the rows they return where they were. A fill that changed a
    sort column doesn't count, as ordering by that column in SQL would then see the
    filled values. None for anything else.
    """
    op = q.step(step_name).op
    if isinstance(op, Sort):
        return list(op.keys)
    if isinstance(op, (AddIndex, DistinctBy)):
        return list(op.order)
    if isinstance(op, FillDown) and not any(c in op.columns for c, _ in op.order):
        return list(op.order)
    return None


def params_in(x: object, found: list[str] | None = None) -> list[str]:
    """The parameters an expression or step reads, in order of first use."""
    found = [] if found is None else found
    if isinstance(x, Param):
        if x.name not in found:
            found.append(x.name)
    elif isinstance(x, (Expr, Op)):
        for v in vars(x).values():
            params_in(v, found)
    elif isinstance(x, (list, tuple)):
        for v in x:
            params_in(v, found)
    return found


@dataclass
class Step:
    name: str
    op: Op
    input: str | None = None  # name of the input step (None for sources)


SOURCE_OPS = (SourceTable, SourceQuery, SourcePrelude)


# --------------------------------------------------------------------- diagnostics
@dataclass
class Flag:
    """A step pbt could not translate."""

    step: str
    reason: str

    def __str__(self) -> str:
        return f"{self.step}: {self.reason}"


@dataclass
class RawTail:
    """Steps from the first untranslatable one onwards, kept verbatim as M."""

    after: str  # the translated step the tail continues from
    bindings: list[str]  # raw `name = expr` texts
    body: str  # raw text after `in`


@dataclass
class Query:
    name: str = "Query"
    steps: list[Step] = field(default_factory=list)
    output: str | None = None
    connection: str | None = None  # raw M, e.g. Sql.Database("srv", "db")
    tail: RawTail | None = None
    flags: list[Flag] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # Names the raw tail uses that aren't plan steps, or that the SQL wouldn't keep:
    # step name -> what it stands for (see "Step references" below).
    tail_names: dict[str, str] = field(default_factory=dict)
    # The model parameters the plan's expressions read, by name, with what pbt knows of each.
    parameters: dict[str, Parameter] = field(default_factory=dict)

    def step(self, name: str) -> Step:
        for s in self.steps:
            if s.name == name:
                return s
        raise KeyError(name)

    def has_step(self, name: str) -> bool:
        return any(s.name == name for s in self.steps)

    def used_parameters(self) -> list[Parameter]:
        """The parameters the plan's steps read, with what pbt knows of each, in order of first use."""
        found: list[str] = []
        for s in self.steps:
            params_in(s.op, found)
        return [self.parameters.get(n) or Parameter(n) for n in found]

    @property
    def status(self) -> str:
        """full | partial | failed"""
        if not self.flags:
            return "full"
        translated = [s for s in self.steps if not isinstance(s.op, SOURCE_OPS)]
        return "partial" if translated else "failed"


# ----------------------------------------------------------------- step references
# What a name in Query.tail_names stands for, written as "<kind> <target>":
#   connection 1         the connector call; 2, 3... the navigation steps after it
#   catalog main         a Databricks catalog step
#   schema main.sales    a schema step (Databricks, or "schema gold" in a lakehouse)
#   table dbo.Orders     a source table
#   query Customers      another query in the model
#   merge Expanded x     the Table.NestedJoin step behind a join step
#   step Filtered Rows   another name for a translated step (e.g. a dropped Table.Buffer)
def dotted(*parts: str | None) -> str:
    """Join name parts with dots, quoting any part that isn't a plain word."""
    return ".".join(p if re.fullmatch(r"\w+", p) else "`" + p.replace("`", "``") + "`" for p in parts if p)


def split_dotted(text: str) -> list[str]:
    """The inverse of ``dotted``."""
    return [p[1:-1].replace("``", "`") if p.startswith("`") else p
            for p in re.findall(r"`(?:[^`]|``)*`|[^.`]+", text)]


def table_ref(t: SourceTable) -> str:
    return "table " + dotted(t.catalog, t.schema or DEFAULT_SCHEMA, t.table)


class Unsupported(Exception):
    """Raised by frontends when a construct has no translation."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def unique_name(base: str, taken: set[str]) -> str:
    """Power Query style de-duplication: 'Filtered Rows', 'Filtered Rows1', ..."""
    if base not in taken:
        return base
    i = 1
    while f"{base}{i}" in taken:
        i += 1
    return f"{base}{i}"
