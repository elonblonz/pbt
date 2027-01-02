"""Column-level lineage: where each column a query returns comes from.

For every output column, pbt walks the query's plan back to its sources and
records the source columns it is made from (``Origin``) and the steps that
change it on the way (``Touch``): renames, type changes, computed columns,
aggregates, fills, unpivots. A query that reads another query in the model is
followed into that query, so the origins are database tables (or raw M sources
such as Excel), with the queries in between listed as ``via``.

Filters, sorts, joins and other steps that change which rows there are, but not
what a column holds, aren't listed: this is lineage of columns, not of rows.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field

from . import ir
from .columns import ColumnLookup, query_columns, step_columns
from .emit import sql as emit_sql

# Stands for "the columns pbt can't list" of a source it can't see into.
OTHER = "*"

# What a touch does to the column, from least to most: decides ColumnLineage.kind.
# "raw" marks raw M steps the column passes through, which pbt can't see into.
CATEGORIES = ("rename", "type", "append", "raw", "derive", "aggregate", "generate")


@dataclass(frozen=True)
class Origin:
    """A source column: of a database table, a raw M source step, or a query pbt didn't follow."""

    kind: str  # table | source | query
    name: str  # dbo.Orders / the raw M step's name / a query name
    column: str  # a column name, or OTHER
    via: tuple[str, ...] = ()  # the queries in between, nearest the output first
    connector: str | None = None  # for kind "source": the function it calls, e.g. Excel.Workbook

    def __str__(self) -> str:
        col = "*" if self.column == OTHER else ir.dotted(self.column)
        if self.kind == "table":
            text = f"{self.name}.{col}"
        elif self.kind == "query":
            text = f"{ir.dotted(self.name)}.{col} (query)"
        else:
            text = f"{col} from {self.connector or 'raw M'} (step \"{self.name}\")"
        if self.via:
            text += " via " + " › ".join(self.via)
        return text

    def as_dict(self) -> dict:
        d = {"kind": self.kind, "name": self.name, "column": self.column, "via": list(self.via)}
        if self.connector:
            d["connector"] = self.connector
        return d


@dataclass(frozen=True)
class Touch:
    """A step that changes a column on its way to the output."""

    query: str
    step: str
    what: str  # e.g. "UPPER(Region)", "renamed from Amt", "SUM(Net) AS Sales"
    category: str  # one of CATEGORIES
    rename: tuple[str, str] | None = None  # (old, new) for a rename

    def label(self, home: str) -> str:
        where = self.step if self.query == home else f"{self.query} › {self.step}"
        return f"{where}: {self.what}"

    def as_dict(self) -> dict:
        return {"query": self.query, "step": self.step, "what": self.what, "category": self.category}


@dataclass
class ColumnLineage:
    column: str  # an output column, or OTHER for the columns pbt can't list
    origins: list[Origin] = field(default_factory=list)
    touches: list[Touch] = field(default_factory=list)  # in step order, source first
    unknown: str | None = None  # why pbt can't trace it

    @property
    def kind(self) -> str:
        """direct | derived | aggregated | generated | unknown"""
        if self.unknown:
            return "unknown"
        cats = {t.category for t in self.touches}
        if "aggregate" in cats:
            return "aggregated"
        if not self.origins:
            return "generated"
        if "derive" in cats or "generate" in cats:
            return "derived"
        return "direct"

    def as_dict(self) -> dict:
        d = {"column": self.column, "kind": self.kind,
             "origins": [o.as_dict() for o in self.origins],
             "steps": [t.as_dict() for t in self.touches]}
        if self.unknown:
            d["unknown"] = self.unknown
        return d


@dataclass
class QueryLineage:
    name: str
    columns: list[ColumnLineage] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def status(self) -> str:
        """traced | partial | unknown"""
        if not self.columns:
            return "unknown"
        if self.notes or any(c.unknown or c.column == OTHER or any(t.category == "raw" for t in c.touches)
                             for c in self.columns):
            return "partial"
        return "traced"

    def as_dict(self) -> dict:
        return {"query": self.name, "status": self.status, "notes": list(self.notes),
                "columns": [c.as_dict() for c in self.columns]}


@dataclass
class _Trace:
    origins: list[Origin] = field(default_factory=list)
    touches: list[Touch] = field(default_factory=list)
    unknown: str | None = None

    def then(self, touch: Touch | None) -> "_Trace":
        if touch is not None:
            self.touches.append(touch)
        return self


def _merge(traces: list[_Trace]) -> _Trace:
    out = _Trace()
    for t in traces:
        out.origins += [o for o in t.origins if o not in out.origins]
        out.touches += [x for x in t.touches if x not in out.touches]
        out.unknown = out.unknown or t.unknown
    return out


def columns_in(e: ir.Expr) -> list[str]:
    """The columns an expression reads, in order of first use."""
    found: list[str] = []

    def walk(x: object) -> None:
        if isinstance(x, ir.Col):
            if x.name not in found:
                found.append(x.name)
        elif isinstance(x, ir.Expr):
            for v in vars(x).values():
                walk(v)
        elif isinstance(x, tuple):
            for v in x:
                walk(v)

    walk(e)
    return found


_BINDING = re.compile(r'^\s*(?:#"(?:[^"]|"")*"|[^=\s]+)\s*=\s*([A-Za-z_][\w.]*)\s*\(')


def _connector(bindings: list[str]) -> str | None:
    """The function the first raw M source step calls, e.g. Excel.Workbook."""
    for b in bindings:
        m = _BINDING.match(b)
        if m:
            return m.group(1)
    return None


def _binding_names(bindings: list[str]) -> list[str]:
    names = []
    for b in bindings:
        m = re.match(r'^\s*(#"(?:[^"]|"")*"|[^=\s]+)\s*=', b)
        if m:
            n = m.group(1)
            names.append(n[2:-1].replace('""', '"') if n.startswith('#"') else n)
    return names


_TEMP_QUOTED = re.compile(r"`__pbt_((?:[^`]|``)*)`")
_TEMP_PLAIN = re.compile(r"\b__pbt_(\w+)")


def tidy(touches: list[Touch]) -> list[Touch]:
    """Leave out the renames pbt adds around temporary names, which say nothing about the column.

    ``pbt build`` adds a column as ``__pbt_Region`` and renames it ``Region``
    afterwards, or expands a joined ``Name`` as ``c.Name`` and renames it back,
    when it can't see the table's columns (see the README). Those renames go,
    and the temporary name is shown as the final one.
    """
    out: list[Touch] = []
    for t in touches:
        if t.rename and t.rename[0].startswith("__pbt_"):
            continue
        if t.rename:
            last = next((i for i in range(len(out) - 1, -1, -1) if out[i].rename), None)
            if last is not None and out[last].rename == (t.rename[1], t.rename[0]):
                del out[last]  # renamed there and back
                continue
        what = _TEMP_PLAIN.sub(r"\1", _TEMP_QUOTED.sub(r"`\1`", t.what))
        out.append(t if what == t.what else Touch(t.query, t.step, what, t.category, t.rename))
    return out


def _raw_touch(q: ir.Query) -> Touch:
    names = _binding_names(q.tail.bindings)
    span = f" up to \"{names[-1]}\"" if len(names) > 1 else ""
    return Touch(q.name, names[0] if names else q.tail.body.strip(),
                 f"raw M from here{span}; pbt can't tell what it does to this column", "raw")


class Tracer:
    """Traces the columns of queries.

    ``plan`` returns another query's plan by name (None when the model has no
    such query, or it's a parameter); ``lookup`` its columns; ``last_refresh``
    the columns the model's TMDL lists for it.
    """

    def __init__(self, plan: Callable[[str], ir.Query | None] | None = None,
                 lookup: ColumnLookup | None = None,
                 last_refresh: Callable[[str], list[str] | None] | None = None):
        self.plan = plan or (lambda name: None)
        self.lookup = lookup
        self.last_refresh = last_refresh or (lambda name: None)
        self._plans: dict[str, ir.Query | None] = {}
        self._active: set[str] = set()

    # ------------------------------------------------------------------ queries
    def query(self, q: ir.Query) -> QueryLineage:
        """The lineage of every column ``q`` returns."""
        result = QueryLineage(q.name)
        if q.output is None or not q.steps:
            reason = "; ".join(str(f) for f in q.flags) or "pbt couldn't read it"
            result.notes.append(f"no steps pbt can follow: {reason}")
            return result
        start = q.tail.after if q.tail else q.output
        at_start = step_columns(q, start, self.lookup)
        names = self.last_refresh(q.name) if q.tail else None
        if q.tail:
            raw = _binding_names(q.tail.bindings)
            result.notes.append(
                f"the steps after \"{start}\" are raw M ({', '.join(raw) or q.tail.body.strip()}); "
                "columns are traced from there, and those steps may still change them")
            if names is None:
                result.notes.append("the model has no column list for this query (refresh it in Desktop), "
                                    f"so these are the columns of \"{start}\"")
        if names is None:
            names = self._output_columns(q)
        if names is None:
            names = list(at_start.names) + ([OTHER] if not at_start.complete else [])
            if not at_start.complete:
                result.notes.append("pbt can't list every column of its source, so * stands for the rest; "
                                    "refresh the model in Desktop, or select the columns, to list them")
        self._active.add(q.name)
        try:
            for col in names:
                if q.tail and at_start.complete and col != OTHER and col not in at_start.names:
                    result.columns.append(ColumnLineage(col, unknown="made by the raw M steps"))
                    continue
                t = self._trace(q, start, col, ())
                if q.tail:
                    t.then(_raw_touch(q))
                result.columns.append(ColumnLineage(col, t.origins, tidy(t.touches), t.unknown))
        finally:
            self._active.discard(q.name)
        return result

    def _output_columns(self, q: ir.Query) -> list[str] | None:
        return query_columns(q, self.lookup, self.last_refresh(q.name))

    def _other(self, name: str) -> ir.Query | None:
        if name not in self._plans:
            try:
                self._plans[name] = self.plan(name)
            except (ir.Unsupported, ValueError):
                self._plans[name] = None
        return self._plans[name]

    def _query_column(self, name: str, col: str, via: tuple[str, ...]) -> _Trace:
        """Trace ``col`` of another query, or stop at it when pbt can't follow."""
        q = self._other(name) if name not in self._active else None
        if q is None or q.output is None or not q.steps:
            return _Trace([Origin("query", name, col, via)])
        start = q.tail.after if q.tail else q.output
        if q.tail:
            cols = step_columns(q, start, self.lookup)
            if col != OTHER and cols.complete and col not in cols.names:
                # Made by the raw M at the end of that query.
                return _Trace([Origin("query", name, col, via)])
        self._active.add(name)
        try:
            trace = self._trace(q, start, col, via + (name,))
            return trace.then(_raw_touch(q)) if q.tail else trace
        finally:
            self._active.discard(name)

    # -------------------------------------------------------------------- steps
    def _trace(self, q: ir.Query, step_name: str, col: str, via: tuple[str, ...]) -> _Trace:
        step = q.step(step_name)
        op = step.op

        def touch(what: str, category: str, rename: tuple[str, str] | None = None) -> Touch:
            return Touch(q.name, step.name, what, category, rename)

        def up(c: str = col, name: str | None = None) -> _Trace:
            return self._trace(q, name or step.input, c, via)

        def gone(why: str) -> _Trace:
            return _Trace(unknown=f"step \"{step.name}\" {why}")

        if isinstance(op, ir.SourceTable):
            return _Trace([Origin("table", ir.dotted(op.catalog, op.schema, op.table), col, via)])
        if isinstance(op, ir.SourceQuery):
            return self._query_column(op.name, col, via)
        if isinstance(op, ir.SourcePrelude):
            return _Trace([Origin("source", step.name, col, via, _connector(op.bindings))])

        if isinstance(op, ir.AddColumn) and col == op.name:
            refs = columns_in(op.expr)
            if op.expr == ir.Col(refs[0] if refs else ""):
                return up(refs[0]).then(touch(f"copy of {emit_sql.ident(refs[0])}", "rename"))
            what = emit_sql.expr(op.expr)
            if op.type:
                what = f"CAST({what} AS {emit_sql.SQL_TYPES[op.type]})"
            what += f" AS {emit_sql.ident(op.name)}"
            return _merge([up(r) for r in refs]).then(touch(what, "derive" if refs else "generate"))
        if isinstance(op, ir.AddIndex) and col == op.name:
            return _Trace().then(touch(emit_sql.index_value(op), "generate"))
        if isinstance(op, ir.ReplaceColumns):
            for c, e in op.items:
                if c == col:
                    return up().then(touch(emit_sql.expr(e), "derive"))
        if isinstance(op, ir.ChangeTypes):
            for c, t in op.pairs:
                if c == col:
                    return up().then(touch(f"type {emit_sql.SQL_TYPES[t]}", "type"))
        if isinstance(op, ir.RenameColumns):
            for old, new in op.pairs:
                if new == col:
                    return up(old).then(touch(f"renamed from {emit_sql.ident(old)}", "rename", (old, new)))
            if col in (old for old, _ in op.pairs):
                return gone(f"renames {col} away")
        if isinstance(op, ir.SelectColumns) and col not in op.columns:
            return _Trace() if col == OTHER else gone(f"doesn't keep {col}")
        if isinstance(op, ir.RemoveColumns) and col in op.columns:
            return gone(f"removes {col}")
        if isinstance(op, ir.Group):
            if col in op.keys:
                return up()
            for a in op.aggregates:
                if a.name == col:
                    trace = up(a.column) if a.column else _Trace()
                    return trace.then(touch(emit_sql.aggregate(a), "aggregate"))
            return _Trace() if col == OTHER else gone(f"doesn't return {col}")
        if isinstance(op, ir.FillDown) and col in op.columns:
            order = ", ".join(emit_sql.ident(c) + (" DESC" if d else "") for c, d in op.order)
            return up().then(touch(f"filled {'up' if op.up else 'down'} (in order of {order})", "derive"))
        if isinstance(op, ir.Unpivot) and col in (op.attribute, op.value):
            traces = [up(c) for c in op.columns]
            what = (f"names of the unpivoted columns ({', '.join(emit_sql.ident(c) for c in op.columns)})"
                    if col == op.attribute else
                    f"values of the unpivoted columns ({', '.join(emit_sql.ident(c) for c in op.columns)})")
            return _merge(traces).then(touch(what, "derive"))
        if isinstance(op, ir.Unpivot) and col in op.columns:
            return gone(f"unpivots {col} into rows")
        if isinstance(op, ir.Join):
            for c, new in op.columns:
                if new == col:
                    trace = up(c, op.right)
                    return trace.then(touch(f"renamed from {emit_sql.ident(c)}", "rename", (c, new)) if c != new else None)
            return up()
        if isinstance(op, ir.Combine):
            branches = [step.input, *op.others]
            traces = []
            for b in branches:
                cols = step_columns(q, b, self.lookup)
                if col != OTHER and cols.complete and col not in cols.names:
                    continue  # M fills it with null for this input
                traces.append(up(name=b))
            if not traces:
                return gone(f"has no input with {col}")
            return _merge(traces).then(touch(f"appended from {len(branches)} inputs", "append"))
        return up()


# --------------------------------------------------------------------- text output
def format_lineage(results: list[QueryLineage], icons: dict[str, str]) -> list[str]:
    lines: list[str] = []
    for r in results:
        if lines:
            lines.append("")
        lines.append(f"{icons.get(r.status, '?')} {r.name}  {r.status}")
        for n in r.notes:
            lines.append(f"    note: {n}")
        width = max((len(c.column) for c in r.columns), default=0)
        for c in r.columns:
            name = c.column.ljust(width)
            if c.unknown:
                lines.append(f"    {name}  ? {c.unknown}")
                continue
            sources = ", ".join(str(o) for o in c.origins) or "no source column"
            lines.append(f"    {name}  ← {sources}")
            for t in c.touches:
                lines.append(f"    {' ' * width}      {t.label(r.name)}")
    return lines
