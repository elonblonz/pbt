"""Runs a plan on small in-memory tables, as strictly as Power Query would.

A missing column, or two columns with the same name, is an error here too, so
tests can check what a compiled query returns instead of how its M is spelled.
"""

from __future__ import annotations

from itertools import groupby

from pbt import ir


class PlanError(Exception):
    """What would be a refresh error in Power Query."""


class Table:
    def __init__(self, columns, rows):
        self.columns = list(columns)
        self.rows = [dict(zip(self.columns, r)) if not isinstance(r, dict) else r for r in rows]
        if len(set(self.columns)) != len(self.columns):
            raise PlanError(f"duplicate column names: {self.columns}")

    def need(self, names):
        for n in names:
            if n not in self.columns:
                raise PlanError(f"the column '{n}' wasn't found; there is {self.columns}")

    def tuples(self, *columns):
        self.need(columns)
        return [tuple(r[c] for c in (columns or self.columns)) for r in self.rows]


def _cast(v, typ):
    if v is None:
        return None
    return {"int": int, "number": float, "text": str}[typ](v)


def value(e: ir.Expr, row: dict):
    if isinstance(e, ir.Col):
        if e.name not in row:
            raise PlanError(f"the field '{e.name}' wasn't found; there is {list(row)}")
        return row[e.name]
    if isinstance(e, ir.Lit):
        return e.value
    if isinstance(e, ir.IsNull):
        return (value(e.operand, row) is None) != e.negated
    if isinstance(e, ir.Not):
        v = value(e.operand, row)
        return None if v is None else not v
    if isinstance(e, ir.Cast):
        return _cast(value(e.operand, row), e.type)
    if isinstance(e, ir.BinOp):
        a, b = value(e.left, row), value(e.right, row)
        if e.op == "and":
            return bool(a) and bool(b)
        if e.op == "or":
            return bool(a) or bool(b)
        if a is None or b is None:
            return None
        return {"=": lambda: a == b, "<>": lambda: a != b, ">": lambda: a > b, "<": lambda: a < b,
                ">=": lambda: a >= b, "<=": lambda: a <= b, "+": lambda: a + b, "-": lambda: a - b,
                "*": lambda: a * b, "concat": lambda: a + b}[e.op]()
    if isinstance(e, ir.Case):
        return value(e.then, row) if value(e.cond, row) else value(e.else_, row)
    if isinstance(e, ir.Call):
        args = [value(a, row) for a in e.args]
        if e.name == "coalesce":
            return next((a for a in args if a is not None), None)
        if args[0] is None:
            return None
        return {"upper": str.upper, "lower": str.lower, "trim": str.strip}[e.name](args[0])
    raise TypeError(f"plan_runner can't evaluate {e!r}")


def _join(op: ir.Join, left: Table, right: Table) -> Table:
    left.need(op.left_keys)
    right.need([*op.right_keys, *(c for c, _ in op.columns)])
    columns = left.columns + [n for _, n in op.columns]
    rows, matched = [], set()
    for lrow in left.rows:
        hits = [i for i, r in enumerate(right.rows)
                if all(lrow[a] == r[b] for a, b in zip(op.left_keys, op.right_keys))]
        matched.update(hits)
        if op.kind == "left_anti":
            rows += [] if hits else [lrow]
            continue
        rows += [{**lrow, **{n: right.rows[i][c] for c, n in op.columns}} for i in hits]
        if not hits and op.kind in ("left", "full"):
            rows.append({**lrow, **{n: None for _, n in op.columns}})
    if op.kind in ("right", "full"):
        rows += [{**{c: None for c in left.columns}, **{n: r[c] for c, n in op.columns}}
                 for i, r in enumerate(right.rows) if i not in matched]
    return Table(columns, rows)


def _aggregate(a: ir.Aggregate, rows: list[dict]):
    if a.func == "count_star":
        return len(rows)
    vals = [r[a.column] for r in rows if r[a.column] is not None]
    if a.func == "count":
        return len(vals)
    return {"sum": sum, "min": min, "max": max}[a.func](vals) if vals else None


def _step(op: ir.Op, t: Table, done: dict[str, Table]) -> Table:
    if isinstance(op, ir.Filter):
        return Table(t.columns, [r for r in t.rows if value(op.predicate, r) is True])
    if isinstance(op, ir.AddColumn):
        return Table([*t.columns, op.name], [{**r, op.name: value(op.expr, r)} for r in t.rows])
    if isinstance(op, ir.ReplaceColumns):
        t.need(c for c, _ in op.items)
        return Table(t.columns, [{**r, **{c: value(e, {c: r[c]}) for c, e in op.items}} for r in t.rows])
    if isinstance(op, ir.ChangeTypes):
        t.need(c for c, _ in op.pairs)
        return Table(t.columns, [{**r, **{c: _cast(r[c], typ) for c, typ in op.pairs}} for r in t.rows])
    if isinstance(op, (ir.SelectColumns, ir.RemoveColumns)):
        t.need(op.columns)
        keep = op.columns if isinstance(op, ir.SelectColumns) else [c for c in t.columns if c not in op.columns]
        return Table(keep, [{c: r[c] for c in keep} for r in t.rows])
    if isinstance(op, ir.ReorderColumns):
        t.need(op.columns)
        order = ir.reorder(t.columns, op.columns)
        return Table(order, [{c: r[c] for c in order} for r in t.rows])
    if isinstance(op, ir.Unpivot):
        if op.keep is not None:  # Table.UnpivotOtherColumns works out the columns at each refresh
            t.need(op.keep)
            op = ir.Unpivot([c for c in t.columns if c not in op.keep], op.attribute, op.value)
        t.need(op.columns)
        rows = [{**{c: r[c] for c in t.columns if c not in op.columns}, op.attribute: c, op.value: r[c]}
                for r in t.rows for c in op.columns if r[c] is not None]
        return Table(ir.unpivot(t.columns, op), rows)
    if isinstance(op, ir.RenameColumns):
        t.need(a for a, _ in op.pairs)
        new = dict(op.pairs)
        return Table([new.get(c, c) for c in t.columns], [{new.get(c, c): v for c, v in r.items()} for r in t.rows])
    if isinstance(op, ir.Sort):
        t.need(c for c, _ in op.keys)
        rows = list(t.rows)
        for c, desc in reversed(op.keys):
            rows.sort(key=lambda r: (r[c] is not None, r[c]), reverse=desc)
        return Table(t.columns, rows)
    if isinstance(op, ir.AddIndex):  # numbers the rows in the order they arrive, as M does
        t.need(c for c, _ in op.order)
        return Table([*t.columns, op.name],
                     [{**r, op.name: op.start + i * op.increment} for i, r in enumerate(t.rows)])
    if isinstance(op, ir.FillDown):  # fills in the order rows arrive, as M does
        t.need([*op.columns, *(c for c, _ in op.order)])
        rows = [dict(r) for r in t.rows]
        seen: dict = {}
        for r in (reversed(rows) if op.up else rows):
            for c in op.columns:
                if r[c] is None:
                    r[c] = seen.get(c)
                else:
                    seen[c] = r[c]
        return Table(t.columns, rows)
    if isinstance(op, ir.Limit):
        return Table(t.columns, t.rows[:op.count])
    if isinstance(op, ir.DistinctBy):  # keeps the first row of each group in the order rows arrive, as M does
        t.need([*op.columns, *(c for c, _ in op.order)])
        first: dict = {}
        for r in t.rows:
            first.setdefault(tuple(r[c] for c in op.columns), r)
        return Table(t.columns, list(first.values()))
    if isinstance(op, ir.Distinct):
        return Table(t.columns, list({tuple(r.items()): r for r in t.rows}.values()))
    if isinstance(op, ir.Group):
        t.need([*op.keys, *(a.column for a in op.aggregates if a.column)])
        key = lambda r: tuple(r[k] for k in op.keys)  # noqa: E731
        nulls_first = lambda r: [(v is not None, v) for v in key(r)]  # noqa: E731
        groups = [(k, list(g)) for k, g in groupby(sorted(t.rows, key=nulls_first), key)]
        return Table([*op.keys, *(a.name for a in op.aggregates)],
                     [(*k, *(_aggregate(a, g) for a in op.aggregates)) for k, g in groups])
    if isinstance(op, ir.Join):
        return _join(op, t, done[op.right])
    raise TypeError(f"plan_runner can't run {op!r}")


def run(q: ir.Query, tables: dict[str, Table]) -> Table:
    """The table a plan returns; ``tables`` are the source tables and queries by name."""
    done: dict[str, Table] = {}
    for s in q.steps:
        if isinstance(s.op, ir.SOURCE_OPS):
            done[s.name] = tables[s.op.dotted if isinstance(s.op, ir.SourceTable) else getattr(s.op, "name", s.name)]
        else:
            done[s.name] = _step(s.op, done[s.input], done)
    return done[q.output]
