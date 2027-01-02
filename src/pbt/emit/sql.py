"""Shared plan -> Spark SQL (Databricks dialect).

Every Power Query step becomes one CTE named after the step, so the SQL reads
like the Applied Steps pane. Connection details, raw-M sources and any steps
pbt couldn't translate are kept in ``pbt:`` comments so ``pbt build`` can
rebuild the exact M.
"""

from __future__ import annotations

import re

from .. import ir
from ..columns import step_columns
from .m import m_ident, m_let, m_text

SQL_TYPES = {
    "text": "STRING", "number": "DOUBLE", "int": "BIGINT", "decimal": "DECIMAL(19,4)",
    "date": "DATE", "datetime": "TIMESTAMP", "bool": "BOOLEAN",
}

RESERVED = {
    "all", "and", "as", "asc", "between", "by", "case", "cast", "cross", "date", "desc",
    "distinct", "else", "end", "except", "exists", "false", "from", "full", "group", "having",
    "in", "inner", "interval", "is", "join", "left", "like", "limit", "not", "null", "on", "or",
    "order", "outer", "right", "select", "table", "then", "timestamp", "true", "union", "when",
    "where", "with", "year", "month", "day", "user", "current_date",
}

_SIMPLE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Column name of the placeholder SELECT written when nothing could be translated.
UNTRANSLATED = "pbt_untranslated"


def ident(name: str) -> str:
    if _SIMPLE.match(name) and name.lower() not in RESERVED:
        return name
    return "`" + name.replace("`", "``") + "`"


def string(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def literal(lit: ir.Lit) -> str:
    if lit.kind == "null":
        return "NULL"
    if lit.kind == "bool":
        return "TRUE" if lit.value else "FALSE"
    if lit.kind == "number":
        v = lit.value
        return repr(v) if isinstance(v, float) else str(v)
    if lit.kind == "date":
        return f"DATE {string(lit.value)}"
    if lit.kind == "datetime":
        return f"TIMESTAMP {string(lit.value)}"
    return string(str(lit.value))


PRECEDENCE = {"or": 1, "and": 2, "=": 4, "<>": 4, "<": 4, ">": 4, "<=": 4, ">=": 4,
              "concat": 5, "+": 6, "-": 6, "*": 7, "/": 7}
SQL_OPS = {"concat": "||", "and": "AND", "or": "OR", "=": "=", "<>": "<>"}


def param(name: str) -> str:
    """A named parameter marker, as Databricks SQL writes them: ``:StartDate``, ``:`Start Date```."""
    return ":" + ident(name)


def parameter_line(p: ir.Parameter) -> str:
    """The ``pbt:parameter`` comment for a parameter: its marker, then its type and the model's value."""
    text = f"-- pbt:parameter {param(p.name)}"
    if p.type:
        text += f" {SQL_TYPES[p.type]}"
    if p.value is not None:
        text += f" = {literal(p.value)}"
    return text


def expr(e: ir.Expr, parent: int = 0) -> str:
    if isinstance(e, ir.Col):
        return ident(e.name)
    if isinstance(e, ir.Param):
        return param(e.name)
    if isinstance(e, ir.Lit):
        return literal(e)
    if isinstance(e, ir.BinOp):
        p = PRECEDENCE[e.op]
        right_p = p + 1 if e.op in ("-", "/", "=", "<>", "<", ">", "<=", ">=") else p
        text = f"{expr(e.left, p)} {SQL_OPS.get(e.op, e.op)} {expr(e.right, right_p)}"
        return f"({text})" if p < parent else text
    if isinstance(e, ir.Not):
        return f"NOT {expr(e.operand, 3)}"
    if isinstance(e, ir.IsNull):
        return f"{expr(e.operand, 4)} IS {'NOT ' if e.negated else ''}NULL"
    if isinstance(e, ir.Cast):
        return f"CAST({expr(e.operand)} AS {SQL_TYPES[e.type]})"
    if isinstance(e, ir.Case):
        parts = []
        node: ir.Expr = e
        while isinstance(node, ir.Case):
            parts.append(f"WHEN {expr(node.cond)} THEN {expr(node.then)}")
            node = node.else_
        return f"CASE {' '.join(parts)} ELSE {expr(node)} END"
    if isinstance(e, ir.InList):
        return f"{expr(e.operand, 4)} IN ({', '.join(expr(x) for x in e.items)})"
    if isinstance(e, ir.Call):
        args = [expr(a) for a in e.args]
        if e.name == "neg":
            return f"-{expr(e.args[0], 8)}"
        if e.name == "substr":
            return f"SUBSTRING({', '.join(args)})"
        return f"{e.name.upper()}({', '.join(args)})"
    raise TypeError(f"unknown expression {e!r}")


def aggregate(a: ir.Aggregate) -> str:
    col = ident(a.column) if a.column else ""
    body = {
        "sum": f"SUM({col})", "avg": f"AVG({col})", "min": f"MIN({col})", "max": f"MAX({col})",
        "count": f"COUNT({col})", "count_star": "COUNT(*)", "count_distinct": f"COUNT(DISTINCT {col})",
    }[a.func]
    return f"{body} AS {ident(a.name)}"


def index_value(op: ir.AddIndex) -> str:
    """``ROW_NUMBER() OVER (ORDER BY …)``, shifted and scaled to the index's start and increment.

    An Int64.Type index is plain ROW_NUMBER(); other number types get a CAST.
    """
    keys = ", ".join(ident(c) + (" DESC" if d else "") for c, d in op.order)
    value = f"ROW_NUMBER() OVER (ORDER BY {keys})"
    if op.increment != 1:
        value = f"({value} - 1) * {op.increment}"
        offset = op.start
    else:
        offset = op.start - 1
    if offset:
        value += f" {'+' if offset > 0 else '-'} {abs(offset)}"
    if op.type not in (None, "int"):
        value = f"CAST({value} AS {SQL_TYPES[op.type]})"
    return value


def distinct_window(op: ir.DistinctBy) -> str:
    """Numbers the rows of each group in sort order, so that row 1 is the one Table.Distinct keeps."""
    groups = ", ".join(ident(c) for c in op.columns)
    keys = ", ".join(ident(c) + (" DESC" if d else "") for c, d in op.order)
    return f"ROW_NUMBER() OVER (PARTITION BY {groups} ORDER BY {keys})"


def fill_value(column: str, op: ir.FillDown) -> str:
    """The last value that isn't null, up to this row (fill down), or the first from this row on (fill up)."""
    keys = ", ".join(ident(c) + (" DESC" if d else "") for c, d in op.order)
    if op.up:
        return (f"FIRST_VALUE({ident(column)}) IGNORE NULLS OVER (ORDER BY {keys} "
                "ROWS BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING)")
    return (f"LAST_VALUE({ident(column)}) IGNORE NULLS OVER (ORDER BY {keys} "
            "ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)")


def full_reorder(q: ir.Query, step: ir.Step) -> list[str] | None:
    """Every column a reorder step returns, in order, when pbt can see them all.

    The SQL then lists them, and a ``-- pbt:reorder`` line tells ``pbt build`` to
    write Table.ReorderColumns rather than Table.SelectColumns. Otherwise the SQL
    is ``SELECT a, b, * EXCEPT (a, b)``, which keeps columns pbt can't see.
    """
    cols = step_columns(q, step.input)
    if cols.complete and all(c in cols.names for c in step.op.columns):
        return ir.reorder(cols.names, step.op.columns)
    return None


def _comment_block(tag: str, lines: list[str]) -> str:
    body = "\n".join("  " + line for text in lines for line in text.splitlines())
    return f"/* pbt:{tag}\n{body.replace('*/', '* /')}\n*/"


class _Emitter:
    def __init__(self, q: ir.Query):
        self.q = q
        self.refs: dict[str, str] = {}  # step name -> SQL table reference

    def ref(self, step_name: str) -> str:
        return self.refs.get(step_name, ident(step_name))

    def body(self, step: ir.Step) -> str | None:
        op, src = step.op, (self.ref(step.input) if step.input else None)
        if isinstance(op, ir.SourceTable):
            schema = op.schema
            if schema is None and ir.is_lakehouse(self.q.connection):
                schema = ir.DEFAULT_SCHEMA  # where the lakehouse's SQL analytics endpoint shows it
            self.refs[step.name] = ".".join(ident(p) for p in (op.catalog, schema, op.table) if p)
            return None
        if isinstance(op, ir.SourceQuery):
            self.refs[step.name] = ident(op.name)
            return None
        if isinstance(op, ir.SourcePrelude):
            self.refs[step.name] = ident(step.name)
            return None
        if isinstance(op, ir.Filter):
            return f"SELECT * FROM {src} WHERE {expr(op.predicate)}"
        if isinstance(op, ir.AddColumn):
            value = op.expr
            if op.type and not (isinstance(value, ir.Cast) and value.type == op.type):
                value = ir.Cast(value, op.type)
            return f"SELECT *, {expr(value)} AS {ident(op.name)} FROM {src}"
        if isinstance(op, ir.ReplaceColumns):
            cols = ", ".join(ident(c) for c, _ in op.items)
            items = ", ".join(f"{expr(e)} AS {ident(c)}" for c, e in op.items)
            return f"SELECT * EXCEPT ({cols}), {items} FROM {src}"
        if isinstance(op, ir.SelectColumns):
            return f"SELECT {', '.join(ident(c) for c in op.columns)} FROM {src}"
        if isinstance(op, ir.RemoveColumns):
            return f"SELECT * EXCEPT ({', '.join(ident(c) for c in op.columns)}) FROM {src}"
        if isinstance(op, ir.ReorderColumns):
            full = full_reorder(self.q, step)
            if full is not None:
                return f"SELECT {', '.join(ident(c) for c in full)} FROM {src}"
            listed = ", ".join(ident(c) for c in op.columns)
            return f"SELECT {listed}, * EXCEPT ({listed}) FROM {src}"
        if isinstance(op, ir.RenameColumns):
            cols = ", ".join(ident(a) for a, _ in op.pairs)
            items = ", ".join(f"{ident(a)} AS {ident(b)}" for a, b in op.pairs)
            return f"SELECT * EXCEPT ({cols}), {items} FROM {src}"
        if isinstance(op, ir.ChangeTypes):
            if not op.pairs:
                return f"SELECT * FROM {src}"
            cols = ", ".join(ident(c) for c, _ in op.pairs)
            items = ", ".join(f"CAST({ident(c)} AS {SQL_TYPES[t]}) AS {ident(c)}" for c, t in op.pairs)
            return f"SELECT * EXCEPT ({cols}), {items} FROM {src}"
        if isinstance(op, ir.Group):
            items = [ident(k) for k in op.keys] + [aggregate(a) for a in op.aggregates]
            group = f" GROUP BY {', '.join(ident(k) for k in op.keys)}" if op.keys else ""
            return f"SELECT {', '.join(items)} FROM {src}{group}"
        if isinstance(op, ir.Sort):
            keys = ", ".join(ident(c) + (" DESC" if d else "") for c, d in op.keys)
            return f"SELECT * FROM {src} ORDER BY {keys}"
        if isinstance(op, ir.AddIndex):
            return f"SELECT *, {index_value(op)} AS {ident(op.name)} FROM {src}"
        if isinstance(op, ir.FillDown):
            cols = ", ".join(ident(c) for c in op.columns)
            items = ", ".join(f"{fill_value(c, op)} AS {ident(c)}" for c in op.columns)
            return f"SELECT * EXCEPT ({cols}), {items} FROM {src}"
        if isinstance(op, ir.Limit):
            return f"SELECT * FROM {src} LIMIT {op.count}"
        if isinstance(op, ir.Distinct):
            return f"SELECT DISTINCT * FROM {src}"
        if isinstance(op, ir.DistinctBy):
            return f"SELECT * FROM {src} QUALIFY {distinct_window(op)} = 1"
        if isinstance(op, ir.Unpivot):
            # Spark's default, EXCLUDE NULLS, drops null values as Table.Unpivot does.
            cols = ", ".join(ident(c) for c in op.columns)
            return f"SELECT * FROM {src} UNPIVOT ({ident(op.value)} FOR {ident(op.attribute)} IN ({cols}))"
        if isinstance(op, ir.Combine):
            parts = [src] + [self.ref(o) for o in op.others]
            return " UNION ALL ".join(f"SELECT * FROM {p}" for p in parts)
        if isinstance(op, ir.Join):
            kind = {"inner": "INNER JOIN", "left": "LEFT JOIN", "right": "RIGHT JOIN",
                    "full": "FULL OUTER JOIN", "left_anti": "LEFT ANTI JOIN"}.get(op.kind)
            if kind is None:
                raise ir.Unsupported("right anti joins are not supported in SQL output yet")
            on = " AND ".join(f"l.{ident(a)} = r.{ident(b)}" for a, b in zip(op.left_keys, op.right_keys))
            cols = ["l.*"] + [f"r.{ident(c)}" + (f" AS {ident(n)}" if n != c else "") for c, n in op.columns]
            return f"SELECT {', '.join(cols)} FROM {src} AS l {kind} {self.ref(op.right)} AS r ON {on}"
        raise TypeError(f"unknown op {op!r}")


def emit(q: ir.Query, pretty: bool = True) -> str:
    """Render a plan as a Spark SQL script with pbt metadata comments."""
    out: list[str] = [f"-- pbt: query {q.name!r}. Each CTE is one Power Query step; `pbt build` compiles this back to M."]
    if q.connection:
        out.append(f"-- pbt:connection {q.connection}")
    if ir.is_lakehouse(q.connection) and any(
            isinstance(s.op, ir.SourceTable) and s.op.schema is None for s in q.steps):
        out.append("-- pbt:lakehouse no-schemas")
    views = []
    for s in q.steps:
        if isinstance(s.op, ir.SourceTable) and s.op.kind == "View" and s.op.dotted not in views:
            views.append(s.op.dotted)
    for v in views:
        out.append(f"-- pbt:view {v}")
    for s in q.steps:
        if isinstance(s.op, ir.ReorderColumns) and full_reorder(q, s) is not None:
            out.append(f"-- pbt:reorder {s.name}")
        if isinstance(s.op, ir.AddIndex) and s.op.type is None:
            out.append(f"-- pbt:untyped-index {s.name}")
        if isinstance(s.op, ir.Unpivot) and s.op.keep is not None:
            keep = ", ".join(m_text(c) for c in s.op.keep)
            out.append(f"-- pbt:unpivot-others {s.name} keep {{{keep}}}")
    for p in q.used_parameters():
        out.append(parameter_line(p))
    for name, ref in (q.tail_names.items() if q.tail else ()):
        out.append(f"-- pbt:step {m_ident(name)} = {ref}")
    for f in q.flags:
        out.append(f"-- pbt:flag {' '.join(str(f).split())}")
    for w in q.warnings:
        out.append(f"-- pbt:warning {' '.join(w.split())}")

    e = _Emitter(q)
    for step in q.steps:
        if isinstance(step.op, ir.SourcePrelude):
            out.append(_comment_block(f"source {step.name}", [m_let(step.op.bindings, m_ident(step.name))]))

    ctes = []
    for step in q.steps:
        body = e.body(step)
        if body is not None:
            ctes.append((step.name, body))

    if q.output is None:
        # Nothing translated at all: keep everything as raw M.
        if q.tail:
            # Without bindings (e.g. M pbt couldn't parse) the body is the whole query text.
            raw = m_let(q.tail.bindings, q.tail.body) if q.tail.bindings else q.tail.body
            out.append(_comment_block("raw-m", [raw]))
        out.append(f"SELECT NULL AS {UNTRANSLATED} -- see pbt:flag above")
        return "\n".join(out) + "\n"

    if ctes:
        with_ = ",\n".join(f"{ident(n)} AS (\n  {b}\n)" for n, b in ctes)
        sql = f"WITH {with_}\nSELECT * FROM {e.ref(q.output)}"
    else:
        sql = f"SELECT * FROM {e.ref(q.output)}"
    if pretty:
        sql = _pretty(sql)
    out.append(sql)
    if q.tail:
        out.append(_comment_block(f"raw-m after {q.tail.after}", [m_let(q.tail.bindings, q.tail.body)]))
    return "\n".join(out) + "\n"


_QUOTED_PARAM = re.compile(r":`(?:[^`]|``)*`")


def _pretty(sql: str) -> str:
    # sqlglot drops the backticks of a parameter marker such as :`Start Date`; stand in a plain name for each.
    quoted: dict[str, str] = {}

    def stand_in(mt: re.Match) -> str:
        key = f"__pbt_param{len(quoted) + 1}"
        quoted[key] = mt.group(0)
        return ":" + key

    try:
        import sqlglot

        pretty = sqlglot.transpile(_QUOTED_PARAM.sub(stand_in, sql), read="databricks", write="databricks",
                                   pretty=True)[0]
    except Exception:
        return sql
    return re.sub(r":(__pbt_param\d+)\b", lambda mt: quoted[mt.group(1)], pretty)
