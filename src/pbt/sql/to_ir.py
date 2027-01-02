"""Spark SQL -> shared plan.

Accepts either SQL that ``pbt import`` generated (one CTE per Power Query step)
or SQL written by hand. Each SELECT is broken into Power Query-shaped steps in
SQL's logical order: FROM/JOIN -> WHERE -> GROUP BY -> HAVING -> SELECT ->
DISTINCT -> ORDER BY -> LIMIT.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp

from .. import ir
from ..columns import ColumnLookup, Columns, step_columns
from ..emit.sql import UNTRANSLATED
from ..ir import Unsupported
from ..m.connection import binding_names
from ..m.parser import MParseError
from .resolve import JoinedTable, conjuncts, lateral_aliases, own_columns, qualify

_SOURCE_BLOCK = re.compile(r"/\*\s*pbt:source[ \t]+(?P<name>[^\n]+)\n(?P<body>.*?)\*/", re.S)
_RAW_BLOCK = re.compile(r"/\*\s*pbt:raw-m(?:[ \t]+after[ \t]+(?P<after>[^\n]+))?\n(?P<body>.*?)\*/", re.S)
_CONNECTION = re.compile(r"^--\s*pbt:connection\s+(?P<m>.+)$", re.M)
_NO_SCHEMAS = re.compile(r"^--\s*pbt:lakehouse\s+no-schemas\s*$", re.M)
_STEP = re.compile(r'^--\s*pbt:step\s+(?:#"(?P<quoted>(?:[^"]|"")*)"|(?P<bare>\S+))\s*=\s*(?P<ref>.+?)\s*$', re.M)
_VIEW = re.compile(r"^--\s*pbt:view\s+(?P<name>.+?)\s*$", re.M)
_REORDER = re.compile(r"^--\s*pbt:reorder\s+(?P<name>.+?)\s*$", re.M)
_UNTYPED_INDEX = re.compile(r"^--\s*pbt:untyped-index\s+(?P<name>.+?)\s*$", re.M)
_UNPIVOT_OTHERS = re.compile(r"^--\s*pbt:unpivot-others\s+(?P<name>.+?)(?:\s+keep\s+\{(?P<keep>.*)\})?\s*$", re.M)
_M_TEXT = re.compile(r'"((?:[^"]|"")*)"')
_QUERY_NAME = re.compile(r"^--\s*pbt: query (?P<q>'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\")", re.M)

SQL_TYPES = {
    "TEXT": "text", "VARCHAR": "text", "CHAR": "text", "NVARCHAR": "text",
    "DOUBLE": "number", "FLOAT": "number", "REAL": "number",
    "BIGINT": "int", "INT": "int", "SMALLINT": "int", "TINYINT": "int",
    "DECIMAL": "decimal", "DATE": "date", "TIMESTAMP": "datetime", "TIMESTAMPNTZ": "datetime",
    "TIMESTAMPLTZ": "datetime", "TIMESTAMPTZ": "datetime", "DATETIME": "datetime", "BOOLEAN": "bool",
}

AGG_FUNCS = {exp.Sum: "sum", exp.Avg: "avg", exp.Min: "min", exp.Max: "max"}


def _unindent(text: str) -> str:
    lines = text.rstrip().splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    indents = [len(l) - len(l.lstrip()) for l in lines if l.strip()]
    cut = min(indents) if indents else 0
    return "\n".join(l[cut:] for l in lines)


def _parse_let(text: str):
    """Split a stored `let ... in ...` back into raw bindings and body."""
    from ..m import ast as m
    from ..m.parser import parse

    tree = parse(text)
    if not isinstance(tree, m.Let):
        return [], tree.raw
    return [b.raw for b in tree.bindings], tree.body.raw


class _Compiler:
    def __init__(self, sql: str, name: str | None, lookup: ColumnLookup | None = None):
        self.lookup = lookup
        self.q = ir.Query(name=name or "Query")
        self.taken: set[str] = set()
        self.ctes: dict[str, str] = {}  # CTE name -> step name
        self.preludes: dict[str, list[str]] = {}
        self.sources: dict[tuple, str] = {}
        self.tail_tables: dict[tuple, str] = {}  # (catalog, schema, table) -> the raw M's name for it
        self.sql = self.read_metadata(sql)

    # ---------------------------------------------------------- metadata
    def read_metadata(self, sql: str) -> str:
        mt = _QUERY_NAME.search(sql)
        if mt and self.q.name == "Query":
            self.q.name = mt.group("q")[1:-1]
        mt = _CONNECTION.search(sql)
        if mt:
            self.q.connection = mt.group("m").strip()
        self.no_schemas = bool(_NO_SCHEMAS.search(sql)) and ir.is_lakehouse(self.q.connection)
        self.views = {mt.group("name") for mt in _VIEW.finditer(sql)}
        self.reorders = {mt.group("name") for mt in _REORDER.finditer(sql)}
        self.untyped_indexes = {mt.group("name") for mt in _UNTYPED_INDEX.finditer(sql)}
        # Step name -> the columns it kept when imported (None when the line doesn't say).
        self.unpivot_others = {
            mt.group("name"): None if mt.group("keep") is None
            else [t.replace('""', '"') for t in _M_TEXT.findall(mt.group("keep"))]
            for mt in _UNPIVOT_OTHERS.finditer(sql)}
        for mt in _SOURCE_BLOCK.finditer(sql):
            bindings, _ = _parse_let(_unindent(mt.group("body")))
            self.preludes[mt.group("name").strip()] = bindings
        raw = _RAW_BLOCK.search(sql)
        if raw:
            after = (raw.group("after") or "").strip()
            text = _unindent(raw.group("body"))
            try:
                bindings, body = _parse_let(text)
            except MParseError:
                if after:
                    raise
                # The whole query is M pbt couldn't parse on import: keep it verbatim.
                bindings, body = [], text
            self.q.tail = ir.RawTail(after=after, bindings=bindings, body=body)
            self.read_tail_names(sql)
        sql = _SOURCE_BLOCK.sub("", sql)
        sql = _RAW_BLOCK.sub("", sql)
        return sql

    def read_tail_names(self, sql: str) -> None:
        """Names the raw M relies on: keep them free, and give its tables the names it uses."""
        self.taken.update(binding_names(self.q.tail.bindings))
        for mt in _STEP.finditer(sql):
            name = mt.group("bare") or mt.group("quoted").replace('""', '"')
            self.q.tail_names[name] = mt.group("ref")
            self.taken.add(name)
            kind, _, target = mt.group("ref").partition(" ")
            if kind == "table":
                parts = ir.split_dotted(target)
                self.tail_tables.setdefault((None, *parts) if len(parts) == 2 else tuple(parts), name)

    def add_tail_tables(self) -> None:
        """Tables only the raw M reads aren't in the SQL, so add their steps here."""
        for (catalog, db, name) in self.tail_tables:
            if (catalog, db, name) not in self.sources:
                self.source(exp.Table(this=exp.to_identifier(name), db=exp.to_identifier(db),
                                      catalog=exp.to_identifier(catalog) if catalog else None))
        for name, ref in self.q.tail_names.items():
            kind, _, target = ref.partition(" ")
            if kind in ("step", "merge") and not self.q.has_step(target):
                raise Unsupported(f"the raw M below the SQL still uses '{name}', which comes from the step "
                                  f"'{target}', but the SQL no longer has that step")

    # ------------------------------------------------------------- steps
    def new_step(self, base: str, op: ir.Op, input: str | None) -> str:
        name = ir.unique_name(base, self.taken)
        self.taken.add(name)
        self.q.steps.append(ir.Step(name, op, input))
        return name

    def rename_step(self, old: str, new: str) -> None:
        step = self.q.step(old)
        step.name = new
        self.taken.discard(old)
        self.taken.add(new)
        for s in self.q.steps:
            if s.input == old:
                s.input = new
            if isinstance(s.op, ir.Join) and s.op.right == old:
                s.op.right = new
            if isinstance(s.op, ir.Combine):
                s.op.others = [new if o == old else o for o in s.op.others]
        for d in (self.sources, self.ctes):
            for k, v in d.items():
                if v == old:
                    d[k] = new

    def compile(self) -> ir.Query:
        statements = [s for s in sqlglot.parse(self.sql, read="databricks") if s is not None]
        if len(statements) != 1:
            raise Unsupported(f"expected exactly one SELECT statement, found {len(statements)}")
        tree = statements[0]
        if self._is_untranslated_placeholder(tree):
            if not (self.q.tail and not self.q.tail.after):
                raise Unsupported(f"SELECT NULL AS {UNTRANSLATED} needs the /* pbt:raw-m */ block "
                                  "that pbt import wrote above it")
            return self.q  # nothing translated: the raw M is the whole query
        if isinstance(tree, exp.SetOperation) and not isinstance(tree, exp.Union):
            raise Unsupported(_SETOP_REASON.format(op=type(tree).__name__.upper()))
        if not isinstance(tree, (exp.Select, exp.Union)):
            raise Unsupported(f"{type(tree).__name__.upper()} queries are not supported yet (only SELECT)")
        with_ = tree.args.get("with") or tree.args.get("with_")
        if with_ is not None:
            for cte in with_.expressions:
                self.taken.add(cte.alias)
            for cte in with_.expressions:
                self.ctes[cte.alias] = self.compile_select(cte.this, cte.alias)
            tree = tree.copy()
            tree.set("with", None)
            tree.set("with_", None)
        out = self.compile_select(tree, None)
        if self.q.tail and self.q.tail.after and out != self.q.tail.after \
                and not self.q.has_step(self.q.tail.after) and out not in self.ctes.values() \
                and not isinstance(self.q.step(out).op, ir.SOURCE_OPS):
            self.rename_step(out, self.q.tail.after)
            out = self.q.tail.after
        self.q.output = out
        self.mark_reorders()
        self.mark_unpivot_others()
        self.mark_untyped_indexes()
        if self.q.tail:
            self.add_tail_tables()
        return self.q

    def mark_reorders(self) -> None:
        """A CTE named in ``-- pbt:reorder`` that lists every column it reads, renaming none, is a reorder."""
        for s in self.q.steps:
            if s.name in self.reorders and isinstance(s.op, ir.SelectColumns) and s.name in self.ctes.values():
                cols = step_columns(self.q, s.input, self.lookup)
                if cols.complete and sorted(cols.names) == sorted(s.op.columns):
                    s.op = ir.ReorderColumns(s.op.columns)

    def mark_untyped_indexes(self) -> None:
        """A plain ROW_NUMBER() CTE named in ``-- pbt:untyped-index`` builds an index without a column type."""
        for s in self.q.steps:
            if s.name in self.untyped_indexes and isinstance(s.op, ir.AddIndex) and s.op.type == "int" \
                    and s.name in self.ctes.values():
                s.op.type = None

    def mark_unpivot_others(self) -> None:
        """A CTE named in ``-- pbt:unpivot-others`` that is an UNPIVOT becomes Table.UnpivotOtherColumns.

        That unpivots whatever the input has besides the kept columns, so it is
        only written when pbt can see the input's columns and they are still the
        kept ones plus the ones the UNPIVOT lists. Otherwise the build writes
        Table.Unpivot with the listed columns, which is what the SQL says, and warns.
        """
        for s in self.q.steps:
            if s.name not in self.unpivot_others or not isinstance(s.op, ir.Unpivot) or s.name not in self.ctes.values():
                continue
            cols = step_columns(self.q, s.input, self.lookup)
            others = [c for c in cols.names if c not in s.op.columns]
            imported = self.unpivot_others[s.name]
            if cols.complete and others and (imported is None or sorted(others) == sorted(imported)):
                s.op.keep = others
                continue
            if not cols.complete:
                why = "pbt can't see every column it reads"
            else:
                new = [c for c in others if c not in imported]
                why = (f"its input now also has {', '.join(new)}, which the UNPIVOT doesn't list" if new
                       else f"its input no longer has {', '.join(c for c in imported if c not in others)}")
            self.q.warnings.append(
                f"{s.name}: {why}, so pbt wrote Table.Unpivot with the columns the UNPIVOT lists rather than "
                "Table.UnpivotOtherColumns; add any column that should be unpivoted to the list")

    @staticmethod
    def _is_untranslated_placeholder(tree: exp.Expression) -> bool:
        if not isinstance(tree, exp.Select) or tree.args.get("from") or tree.args.get("from_"):
            return False
        items = tree.expressions
        return (len(items) == 1 and isinstance(items[0], exp.Alias)
                and isinstance(items[0].this, exp.Null) and items[0].alias == UNTRANSLATED)

    # ------------------------------------------------------------ sources
    def source(self, node: exp.Expression) -> tuple[str, str]:
        """Resolve a FROM/JOIN item, with any UNPIVOT after it, to (step name, alias)."""
        step, alias = self.source_table(node)
        for pivot in node.args.get("pivots") or []:
            step = self.compile_unpivot(pivot, step)
            if pivot.alias:
                alias = pivot.alias
        return step, alias

    def compile_unpivot(self, pivot: exp.Pivot, cur: str) -> str:
        """``UNPIVOT (value FOR attribute IN (a, b))`` -> Table.Unpivot."""
        if not pivot.args.get("unpivot"):
            raise Unsupported("PIVOT is not supported yet; it depends on the values in the data")
        if pivot.args.get("include_nulls"):
            raise Unsupported("UNPIVOT INCLUDE NULLS: Power Query's unpivot always leaves out null values; "
                              "drop INCLUDE NULLS, or replace the nulls before unpivoting")
        values, fields = pivot.expressions, pivot.args.get("fields") or []
        # Older sqlglot parses the value column as a Column, newer as an Identifier.
        if len(values) != 1 or not isinstance(values[0], (exp.Identifier, exp.Column)) or len(fields) != 1:
            raise Unsupported("UNPIVOT into several value columns is not supported; Power Query unpivots "
                              "into one attribute and one value column")
        value, attribute = values[0].name, fields[0].this.name
        columns = []
        for item in fields[0].expressions:
            if isinstance(item, exp.PivotAlias):
                raise Unsupported(f"UNPIVOT … IN ({item.sql(dialect='databricks')}): Power Query names each "
                                  "attribute after its column; rename the column before the UNPIVOT instead")
            if not isinstance(item, exp.Column):
                raise Unsupported(f"UNPIVOT … IN ({item.sql(dialect='databricks')}): expected column names")
            if item.name in columns:
                raise Unsupported(f"UNPIVOT lists the column {item.name} twice")
            columns.append(item.name)
        if attribute == value:
            raise Unsupported(f"UNPIVOT names the attribute and the value column both {attribute}")
        cols = step_columns(self.q, cur, self.lookup)
        if cols.complete:
            missing = [c for c in columns if c not in cols.names]
            if missing:
                raise Unsupported(f"UNPIVOT … IN: there is no column {missing[0]} to unpivot")
            clash = next((c for c in (attribute, value) if c in cols.names and c not in columns), None)
            if clash is not None:
                raise Unsupported(f"UNPIVOT: the table already has a column {clash}; name the new column "
                                  "differently, or remove the old one first")
        else:
            gone = next((c for c in columns if c in cols.gone), None)
            if gone is not None:
                raise Unsupported(f"UNPIVOT … IN: the column {gone} was removed or renamed before this")
        return self.new_step("Unpivoted Columns", ir.Unpivot(columns, attribute, value), cur)

    def source_table(self, node: exp.Expression) -> tuple[str, str]:
        """Resolve a FROM/JOIN table or subquery to (step name, alias)."""
        if isinstance(node, exp.Subquery):
            step = self.compile_select(node.this, None)
            return step, node.alias or step
        if not isinstance(node, exp.Table):
            raise Unsupported(f"{node.sql(dialect='databricks')} is not a supported table source")
        name, db, catalog = node.name, node.args.get("db"), node.args.get("catalog")
        db = db.name if db is not None else None
        catalog = catalog.name if catalog is not None else None
        alias = node.alias or name
        databricks = ir.is_databricks(self.q.connection)
        if catalog is not None and not databricks:
            raise Unsupported(f"{catalog}.{db}.{name}: three-part names (catalog.schema.table) need a "
                              "Databricks connection, e.g. -- pbt:connection Databricks.Catalogs(\"host\", "
                              "\"http-path\", [Catalog=null, Database=null, EnableAutomaticProxyDiscovery=null])")
        if databricks and db is not None and catalog is None:
            raise Unsupported(f"{db}.{name}: on a Databricks connection, name tables as catalog.schema.table")
        if db is None and name in self.ctes:
            return self.ctes[name], alias
        key = (catalog, db, name)
        if key in self.sources:
            return self.sources[key], alias
        if db is None and name in self.preludes:
            step = name
            self.taken.add(step)
            self.q.steps.append(ir.Step(step, ir.SourcePrelude(self.preludes[name])))
        elif catalog is not None:
            table = ir.SourceTable(db, name, catalog=catalog)
            if table.dotted in self.views:
                table.kind = "View"
            step = self.new_table(key, table)
        elif db is not None:
            if self.no_schemas and db != ir.DEFAULT_SCHEMA:
                raise Unsupported(f"{db}.{name}: the line '-- pbt:lakehouse no-schemas' says this lakehouse has no "
                                  f"schemas, so name its tables {ir.DEFAULT_SCHEMA}.<table>; delete the line if "
                                  "the lakehouse does have schemas")
            table = ir.SourceTable(None if self.no_schemas else db, name)
            step = self.new_table(key, table)
        else:
            step = name
            self.taken.add(step)
            self.q.steps.append(ir.Step(step, ir.SourceQuery(name)))
        self.sources[key] = step
        return step, alias

    def new_table(self, key: tuple, table: ir.SourceTable) -> str:
        name = self.tail_tables.get(key)
        if name is None:
            return self.new_step(table.default_step_name, table, None)
        self.q.steps.append(ir.Step(name, table))  # already reserved in self.taken
        return name

    # ------------------------------------------------------------ selects
    def compile_select(self, sel: exp.Expression, target: str | None) -> str:
        while isinstance(sel, (exp.Subquery, exp.Paren)):
            sel = sel.this
        if sel.args.get("with") or sel.args.get("with_"):
            raise Unsupported("WITH inside a subquery or CTE is not supported yet; move its CTEs to the top of the query")
        if isinstance(sel, exp.Union):
            return self.compile_union(sel, target)
        if isinstance(sel, exp.SetOperation):
            raise Unsupported(_SETOP_REASON.format(op=type(sel).__name__.upper()))
        if not isinstance(sel, exp.Select):
            raise Unsupported(f"{type(sel).__name__.upper()} is not supported yet (only SELECT)")
        for key in ("windows", "laterals", "pivots", "offset"):
            if sel.args.get(key):
                raise Unsupported(f"{key.upper()} is not supported yet")
        from_ = sel.args.get("from") or sel.args.get("from_")
        if from_ is None:
            raise Unsupported("a SELECT without FROM is not supported")
        self.check_windows(sel)
        first_new = len(self.q.steps)
        cur, left_alias = self.source(from_.this)
        scope = _Scope(left_alias, _stars(sel))

        for join, right, ralias, source_steps in self.join_sources(sel, cur, left_alias):
            self.q.steps += source_steps
            cur = self.compile_join(sel, join, cur, right, ralias, scope)
        scope.check_stars()

        where = sel.args.get("where")
        if where is not None:
            cur = self.new_step("Filtered Rows", ir.Filter(self.expr(where.this, scope)), cur)

        group = sel.args.get("group")
        has_agg = any(_has_aggregate(p) for p in sel.expressions)
        grouped = group is not None or has_agg
        if sel.args.get("qualify") is not None:
            cur = self.compile_qualify(sel, cur, scope, grouped)
        projected_from, first_projection = cur, len(self.q.steps)
        if grouped:
            cur, output = self.compile_group(sel, cur, scope)
        else:
            if sel.args.get("having"):
                raise Unsupported("HAVING without GROUP BY")
            cur, output = self.compile_projection(sel, cur, scope)

        order = sel.args.get("order")
        if order is not None:
            unselected = [c for c in (o.this for o in order.expressions)
                          if isinstance(c, exp.Column) and output.find(c, scope) is None]
            if unselected:
                if grouped or sel.args.get("distinct"):
                    raise Unsupported(f"ORDER BY {unselected[0].sql(dialect='databricks')}: "
                                      "the column isn't in the SELECT list, so add it there")
                # SQL may sort by a column it doesn't return; in M, sort before that column goes.
                self.sort_before(first_projection, projected_from, sel, order, scope)
                order = None

        if sel.args.get("distinct"):
            if sel.args["distinct"].args.get("on"):
                raise Unsupported("DISTINCT ON is not supported")
            cur = self.new_step("Removed Duplicates", ir.Distinct(), cur)

        cur = self.order_and_limit(sel, order, cur, lambda col: output.find(col, scope))
        return self.finish(cur, target, first_new)

    @staticmethod
    def sort_keys(order: exp.Order, column_name) -> list[tuple[str, bool]]:
        keys = []
        for o in order.expressions:
            col = o.this
            if not isinstance(col, exp.Column):
                raise Unsupported(f"ORDER BY {col.sql(dialect='databricks')}: only columns are supported")
            nulls_first = o.args.get("nulls_first")
            if nulls_first is not None and bool(nulls_first) == bool(o.args.get("desc")):
                raise Unsupported(f"ORDER BY {o.sql(dialect='databricks')}: Power Query sorts nulls first going up "
                                  "and last going down; leave out NULLS FIRST / NULLS LAST")
            keys.append((column_name(col), bool(o.args.get("desc"))))
        return keys

    def sort_before(self, index: int, source: str, sel: exp.Select, order: exp.Order, scope: "_Scope") -> None:
        """Sort step ``source`` before the SELECT list's own steps, which start at ``index``."""
        aliases = {p.alias: p.this for p in sel.expressions if isinstance(p, exp.Alias)}

        def input_name(col: exp.Column) -> str:
            node = aliases.get(col.name, col) if not col.table else col
            if not isinstance(node, exp.Column):
                raise Unsupported(f"ORDER BY mixes the computed column {col.name} with a column that isn't in the "
                                  "SELECT list; add that column to the SELECT list, or compute "
                                  f"{col.name} in an earlier CTE")
            return scope.name(node)

        projection = self.q.steps[index:]
        del self.q.steps[index:]
        # An index or a fill sorts the rows its own way, so the ORDER BY sorts them after the last one.
        last = max((k for k, s in enumerate(projection) if isinstance(s.op, (ir.AddIndex, ir.FillDown))),
                   default=None)
        if last is not None:
            self.q.steps.extend(projection[:last + 1])
            source, projection = projection[last].name, projection[last + 1:]
        name = self.new_step("Sorted Rows", ir.Sort(self.sort_keys(order, input_name)), source)
        for step in projection:
            if step.input == source:
                step.input = name
        self.q.steps.extend(projection)

    def order_and_limit(self, node: exp.Expression, order: exp.Order | None, cur: str, column_name) -> str:
        if order is not None:
            cur = self.new_step("Sorted Rows", ir.Sort(self.sort_keys(order, column_name)), cur)

        limit = node.args.get("limit")
        if limit is not None:
            n = limit.expression if limit.expression is not None else limit.this
            if not (isinstance(n, exp.Literal) and not n.is_string):
                raise Unsupported("LIMIT must be a number")
            cur = self.new_step("Kept First Rows", ir.Limit(int(n.this)), cur)
        return cur

    def finish(self, cur: str, target: str | None, first_new: int) -> str:
        """Give the last step a CTE's name, when this SELECT created it."""
        if target is not None:
            created = [s.name for s in self.q.steps[first_new:]]
            if cur in created and not isinstance(self.q.step(cur).op, ir.SourcePrelude):
                if cur != target:
                    self.taken.discard(target)
                    self.rename_step(cur, target)
                cur = target
        return cur

    # ------------------------------------------------------------- unions
    def compile_union(self, node: exp.Union, target: str | None) -> str:
        """UNION ALL -> Table.Combine; UNION (DISTINCT) -> Table.Combine + Table.Distinct."""
        if node.args.get("side") or node.args.get("kind") or node.args.get("on"):
            raise Unsupported("this UNION variant (OUTER / CORRESPONDING / BY NAME ON) is not supported")
        first_new = len(self.q.steps)
        distinct = bool(node.args.get("distinct"))
        by_name = bool(node.args.get("by_name"))
        branches = self._union_branches(node, distinct, by_name)
        if not by_name:
            self._check_positional(branches)
        inputs = [self.union_input(b) for b in branches]
        cur = self.new_step("Appended Query", ir.Combine(inputs[1:]), inputs[0])
        if distinct:
            cur = self.new_step("Removed Duplicates", ir.Distinct(), cur)
        cur = self.order_and_limit(node, node.args.get("order"), cur, lambda col: col.name)
        return self.finish(cur, target, first_new)

    def _union_branches(self, node: exp.Expression, distinct: bool, by_name: bool) -> list[exp.Expression]:
        """Flatten a chain of the same kind of UNION (a UNION ALL b UNION ALL c) into its branches."""
        if (isinstance(node, exp.Union) and bool(node.args.get("distinct")) == distinct
                and bool(node.args.get("by_name")) == by_name):
            return self._union_branches(node.this, distinct, by_name) + \
                self._union_branches(node.expression, distinct, by_name)
        return [node]

    def union_input(self, branch: exp.Expression) -> str:
        """The step one UNION branch reads: `SELECT * FROM t` is just t."""
        inner = branch
        while isinstance(inner, (exp.Subquery, exp.Paren)):
            inner = inner.this
        if isinstance(inner, exp.Select) and len(inner.expressions) == 1 \
                and isinstance(inner.expressions[0], exp.Star) and not _star_has_modifiers(inner.expressions[0]):
            from_ = inner.args.get("from") or inner.args.get("from_")
            others = {k: v for k, v in inner.args.items() if v and k not in ("expressions", "from", "from_")}
            if from_ is not None and not others and isinstance(from_.this, exp.Table):
                return self.source(from_.this)[0]
        return self.compile_select(inner, None)

    @staticmethod
    def _check_positional(branches: list[exp.Expression]) -> None:
        """Plain UNION ALL lines columns up by position, Table.Combine by name.

        When every branch lists its columns, the names must match in order;
        otherwise the M would put them in different columns.
        """
        lists = []
        for b in branches:
            while isinstance(b, (exp.Subquery, exp.Paren)):
                b = b.this
            if not isinstance(b, exp.Select):
                return
            names = []
            for p in b.expressions:
                inner = p.this if isinstance(p, exp.Alias) else p
                if isinstance(inner, exp.Star) or (isinstance(inner, exp.Column) and isinstance(inner.this, exp.Star)):
                    return  # pbt can't see the columns behind *
                names.append(p.alias_or_name)
            lists.append(names)
        for names in lists[1:]:
            if names != lists[0]:
                raise Unsupported(
                    f"UNION ALL pairs columns by position, but Power Query's Table.Combine pairs them by name, "
                    f"and these branches name them differently ({', '.join(lists[0])} vs {', '.join(names)}); "
                    "alias the columns so every branch uses the same names in the same order")

    def join_sources(self, sel: exp.Select, left: str, left_alias: str) -> list[tuple[exp.Join, str, str, list[ir.Step]]]:
        """The (join, step, alias, steps that make it) of each JOIN, with every column in ``sel`` given its table.

        The steps are taken back out of the plan, for the caller to add just before the join that reads them.
        """
        joins = sel.args.get("joins") or []
        if not joins:
            self.q.warnings += lateral_aliases(sel, JoinedTable(left_alias, step_columns(self.q, left, self.lookup)))
            return []
        first = len(self.q.steps)
        tables = [JoinedTable(left_alias, step_columns(self.q, left, self.lookup))]
        out = []
        for join in joins:
            start = len(self.q.steps)
            right, alias = self.source(join.this)
            out.append((join, right, alias, self.q.steps[start:]))
            tables.append(JoinedTable(alias, step_columns(self.q, right, self.lookup), join,
                                      returned=(join.kind or "").upper() != "ANTI"))
        self.q.warnings += qualify(sel, tables)
        del self.q.steps[first:]
        return out

    def compile_join(self, sel: exp.Select, join: exp.Join, cur: str, right: str, ralias: str, scope: "_Scope") -> str:
        side = (join.side or "").upper()
        kind = (join.kind or "").upper()
        if kind in ("CROSS", "SEMI") or (kind == "ANTI" and side != "LEFT"):
            raise Unsupported(f"{(side + ' ' + kind).strip()} JOIN is not supported yet")
        jkind = {"": "inner", "LEFT": "left", "RIGHT": "right", "FULL": "full"}[side]
        if kind == "ANTI":
            jkind = "left_anti"

        lkeys, rkeys = [], []
        using = join.args.get("using")
        if using:
            for u in using:
                lkeys.append(u.name)
                rkeys.append(u.name)
        else:
            on = join.args.get("on")
            if on is None:
                raise Unsupported("joins need an ON or USING condition")
            for cond in conjuncts(on):
                if not (isinstance(cond, exp.EQ) and isinstance(cond.this, exp.Column) and isinstance(cond.expression, exp.Column)):
                    raise Unsupported(f"join condition {cond.sql(dialect='databricks')}: only column = column is supported")
                a, b = cond.this, cond.expression
                if a.table == ralias and b.table != ralias:
                    a, b = b, a
                if b.table != ralias:
                    raise Unsupported(f"join condition {cond.sql(dialect='databricks')} must compare a left column to a {ralias} column")
                lkeys.append(scope.name(a))
                rkeys.append(b.name)

        if jkind == "left_anti":
            if scope.star_over(ralias, named=True):
                raise Unsupported(f"{ralias}.* after a LEFT ANTI JOIN: the rows it keeps have no match in {ralias}")
            columns: list[tuple[str, str]] = []
        else:
            before = step_columns(self.q, cur, self.lookup)
            before.add(*lkeys, *(c.name for c in _columns_read(sel) if c.table == scope.left))
            if jkind in ("inner", "left"):
                scope.same_as.update({(ralias, r): l for l, r in zip(lkeys, rkeys)})
            columns = self.star_join_columns(right, ralias, jkind, before, scope) if scope.star_over(ralias) else []
            columns += self.named_join_columns(sel, join, ralias, before, scope)
        step = self.new_step(f"Expanded {right}" if columns else "Merged Queries",
                             ir.Join(right, lkeys, rkeys, jkind, columns), cur)
        scope.joined.add(ralias)
        return step

    def star_join_columns(self, right: str, ralias: str, jkind: str, before: Columns,
                          scope: "_Scope") -> list[tuple[str, str]]:
        """The right-hand columns a * returns, as (column, name after the expand) pairs."""
        known = step_columns(self.q, right, self.lookup)
        if not known.complete:
            raise Unsupported(
                f"SELECT * across a join: pbt doesn't know {ralias}'s columns, so list the ones you need. "
                "It can only see the columns of a CTE or query that lists them, or of a table loaded into the model")
        excepted = scope.star_excepts(ralias, known.names, before.names)
        missing = [c for c in excepted if c not in known.names]
        if missing:
            raise Unsupported(f"EXCEPT ({', '.join(missing)}): {ralias} has no such column")
        left = scope.left
        returned = {scope.returned_as(n) for n in before.names}
        columns = []
        for col in known.names:
            if col in excepted:
                continue
            if col in returned:
                if scope.key_returned_as(ralias, col) == col:
                    continue  # ON l.k = r.k: both hold the same value, so one copy is enough
                if jkind in ("right", "full"):
                    raise Unsupported(
                        f"SELECT * across a {jkind.upper()} JOIN would return two columns called {col}. If it's the "
                        f"join key, write {left}.* EXCEPT ({col}), {ralias}.* EXCEPT ({col}), "
                        f"COALESCE({left}.{col}, {ralias}.{col}) AS {col}")
                raise Unsupported(
                    f"SELECT * across a join would return two columns called {col}; leave {ralias}'s out with "
                    f"* EXCEPT ({ralias}.{col}), or rename it: "
                    f"* EXCEPT ({ralias}.{col}), {ralias}.{col} AS {ralias}_{col}")
            name = f"{ralias}.{col}" if col in before.names else col
            columns.append((col, name))
            scope.map[(ralias, col)] = name
            scope.expanded[name] = col
        scope.star_columns[ralias] = [c for c, _ in columns]
        unsure = [c for c, name in columns if c == name]
        if unsure and not before.complete:
            self.q.warnings.append(
                f"SELECT * across the join to {ralias}: pbt can't see every column to the left of it. The refresh fails "
                f"if one of these is there too: {', '.join(unsure)}. "
                f"If so, leave it out with * EXCEPT ({ralias}.<column>)")
        return columns

    def named_join_columns(self, sel: exp.Select, join: exp.Join, ralias: str, left: Columns,
                           scope: "_Scope") -> list[tuple[str, str]]:
        """The right-hand columns the query names itself (ralias.col), as (column, name after the expand) pairs.

        When pbt can't see every column to the left of the join (a database table, say), any name could
        already be there, and expanding a second one fails the refresh. Such columns are expanded under
        a temporary name, ralias.col, that the SELECT list renames once the left's other columns are gone.
        """
        before = left.names
        returned: dict[str, list[str]] = {}
        for p in sel.expressions:
            column = p.this if isinstance(p, exp.Alias) else p
            if isinstance(column, exp.Column) and column.table == ralias:
                returned.setdefault(column.name, []).append(p.alias_or_name)
        # A column returned once, under an alias, gets that name straight from the expand.
        preferred = {c: names[0] for c, names in returned.items() if len(names) == 1}
        read = _columns_read(sel)
        left_names = {c.name for c in read if c.table != ralias} | set(before)
        columns = []
        for c in read:
            if c.table != ralias or (ralias, c.name) in scope.map or _inside(c, join):
                continue
            new = preferred.get(c.name, c.name)
            if new in (left_names if new == c.name else before) or new in scope.expanded:
                new = f"{ralias}.{c.name}"
            elif not (left.complete or new in left.gone or (scope.star_left and c.name in returned)):
                # Next to a *, SQL returns the left's own copy too, so the name stays as the SQL wrote it.
                new = f"{ralias}.{c.name}"
                scope.temporary[new] = c.name
            columns.append((c.name, new))
            scope.map[(ralias, c.name)] = new
            scope.expanded[new] = None
            if (ralias, c.name) in scope.same_as:
                scope.same_name[new] = scope.same_as[(ralias, c.name)]
        return columns

    # ------------------------------------------------------------ windows
    @staticmethod
    def check_windows(sel: exp.Select) -> None:
        """Window functions this SELECT can turn into Power Query steps.

        ``ROW_NUMBER() OVER (ORDER BY columns)`` becomes an index column, and
        ``LAST_VALUE(c) IGNORE NULLS`` / ``FIRST_VALUE(c) IGNORE NULLS`` over the frame
        that ends (starts) at the current row become fill down (fill up).
        """
        for w in sel.find_all(exp.Window):
            owner = w.parent
            while owner is not None and not isinstance(owner, exp.Select):
                owner = owner.parent
            if owner is not sel:
                continue  # a subquery's, checked when it's compiled
            if sel.args.get("qualify") is not None and _inside(w, sel.args["qualify"]):
                continue  # checked by compile_qualify
            text = w.sql(dialect="databricks")
            fill = _fill_function(w)
            if fill is not None:
                _check_fill(w, text, *fill)
                what, step = "filling", "fill"
            elif isinstance(w.this, exp.RowNumber):
                if w.args.get("spec"):
                    raise Unsupported(f"{text}: ROW_NUMBER() doesn't take a window frame")
                what, step = "numbering rows", "number the rows"
            else:
                raise Unsupported(f"{text}: only ROW_NUMBER() OVER (ORDER BY …), which becomes an index column, and "
                                  "LAST_VALUE / FIRST_VALUE(col) IGNORE NULLS, which become fill down / up, "
                                  "are supported so far")
            if w.args.get("partition_by"):
                hint = (" (to keep one row per group, write QUALIFY ROW_NUMBER() OVER (PARTITION BY … ORDER BY …) = 1, "
                        "which becomes Remove Duplicates)") if step == "number the rows" else ""
                raise Unsupported(f"{text}: {what} within groups (PARTITION BY) is not supported yet{hint}")
            order = w.args.get("order")
            if order is None or not order.expressions:
                raise Unsupported(f"{text}: without ORDER BY the result depends on row order; "
                                  "say which column to order the rows by")
            for o in order.expressions:
                if not isinstance(o.this, exp.Column) or isinstance(o.this.this, exp.Star):
                    raise Unsupported(f"{text}: order by columns only; compute "
                                      f"{o.this.sql(dialect='databricks')} in an earlier CTE")
                nulls_first = o.args.get("nulls_first")
                if nulls_first is not None and bool(nulls_first) == bool(o.args.get("desc")):
                    raise Unsupported(f"{text}: Power Query sorts nulls first going up and last going down; "
                                      "leave out NULLS FIRST / NULLS LAST")
            if not any(p is w or _inside(w, p) for p in sel.expressions):
                raise Unsupported(f"{text}: window functions only work in the SELECT list; to filter or sort on "
                                  f"the result, {step} in a CTE and use the column in the next one")
            if sel.args.get("group") is not None or any(_has_aggregate(p) for p in sel.expressions):
                raise Unsupported(f"{text} in a SELECT with GROUP BY or aggregates: {step} in a later CTE")

    def compile_qualify(self, sel: exp.Select, cur: str, scope: "_Scope", grouped: bool) -> str:
        """``QUALIFY ROW_NUMBER() OVER (PARTITION BY a ORDER BY s) = 1`` -> Sort, then Table.Distinct on a.

        Spark works out QUALIFY after WHERE and before the SELECT list, so the steps go there too.
        """
        cond = sel.args["qualify"].this
        while isinstance(cond, exp.Paren):
            cond = cond.this
        text = cond.sql(dialect="databricks")
        shape = (f"QUALIFY {text}: pbt reads QUALIFY ROW_NUMBER() OVER (PARTITION BY … ORDER BY …) = 1 as Remove "
                 "Duplicates (keep the first row of each group); for other filters, number the rows in a CTE and "
                 "filter in the next one")
        window = None
        if isinstance(cond, (exp.EQ, exp.LTE)) and _is_one(cond.expression):
            window = cond.this
        elif isinstance(cond, (exp.EQ, exp.GTE)) and _is_one(cond.this):
            window = cond.expression
        if not (isinstance(window, exp.Window) and isinstance(window.this, exp.RowNumber)):
            raise Unsupported(shape)
        wtext = window.sql(dialect="databricks")
        if grouped:
            raise Unsupported(f"QUALIFY {wtext} in a SELECT with GROUP BY or aggregates: group in an earlier CTE")
        if any(p.find(exp.Window) for p in sel.expressions):
            raise Unsupported(f"QUALIFY next to window functions in the SELECT list: Spark works those out before "
                              "QUALIFY drops rows, and Power Query would do it after; remove the duplicates in a CTE "
                              "of its own")
        if window.args.get("spec"):
            raise Unsupported(f"{wtext}: ROW_NUMBER() doesn't take a window frame")
        partition = window.args.get("partition_by") or []
        if not partition:
            raise Unsupported(f"QUALIFY {wtext} = 1 without PARTITION BY keeps a single row; write ORDER BY … LIMIT 1")
        order = window.args.get("order")
        if order is None or not order.expressions:
            raise Unsupported(f"{wtext}: without ORDER BY, which row of each group is kept depends on row order; "
                              "say which column decides it")
        aliases = {p.alias: p.this for p in sel.expressions if isinstance(p, exp.Alias)}

        def column(node: exp.Expression, what: str) -> str:
            if not isinstance(node, exp.Column) or isinstance(node.this, exp.Star):
                raise Unsupported(f"{wtext}: {what} columns only; compute {node.sql(dialect='databricks')} "
                                  "in an earlier CTE")
            alias = aliases.get(node.name) if not node.table else None
            if alias is not None and not (isinstance(alias, exp.Column) and alias.name == node.name):
                raise Unsupported(f"{wtext}: {node.name} is also a name in the SELECT list; QUALIFY here reads the "
                                  "table's columns, so compute the column in an earlier CTE")
            return scope.name(node)

        columns: list[str] = []
        for p in partition:
            name = column(p, "partition by")
            if name not in columns:
                columns.append(name)
        keys = []
        for o in order.expressions:
            nulls_first = o.args.get("nulls_first")
            if nulls_first is not None and bool(nulls_first) == bool(o.args.get("desc")):
                raise Unsupported(f"{wtext}: Power Query sorts nulls first going up and last going down; "
                                  "leave out NULLS FIRST / NULLS LAST")
            keys.append((column(o.this, "order by"), bool(o.args.get("desc"))))
        if ir.row_order(self.q, cur) != keys:
            cur = self.new_step("Sorted Rows", ir.Sort(list(keys)), cur)
        return self.new_step("Removed Duplicates", ir.DistinctBy(columns, keys), cur)

    def add_indexes(self, cur: str, indexes: list[tuple[str, ir.AddIndex]]) -> str:
        """Sort, then Table.AddIndexColumn, for each ROW_NUMBER() (no new sort when ``cur`` already is that one)."""
        for name, index in indexes:
            before = self.q.step(cur).op
            if not (isinstance(before, ir.Sort) and before.keys == index.order):
                cur = self.new_step("Sorted Rows", ir.Sort(list(index.order)), cur)
            index.name = name
            cur = self.new_step("Added Index", index, cur)
        return cur

    def add_fills(self, cur: str, fills: "list[_Fill]") -> str:
        """Sort, then Table.FillDown / FillUp, for each order the fills use (no new sort when ``cur`` has it).

        Fills that share an order and a direction become one step, as Desktop writes them.
        Every window reads the rows as they came in, so a later fill step can't sort by a
        column an earlier one filled.
        """
        groups: list[ir.FillDown] = []
        for f in fills:
            g = next((g for g in groups if g.order == list(f.order) and g.up == f.up), None)
            if g is None:
                groups.append(ir.FillDown([f.column], list(f.order), f.up))
            else:
                g.columns.append(f.column)
        filled: set[str] = set()
        for g in groups:
            clash = next((c for c, _ in g.order if c in filled), None)
            if clash is not None:
                raise Unsupported(f"one window fills {clash} and another orders by it; Power Query fills in steps, "
                                  f"so the second would see the filled {clash}. Fill {clash} in a later CTE")
            filled.update(g.columns)
            if ir.row_order(self.q, cur) != g.order:
                cur = self.new_step("Sorted Rows", ir.Sort(list(g.order)), cur)
            cur = self.new_step("Filled Up" if g.up else "Filled Down", g, cur)
        return cur

    @staticmethod
    def fill_item(fill: "_Fill", name: str, i: int, reads, scope: "_Scope") -> None:
        """Refuse a fill that Power Query's in-place Table.FillDown can't give as written."""
        if fill.column != name and scope.temporary.get(fill.column) != name:
            raise Unsupported(f"{name}: Power Query fills a column in place, so the filled column has to keep its "
                              f"name ({'FIRST' if fill.up else 'LAST'}_VALUE({fill.column}) … AS {fill.column}); "
                              "copy or rename it in another CTE")
        if any(fill.column in r for j, r in enumerate(reads) if j != i):
            raise Unsupported(f"other columns in this SELECT read {name} before it's filled, but Power Query fills "
                              "it in place first; fill it in a CTE of its own")

    def compile_projection(self, sel: exp.Select, cur: str, scope: "_Scope") -> tuple[str, "_Output"]:
        items: list[tuple[str, exp.Expression]] = []
        for p in sel.expressions:
            inner = p.this if isinstance(p, exp.Alias) else p
            star = _star(inner)
            if star is None:
                items.append((p.alias_or_name, inner))
                continue
            if star.args.get("replace") or star.args.get("replace_"):
                raise Unsupported("SELECT * REPLACE is not supported")
            if not scope.star_left:  # only right-hand stars: list their columns like any others
                items += [(c, exp.column(c, table=inner.table)) for c in scope.star_columns[inner.table]]
        items = self.merge_key_items(items, scope)
        if scope.star_left:
            return self.compile_star(cur, items, scope, self.columns_before_star(sel, scope))

        # What each item reads, to tell when an alias is also the name of an input column.
        reads = [{scope.name(c) for c in node.find_all(exp.Column)} for _, node in items]
        values = [{scope.name(c) for c in _value_columns(node)} for _, node in items]  # not ORDER BY in OVER (…)
        where = sel.args.get("where")
        left = step_columns(self.q, cur, self.lookup)
        inputs = set().union(*reads, {scope.name(c) for c in where.find_all(exp.Column)} if where else (),
                             left.names)
        casts, replaces, adds, selected, renames, indexes, fills = [], [], [], [], [], [], []
        labels: dict[str, str] = {}  # temporary column -> the step name it's added under
        output = _Output(names=[name for name, _ in items])
        for i, (name, node) in enumerate(items):
            if isinstance(node, exp.Column) and scope.name(node) not in selected:
                src = scope.name(node)
                selected.append(src)
                if src != name:
                    renames.append((src, name))
                output.moved[src] = name
                continue
            e = self.expr(node, scope)
            if not isinstance(node, exp.Column):
                output.computed.add(name)
            index = _index(e)
            if index is not None:
                # Added under a temporary name when the input has, or may have, a column called that.
                plain = name not in inputs and (left.complete or name in left.gone)
                indexes.append((name if plain else f"__pbt_{name}", index))
                if not plain:
                    renames.append((f"__pbt_{name}", name))
                selected.append(indexes[-1][0])
                continue
            fill = _fill(e)
            if fill is not None:
                self.fill_item(fill, name, i, values, scope)
                fills.append(fill)
                selected.append(fill.column)
                if fill.column != name:  # a joined column expanded under a temporary name
                    renames.append((fill.column, name))
                continue
            temp = self.temporary_source(e, name, i, reads, scope) if name not in inputs else None
            if temp is not None:
                # UPPER(c.Name) AS Name, with c.Name expanded under a temporary name: change it in place.
                if isinstance(e, ir.Cast) and e.operand == ir.Col(temp):
                    casts.append((temp, e.type))
                else:
                    replaces.append((temp, e))
                selected.append(temp)
                renames.append((temp, name))
                continue
            if name not in inputs and not (left.complete or name in left.gone):
                # UPPER(City) AS Region on a table pbt can't see into: it may already have a Region, and
                # adding a second one fails the refresh. Add it under a temporary name, renamed once the
                # table's other columns are gone.
                tmp = f"__pbt_{name}"
                adds.append((tmp, e))
                labels[tmp] = f"Added {name}"
                renames.append((tmp, name))
                selected.append(tmp)
                continue
            if name not in inputs:
                adds.append((name, e))
            elif _only_uses(e, name) and not any(name in r for j, r in enumerate(reads) if j != i):
                # TRIM(Name) AS Name: change the column in place, as adding a second Name would fail.
                if isinstance(e, ir.Cast) and e.operand == ir.Col(name):
                    casts.append((name, e.type))
                else:
                    replaces.append((name, e))
            else:
                tmp = f"__pbt_{name}"
                adds.append((tmp, e))
                renames.append((tmp, name))
                selected.append(tmp)
                continue
            selected.append(name)
        cur = self.add_indexes(cur, indexes)
        cur = self.add_fills(cur, fills)
        if casts:
            cur = self.new_step("Changed Type", ir.ChangeTypes(casts), cur)
        if replaces:
            cur = self.new_step("Transformed Columns", ir.ReplaceColumns(replaces), cur)
        for name, e in adds:
            label = labels.get(name) or (f"Added {name}" if not name.startswith("__pbt_") else "Added Custom")
            cur = self.new_step(label, ir.AddColumn(name, e, _declared(e)), cur)
        cur = self.new_step("Selected Columns" if not adds else "Removed Other Columns", ir.SelectColumns(selected), cur)
        if renames:
            cur = self.new_step("Renamed Columns", ir.RenameColumns(renames), cur)
        return cur, output

    @staticmethod
    def temporary_source(e: ir.Expr, name: str, i: int, reads, scope: "_Scope") -> str | None:
        """The joined column, under a temporary name, that ``e`` only reads and that is called ``name`` itself."""
        for temp, own in scope.temporary.items():
            if own == name and _only_uses(e, temp) and not any(temp in r for j, r in enumerate(reads) if j != i):
                return temp
        return None

    @staticmethod
    def merge_key_items(items, scope: "_Scope"):
        """SELECT l.k, r.* with ON l.k = r.k names k twice: keep the left one."""
        out = []
        for name, node in items:
            twins = {scope.name(n) for other, n in items
                     if other == name and n is not node and isinstance(n, exp.Column)}
            if not (isinstance(node, exp.Column) and scope.same_as.get((node.table, node.name)) in twins):
                out.append((name, node))
        names = [name for name, _ in out]
        for name in names:
            if names.count(name) > 1:
                raise Unsupported(f"the SELECT list returns two columns called {name}; rename or leave out one")
        return out

    @staticmethod
    def columns_before_star(sel: exp.Select, scope: "_Scope") -> list[str]:
        """``SELECT a, b, * EXCEPT (a, b)``: the columns moved to the front, or [] when it isn't that shape."""
        leading = []
        for p in sel.expressions:
            inner = p.this if isinstance(p, exp.Alias) else p
            star = _star(inner)
            if star is not None:
                alias = "" if star is inner else inner.table
                return leading if alias.lower() in ("", scope.left.lower()) else []
            if not (isinstance(inner, exp.Column) and p.alias_or_name == inner.name):
                return []
            leading.append(scope.name(inner))
        return []

    def compile_star(self, cur: str, items, scope: "_Scope", leading: list[str] = ()) -> tuple[str, "_Output"]:
        output = _Output(names=None)
        # SELECT a, b, * EXCEPT (a, b): a reorder, as long as every column before the * is one it leaves out.
        excepted_left = scope.left_excepts()
        moved = list(leading) if leading and all(c in excepted_left for c in leading) else []
        # Columns a * returns, as far as pbt knows, to catch an item that would repeat one.
        returned = {scope.returned_as(n) for n in step_columns(self.q, cur, self.lookup).names}
        items = self.star_items(items, returned, scope)
        # Columns to drop at the end: the EXCEPT list, and joined columns that only WHERE, ON... needed.
        remaining = scope.left_excepts() + [n for n, out in scope.expanded.items() if out is None]
        casts, replaces, adds, indexes, fills = [], [], [], [], []
        renames = [(n, out) for n, out in scope.expanded.items() if out not in (None, n)]
        output.moved.update(renames)
        plain = [(name, scope.name(node)) for name, node in items if isinstance(node, exp.Column)]
        remaining = [c for c in remaining if (c, c) not in plain]  # * EXCEPT (x), x
        excepted = set(remaining)
        reads = [{scope.name(c) for c in node.find_all(exp.Column)} for _, node in items]
        values = [{scope.name(c) for c in _value_columns(node)} for _, node in items]  # not ORDER BY in OVER (…)
        for i, (name, node) in enumerate(items):
            if isinstance(node, exp.Column):
                src = scope.name(node)
                if src == name:
                    continue  # already present via * (e.g. a joined column)
                if src in remaining:
                    renames.append((src, name))
                    output.moved[src] = name
                    remaining.remove(src)
                    continue
            else:
                output.computed.add(name)
            e = self.expr(node, scope)
            index = _index(e)
            if index is not None:
                if name in excepted:  # * EXCEPT (Rank), ROW_NUMBER() … AS Rank
                    indexes.append((f"__pbt_{name}", index))
                    renames.append((f"__pbt_{name}", name))
                else:
                    indexes.append((name, index))
                continue
            fill = _fill(e)
            if fill is not None:
                self.fill_item(fill, name, i, values, scope)
                if fill.column != name:
                    raise Unsupported(f"{name}: next to a *, fill a joined column in a later CTE")
                if fill.column not in excepted:
                    raise Unsupported(f"the * already returns {name}, so filling it here would add a second one; "
                                      f"leave it out with * EXCEPT ({name})")
                remaining.remove(fill.column)
                fills.append(fill)
                continue
            if name not in excepted:
                adds.append((name, e))
            elif isinstance(e, ir.Cast) and e.operand == ir.Col(name) and all(src != name for _, src in plain):
                # Retyped first, so other expressions in this SELECT that read the column get the new type.
                remaining.remove(name)
                casts.append((name, e.type))
            elif _only_uses(e, name) and not any(name in r for j, r in enumerate(reads) if j != i):
                remaining.remove(name)
                replaces.append((name, e))
            else:  # other items still need the original, so swap the new one in at the end
                adds.append((f"__pbt_{name}", e))
                renames.append((f"__pbt_{name}", name))
        cur = self.add_indexes(cur, indexes)
        cur = self.add_fills(cur, fills)
        if casts:
            cur = self.new_step("Changed Type", ir.ChangeTypes(casts), cur)
        if replaces:
            cur = self.new_step("Transformed Columns", ir.ReplaceColumns(replaces), cur)
        for name, e in adds:
            cur = self.new_step(f"Added {name}" if not name.startswith("__pbt_") else "Added Custom",
                                ir.AddColumn(name, e, _declared(e)), cur)
        output.dropped = set(remaining)
        if remaining:
            cur = self.new_step("Removed Columns", ir.RemoveColumns(remaining), cur)
        if renames:
            cur = self.new_step("Renamed Columns", ir.RenameColumns(renames), cur)
        if moved:
            cols = step_columns(self.q, cur, self.lookup)
            if not cols.complete:
                # Power Query only moves the listed columns among their own places; see README.
                cur = self.new_step("Reordered Columns", ir.ReorderColumns(moved), cur)
                if len(moved) == 1:
                    c = moved[0]
                    self.q.warnings.append(
                        f"SELECT {c}, * EXCEPT ({c}): moving {c} to the front does nothing in Power Query, "
                        "which only swaps the listed columns among their own places, and pbt can't see the "
                        "table's other columns; list every column in the order you want")
            else:
                order = moved + [c for c in cols.names if c not in moved]
                if order != cols.names:
                    cur = self.new_step("Reordered Columns", ir.ReorderColumns(order), cur)
        return cur, output

    @staticmethod
    def star_items(items, returned: set[str | None], scope: "_Scope"):
        """Settle which joined columns the items next to a * return, and drop items the * already covers."""
        left = []
        own_name = {name for name, node in items if isinstance(node, exp.Column) and scope.name(node) == name}
        for name, node in items:
            src = scope.name(node) if isinstance(node, exp.Column) else None
            if src is not None and scope.returned_as(src) == name:
                continue  # already present via *
            if name in returned:
                if src is not None and scope.key_returned_as(node.table, node.name) == name:
                    continue  # SELECT l.*, r.k with ON l.k = r.k
                raise Unsupported(f"the * already returns a column called {name}, so this would be a second one; "
                                  f"rename it, or leave the other out with * EXCEPT ({name})")
            if src in scope.expanded and scope.expanded[src] is None and (src == name or src not in own_name):
                scope.expanded[src] = name
                returned.add(name)
                continue
            left.append((name, node))
        return left

    def compile_group(self, sel: exp.Select, cur: str, scope: "_Scope") -> tuple[str, "_Output"]:
        group = sel.args.get("group")
        keys = []
        for g in (group.expressions if group is not None else []):
            if not isinstance(g, exp.Column):
                raise Unsupported(f"GROUP BY {g.sql(dialect='databricks')}: group by columns only (add the column in an earlier step)")
            keys.append(scope.name(g))

        aggs: list[ir.Aggregate] = []
        agg_names: dict[str, str] = {}  # aggregate SQL text -> output column
        order: list[str] = []
        renames: list[tuple[str, str]] = []
        pre_adds: list[tuple[str, ir.Expr]] = []
        for p in sel.expressions:
            inner = p.this if isinstance(p, exp.Alias) else p
            name = p.alias_or_name
            if isinstance(inner, exp.Column) and scope.name(inner) in keys:
                src = scope.name(inner)
                order.append(src)
                if src != name:
                    renames.append((src, name))
                continue
            if not isinstance(inner, exp.AggFunc):
                if inner.find(exp.AggFunc):
                    raise Unsupported(f"{inner.sql(dialect='databricks')}: wrap aggregates in a later step (e.g. a CTE) rather than in an expression")
                raise Unsupported(f"{inner.sql(dialect='databricks')} is neither grouped nor aggregated")
            agg = self.aggregate(inner, name, scope, pre_adds)
            if not isinstance(p, exp.Alias):
                # Named after the column as the SQL writes it: SUM(c.Amount) is sum_Amount.
                arg = inner.this.expressions[0] if isinstance(inner.this, exp.Distinct) else inner.this
                column = arg.name if isinstance(arg, exp.Column) and not isinstance(arg.this, exp.Star) else agg.column
                agg.name = name = f"{agg.func}_{column}" if column else "count"
            aggs.append(agg)
            agg_names[inner.sql(dialect="databricks")] = agg.name
            order.append(agg.name)

        made = [*keys, *(a.name for a in aggs)]  # what Table.Group returns, before any rename
        moved = dict(renames)
        for names in (made, [moved.get(n, n) for n in order]):
            twice = next((n for n in names if names.count(n) > 1), None)
            if twice is not None:
                raise Unsupported(f"the grouping would return two columns called {twice}; "
                                  "give the aggregate a different name with AS")
        for tmp, e in pre_adds:
            cur = self.new_step("Added Custom", ir.AddColumn(tmp, e), cur)
        cur = self.new_step("Grouped Rows", ir.Group(keys, aggs), cur)

        having = sel.args.get("having")
        if having is not None:
            keys_by_alias = {name: src for src, name in renames if name not in keys}
            for c in own_columns(having):  # SELECT Region AS R ... HAVING R = 'x': the rename comes later
                if not c.table and c.name in keys_by_alias:
                    c.set("this", exp.to_identifier(keys_by_alias[c.name]))
            scope.aggregates = agg_names
            pred = self.expr(having.this, scope)
            scope.aggregates = {}
            cur = self.new_step("Filtered Rows", ir.Filter(pred), cur)

        natural = keys + [a.name for a in aggs]
        if order != natural:
            cur = self.new_step("Reordered Columns", ir.SelectColumns(order), cur)
        if renames:
            cur = self.new_step("Renamed Columns", ir.RenameColumns(renames), cur)
        return cur, _Output(names=[moved.get(name, name) for name in order], moved=moved)

    def aggregate(self, node: exp.AggFunc, name: str, scope: "_Scope", pre_adds) -> ir.Aggregate:
        if isinstance(node, exp.Count):
            arg = node.this
            if isinstance(arg, exp.Star):
                return ir.Aggregate(name, "count_star", None)
            if isinstance(arg, exp.Distinct):
                cols = arg.expressions
                if len(cols) != 1:
                    raise Unsupported("COUNT(DISTINCT ...) over several columns is not supported")
                return ir.Aggregate(name, "count_distinct", self.agg_column(cols[0], scope, pre_adds))
            return ir.Aggregate(name, "count", self.agg_column(arg, scope, pre_adds))
        for cls, func in AGG_FUNCS.items():
            if type(node) is cls:
                if isinstance(node.this, exp.Distinct):
                    raise Unsupported(f"{func.upper()}(DISTINCT ...) is not supported")
                return ir.Aggregate(name, func, self.agg_column(node.this, scope, pre_adds))
        raise Unsupported(f"aggregate {node.sql(dialect='databricks')} is not supported yet")

    def parameter(self, node: exp.Placeholder) -> ir.Param:
        """``:StartDate``: the model parameter of that name. With the model at hand, it must be one of its own."""
        name = node.name if isinstance(node.this, str) else None
        if not name:
            raise Unsupported(f"{node.sql(dialect='databricks')}: only named parameters (:StartDate) become "
                              "Power Query parameters")
        known = getattr(self.lookup, "parameters", None)
        if known is not None:
            if name not in known:
                have = ", ".join(sorted(known)) or "none"
                raise Unsupported(f":{name} isn't a parameter of the model (its parameters: {have}); "
                                  "add it in Power BI Desktop (Manage Parameters) first")
            self.q.parameters[name] = known[name]
        else:
            self.q.parameters.setdefault(name, ir.Parameter(name))
        return ir.Param(name)

    def agg_column(self, node: exp.Expression, scope: "_Scope", pre_adds) -> str:
        if isinstance(node, exp.Column):
            return scope.name(node)
        tmp = f"__pbt_agg{len(pre_adds) + 1}"
        pre_adds.append((tmp, self.expr(node, scope)))
        return tmp

    # -------------------------------------------------------- expressions
    def expr(self, node: exp.Expression, scope: "_Scope") -> ir.Expr:
        sql = lambda n: n.sql(dialect="databricks")  # noqa: E731
        if scope.aggregates and isinstance(node, exp.AggFunc):
            key = sql(node)
            if key in scope.aggregates:
                return ir.Col(scope.aggregates[key])
            raise Unsupported(f"HAVING {key}: only aggregates that are also in the SELECT list are supported")
        if isinstance(node, exp.Paren):
            return self.expr(node.this, scope)
        if isinstance(node, exp.Window):  # shape checked by check_windows
            order = tuple((scope.name(o.this), bool(o.args.get("desc"))) for o in node.args["order"].expressions)
            fill = _fill_function(node)
            if fill is not None:
                return _Fill(scope.name(fill[0]), order, fill[1])
            return _RowNumber(order)
        if isinstance(node, exp.Column):
            if isinstance(node.this, exp.Star):
                raise Unsupported("* is not allowed here")
            return ir.Col(scope.name(node))
        if isinstance(node, exp.Literal):
            if node.is_string:
                return ir.Lit(node.this, "text")
            text = node.this
            return ir.Lit(float(text) if any(c in text for c in ".eE") else int(text), "number")
        if isinstance(node, exp.Placeholder):
            return self.parameter(node)
        if isinstance(node, exp.Boolean):
            return ir.Lit(bool(node.this), "bool")
        if isinstance(node, exp.Null):
            return ir.Lit(None, "null")
        binops = {exp.EQ: "=", exp.NEQ: "<>", exp.GT: ">", exp.GTE: ">=", exp.LT: "<", exp.LTE: "<=",
                  exp.And: "and", exp.Or: "or", exp.Add: "+", exp.Sub: "-", exp.Mul: "*", exp.Div: "/",
                  exp.DPipe: "concat"}
        for cls, op in binops.items():
            if type(node) is cls:
                if op in ("=", "<>") and isinstance(node.expression, exp.Null):
                    raise Unsupported(f"{sql(node)} is never true in SQL; use IS NULL / IS NOT NULL")
                return ir.BinOp(op, self.expr(node.this, scope), self.expr(node.expression, scope))
        if isinstance(node, exp.Is):
            if not isinstance(node.expression, exp.Null):
                raise Unsupported(f"{sql(node)} is not supported")
            return ir.IsNull(self.expr(node.this, scope))
        if isinstance(node, exp.Not):
            if isinstance(node.this, exp.Is) and isinstance(node.this.expression, exp.Null):
                return ir.IsNull(self.expr(node.this.this, scope), negated=True)
            return ir.Not(self.expr(node.this, scope))
        if isinstance(node, exp.Neg):
            inner = self.expr(node.this, scope)
            if isinstance(inner, ir.Lit) and inner.kind == "number":
                return ir.Lit(-inner.value, "number")
            return ir.Call("neg", (inner,))
        if isinstance(node, exp.Cast):
            to = _sql_type(node.args["to"])
            if isinstance(node.this, exp.Literal) and node.this.is_string and to in ("date", "datetime"):
                return ir.Lit(node.this.this, to)
            return ir.Cast(self.expr(node.this, scope), to)
        if isinstance(node, exp.Case):
            if node.this is not None:
                raise Unsupported("CASE <value> WHEN ... is not supported; use CASE WHEN <condition>")
            result = self.expr(node.args["default"], scope) if node.args.get("default") else ir.Lit(None, "null")
            for when in reversed(node.args["ifs"]):
                result = ir.Case(self.expr(when.this, scope), self.expr(when.args["true"], scope), result)
            return result
        if isinstance(node, exp.If):
            false = node.args.get("false")
            return ir.Case(self.expr(node.this, scope), self.expr(node.args["true"], scope),
                           self.expr(false, scope) if false is not None else ir.Lit(None, "null"))
        if isinstance(node, exp.In):
            if node.args.get("query"):
                raise Unsupported("IN (subquery) is not supported yet")
            return ir.InList(self.expr(node.this, scope), tuple(self.expr(x, scope) for x in node.expressions))
        if isinstance(node, exp.Like):
            return self.like(node, scope)
        if isinstance(node, exp.Coalesce):
            return ir.Call("coalesce", tuple(self.expr(x, scope) for x in [node.this, *node.expressions]))
        if isinstance(node, exp.ConcatWs):
            return ir.Call("concat_ws", tuple(self.expr(x, scope) for x in node.expressions))
        if isinstance(node, exp.Concat):
            parts = [self.expr(x, scope) for x in node.expressions]
            result = parts[0]
            for p in parts[1:]:
                result = ir.BinOp("concat", result, p)
            return result
        if isinstance(node, exp.Substring):
            length = node.args.get("length")
            if length is None:
                raise Unsupported("SUBSTRING without a length is not supported")
            return ir.Call("substr", (self.expr(node.this, scope), self.expr(node.args["start"], scope), self.expr(length, scope)))
        if isinstance(node, exp.Round):
            digits = node.args.get("decimals")
            return ir.Call("round", (self.expr(node.this, scope), self.expr(digits, scope) if digits else ir.Lit(0, "number")))
        if isinstance(node, (exp.TsOrDsAdd, exp.DateAdd)):  # which one depends on the sqlglot version
            unit = node.args.get("unit")
            if unit is not None and unit.name.upper() not in ("DAY", ""):
                raise Unsupported(f"date arithmetic in {unit.name} is not supported yet")
            return ir.Call("date_add", (self.expr(node.this, scope), self.expr(node.expression, scope)))
        if isinstance(node, (exp.Year, exp.Month, exp.Day)):
            inner = node.this
            if isinstance(inner, exp.TsOrDsToDate):
                inner = inner.this
            return ir.Call(type(node).__name__.lower(), (self.expr(inner, scope),))
        simple = {exp.Upper: "upper", exp.Lower: "lower", exp.Trim: "trim", exp.Length: "length",
                  exp.Abs: "abs", exp.Left: "left", exp.Right: "right", exp.Contains: "contains",
                  exp.StartsWith: "startswith", exp.EndsWith: "endswith", exp.Replace: "replace"}
        for cls, name in simple.items():
            if type(node) is cls:
                if isinstance(node, exp.Trim) and node.args.get("position"):
                    raise Unsupported("LTRIM/RTRIM are not supported yet")
                args = [a for a in (node.this, node.args.get("expression"), node.args.get("replacement")) if a is not None]
                return ir.Call(name, tuple(self.expr(a, scope) for a in args))
        if isinstance(node, exp.Anonymous) and node.name.lower() == "bround":
            args = [self.expr(a, scope) for a in node.expressions]
            if len(args) == 1:
                args.append(ir.Lit(0, "number"))
            return ir.Call("bround", tuple(args))
        if isinstance(node, exp.AggFunc):
            raise Unsupported(f"{sql(node)}: aggregates need GROUP BY context")
        if isinstance(node, (exp.Subquery, exp.Exists)):
            raise Unsupported(f"subqueries in expressions are not supported yet: {sql(node)}")
        raise Unsupported(f"{sql(node)} has no Power Query translation yet")

    def like(self, node: exp.Like, scope: "_Scope") -> ir.Expr:
        pattern = node.expression
        if not (isinstance(pattern, exp.Literal) and pattern.is_string):
            raise Unsupported("LIKE needs a literal pattern")
        p = pattern.this
        core = p.strip("%")
        if "_" in core or "%" in core or "\\" in core:
            raise Unsupported(f"LIKE '{p}': only 'abc%', '%abc' and '%abc%' patterns are supported")
        subject = self.expr(node.this, scope)
        lit = ir.Lit(core, "text")
        starts, ends = p.startswith("%"), p.endswith("%")
        if starts and ends:
            return ir.Call("contains", (subject, lit))
        if ends:
            return ir.Call("startswith", (subject, lit))
        if starts:
            return ir.Call("endswith", (subject, lit))
        return ir.BinOp("=", subject, lit)


class _Scope:
    """Column name resolution for one SELECT (handles join aliases and stars)."""

    def __init__(self, left_alias: str, stars: "list[tuple[str, list[exp.Expression]]]"):
        self.left = left_alias
        self.map: dict[tuple[str, str], str] = {}
        self.joined: set[str] = set()
        self.aggregates: dict[str, str] = {}
        self.stars = [(left_alias if alias.lower() == left_alias.lower() else alias, excepts)
                      for alias, excepts in stars]  # alias "" for a bare *
        self.star_left = any(alias in ("", left_alias) for alias, _ in self.stars)
        self.star_columns: dict[str, list[str]] = {}  # join alias -> its columns that a * returns
        # Joined column (as named in the plan) -> the name it's returned under, or None if it isn't.
        self.expanded: dict[str, str | None] = {}
        # (join alias, column) -> the column to its left that the join says is equal.
        self.same_as: dict[tuple[str, str], str] = {}
        self.same_name: dict[str, str] = {}  # the same, for expanded columns by their name in the plan
        self.right_excepts: set[int] = set()  # EXCEPT entries that turned out to be a joined table's
        self.temporary: dict[str, str] = {}  # joined column expanded under a temporary name -> its own name

    def name(self, col: exp.Column) -> str:
        table = col.table
        if table and (table, col.name) in self.map:
            return self.map[(table, col.name)]
        if table and table in self.joined:
            raise Unsupported(f"{table}.{col.name} isn't available here")
        return col.name

    def star_over(self, alias: str, named: bool = False) -> bool:
        """True when a * returns this join's columns (``named``: only by alias.*)."""
        return any(a == alias or (a == "" and not named) for a, _ in self.stars)

    def star_excepts(self, alias: str, columns: list[str], left: list[str]) -> list[str]:
        """The columns of one joined table that EXCEPT leaves out.

        A bare ``* EXCEPT (x)`` means every x: this table's, and one to its left if it's known to be there.
        """
        out = []
        for star, excepts in self.stars:
            for c in excepts:
                if star == alias or (star == "" and (c.table == alias or (not c.table and c.name in columns))):
                    out.append(c.name)
                    if c.table or star or c.name not in left:
                        self.right_excepts.add(id(c))
        return out

    def left_excepts(self) -> list[str]:
        """The columns EXCEPT leaves out that aren't a joined table's."""
        names = [c.name for star, excepts in self.stars for c in excepts
                 if star == self.left or (star == "" and c.table in ("", self.left) and id(c) not in self.right_excepts)]
        return list(dict.fromkeys(names))

    def returned_as(self, name: str | None) -> str | None:
        """The name a * returns this plan column under, or None when it doesn't return it."""
        if name in self.expanded:
            return self.expanded[name]
        if name is None or not self.star_left or name in self.left_excepts():
            return None
        return name

    def key_returned_as(self, alias: str, column: str) -> str | None:
        """The name a * returns a join key under, through the columns it's joined on (l.k = r.k)."""
        key = self.same_as.get((alias, column))
        while key is not None and self.returned_as(key) is None:
            key = self.same_name.get(key)
        return self.returned_as(key)

    def check_stars(self) -> None:
        known = ("", self.left, *self.joined)
        for alias, excepts in self.stars:
            for used in (alias, *(c.table for c in excepts)):
                if used not in known:
                    raise Unsupported(f"{used}.* or EXCEPT ({used}.…): there is no {used} in FROM or JOIN")


@dataclass
class _Output:
    """What a SELECT list did to the columns it read, for resolving ORDER BY."""

    names: list[str] | None  # the columns it returns; None when * returns ones pbt can't list
    moved: dict[str, str] = field(default_factory=dict)  # input column -> the name it's returned under
    computed: set[str] = field(default_factory=set)  # names that hold an expression's result
    dropped: set[str] = field(default_factory=set)  # input columns left out of a *

    def find(self, col: exp.Column, scope: _Scope) -> str | None:
        """The returned column an ORDER BY column means, or None when it isn't returned."""
        aliases = self.names if self.names is not None else [*self.moved.values(), *self.computed]
        if not col.table and col.name in aliases:
            return col.name
        name = scope.name(col)
        if name in self.moved:
            return self.moved[name]
        if name in self.dropped or name in self.computed or (self.names is not None and name not in self.names):
            return None
        return name


_SETOP_REASON = ("{op} is not supported yet; a LEFT ANTI JOIN (for EXCEPT) or an INNER JOIN "
                 "(for INTERSECT) on the key columns often does the same job")


def _star(node: exp.Expression) -> exp.Star | None:
    """The * in ``*`` or ``alias.*``."""
    if isinstance(node, exp.Star):
        return node
    return node.this if isinstance(node, exp.Column) and isinstance(node.this, exp.Star) else None


def _stars(sel: exp.Select) -> list[tuple[str, list[exp.Expression]]]:
    """Every * in the SELECT list: its alias ("" for a bare one) and its EXCEPT columns."""
    out = []
    for p in sel.expressions:
        star = _star(p)
        if star is not None:
            excepts = star.args.get("except") or star.args.get("except_") or []
            out.append(("" if star is p else p.table, list(excepts)))
    return out


def _columns_read(sel: exp.Select) -> list[exp.Column]:
    """The columns a SELECT names, other than in an EXCEPT list: the SELECT list's first, in its order."""
    listed = [c for p in sel.expressions for c in own_columns(p)]
    seen = {id(c) for c in listed}
    return listed + [c for c in own_columns(sel) if id(c) not in seen]


def _star_has_modifiers(star: exp.Star) -> bool:
    return any(star.args.get(k) for k in ("except", "except_", "replace", "replace_", "rename"))


def _inside(node: exp.Expression, container: exp.Expression) -> bool:
    p = node.parent
    while p is not None:
        if p is container:
            return True
        p = p.parent
    return False


def _sql_type(dt: exp.DataType) -> str:
    name = dt.this.name if hasattr(dt.this, "name") else str(dt.this)
    name = name.upper().replace("TYPE.", "")
    if name in SQL_TYPES:
        return SQL_TYPES[name]
    raise Unsupported(f"type {dt.sql(dialect='databricks')} is not supported yet")


@dataclass(frozen=True)
class _RowNumber(ir.Expr):
    """ROW_NUMBER() OVER (ORDER BY …), on its way to becoming an index column (never left in a plan)."""

    order: tuple[tuple[str, bool], ...]


def _index(e: ir.Expr) -> ir.AddIndex | None:
    """The index column a SELECT item stands for, or None when it has no ROW_NUMBER().

    ``ROW_NUMBER() OVER (…) - 1``, ``(ROW_NUMBER() OVER (…) - 1) * 10 + 100`` and a CAST
    to a number type around them give the start and increment Power Query asks for.
    """
    if not _has_row_number(e):
        return None
    typ = "int"
    if isinstance(e, ir.Cast):
        typ, e = e.type, e.operand
        if typ not in ir.INDEX_TYPES:
            raise Unsupported(f"CAST(ROW_NUMBER() … AS {typ}): an index column holds whole numbers; "
                              "convert it in a later CTE")
    linear = _linear(e)
    if linear is None or linear[0] == 0:
        raise Unsupported("ROW_NUMBER() can only be used on its own, or with + - * and whole numbers "
                          "(e.g. ROW_NUMBER() OVER (…) - 1); compute anything else from it in a later CTE")
    a, b, order = linear
    return ir.AddIndex("", list(order), start=a + b, increment=a, type=typ)


def _linear(e: ir.Expr) -> tuple[int, int, tuple | None] | None:
    """``e`` as a * ROW_NUMBER() + b with whole numbers a and b, or None when it isn't that."""
    if isinstance(e, _RowNumber):
        return 1, 0, e.order
    if isinstance(e, ir.Lit) and e.kind == "number" and isinstance(e.value, int):
        return 0, e.value, None
    if isinstance(e, ir.Call) and e.name == "neg":
        inner = _linear(e.args[0])
        return None if inner is None else (-inner[0], -inner[1], inner[2])
    if not (isinstance(e, ir.BinOp) and e.op in ("+", "-", "*")):
        return None
    left, right = _linear(e.left), _linear(e.right)
    if left is None or right is None or (left[2] is not None and right[2] is not None):
        return None  # two ROW_NUMBER()s in one expression
    order = left[2] or right[2]
    if e.op == "+":
        return left[0] + right[0], left[1] + right[1], order
    if e.op == "-":
        return left[0] - right[0], left[1] - right[1], order
    if left[2] is None:
        left, right = right, left
    return left[0] * right[1], left[1] * right[1], order  # right is a constant


@dataclass(frozen=True)
class _Fill(ir.Expr):
    """LAST_VALUE / FIRST_VALUE(column) IGNORE NULLS OVER (…), on its way to becoming a fill step."""

    column: str
    order: tuple[tuple[str, bool], ...]
    up: bool


# Window functions that fill: the function -> whether it fills up (takes the next value) or down.
_FILL_FUNCTIONS = {exp.LastValue: False, exp.Last: False, exp.FirstValue: True, exp.First: True}

_FILL_FRAMES = {
    False: ("ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW", ("UNBOUNDED", "PRECEDING", ("CURRENT ROW", None), None)),
    True: ("ROWS BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING", ("CURRENT ROW", None, ("UNBOUNDED",), "FOLLOWING")),
}


def _fill_function(w: exp.Window) -> tuple[exp.Expression, bool] | None:
    """(what it fills, whether it fills up) for LAST_VALUE / FIRST_VALUE / LAST / FIRST (…) OVER, else None."""
    func = w.this.this if isinstance(w.this, (exp.IgnoreNulls, exp.RespectNulls)) else w.this
    up = _FILL_FUNCTIONS.get(type(func))
    return None if up is None else (func.this, up)


def _check_fill(w: exp.Window, text: str, column: exp.Expression, up: bool) -> None:
    """Only the one shape that means fill down (or up): IGNORE NULLS over the frame that ends (starts) here."""
    func = "FIRST_VALUE" if up else "LAST_VALUE"
    what = "fill up" if up else "fill down"
    frame, (start, start_side, ends, end_side) = _FILL_FRAMES[up]
    if not isinstance(column, exp.Column) or isinstance(column.this, exp.Star):
        raise Unsupported(f"{text}: {what} works on a column; compute {column.sql(dialect='databricks')} "
                          "in an earlier CTE")
    if not isinstance(w.this, exp.IgnoreNulls):
        raise Unsupported(f"{text}: without IGNORE NULLS this is {column.name} unchanged (or a null); "
                          f"to {what}, write {func}({column.name}) IGNORE NULLS")
    spec = w.args.get("spec")
    shape = None if spec is None else (spec.args.get("kind"), spec.args.get("start"), spec.args.get("start_side"),
                                       spec.args.get("end"), spec.args.get("end_side"))
    if shape is None or not (shape[0] == "ROWS" and shape[1] == start and shape[2] == start_side
                             and shape[3] in ends and shape[4] == end_side):
        raise Unsupported(f"{text}: pbt reads {func}(col) IGNORE NULLS OVER (ORDER BY … {frame}) as {what}; "
                          "write that frame (without it, rows that tie on the ORDER BY columns change the result)")


def _fill(e: ir.Expr) -> _Fill | None:
    """The fill a SELECT item stands for, or None when it has none. A fill must stand on its own."""
    if isinstance(e, _Fill):
        return e
    if _contains(e, _Fill):
        raise Unsupported("LAST_VALUE / FIRST_VALUE … IGNORE NULLS becomes a fill step, which changes a column in "
                          "place; use it on its own (AS the column it fills) and compute from it in a later CTE")
    return None


def _contains(e: object, cls: type) -> bool:
    if isinstance(e, cls):
        return True
    if isinstance(e, tuple):
        return any(_contains(x, cls) for x in e)
    return isinstance(e, ir.Expr) and any(_contains(v, cls) for v in vars(e).values())


def _has_aggregate(node: exp.Expression) -> bool:
    """True when ``node`` aggregates rows: an aggregate function that isn't a window's (LAST_VALUE … OVER)."""
    return any(not isinstance(a.find_ancestor(exp.Window, exp.Select), exp.Window) for a in node.find_all(exp.AggFunc))


def _value_columns(node: exp.Expression) -> list[exp.Column]:
    """The columns ``node`` reads values from: all of them, except those a window only orders by."""
    out = []
    for c in node.find_all(exp.Column):
        o = c.find_ancestor(exp.Order, exp.Window, exp.Select)
        if not (isinstance(o, exp.Order) and isinstance(o.parent, exp.Window)):
            out.append(c)
    return out


def _is_one(node: exp.Expression) -> bool:
    return isinstance(node, exp.Literal) and not node.is_string and node.this == "1"


def _has_row_number(e: object) -> bool:
    if isinstance(e, _RowNumber):
        return True
    if isinstance(e, tuple):
        return any(_has_row_number(x) for x in e)
    return isinstance(e, ir.Expr) and any(_has_row_number(v) for v in vars(e).values())


def _declared(e: ir.Expr) -> str | None:
    return e.type if isinstance(e, ir.Cast) else None


def _only_uses(e: ir.Expr, col: str) -> bool:
    cols = set()

    def walk(x):
        if isinstance(x, ir.Col):
            cols.add(x.name)
        for v in getattr(x, "__dict__", {}).values():
            if isinstance(v, ir.Expr):
                walk(v)
            elif isinstance(v, tuple):
                for i in v:
                    if isinstance(i, ir.Expr):
                        walk(i)

    walk(e)
    return cols <= {col}


def sql_to_ir(sql: str, name: str | None = None, lookup: ColumnLookup | None = None) -> ir.Query:
    """Compile a Spark SQL script (with optional pbt comments) into a plan.

    ``lookup`` gives the columns of other queries in the model, which SELECT *
    across a join needs.

    Raises ``ir.Unsupported`` with a human-readable reason when part of the
    SQL has no Power Query equivalent.
    """
    try:
        return _Compiler(sql, name, lookup).compile()
    except sqlglot.errors.ParseError as exc:
        raise Unsupported(f"couldn't parse the SQL: {exc}") from exc
