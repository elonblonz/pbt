"""Shared plan -> Power Query M, written the way Power Query's own UI writes it."""

from __future__ import annotations

import datetime as dt
import re

from .. import ir
from ..m import ast
from ..m.connection import split_connection
from ..m.parser import MParseError

M_KEYWORDS = {
    "and", "as", "each", "else", "error", "false", "if", "in", "is", "let", "meta", "not",
    "null", "or", "otherwise", "section", "shared", "then", "true", "try", "type",
}
_SIMPLE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
_FIELD_SAFE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_ .]*[A-Za-z0-9_.]$|^[A-Za-z0-9_]$")

M_TYPES = {
    "text": "type text", "number": "type number", "int": "Int64.Type", "decimal": "Currency.Type",
    "date": "type date", "datetime": "type datetime", "bool": "type logical",
}
M_CASTS = {
    "text": "Text.From", "number": "Number.From", "int": "Int64.From", "decimal": "Currency.From",
    "date": "Date.From", "datetime": "DateTime.From", "bool": "Logical.From",
}
SIMPLE_FUNCS = {
    "upper": "Text.Upper", "lower": "Text.Lower", "trim": "Text.Trim", "length": "Text.Length",
    "left": "Text.Start", "right": "Text.End", "contains": "Text.Contains",
    "startswith": "Text.StartsWith", "endswith": "Text.EndsWith", "replace": "Text.Replace",
    "abs": "Number.Abs", "year": "Date.Year", "month": "Date.Month", "day": "Date.Day",
    "date_add": "Date.AddDays",
}
JOIN_KINDS = {
    "inner": "JoinKind.Inner", "left": "JoinKind.LeftOuter", "right": "JoinKind.RightOuter",
    "full": "JoinKind.FullOuter", "left_anti": "JoinKind.LeftAnti", "right_anti": "JoinKind.RightAnti",
}


def m_text(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def m_ident(name: str) -> str:
    """A step or query name: bare when possible, otherwise #"quoted"."""
    if _SIMPLE.match(name) and name not in M_KEYWORDS:
        return name
    return "#" + m_text(name)


def m_field(name: str) -> str:
    """A field name inside [...], e.g. [Order Date] or [#"a,b"]."""
    if _FIELD_SAFE.match(name) and name not in M_KEYWORDS:
        return f"[{name}]"
    return f"[#{m_text(name)}]"


def m_let(bindings: list[str], body: str) -> str:
    inner = ",\n".join("    " + b for b in bindings)
    return f"let\n{inner}\nin\n    {body}"


def m_list(items: list[str]) -> str:
    return "{" + ", ".join(items) + "}"


def literal(lit: ir.Lit) -> str:
    if lit.kind == "null":
        return "null"
    if lit.kind == "bool":
        return "true" if lit.value else "false"
    if lit.kind == "number":
        return repr(lit.value) if isinstance(lit.value, float) else str(lit.value)
    if lit.kind == "date":
        d = dt.date.fromisoformat(str(lit.value))
        return f"#date({d.year}, {d.month}, {d.day})"
    if lit.kind == "datetime":
        d = dt.datetime.fromisoformat(str(lit.value))
        sec = d.second + d.microsecond / 1e6
        sec_text = str(int(sec)) if sec == int(sec) else repr(sec)
        return f"#datetime({d.year}, {d.month}, {d.day}, {d.hour}, {d.minute}, {sec_text})"
    return m_text(str(lit.value))


PRECEDENCE = {"??": 0, "or": 1, "and": 2, "=": 3, "<>": 3, "<": 4, ">": 4, "<=": 4, ">=": 4,
              "concat": 5, "+": 5, "-": 5, "*": 6, "/": 6}
M_OPS = {"concat": "&"}


class ExprWriter:
    """Writes expressions for `each` (row) or column-transform (value) contexts."""

    def __init__(self, value_column: str | None = None):
        self.value_column = value_column

    def write(self, e: ir.Expr, parent: int = -1) -> str:
        if isinstance(e, ir.Col):
            if self.value_column is not None:
                if e.name != self.value_column:
                    raise ir.Unsupported(f"a column transformation of '{self.value_column}' can't read '{e.name}'")
                return "_"
            return m_field(e.name)
        if isinstance(e, ir.Lit):
            return literal(e)
        if isinstance(e, ir.BinOp):
            p = PRECEDENCE[e.op]
            right_p = p + 1 if e.op in ("-", "/", "=", "<>", "<", ">", "<=", ">=") else p
            text = f"{self.write(e.left, p)} {M_OPS.get(e.op, e.op)} {self.write(e.right, right_p)}"
            return f"({text})" if p < parent else text
        if isinstance(e, ir.Not):
            return f"not {self.write(e.operand, 7)}"
        if isinstance(e, ir.IsNull):
            text = f"{self.write(e.operand, 4)} {'<>' if e.negated else '='} null"
            return f"({text})" if 3 < parent else text
        if isinstance(e, ir.Cast):
            return f"{M_CASTS[e.type]}({self.write(e.operand)})"
        if isinstance(e, ir.Case):
            text = f"if {self.write(e.cond)} then {self.write(e.then)} else {self.write(e.else_)}"
            return f"({text})" if parent >= 0 else text
        if isinstance(e, ir.InList):
            return f"List.Contains({m_list([self.write(x) for x in e.items])}, {self.write(e.operand)})"
        if isinstance(e, ir.Call):
            return self.call(e, parent)
        raise TypeError(f"unknown expression {e!r}")

    def call(self, e: ir.Call, parent: int) -> str:
        args = [self.write(a) for a in e.args]
        if e.name in SIMPLE_FUNCS:
            return f"{SIMPLE_FUNCS[e.name]}({', '.join(args)})"
        if e.name == "substr":
            start = e.args[1]
            zero = literal(ir.Lit(start.value - 1, "number")) if isinstance(start, ir.Lit) and start.kind == "number" \
                else f"{self.write(start, 5)} - 1"
            return f"Text.Middle({args[0]}, {zero}, {args[2]})"
        if e.name == "round":
            return f"Number.Round({args[0]}, {args[1]}, RoundingMode.AwayFromZero)"
        if e.name == "bround":
            return f"Number.Round({args[0]}, {args[1]})"
        if e.name == "neg":
            return f"-{self.write(e.args[0], 7)}"
        if e.name == "coalesce":
            text = " ?? ".join(self.write(a, 1) for a in e.args)
            return f"({text})" if parent >= 0 else text
        if e.name == "concat_ws":
            return f"Text.Combine({m_list(args[1:])}, {args[0]})"
        raise ir.Unsupported(f"function {e.name} has no M translation yet")


def _group_entry(a: ir.Aggregate) -> str:
    col = m_field(a.column) if a.column else ""
    body, typ = {
        "sum": (f"List.Sum({col})", "type nullable number"),
        "avg": (f"List.Average({col})", "type nullable number"),
        "min": (f"List.Min({col})", None),
        "max": (f"List.Max({col})", None),
        "count": (f"List.NonNullCount({col})", "Int64.Type"),
        "count_star": ("Table.RowCount(_)", "Int64.Type"),
        "count_distinct": (f"List.NonNullCount(List.Distinct({col}))", "Int64.Type"),
    }[a.func]
    parts = [m_text(a.name), f"each {body}"] + ([typ] if typ else [])
    return "{" + ", ".join(parts) + "}"


def _transform_entry(col: str, e: ir.Expr) -> str:
    # Text.Upper rather than each Text.Upper(_) when it's a plain one-argument call.
    if isinstance(e, ir.Call) and e.name in SIMPLE_FUNCS and len(e.args) == 1 and e.args[0] == ir.Col(col):
        fn = SIMPLE_FUNCS[e.name]
        typ = ", type text" if fn.startswith("Text.") and e.name != "length" else ""
        return "{" + f"{m_text(col)}, {fn}{typ}" + "}"
    return "{" + f"{m_text(col)}, each {ExprWriter(col).write(e)}" + "}"


class _Emitter:
    def __init__(self, q: ir.Query):
        self.q = q
        self.lines: list[str] = []
        self.taken = {s.name for s in q.steps}
        self.nav_steps: dict[tuple, str] = {}  # (catalog,) / (catalog, schema) / (None, schema) -> step

    def bind(self, name: str, text: str) -> None:
        self.lines.append(f"{m_ident(name)} = {text}")

    def emit(self) -> str:
        q = self.q
        conn_name = None
        if any(isinstance(s.op, ir.SourceTable) for s in q.steps):
            if not q.connection:
                tables = [s.op for s in q.steps if isinstance(s.op, ir.SourceTable)]
                t = tables[0]
                raise ValueError(
                    f"the query reads {'.'.join(p for p in (t.schema, t.table) if p)} but has no connection; "
                    "add a line like: -- pbt:connection Sql.Database(\"server\", \"database\")")
            self._check_connection(q)
            conn_name = "Source" if "Source" not in self.taken else ir.unique_name("Source", self.taken)
            self.taken.add(conn_name)
            conn_name = self._connect(conn_name, q.connection)

        for step in q.steps:
            self.step(step, conn_name)

        output = q.output
        if q.tail:
            if q.tail.after and output and q.tail.after != output:
                self.bind(q.tail.after, m_ident(output))
            self.lines.extend(q.tail.bindings)
            body = q.tail.body
            if not self.lines:
                return body  # the whole query is raw M without a let (e.g. M pbt couldn't parse)
        else:
            body = m_ident(output) if output else "null"
        return m_let(self.lines, body)

    def _connect(self, name: str, connection: str) -> str:
        """Write the connection steps; returns the step that tables are navigated from."""
        levels = ir.container_levels(connection)
        if not levels:
            self.bind(name, connection)
            return name
        try:
            call, keys = split_connection(connection)
        except MParseError as exc:
            raise ValueError(f"couldn't read the -- pbt:connection line: {exc}") from exc
        if len(keys) != len(levels) or not all(
                len(k.fields) == 1 and k.fields[0][0] in allowed for k, allowed in zip(keys, levels)):
            path = "".join(f'{{[{allowed[0]} = "..."]}}[Data]' for allowed in levels)
            raise ValueError(f"the {ir.connector(connection)} connection must say where the tables are; "
                             f"use a line like: -- pbt:connection {call}{path}")
        self.bind(name, call)
        for i, key in enumerate(keys, 1):
            value = key.fields[0][1]
            # Power Query names a database step after the database, and Fabric steps Navigation 1, 2...
            base = (value.value if key.fields[0][0] == "Name" and isinstance(value, ast.Literal)
                    else f"Navigation {i}")
            step = ir.unique_name(base, self.taken)
            self.taken.add(step)
            self.bind(step, f"{m_ident(name)}{{{key.raw}}}[Data]")
            name = step
        return name

    def _check_connection(self, q: ir.Query) -> None:
        databricks = ir.is_databricks(q.connection)
        for s in q.steps:
            t = s.op
            if not isinstance(t, ir.SourceTable):
                continue
            if t.catalog is not None and not databricks:
                raise ValueError(
                    f"{t.dotted} is a three-part name (catalog.schema.table), which needs a Databricks "
                    "connection; use a line like: -- pbt:connection Databricks.Catalogs(\"host\", \"http-path\", "
                    "[Catalog=null, Database=null, EnableAutomaticProxyDiscovery=null])")
            if databricks and (t.catalog is None or t.schema is None):
                raise ValueError(
                    f"{t.dotted}: on a Databricks connection, name tables as catalog.schema.table")

    def _databricks_nav(self, op: ir.SourceTable, name: str, conn_name: str) -> None:
        """Source -> catalog -> schema -> table, sharing catalog/schema steps within the query."""
        cat_key, sch_key = (op.catalog,), (op.catalog, op.schema)
        if cat_key not in self.nav_steps:
            cat_step = ir.unique_name(f"{op.catalog}_Database", self.taken)
            self.taken.add(cat_step)
            self.nav_steps[cat_key] = cat_step
            self.bind(cat_step, f'{m_ident(conn_name)}{{[Name={m_text(op.catalog)},Kind="Database"]}}[Data]')
        if sch_key not in self.nav_steps:
            sch_step = ir.unique_name(f"{op.schema}_Schema", self.taken)
            self.taken.add(sch_step)
            self.nav_steps[sch_key] = sch_step
            self.bind(sch_step, f'{m_ident(self.nav_steps[cat_key])}{{[Name={m_text(op.schema)},Kind="Schema"]}}[Data]')
        parent = m_ident(self.nav_steps[sch_key])
        self.bind(name, f"{parent}{{[Name={m_text(op.table)},Kind={m_text(op.kind)}]}}[Data]")

    def _lakehouse_nav(self, op: ir.SourceTable, name: str, conn_name: str) -> None:
        """Lakehouse -> schema (when it has schemas) -> table, sharing schema steps within the query."""
        parent = conn_name
        if op.schema is not None:
            key = (None, op.schema)
            if key not in self.nav_steps:
                sch_step = ir.unique_name(f"{op.schema}_Schema", self.taken)
                self.taken.add(sch_step)
                self.nav_steps[key] = sch_step
                self.bind(sch_step, f'{m_ident(conn_name)}{{[Id = {m_text(op.schema)}, ItemKind = "Schema"]}}[Data]')
            parent = self.nav_steps[key]
        self.bind(name, f'{m_ident(parent)}{{[Id = {m_text(op.table)}, ItemKind = "Table"]}}[Data]')

    def step(self, step: ir.Step, conn_name: str | None) -> None:
        op = step.op
        src = m_ident(step.input) if step.input else None
        name = step.name
        if isinstance(op, ir.SourceTable):
            if op.catalog is not None:
                self._databricks_nav(op, name, conn_name)
                return
            if ir.is_lakehouse(self.q.connection):
                self._lakehouse_nav(op, name, conn_name)
                return
            key = (f'[Schema={m_text(op.schema)},Item={m_text(op.table)}]' if op.schema
                   else f'[Item={m_text(op.table)}]')
            self.bind(name, f"{m_ident(conn_name)}{{{key}}}[Data]")
        elif isinstance(op, ir.SourceQuery):
            if name != op.name:
                self.bind(name, m_ident(op.name))
        elif isinstance(op, ir.SourcePrelude):
            self.lines.extend(op.bindings)
        elif isinstance(op, ir.Filter):
            self.bind(name, f"Table.SelectRows({src}, each {ExprWriter().write(op.predicate)})")
        elif isinstance(op, ir.AddColumn):
            declared = op.type or (op.expr.type if isinstance(op.expr, ir.Cast) else None)
            typ = f", {M_TYPES[declared]}" if declared else ""
            self.bind(name, f"Table.AddColumn({src}, {m_text(op.name)}, each {ExprWriter().write(op.expr)}{typ})")
        elif isinstance(op, ir.ReplaceColumns):
            entries = [_transform_entry(c, e) for c, e in op.items]
            self.bind(name, f"Table.TransformColumns({src}, {m_list(entries)})")
        elif isinstance(op, ir.SelectColumns):
            self.bind(name, f"Table.SelectColumns({src}, {m_list([m_text(c) for c in op.columns])})")
        elif isinstance(op, ir.RemoveColumns):
            self.bind(name, f"Table.RemoveColumns({src}, {m_list([m_text(c) for c in op.columns])})")
        elif isinstance(op, ir.RenameColumns):
            pairs = ["{" + f"{m_text(a)}, {m_text(b)}" + "}" for a, b in op.pairs]
            self.bind(name, f"Table.RenameColumns({src}, {m_list(pairs)})")
        elif isinstance(op, ir.ChangeTypes):
            pairs = ["{" + f"{m_text(c)}, {M_TYPES[t]}" + "}" for c, t in op.pairs]
            self.bind(name, f"Table.TransformColumnTypes({src}, {m_list(pairs)})")
        elif isinstance(op, ir.Group):
            keys = m_list([m_text(k) for k in op.keys])
            self.bind(name, f"Table.Group({src}, {keys}, {m_list([_group_entry(a) for a in op.aggregates])})")
        elif isinstance(op, ir.Sort):
            keys = ["{" + f"{m_text(c)}, {'Order.Descending' if d else 'Order.Ascending'}" + "}" for c, d in op.keys]
            self.bind(name, f"Table.Sort({src}, {m_list(keys)})")
        elif isinstance(op, ir.Limit):
            self.bind(name, f"Table.FirstN({src}, {op.count})")
        elif isinstance(op, ir.Distinct):
            self.bind(name, f"Table.Distinct({src})")
        elif isinstance(op, ir.Combine):
            tables = m_list([src] + [m_ident(o) for o in op.others])
            self.bind(name, f"Table.Combine({tables})")
        elif isinstance(op, ir.Join):
            merge = op.merge_step or ir.unique_name("Merged Queries", self.taken)
            self.taken.add(merge)
            nested = op.nested_column or op.right
            lk = m_list([m_text(k) for k in op.left_keys])
            rk = m_list([m_text(k) for k in op.right_keys])
            self.bind(merge, f"Table.NestedJoin({src}, {lk}, {m_ident(op.right)}, {rk}, {m_text(nested)}, {JOIN_KINDS[op.kind]})")
            if op.kind in ("left_anti", "right_anti"):
                self.bind(name, f"Table.RemoveColumns({m_ident(merge)}, {m_list([m_text(nested)])})")
            else:
                cols = m_list([m_text(c) for c, _ in op.columns])
                names = m_list([m_text(n) for _, n in op.columns])
                self.bind(name, f"Table.ExpandTableColumn({m_ident(merge)}, {m_text(nested)}, {cols}, {names})")
        else:
            raise TypeError(f"unknown op {op!r}")


def emit(q: ir.Query) -> str:
    """Render a plan as a Power Query M ``let`` expression."""
    return _Emitter(q).emit()
