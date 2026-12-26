"""Work out which columns each step of a plan returns, as far as the plan shows it."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from . import ir

# Query name -> the columns that query returns, or None when they aren't known.
ColumnLookup = Callable[[str], "list[str] | None"]


@dataclass
class Columns:
    """The columns a step is known to return.

    When ``complete`` is False the step reads a source pbt can't see into:
    ``names`` are then only the columns the plan mentions, and ``gone`` the ones
    it removes or renames.
    """

    names: list[str] = field(default_factory=list)
    complete: bool = False
    gone: set[str] = field(default_factory=set)

    def add(self, *names: str) -> None:
        for n in names:
            if n not in self.names:
                self.names.append(n)
            self.gone.discard(n)

    def remove(self, *names: str) -> None:
        self.names = [n for n in self.names if n not in names]
        if not self.complete:
            self.gone.update(names)


def step_columns(q: ir.Query, step_name: str, lookup: ColumnLookup | None = None) -> Columns:
    """The columns step ``step_name`` returns. ``lookup`` answers for other queries in the model."""
    step = q.step(step_name)
    op = step.op
    if isinstance(op, ir.SourceQuery):
        names = lookup(op.name) if lookup else None
        return Columns(list(names), complete=True) if names is not None else Columns()
    if isinstance(op, ir.SOURCE_OPS):
        return Columns()
    if isinstance(op, ir.SelectColumns):
        return Columns(list(op.columns), complete=True)
    if isinstance(op, ir.Group):
        return Columns([*op.keys, *(a.name for a in op.aggregates)], complete=True)

    cols = step_columns(q, step.input, lookup)
    if isinstance(op, (ir.AddColumn, ir.AddIndex)):
        cols.add(op.name)
    elif isinstance(op, ir.RemoveColumns):
        cols.remove(*op.columns)
    elif isinstance(op, ir.RenameColumns):
        new = dict(op.pairs)
        cols.add(*new)  # a renamed column must have been there
        names = [new.get(n, n) for n in cols.names]
        cols.remove(*new)
        cols.names = names
        cols.gone.difference_update(names)
    elif isinstance(op, ir.ReorderColumns):
        if cols.complete:
            cols.names = ir.reorder(cols.names, op.columns)
        else:
            cols.add(*op.columns)  # a listed column must have been there
    elif isinstance(op, ir.Unpivot):
        if cols.complete:
            cols.names = ir.unpivot(cols.names, op)
        else:
            cols.remove(*op.columns)
            cols.add(op.attribute, op.value)
    elif isinstance(op, ir.ReplaceColumns):
        cols.add(*(c for c, _ in op.items))
    elif isinstance(op, ir.FillDown):
        cols.add(*op.columns)  # a filled column must have been there
    elif isinstance(op, ir.DistinctBy):
        cols.add(*op.columns)  # a compared column must have been there
    elif isinstance(op, ir.ChangeTypes):
        cols.add(*(c for c, _ in op.pairs))
    elif isinstance(op, ir.Join):
        cols.add(*op.left_keys, *(new for _, new in op.columns))
    elif isinstance(op, ir.Combine):
        for other in (step_columns(q, o, lookup) for o in op.others):
            # A column is only gone when no input still has it.
            gone = {n for n in cols.gone | other.gone
                    if (n in cols.gone or cols.complete) and (n in other.gone or other.complete)}
            cols = Columns(cols.names + [n for n in other.names if n not in cols.names],
                           cols.complete and other.complete, gone)
            cols.gone.difference_update(cols.names)
    return cols


def query_columns(q: ir.Query, lookup: ColumnLookup | None = None,
                  last_refresh: list[str] | None = None) -> list[str] | None:
    """The columns a whole query returns, or None when pbt can't tell.

    The plan decides where it can. Where it reads a source pbt can't see into,
    ``last_refresh`` (the columns the model has for it) fills in the rest,
    updated with the columns the plan adds, renames or removes.
    """
    if q.tail is not None or q.output is None:
        return last_refresh  # ends in raw M, which can return anything
    cols = step_columns(q, q.output, lookup)
    if cols.complete:
        return cols.names
    if last_refresh is None:
        return None
    return [n for n in last_refresh if n not in cols.gone] + [n for n in cols.names if n not in last_refresh]
