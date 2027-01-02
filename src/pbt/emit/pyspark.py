"""Shared plan -> PySpark DataFrame code.

Each Power Query step becomes one DataFrame variable named after the step.
``pbt:`` comments keep what M needs that the code doesn't say (the connection,
step names the variable names can't spell), so ``pyspark/to_ir.py`` can read
the simple steps back.
"""

from __future__ import annotations

import datetime as dt
import keyword
import re

from .. import ir
from ..m.to_ir import COMBINE_WARNING

SPARK_TYPES = {
    "text": "string", "number": "double", "int": "bigint", "decimal": "decimal(19,4)",
    "date": "date", "datetime": "timestamp", "bool": "boolean",
}
PY_OPS = {"=": "==", "<>": "!=", "and": "&", "or": "|"}
PRECEDENCE = {"or": 1, "and": 2, "=": 3, "<>": 3, "<": 3, ">": 3, "<=": 3, ">=": 3,
              "+": 4, "-": 4, "*": 5, "/": 5}


def var(name: str, taken: dict[str, str]) -> str:
    if name in taken:
        return taken[name]
    base = re.sub(r"\W+", "_", name).strip("_").lower() or "step"
    if base[0].isdigit() or keyword.iskeyword(base) or base in ("F", "spark"):
        base = "df_" + base
    candidate, i = base, 1
    while candidate in taken.values():
        i += 1
        candidate = f"{base}_{i}"
    taken[name] = candidate
    return candidate


# The dict the code reads model parameters from: params['StartDate'].
PARAMS = "params"


def param(name: str) -> str:
    return f"F.lit({PARAMS}[{name!r}])"


def python_value(v: ir.Lit) -> str:
    """A parameter's value as Python writes it."""
    if v.kind == "date":
        return repr(dt.date.fromisoformat(str(v.value)))
    if v.kind == "datetime":
        return repr(dt.datetime.fromisoformat(str(v.value)))
    return repr(v.value)


def params_block(q: ir.Query) -> list[str]:
    """``params = {...}`` with each parameter the code reads, at the model's value when pbt knows it."""
    used = q.used_parameters()
    if not used:
        return []
    out = ["# Power BI parameters: pbt build writes params['X'] back as the model's parameter X.",
           f"{PARAMS} = {{"]
    for p in used:
        note = [SPARK_TYPES[p.type]] if p.type else []
        if p.value is None:
            note.append("set this to the parameter's value in the model")
        value = python_value(p.value) if p.value is not None else "None"
        out.append(f"    {p.name!r}: {value}," + (f"  # {': '.join(note)}" if note else ""))
    return out + ["}", ""]


def lit(v: ir.Lit) -> str:
    if v.kind == "null":
        return "F.lit(None)"
    if v.kind == "date":
        return f"F.to_date(F.lit({v.value!r}))"
    if v.kind == "datetime":
        return f"F.to_timestamp(F.lit({v.value!r}))"
    return f"F.lit({v.value!r})"


def receiver(e: ir.Expr) -> str:
    """A Column expression that a method is called on, or that ``-`` applies to.

    A method binds tighter than any operator, so ``(a - b).cast(...)`` and ``-(a + 1)``
    need their brackets.
    """
    text = col(e)
    compound = isinstance(e, (ir.BinOp, ir.Not)) or (isinstance(e, ir.Call) and e.name == "neg")
    return f"({text})" if compound and not text.startswith("F.concat") else text


def col(e: ir.Expr, parent: int = 0) -> str:
    """A Column expression."""
    if isinstance(e, ir.Col):
        return f"F.col({e.name!r})"
    if isinstance(e, ir.Param):
        return param(e.name)
    if isinstance(e, ir.Lit):
        return lit(e)
    if isinstance(e, ir.BinOp):
        if e.op == "concat":
            return f"F.concat({col(e.left)}, {col(e.right)})"
        # Python's & and | bind tighter than comparisons, so wrap every compound operand.
        def operand(x: ir.Expr, allow_plain_literal: bool) -> str:
            if allow_plain_literal and isinstance(x, ir.Lit) and x.kind in ("number", "text", "bool"):
                return repr(x.value)
            text = col(x)
            return f"({text})" if isinstance(x, (ir.BinOp, ir.Not)) and not text.startswith("F.concat") else text

        plain = e.op not in ("and", "or")
        return f"{operand(e.left, False)} {PY_OPS.get(e.op, e.op)} {operand(e.right, plain)}"
    if isinstance(e, ir.Not):
        return f"~({col(e.operand)})"
    if isinstance(e, ir.IsNull):
        return f"{receiver(e.operand)}.{'isNotNull' if e.negated else 'isNull'}()"
    if isinstance(e, ir.Cast):
        return f"{receiver(e.operand)}.cast({SPARK_TYPES[e.type]!r})"
    if isinstance(e, ir.Case):
        parts = []
        node: ir.Expr = e
        while isinstance(node, ir.Case):
            parts.append(f".when({col(node.cond)}, {col(node.then)})")
            node = node.else_
        return "F" + "".join(parts) + f".otherwise({col(node)})"
    if isinstance(e, ir.InList):
        return f"{receiver(e.operand)}.isin({', '.join(repr(i.value) if isinstance(i, ir.Lit) else col(i) for i in e.items)})"
    if isinstance(e, ir.Call):
        a = [col(x) for x in e.args]
        n = e.name
        if n in ("contains", "startswith", "endswith"):
            return f"{receiver(e.args[0])}.{n}({a[1]})"
        if n == "left":
            return f"F.substring({a[0]}, 1, {_int(e.args[1])})"
        if n == "right":
            return f"F.substring({a[0]}, -{_int(e.args[1])}, {_int(e.args[1])})"
        if n == "substr":
            return f"F.substring({a[0]}, {_int(e.args[1])}, {_int(e.args[2])})"
        if n == "replace":
            return f"F.replace({a[0]}, {a[1]}, {a[2]})"
        if n in ("round", "bround"):
            return f"F.{n}({a[0]}, {_int(e.args[1])})"
        if n == "neg":
            return f"-{receiver(e.args[0])}"
        if n == "date_add":
            return f"F.date_add({a[0]}, {_int(e.args[1]) if isinstance(e.args[1], ir.Lit) else a[1]})"
        if n == "length":
            return f"F.length({a[0]})"
        return f"F.{n}({', '.join(a)})"
    raise TypeError(f"unknown expression {e!r}")


def _int(e: ir.Expr) -> str:
    if isinstance(e, ir.Lit) and e.kind == "number":
        return str(e.value)
    raise ir.Unsupported("PySpark output needs a literal number here")


AGG = {"sum": "F.sum", "avg": "F.avg", "min": "F.min", "max": "F.max", "count": "F.count",
       "count_distinct": "F.countDistinct"}


def index_column(op: ir.AddIndex) -> str:
    """Table.AddIndexColumn after a sort: row_number() over that order, from ``start`` by ``increment``.

    A window without partitionBy runs on one partition, as numbering every row in order must.
    """
    keys = ", ".join(f"F.col({c!r}).{'desc' if d else 'asc'}()" for c, d in op.order)
    value = f"F.row_number().over(Window.orderBy({keys}))"
    if op.increment != 1:
        value = f"({value} - 1) * {op.increment}"
        offset = op.start
    else:
        offset = op.start - 1
    if offset:
        value += f" {'+' if offset > 0 else '-'} {abs(offset)}"
    if op.type not in (None, "int"):
        value = f"({value}).cast({SPARK_TYPES[op.type]!r})"
    return value


def fill_window(op: ir.FillDown) -> str:
    """The rows Table.FillDown (FillUp) looks at for each row: those up to it (from it), in sort order."""
    keys = ", ".join(f"F.col({c!r}).{'desc' if d else 'asc'}()" for c, d in op.order)
    if op.up:
        return f"Window.orderBy({keys}).rowsBetween(Window.currentRow, Window.unboundedFollowing)"
    return f"Window.orderBy({keys}).rowsBetween(Window.unboundedPreceding, Window.currentRow)"


def distinct_window(op: ir.DistinctBy) -> str:
    """The groups Table.Distinct compares, each in sort order."""
    groups = ", ".join(repr(c) for c in op.columns)
    keys = ", ".join(f"F.col({c!r}).{'desc' if d else 'asc'}()" for c, d in op.order)
    return f"Window.partitionBy({groups}).orderBy({keys})"


def fill_columns(op: ir.FillDown, window: str) -> str:
    """The last (first) value that isn't null in ``window``, for each filled column.

    ``withColumns`` works every column out from the input, as the SQL does, so filling a sort
    column doesn't change the order the others are filled in.
    """
    func = "F.first" if op.up else "F.last"
    items = ", ".join(f"{c!r}: {func}({c!r}, ignorenulls=True).over({window})" for c in op.columns)
    return f".withColumns({{{items}}})"


# Written once at the top of a script that reorders columns: Table.ReorderColumns exactly.
REORDER_HELPER = [
    "def reorder_columns(df, order):",
    '    """Table.ReorderColumns: listed columns swap into the places they held; the others stay put."""',
    "    queue = [c for c in order if c in df.columns]",
    "    return df.select(*[queue.pop(0) if c in order else c for c in df.columns])",
    "",
    "",
]


def table_name(q: ir.Query, op: ir.SourceTable | ir.SourceQuery) -> str:
    """What ``spark.table`` reads: ``dbo.Orders``, ``main.sales.orders``, or another query's name.

    A part that isn't a plain word goes in backticks, as Spark needs.
    """
    if isinstance(op, ir.SourceQuery):
        return ir.dotted(op.name)
    return ir.dotted(op.catalog, op.schema, op.table)


def header(q: ir.Query, names: dict[str, str]) -> list[str]:
    """``pbt:`` lines for what the code doesn't say: the connection, and step names a variable can't spell."""
    out = []
    if q.connection:
        out.append(f"# pbt:connection {q.connection}")
    if ir.is_lakehouse(q.connection) and any(
            isinstance(s.op, ir.SourceTable) and s.op.schema is None for s in q.steps):
        out.append("# pbt:lakehouse no-schemas")
    views = []
    for s in q.steps:
        if isinstance(s.op, ir.SourceTable) and s.op.kind == "View" and s.op.dotted not in views:
            views.append(s.op.dotted)
    out += [f"# pbt:view {v}" for v in views]
    # F.row_number() builds Int64.Type, as Desktop does now; older Desktop left the index untyped.
    out += [f"# pbt:untyped-index {s.name}" for s in q.steps if isinstance(s.op, ir.AddIndex) and s.op.type is None]
    for s in q.steps:
        if not isinstance(s.op, ir.SOURCE_OPS) and step_name(names[s.name]) != s.name:
            out.append(f"# pbt:name {names[s.name]} = {s.name}")
    return out


def step_name(variable: str) -> str:
    """The step name pbt reads a variable as when no ``pbt:name`` line says otherwise."""
    return " ".join(w[:1].upper() + w[1:] for w in variable.split("_") if w) or variable


def emit(q: ir.Query) -> str:
    names: dict[str, str] = {}
    for step in q.steps:
        var(step.name, names)
    out = [f"# pbt: query {q.name!r}. Each variable is one Power Query step; `pbt build` compiles simple "
           "steps back to M.",
           *header(q, names),
           "from pyspark.sql import functions as F", ""]
    for f in q.flags:
        out.append(f"# pbt:flag {' '.join(str(f).split())}")
    # unionByName matches columns by name, as Table.Combine does: the SQL view's warning doesn't apply here.
    warnings = [w for w in q.warnings if not w.endswith(COMBINE_WARNING)]
    for w in warnings:
        out.append(f"# pbt:warning {' '.join(w.split())}")
    if q.flags or warnings:
        out.append("")
    if any(isinstance(s.op, (ir.AddIndex, ir.FillDown, ir.DistinctBy)) for s in q.steps):
        out[out.index("from pyspark.sql import functions as F")] = "from pyspark.sql import Window, functions as F"
    block = params_block(q)
    if any("datetime." in line for line in block):
        out.insert(next(i for i, line in enumerate(out) if line.startswith("from pyspark.sql import")),
                   "import datetime")
    out += block
    if any(isinstance(s.op, ir.ReorderColumns) for s in q.steps):
        out += REORDER_HELPER
    for step in q.steps:
        v = var(step.name, names)
        src = names.get(step.input) if step.input else None
        op = step.op
        if isinstance(op, ir.SourceTable):
            line = f"spark.table({table_name(q, op)!r})"
        elif isinstance(op, ir.SourceQuery):
            line = f"spark.table({table_name(q, op)!r})  # Power Query query {op.name!r}: point this at its table"
        elif isinstance(op, ir.SourcePrelude):
            out.append("# Source steps kept as Power Query M:")
            out.extend("#   " + l for b in op.bindings for l in b.splitlines())
            line = f"spark.table({step.name!r})  # TODO: load this source in Spark"
        elif isinstance(op, ir.Filter):
            line = f"{src}.filter({col(op.predicate)})"
        elif isinstance(op, ir.AddColumn):
            value = op.expr
            if op.type and not (isinstance(value, ir.Cast) and value.type == op.type):
                value = ir.Cast(value, op.type)
            line = f"{src}.withColumn({op.name!r}, {col(value)})"
        elif isinstance(op, ir.ReplaceColumns):
            line = src + "".join(f".withColumn({c!r}, {col(e)})" for c, e in op.items)
        elif isinstance(op, ir.SelectColumns):
            line = f"{src}.select({', '.join(repr(c) for c in op.columns)})"
        elif isinstance(op, ir.RemoveColumns):
            line = f"{src}.drop({', '.join(repr(c) for c in op.columns)})"
        elif isinstance(op, ir.ReorderColumns):
            line = f"reorder_columns({src}, [{', '.join(repr(c) for c in op.columns)}])"
        elif isinstance(op, ir.RenameColumns):
            line = src + "".join(f".withColumnRenamed({a!r}, {b!r})" for a, b in op.pairs)
        elif isinstance(op, ir.ChangeTypes):
            line = src + "".join(f".withColumn({c!r}, F.col({c!r}).cast({SPARK_TYPES[t]!r}))" for c, t in op.pairs)
        elif isinstance(op, ir.Group):
            aggs = []
            for a in op.aggregates:
                body = "F.count(F.lit(1))" if a.func == "count_star" else f"{AGG[a.func]}({a.column!r})"
                aggs.append(f"{body}.alias({a.name!r})")
            keys = ", ".join(repr(k) for k in op.keys)
            line = f"{src}.groupBy({keys}).agg({', '.join(aggs)})"
        elif isinstance(op, ir.Sort):
            keys = ", ".join(f"F.col({c!r}).{'desc' if d else 'asc'}()" for c, d in op.keys)
            line = f"{src}.orderBy({keys})"
        elif isinstance(op, ir.AddIndex):
            line = f"{src}.withColumn({op.name!r}, {index_column(op)})"
        elif isinstance(op, ir.FillDown):
            window = var(f"{step.name}\0window", names)  # a name of its own, which no step can take
            out.append(f"{window} = {fill_window(op)}")
            line = src + fill_columns(op, window)
        elif isinstance(op, ir.Limit):
            line = f"{src}.limit({op.count})"
        elif isinstance(op, ir.Distinct):
            line = f"{src}.distinct()"
        elif isinstance(op, ir.DistinctBy):
            # dropDuplicates keeps any row of a group; number them in sort order and keep the first.
            window = var(f"{step.name}\0window", names)  # a name of its own, which no step can take
            out.append(f"{window} = {distinct_window(op)}")
            line = (f"{src}.withColumn('__pbt_row', F.row_number().over({window}))"
                    ".where(F.col('__pbt_row') == 1).drop('__pbt_row')")
        elif isinstance(op, ir.Unpivot):
            # DataFrame.unpivot keeps nulls; Table.Unpivot (and SQL UNPIVOT) drop them.
            if op.keep is None:
                cols = ", ".join(repr(c) for c in op.columns)
                ids, values = f"[c for c in {src}.columns if c not in ({cols},)]", f"[{cols}]"
            else:  # Table.UnpivotOtherColumns: every column it doesn't keep, as M works out at each refresh
                cols = ", ".join(repr(c) for c in op.keep)
                ids, values = f"[{cols}]", f"[c for c in {src}.columns if c not in ({cols},)]"
            line = (f"{src}.unpivot({ids}, {values}, {op.attribute!r}, {op.value!r})"
                    f".where(F.col({op.value!r}).isNotNull())")
        elif isinstance(op, ir.Combine):
            # unionByName with allowMissingColumns matches Table.Combine exactly (by name, nulls for gaps).
            line = src + "".join(f".unionByName({names[o]}, allowMissingColumns=True)" for o in op.others)
        elif isinstance(op, ir.Join):
            right = names[op.right]
            how = {"inner": "inner", "left": "left", "right": "right", "full": "full",
                   "left_anti": "left_anti", "right_anti": "right_anti"}[op.kind]
            keep = [f"F.col({c!r}).alias({n!r})" for c, n in op.columns]
            rkeys = [f"F.col({k!r}).alias({'__r_' + k!r})" for k in op.right_keys]
            cond = " & ".join(f"(F.col({l!r}) == F.col({'__r_' + r!r}))" for l, r in zip(op.left_keys, op.right_keys))
            drops = ", ".join(repr("__r_" + k) for k in op.right_keys)
            line = (f"{src}.join({right}.select({', '.join(rkeys + keep)}), {cond}, {how!r})"
                    + (f".drop({drops})" if how not in ("left_anti",) else ""))
        else:
            raise TypeError(f"unknown op {op!r}")
        out.append(f"{v} = {line}")
    if q.output:
        out.append("")
        out.append(f"result = {names[q.output]}")
    if q.tail:
        out.append("")
        out.append(f"# pbt:raw-m after {q.tail.after} (not translated; still Power Query M):")
        out.extend("#   " + l for b in q.tail.bindings for l in b.splitlines())
    return "\n".join(out) + "\n"
