"""Power Query M -> shared plan.

Walks a query's ``let`` steps in order. Leading source steps (connections,
navigation, file parsing) become a source step; each recognised table
transformation becomes a plan step. At the first step pbt cannot translate it
records a Flag explaining why and keeps that step and everything after it as
raw M, so nothing is ever lost.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass

from .. import ir
from ..columns import ColumnLookup, step_columns
from ..ir import Unsupported
from . import ast as m
from .connection import one_line
from .parser import MParseError, parse

# ------------------------------------------------------------------ type mapping
M_TYPE_NAMES = {
    "text": "text", "Text.Type": "text",
    "number": "number", "Number.Type": "number", "Percentage.Type": "number",
    "Double.Type": "number", "Single.Type": "number",
    "Int64.Type": "int", "Int32.Type": "int", "Int16.Type": "int", "Int8.Type": "int",
    "Currency.Type": "decimal", "Decimal.Type": "decimal",
    "date": "date", "Date.Type": "date",
    "datetime": "datetime", "DateTime.Type": "datetime",
    "logical": "bool", "Logical.Type": "bool",
}

# Functions with a known reason why they cannot become SQL.
UNSUPPORTED_REASONS = {
    "Table.Pivot": "pivoting depends on the values in the data; not supported yet",
    "Table.ExpandRecordColumn": "nested record columns have no flat SQL equivalent",
    "Table.ExpandListColumn": "nested list columns have no flat SQL equivalent",
    "Table.SplitColumn": "splitter functions are not supported yet",
    "Table.PromoteHeaders": "promoting headers depends on the first row's values",
    "Table.DemoteHeaders": "demoting headers depends on the column names as data",
    "Table.Skip": "skipping rows depends on row order",
    "Table.LastN": "taking the last rows depends on row order",
    "Table.Range": "row ranges depend on row order",
    "Table.Transpose": "transposing has no SQL equivalent",
    "Table.Join": "flat Table.Join is not supported yet; use Merge Queries (Table.NestedJoin)",
    "Table.FuzzyNestedJoin": "fuzzy matching has no SQL equivalent",
    "Table.AddFuzzyClusterColumn": "fuzzy clustering has no SQL equivalent",
    "List.Generate": "iterative list generation has no SQL equivalent",
    "List.Accumulate": "accumulation loops have no SQL equivalent",
    "Web.Contents": "web/API calls can't run as SQL",
    "Json.Document": "parsing JSON payloads is not supported yet",
    "Table.TransformColumnNames": "transforming column names needs the schema",
    "Table.Profile": "column profiling has no SQL equivalent",
}

TABLE_FUNCS = {
    "Table.SelectRows", "Table.SelectColumns", "Table.RemoveColumns", "Table.RenameColumns",
    "Table.TransformColumnTypes", "Table.TransformColumns", "Table.AddColumn", "Table.Group",
    "Table.Sort", "Table.FirstN", "Table.Distinct", "Table.Buffer", "Table.NestedJoin",
    "Table.ReplaceValue", "Table.Combine", "Table.ReorderColumns", "Table.Unpivot",
    "Table.UnpivotOtherColumns", "Table.AddIndexColumn", "Table.FillDown", "Table.FillUp",
}

INDEX_REASON = ("index numbers depend on the current row order; pbt converts an index column straight after "
                "a Sort step (to ROW_NUMBER() OVER (ORDER BY ...)), so sort the rows first")

DISTINCT_REASON = ("removing duplicates on selected columns keeps the first row of each group, which depends on "
                   "row order; pbt converts it straight after a Sort step (to QUALIFY ROW_NUMBER() OVER (PARTITION BY "
                   "... ORDER BY ...) = 1), so sort the rows first, by the column that decides which row to keep")

BUFFER_DROPPED = "Table.Buffer dropped (it only affects performance)"

UNBUFFERED_WARNING = ("Power Query can skip a sort that comes before Table.Distinct, and then keep any row of a "
                      "group rather than the first in sort order. The SQL keeps the first, and pbt build writes "
                      "Table.Distinct(Table.Buffer(...)) so Power Query does too")

FILL_REASON = ("{what} depends on row order; pbt converts it straight after a Sort step (to {sql} OVER "
               "(ORDER BY ...)), so sort the rows first")

# Warning attached to every appended step: the two languages line columns up differently.
COMBINE_WARNING = ("Table.Combine matches columns by name; SQL UNION ALL matches them by position, "
                   "so every input must have the same columns in the same order")

SCALAR_FUNCS = {
    "Text.Upper": "upper", "Text.Lower": "lower", "Text.Trim": "trim", "Text.Length": "length",
    "Text.Start": "left", "Text.End": "right", "Text.Replace": "replace",
    "Number.Abs": "abs", "Date.Year": "year", "Date.Month": "month", "Date.Day": "day",
    "Date.AddDays": "date_add",
}

CAST_FUNCS = {
    "Text.From": "text", "Number.ToText": "text", "Number.From": "number", "Int64.From": "int",
    "Currency.From": "decimal", "Decimal.From": "decimal", "Date.From": "date",
    "DateTime.Date": "date", "DateTime.From": "datetime", "Logical.From": "bool",
}

JOIN_KINDS = {
    "JoinKind.Inner": "inner", "JoinKind.LeftOuter": "left", "JoinKind.RightOuter": "right",
    "JoinKind.FullOuter": "full", "JoinKind.LeftAnti": "left_anti", "JoinKind.RightAnti": "right_anti",
}

STEP_DEFAULTS = {"Sql.Database", *ir.CONTAINER_LEVELS, *ir.DATABRICKS_CONNECTORS}

# Connector / file-parsing namespaces whose steps form the query's source.
SOURCE_NAMESPACES = {
    "Sql", "Excel", "Csv", "File", "Folder", "SharePoint", "Web", "Json", "Xml", "OData", "Odbc",
    "OleDb", "Oracle", "PostgreSQL", "MySQL", "Snowflake", "Databricks", "DatabricksMultiCloud",
    "AzureStorage", "AzureDataLakeStorage", "AzureDataExplorer", "Lakehouse", "Warehouse",
    "Fabric", "PowerPlatform", "PowerBI", "Dataflows", "Access", "Binary", "Pdf", "Salesforce",
    "GoogleBigQuery", "AmazonRedshift", "Teradata", "Sybase", "DB2", "Informix", "Essbase",
    "AnalysisServices", "Exchange", "ActiveDirectory", "Hdfs", "Spark", "Impala", "Cdm",
}


def _func_name(node: m.Node) -> str | None:
    if isinstance(node, m.Invoke) and isinstance(node.func, m.Ident):
        return node.func.name
    return None


def _mentions(node: object, names) -> bool:
    """True when an expression refers to any of these names."""
    if isinstance(node, m.Ident) and node.name in names:
        return True
    if isinstance(node, (list, tuple)):
        return any(_mentions(x, names) for x in node)
    if isinstance(node, (m.Node, m.Binding)):
        return any(_mentions(v, names) for v in vars(node).values())
    return False


def _uses_name(raw: str, name: str) -> bool:
    """True when raw M text contains this step name, bare or as #"name"."""
    if '#"' + name.replace('"', '""') + '"' in raw:
        return True
    return re.search(rf"(?<![\w.\"]){re.escape(name)}(?![\w\"])", raw) is not None


@dataclass(frozen=True)
class _Nav:
    """How far navigation from the connection has got.

    ``path`` holds the workspace/lakehouse/database keys passed on the way (raw
    M records); ``table`` is set once it reaches a table.
    """

    path: tuple[str, ...] = ()
    catalog: str | None = None
    schema: str | None = None
    table: ir.SourceTable | None = None


class _Converter:
    def __init__(self, name: str, lookup: ColumnLookup | None = None):
        self.q = ir.Query(name=name)
        self.lookup = lookup
        self.aliases: dict[str, str] = {}
        self.bindings: dict[str, m.Binding] = {}
        self.connection_step: str | None = None
        self.base_connection: str | None = None  # the connector call, before any container path
        self.container: tuple[str, ...] = ()  # the workspace/lakehouse/database the tables are in
        self.partial_nav: dict[str, _Nav] = {}

    # ------------------------------------------------------------- utilities
    def resolve(self, name: str) -> str:
        while name in self.aliases:
            name = self.aliases[name]
        return name

    def add(self, name: str, op: ir.Op, input: str | None = None) -> None:
        self.q.steps.append(ir.Step(name, op, input))

    def table_input(self, node: m.Node) -> str:
        """The step a table function reads from: must be a step or query name."""
        if isinstance(node, m.Ident):
            name = self.resolve(node.name)
            if self.q.has_step(name):
                return name
            if name in self.bindings:
                raise Unsupported(f"refers to step '{name}', which pbt couldn't translate")
            # Not a step in this query: another query in the model.
            self.add(name, ir.SourceQuery(name))
            return name
        nav = self.navigation(node)
        if nav is not None:
            return nav
        raise Unsupported("its input is a nested expression; split it into its own step")

    def navigation(self, node: m.Node, step_name: str | None = None) -> str | None:
        """Navigation from the connection to a table.

        SQL Server: ``Source{[Schema="dbo",Item="Orders"]}[Data]``.
        Databricks: ``Source{[Name="main",Kind="Database"]}[Data]``, then
        ``{[Name="sales",Kind="Schema"]}``, then ``{[Name="orders",Kind="Table"]}``,
        either as separate steps or chained in one expression.
        Fabric: ``{[workspaceId=...]}`` then ``{[lakehouseId=...]}`` or
        ``{[warehouseId=...]}``, then the table. ``Sql.Databases``: ``{[Name="db"]}``,
        then the table. These leading steps become part of the connection.

        Returns the step name of the source table. A step that only navigates part
        of the way is remembered and also returns its own name.
        """
        nav = self._nav_state(node)
        if nav is None:
            return None
        n = min(len(nav.path), len(self.container))
        if nav.path[:n] != self.container[:n]:
            return None  # a second workspace, lakehouse or database; a query has one connection
        if len(nav.path) > len(self.container):
            self.container = nav.path
            self.q.connection = self.base_connection + "".join(f"{{{key}}}[Data]" for key in nav.path)
        if nav.table is None:
            if step_name is None:
                raise Unsupported("navigates to a catalog, schema or database rather than a table")
            self.partial_nav[step_name] = nav
            return step_name
        if ir.is_lakehouse(self.q.connection):
            others = [s.op for s in self.q.steps if isinstance(s.op, ir.SourceTable)]
            if any((t.schema is None) != (nav.table.schema is None) for t in others):
                return None
        if step_name is None:
            step_name = ir.unique_name(nav.table.default_step_name, {s.name for s in self.q.steps})
        self.add(step_name, nav.table)
        return step_name

    def _nav_state(self, node: m.Node) -> _Nav | None:
        if not (isinstance(node, m.FieldAccess) and node.name == "Data"
                and isinstance(node.target, m.ItemAccess)
                and isinstance(node.target.key, m.RecordExpr)):
            return None
        if node.optional or node.target.optional:
            return None  # {...}? and [Data]? return null when the table is missing; a plain table name can't
        base_node = node.target.target
        if isinstance(base_node, m.Ident):
            base_name = self.resolve(base_node.name)
            if base_name == self.connection_step:
                base = _Nav()
            elif base_name in self.partial_nav:
                base = self.partial_nav[base_name]
            else:
                return None
        else:
            base = self._nav_state(base_node)
            if base is None or base.table is not None:
                return None
        key = node.target.key
        levels = ir.container_levels(self.q.connection)
        if len(base.path) < len(levels):
            # Workspace, lakehouse, database...: kept as written, so parameters are fine here.
            if len(key.fields) != 1 or key.fields[0][0] not in levels[len(base.path)]:
                return None
            if _mentions(key.fields[0][1], self.bindings):
                return None
            return _Nav(path=(*base.path, one_line(key.raw)))
        fields = {}
        for k, v in key.fields:
            if not (isinstance(v, m.Literal) and v.kind == "text"):
                return None
            fields[k] = v.value

        if ir.is_databricks(self.q.connection):
            if set(fields) != {"Name", "Kind"}:
                return None
            kind, name = fields["Kind"], fields["Name"]
            if kind == "Database" and base.catalog is None and base.schema is None:
                return _Nav(catalog=name)
            if kind == "Schema" and base.catalog is not None and base.schema is None:
                return _Nav(catalog=base.catalog, schema=name)
            if kind in ("Table", "View") and base.catalog is not None and base.schema is not None:
                return _Nav(table=ir.SourceTable(base.schema, name, catalog=base.catalog, kind=kind))
            return None

        if ir.is_lakehouse(self.q.connection):
            if set(fields) != {"Id", "ItemKind"}:
                return None
            if fields["ItemKind"] == "Schema" and base.schema is None:
                return _Nav(path=base.path, schema=fields["Id"])
            if fields["ItemKind"] == "Table":
                return _Nav(path=base.path, table=ir.SourceTable(base.schema, fields["Id"]))
            return None  # Files, shortcuts to folders, ...

        # SQL Server style (Fabric warehouses too): one step straight from the database.
        # Without a schema, SQL would have a bare name, which means another query.
        if set(fields) != {"Schema", "Item"}:
            return None
        return _Nav(path=base.path, table=ir.SourceTable(fields["Schema"], fields["Item"]))

    # ------------------------------------------------------------- top level
    def convert(self, tree: m.Node) -> ir.Query:
        if isinstance(tree, m.Let):
            bindings, body = tree.bindings, tree.body
        else:
            bindings = [m.Binding("Source", tree, "Source = " + tree.raw)]
            body = m.Ident("Source")
        self.bindings = {b.name: b for b in bindings}

        i = self.convert_prelude(bindings)
        flagged = False
        while i < len(bindings):
            b = bindings[i]
            try:
                consumed = self.convert_step(b, bindings, i)
            except Unsupported as exc:
                fname = _func_name(b.expr) or type(b.expr).__name__
                self.q.flags.append(ir.Flag(b.name, exc.reason if exc.reason else f"{fname} is not supported"))
                self.keep_tail(bindings, i, body)
                flagged = True
                break
            i += consumed

        if not flagged:
            if isinstance(body, m.Ident) and self.q.has_step(self.resolve(body.name)):
                self.q.output = self.resolve(body.name)
            else:
                self.q.flags.append(ir.Flag("(result)", "the query returns an expression rather than a step"))
                self.keep_tail(bindings, len(bindings), body)
        return self.q

    def keep_tail(self, bindings: list[m.Binding], i: int, body: m.Node) -> None:
        after = self._tail_start(bindings[i].expr if i < len(bindings) else body)
        if after is None:
            # Nothing translated: the whole query becomes the source prelude.
            raw = [b.raw for b in bindings[:i]]
            self.q.tail = ir.RawTail(after="", bindings=raw + [b.raw for b in bindings[i:]], body=body.raw)
            return
        self.q.output = after
        self.q.tail = ir.RawTail(after=after, bindings=[b.raw for b in bindings[i:]], body=body.raw)
        self.q.tail_names = self._tail_names("\n".join([*self.q.tail.bindings, body.raw]))

    def _tail_start(self, node: m.Node) -> str | None:
        """The translated step the raw tail continues from."""
        if isinstance(node, m.Invoke) and node.args:
            node = node.args[0]
        if isinstance(node, m.Ident) and self.q.has_step(self.resolve(node.name)):
            return self.resolve(node.name)
        for wanted in (lambda s: not isinstance(s.op, ir.SOURCE_OPS), lambda s: True):
            for s in reversed(self.q.steps):
                if wanted(s):
                    return s.name
        return None

    def _tail_names(self, raw: str) -> dict[str, str]:
        """Names the raw tail uses that the SQL wouldn't otherwise carry.

        Translated steps keep their names as CTEs, but connection, navigation and
        table steps get default names, and dropped or merged steps get none.
        """
        refs: dict[str, str] = {}
        if self.connection_step is not None:
            refs[self.connection_step] = "connection 1"
        for name, nav in self.partial_nav.items():
            if nav.schema is not None:
                refs[name] = "schema " + ir.dotted(nav.catalog, nav.schema)
            elif nav.catalog is not None:
                refs[name] = "catalog " + ir.dotted(nav.catalog)
            else:
                refs[name] = f"connection {len(nav.path) + 1}"
        for s in self.q.steps:
            if isinstance(s.op, ir.SourceTable):
                refs[s.name] = ir.table_ref(s.op)
            elif isinstance(s.op, ir.SourceQuery):
                refs[s.name] = f"query {s.op.name}"
            elif isinstance(s.op, ir.Join) and s.op.merge_step:
                refs[s.op.merge_step] = f"merge {s.name}"
        for name in self.aliases:
            target = self.resolve(name)
            refs[name] = refs.get(target, f"step {target}")

        used = set()  # steps the SQL will mention anyway
        for s in self.q.steps:
            used.update([s.input, getattr(s.op, "right", None), *getattr(s.op, "others", [])])
        used.add(self.q.output)
        out = {}
        for name, ref in refs.items():
            if not _uses_name(raw, name) or ref == f"query {name}":
                continue
            if name in used and self.q.has_step(name) and isinstance(self.q.step(name).op, ir.SourceTable) \
                    and name == self.q.step(name).op.default_step_name:
                continue  # pbt build gives it this name without being told
            out[name] = ref
        return out

    def convert_prelude(self, bindings: list[m.Binding]) -> int:
        """Consume leading source steps; returns the index of the first transform."""
        n = 0
        while n < len(bindings) and self.is_source_step(bindings[n], bindings[:n]):
            n += 1
        if n == 0:
            return 0
        pre = bindings[:n]
        first = pre[0]
        fname = _func_name(first.expr)
        # Sql.Database + navigation => connection + table
        if fname in STEP_DEFAULTS and not self._has_native_query(first.expr):
            self.q.connection = self.base_connection = one_line(first.expr.raw)
            self.connection_step = first.name
            if n == 1:
                return 1  # navigation will happen inside later steps
            if all(self.navigation(b.expr, b.name) is not None for b in pre[1:]):
                return n
            self.q.connection = None
            self.connection_step = None
            self.base_connection = None
            self.container = ()
            self.partial_nav.clear()
            self.q.steps.clear()
        if n == 1 and isinstance(first.expr, m.Ident) and first.expr.name not in self.bindings:
            self.add(first.name, ir.SourceQuery(first.expr.name))
            return 1
        self.add(pre[-1].name, ir.SourcePrelude([b.raw for b in pre]))
        for b in pre[:-1]:
            self.aliases.setdefault(b.name, b.name)  # known but not addressable
            self.aliases.pop(b.name)
        return n

    def _has_native_query(self, node: m.Node) -> bool:
        if isinstance(node, m.Invoke) and len(node.args) >= 3 and isinstance(node.args[2], m.RecordExpr):
            return any(k == "Query" for k, _ in node.args[2].fields)
        return False

    def is_source_step(self, b: m.Binding, previous: list[m.Binding]) -> bool:
        expr = b.expr
        fname = _func_name(expr)
        if fname is not None:
            if fname == "Table.PromoteHeaders":
                return bool(previous)
            if fname.startswith("Table.") or fname.startswith("List."):
                return False
            if fname in self.bindings:  # custom function defined in this query
                return False
            if fname.split(".")[0] in SOURCE_NAMESPACES or fname.startswith("#"):
                return True
            return not previous  # an unknown call first is the source; later it's a transform
        if isinstance(expr, (m.ItemAccess, m.FieldAccess)) and previous:
            return True
        if isinstance(expr, m.Ident) and not previous:
            return True
        return False

    # --------------------------------------------------------------- steps
    def convert_step(self, b: m.Binding, bindings: list[m.Binding], i: int) -> int:
        expr = b.expr
        fname = _func_name(expr)
        if fname is None:
            if isinstance(expr, m.Ident):
                target = self.table_input(expr)
                self.aliases[b.name] = target
                return 1
            nav = self.navigation(expr, b.name)
            if nav is not None:
                return 1
            raise Unsupported(f"this step is a {type(expr).__name__.lower()} expression, not a table transformation")
        if fname not in TABLE_FUNCS:
            if fname in UNSUPPORTED_REASONS:
                raise Unsupported(f"{fname}: {UNSUPPORTED_REASONS[fname]}")
            if fname in self.bindings or "." not in fname:
                raise Unsupported(f"calls '{fname}', which looks like a custom function or another query; "
                                  "pbt can't see inside it")
            raise Unsupported(f"{fname} has no translation yet")
        args = expr.args
        handler = getattr(self, "step_" + fname.split(".", 1)[1])
        return handler(b, args, bindings, i)

    def step_Buffer(self, b, args, bindings, i):
        self.aliases[b.name] = self.table_input(args[0])
        self.q.warnings.append(f"{b.name}: {BUFFER_DROPPED}")
        return 1

    def step_SelectRows(self, b, args, bindings, i):
        src = self.table_input(args[0])
        pred = self.row_function(args[1])
        self.add(b.name, ir.Filter(pred), src)
        return 1

    def step_SelectColumns(self, b, args, bindings, i):
        src = self.table_input(args[0])
        self._no_missing_field(args)
        self.add(b.name, ir.SelectColumns(self.text_list(args[1])), src)
        return 1

    def step_RemoveColumns(self, b, args, bindings, i):
        src = self.table_input(args[0])
        self._no_missing_field(args)
        self.add(b.name, ir.RemoveColumns(self.text_list(args[1])), src)
        return 1

    def _no_missing_field(self, args):
        if len(args) > 2:
            raise Unsupported("MissingField options are not supported")

    def step_ReorderColumns(self, b, args, bindings, i):
        src = self.table_input(args[0])
        if len(args) > 2:
            raise Unsupported("MissingField options are not supported")
        columns = self.text_list(args[1])
        twice = next((c for c in columns if columns.count(c) > 1), None)
        if twice is not None:
            raise Unsupported(f"lists the column {twice} twice")
        self.add(b.name, ir.ReorderColumns(columns), src)
        return 1

    def step_Unpivot(self, b, args, bindings, i):
        src = self.table_input(args[0])
        if len(args) != 4:
            raise Unsupported("expected Table.Unpivot(table, columns, attribute column, value column)")
        columns = self.text_list(args[1])
        if not columns:
            raise Unsupported("unpivots no columns")
        twice = next((c for c in columns if columns.count(c) > 1), None)
        if twice is not None:
            raise Unsupported(f"lists the column {twice} twice")
        attribute, value = self.text(args[2]), self.text(args[3])
        if attribute == value:
            raise Unsupported(f"names the attribute and the value column both {attribute}")
        self.add(b.name, ir.Unpivot(columns, attribute, value), src)
        return 1

    def step_UnpivotOtherColumns(self, b, args, bindings, i):
        src = self.table_input(args[0])
        if len(args) != 4:
            raise Unsupported("expected Table.UnpivotOtherColumns(table, columns, attribute column, value column)")
        keep = self.text_list(args[1])
        twice = next((c for c in keep if keep.count(c) > 1), None)
        if twice is not None:
            raise Unsupported(f"lists the column {twice} twice")
        attribute, value = self.text(args[2]), self.text(args[3])
        if attribute == value:
            raise Unsupported(f"names the attribute and the value column both {attribute}")
        cols = step_columns(self.q, src, self.lookup)
        if not cols.complete:
            raise Unsupported("'unpivot other columns' needs every column of its input, and pbt can't see "
                              f"them for {src}; SQL's UNPIVOT has to list the columns it unpivots")
        missing = next((c for c in keep if c not in cols.names), None)
        if missing is not None:
            raise Unsupported(f"keeps the column {missing}, which {src} doesn't have")
        columns = [c for c in cols.names if c not in keep]
        if not columns:
            raise Unsupported("keeps every column, so there's nothing to unpivot")
        self.add(b.name, ir.Unpivot(columns, attribute, value, keep=[c for c in cols.names if c in keep]), src)
        return 1

    def step_RenameColumns(self, b, args, bindings, i):
        src = self.table_input(args[0])
        if len(args) > 2:
            raise Unsupported("MissingField options are not supported")
        pairs = [(a, c) for a, c in self.pairs(args[1], self.text)]
        self.add(b.name, ir.RenameColumns(pairs), src)
        return 1

    def step_TransformColumnTypes(self, b, args, bindings, i):
        src = self.table_input(args[0])
        if len(args) > 2:
            self.q.warnings.append(f"{b.name}: culture argument ignored")
        pairs = []
        for col, typ in self.pairs(args[1], self.m_type):
            if typ is not None:
                pairs.append((col, typ))
        self.add(b.name, ir.ChangeTypes(pairs), src)
        return 1

    def step_TransformColumns(self, b, args, bindings, i):
        src = self.table_input(args[0])
        if len(args) > 2:
            raise Unsupported("a default transformation for other columns is not supported")
        items = []
        for entry in self.list_items(args[1], allow_single_pair=True):
            if not isinstance(entry, m.ListExpr) or len(entry.items) not in (2, 3):
                raise Unsupported("expected {column, transformation} pairs")
            col = self.text(entry.items[0])
            items.append((col, self.value_function(entry.items[1], col)))
        self.add(b.name, ir.ReplaceColumns(items), src)
        return 1

    def step_ReplaceValue(self, b, args, bindings, i):
        if len(args) != 5:
            raise Unsupported("unexpected Table.ReplaceValue arguments")
        src = self.table_input(args[0])
        old, new = self.expr(args[1], {}), self.expr(args[2], {})
        replacer = args[3]
        cols = self.text_list(args[4])
        items = []
        for c in cols:
            if isinstance(replacer, m.Ident) and replacer.name == "Replacer.ReplaceText":
                items.append((c, ir.Call("replace", (ir.Col(c), old, new))))
            elif isinstance(replacer, m.Ident) and replacer.name == "Replacer.ReplaceValue":
                cond = ir.IsNull(ir.Col(c)) if old == ir.Lit(None, "null") else ir.BinOp("=", ir.Col(c), old)
                items.append((c, ir.Case(cond, new, ir.Col(c))))
            else:
                raise Unsupported("custom replacer functions are not supported")
        self.add(b.name, ir.ReplaceColumns(items), src)
        return 1

    def step_AddColumn(self, b, args, bindings, i):
        src = self.table_input(args[0])
        name = self.text(args[1])
        typ = self.m_type(args[3]) if len(args) > 3 else None
        self.add(b.name, ir.AddColumn(name, self.row_function(args[2]), typ), src)
        return 1

    def step_Group(self, b, args, bindings, i):
        src = self.table_input(args[0])
        if len(args) > 3:
            raise Unsupported("GroupKind.Local and custom comparers group consecutive rows only; no SQL equivalent")
        keys = self.text_list(args[1])
        aggs = []
        for entry in self.list_items(args[2], allow_single_pair=True):
            if not isinstance(entry, m.ListExpr) or len(entry.items) not in (2, 3):
                raise Unsupported("expected {name, each aggregation, type} entries")
            name = self.text(entry.items[0])
            aggs.append(self.aggregate(name, entry.items[1]))
        self.add(b.name, ir.Group(keys, aggs), src)
        return 1

    def aggregate(self, name: str, fn: m.Node) -> ir.Aggregate:
        body = fn.body if isinstance(fn, m.Each) else None
        if body is None:
            raise Unsupported(f"aggregation '{name}' isn't an 'each' expression")
        if isinstance(body, m.Ident) and body.name == "_":
            raise Unsupported(f"'{name}' keeps all rows as a nested table; no SQL equivalent")
        fname = _func_name(body)
        simple = {"List.Sum": "sum", "List.Average": "avg", "List.Min": "min", "List.Max": "max",
                  "List.NonNullCount": "count"}
        if fname == "Table.RowCount" and len(body.args) == 1 and isinstance(body.args[0], m.Ident) and body.args[0].name == "_":
            return ir.Aggregate(name, "count_star", None)
        if fname in ("List.Count", "List.NonNullCount") and len(body.args) == 1 and _func_name(body.args[0]) == "List.Distinct":
            col = self.group_column(body.args[0].args[0], name)
            if fname == "List.Count":
                self.q.warnings.append(f"'{name}': List.Count(List.Distinct()) counts null as a value; COUNT(DISTINCT) doesn't")
            return ir.Aggregate(name, "count_distinct", col)
        if fname == "List.Count" and len(body.args) == 1:
            self.group_column(body.args[0], name)
            return ir.Aggregate(name, "count_star", None)
        if fname in simple and len(body.args) == 1:
            return ir.Aggregate(name, simple[fname], self.group_column(body.args[0], name))
        raise Unsupported(f"aggregation '{name}' ({body.raw}) is not supported yet")

    def group_column(self, node: m.Node, agg: str) -> str:
        if isinstance(node, m.FieldAccess) and (node.target is None or (isinstance(node.target, m.Ident) and node.target.name == "_")):
            return node.name
        raise Unsupported(f"aggregation '{agg}' must aggregate a single column")

    def step_Sort(self, b, args, bindings, i):
        src = self.table_input(args[0])
        keys = []
        node = args[1]
        items = [node] if isinstance(node, m.Literal) else self.list_items(node, allow_single_pair=True)
        for item in items:
            if isinstance(item, m.Literal) and item.kind == "text":
                keys.append((item.value, False))
            elif isinstance(item, m.ListExpr) and len(item.items) == 2:
                order = item.items[1]
                desc = isinstance(order, m.Ident) and order.name == "Order.Descending"
                if not (isinstance(order, m.Ident) and order.name in ("Order.Ascending", "Order.Descending")) and not (
                        isinstance(order, m.Literal) and order.value in (0, 1)):
                    raise Unsupported("custom sort comparers are not supported")
                if isinstance(order, m.Literal):
                    desc = order.value == 1
                keys.append((self.text(item.items[0]), desc))
            else:
                raise Unsupported("custom sort comparers are not supported")
        self.add(b.name, ir.Sort(keys), src)
        return 1

    def step_AddIndexColumn(self, b, args, bindings, i):
        if not 2 <= len(args) <= 5:
            raise Unsupported("expected Table.AddIndexColumn(table, name, start, increment, type)")
        src = self.table_input(args[0])
        sort = self.q.step(src).op
        if not isinstance(sort, ir.Sort):
            raise Unsupported(f"Table.AddIndexColumn: {INDEX_REASON}")
        name = self.text(args[1])
        start = self.whole_number(args[2], "start", 0) if len(args) > 2 else 0
        increment = self.whole_number(args[3], "increment", 1) if len(args) > 3 else 1
        if increment == 0:
            raise Unsupported("an index that goes up by 0 gives every row the same number; add a column instead")
        typ = self.m_type(args[4]) if len(args) > 4 else None
        if typ is not None and typ not in ir.INDEX_TYPES:
            raise Unsupported(f"an index column of type {args[4].raw} is not supported; index numbers are whole numbers")
        self.add(b.name, ir.AddIndex(name, list(sort.keys), start, increment, typ), src)
        return 1

    def step_FillDown(self, b, args, bindings, i, up: bool = False):
        func = "Table.FillUp" if up else "Table.FillDown"
        if len(args) != 2:
            raise Unsupported(f"expected {func}(table, columns)")
        src = self.table_input(args[0])
        order = ir.row_order(self.q, src)
        if order is None:
            what, sql = ("fill up", "FIRST_VALUE(col) IGNORE NULLS") if up else ("fill down", "LAST_VALUE(col) IGNORE NULLS")
            raise Unsupported(f"{func}: {FILL_REASON.format(what=what, sql=sql)}")
        columns = self.text_list(args[1])
        if not columns:
            raise Unsupported("fills no columns")
        twice = next((c for c in columns if columns.count(c) > 1), None)
        if twice is not None:
            raise Unsupported(f"lists the column {twice} twice")
        self.add(b.name, ir.FillDown(columns, order, up), src)
        return 1

    def step_FillUp(self, b, args, bindings, i):
        return self.step_FillDown(b, args, bindings, i, up=True)

    def whole_number(self, node: m.Node, what: str, default: int) -> int:
        """A literal whole number argument, or ``default`` for null."""
        sign = 1
        if isinstance(node, m.Unary) and node.op in ("-", "+"):
            sign, node = (-1 if node.op == "-" else 1), node.operand
        if isinstance(node, m.Literal) and node.kind == "null" and sign == 1:
            return default
        if isinstance(node, m.Literal) and node.kind == "number" and isinstance(node.value, int):
            return sign * node.value
        raise Unsupported(f"the index {what} must be a whole number, not {node.raw}")

    def step_FirstN(self, b, args, bindings, i):
        src = self.table_input(args[0])
        n = args[1]
        if not (isinstance(n, m.Literal) and n.kind == "number" and isinstance(n.value, int)):
            raise Unsupported("Table.FirstN with a condition (keep rows while ...) depends on row order")
        self.add(b.name, ir.Limit(n.value), src)
        return 1

    def step_Distinct(self, b, args, bindings, i):
        if not 1 <= len(args) <= 2:
            raise Unsupported("expected Table.Distinct(table, columns)")
        if len(args) == 1:
            self.add(b.name, ir.Distinct(), self.table_input(args[0]))
            return 1
        source = args[0]
        if _func_name(source) == "Table.Buffer" and len(source.args) == 1:
            source = source.args[0]  # Table.Distinct(Table.Buffer(#"Sorted Rows"), …): what pbt writes back
        src = self.table_input(source)
        columns = self.distinct_columns(args[1])
        order = ir.row_order(self.q, src)
        if order is None:
            raise Unsupported(f"Table.Distinct: {DISTINCT_REASON}")
        buffer = self.buffer_step(source) if source is args[0] else None
        if source is args[0] and buffer is None:
            self.q.warnings.append(f"{b.name}: {UNBUFFERED_WARNING}")
        elif buffer is not None:  # not dropped after all: pbt writes it back, inside the Table.Distinct
            self.q.warnings = [w for w in self.q.warnings if w != f"{buffer}: {BUFFER_DROPPED}"]
        self.add(b.name, ir.DistinctBy(columns, order), src)
        return 1

    def buffer_step(self, node: m.Node) -> str | None:
        """The Table.Buffer step ``node`` names (perhaps through other names for it), or None."""
        name = node.name if isinstance(node, m.Ident) else None
        while name in self.aliases:
            b = self.bindings.get(name)
            if b is not None and _func_name(b.expr) == "Table.Buffer":
                return name
            name = self.aliases[name]
        return None

    def distinct_columns(self, node: m.Node) -> list[str]:
        """The columns Table.Distinct compares: "a" or {"a", "b"}; comparers are refused."""
        if isinstance(node, m.ListExpr) and any(not (isinstance(x, m.Literal) and x.kind == "text") for x in node.items):
            raise Unsupported("Table.Distinct with a comparer (such as Comparer.OrdinalIgnoreCase) is not supported "
                              "yet; pbt compares the columns exactly, as Power Query does by default")
        columns = self.text_list(node)
        if not columns:
            raise Unsupported("Table.Distinct on no columns")
        twice = next((c for c in columns if columns.count(c) > 1), None)
        if twice is not None:
            raise Unsupported(f"lists the column {twice} twice")
        return columns

    def step_Combine(self, b, args, bindings, i):
        if len(args) > 1:
            raise Unsupported("Table.Combine with an explicit column list is not supported yet")
        if not isinstance(args[0], m.ListExpr):
            raise Unsupported("Table.Combine needs a literal list of tables, e.g. {#\"Step\", OtherQuery}")
        items = args[0].items
        if len(items) < 2:
            raise Unsupported("Table.Combine of a single table; remove the step or add the other tables")
        inputs = [self.table_input(t) for t in items]
        self.add(b.name, ir.Combine(inputs[1:]), inputs[0])
        self.q.warnings.append(f"{b.name}: {COMBINE_WARNING}")
        return 1

    def step_NestedJoin(self, b, args, bindings, i):
        if len(args) not in (5, 6):
            raise Unsupported("join comparers are not supported")
        left = self.table_input(args[0])
        lkeys = self.text_list(args[1])
        right = self.table_input(args[2])
        rkeys = self.text_list(args[3])
        newcol = self.text(args[4])
        kind = "left"
        if len(args) == 6:
            k = args[5]
            if not (isinstance(k, m.Ident) and k.name in JOIN_KINDS):
                raise Unsupported("unknown join kind")
            kind = JOIN_KINDS[k.name]
        # The merge must be followed by an expand of the nested column.
        nxt = bindings[i + 1] if i + 1 < len(bindings) else None
        if kind in ("left_anti", "right_anti"):
            columns: list[tuple[str, str]] = []
            if nxt is not None and _func_name(nxt.expr) == "Table.RemoveColumns" \
                    and isinstance(nxt.expr.args[0], m.Ident) and nxt.expr.args[0].name == b.name \
                    and self.text_list(nxt.expr.args[1]) == [newcol]:
                self.add(nxt.name, ir.Join(right, lkeys, rkeys, kind, [], b.name, newcol), left)
                return 2
            raise Unsupported("anti join must be followed by removing the merged column")
        if nxt is None or _func_name(nxt.expr) != "Table.ExpandTableColumn":
            raise Unsupported("the merged column is a nested table; expand it in the next step")
        eargs = nxt.expr.args
        if not (isinstance(eargs[0], m.Ident) and eargs[0].name == b.name and self.text(eargs[1]) == newcol):
            raise Unsupported("the merged column is a nested table; expand it in the next step")
        cols = self.text_list(eargs[2])
        names = self.text_list(eargs[3]) if len(eargs) > 3 else list(cols)
        self.add(nxt.name, ir.Join(right, lkeys, rkeys, kind, list(zip(cols, names)), b.name, newcol), left)
        return 2

    # ------------------------------------------------------------ arguments
    def text(self, node: m.Node) -> str:
        if isinstance(node, m.Literal) and node.kind == "text":
            return node.value
        raise Unsupported(f"expected a text value but found {node.raw or type(node).__name__}")

    def list_items(self, node: m.Node, allow_single_pair: bool = False) -> list[m.Node]:
        if not isinstance(node, m.ListExpr):
            raise Unsupported(f"expected a list but found {node.raw}")
        if allow_single_pair and node.items and not isinstance(node.items[0], m.ListExpr):
            return [node]
        return node.items

    def text_list(self, node: m.Node) -> list[str]:
        if isinstance(node, m.Literal) and node.kind == "text":
            return [node.value]
        return [self.text(x) for x in self.list_items(node)]

    def pairs(self, node: m.Node, second):
        out = []
        for item in self.list_items(node, allow_single_pair=True):
            if not isinstance(item, m.ListExpr) or len(item.items) != 2:
                raise Unsupported("expected {column, value} pairs")
            out.append((self.text(item.items[0]), second(item.items[1])))
        return out

    def m_type(self, node: m.Node) -> str | None:
        name = node.name if isinstance(node, (m.TypeExpr, m.Ident)) else None
        if name in ("any", "anynonnull"):
            return None
        if name == "datetimezone" or name == "DateTimeZone.Type":
            self.q.warnings.append("datetimezone mapped to TIMESTAMP (time zone offset dropped)")
            return "datetime"
        if name in M_TYPE_NAMES:
            return M_TYPE_NAMES[name]
        raise Unsupported(f"type {node.raw} is not supported yet")

    # ----------------------------------------------------------- expressions
    def row_function(self, node: m.Node) -> ir.Expr:
        if isinstance(node, m.Each):
            return self.expr(node.body, {"row": "_"})
        if isinstance(node, m.Func) and len(node.params) == 1:
            return self.expr(node.body, {"row": node.params[0]})
        raise Unsupported("expected an 'each' expression")

    def value_function(self, node: m.Node, col: str) -> ir.Expr:
        if isinstance(node, m.Each):
            return self.expr(node.body, {"value": ("_", col)})
        if isinstance(node, m.Func) and len(node.params) == 1:
            return self.expr(node.body, {"value": (node.params[0], col)})
        if isinstance(node, m.Ident):
            if node.name in SCALAR_FUNCS and node.name not in ("Text.Start", "Text.End", "Text.Replace", "Date.AddDays"):
                return ir.Call(SCALAR_FUNCS[node.name], (ir.Col(col),))
            if node.name in CAST_FUNCS:
                return ir.Cast(ir.Col(col), CAST_FUNCS[node.name])
            if node.name == "Number.Round":
                return ir.Call("bround", (ir.Col(col), ir.Lit(0, "number")))
        raise Unsupported(f"column transformation {node.raw} is not supported yet")

    def expr(self, node: m.Node, ctx: dict) -> ir.Expr:
        row = ctx.get("row")
        value = ctx.get("value")
        if isinstance(node, m.Literal):
            return ir.Lit(node.value, node.kind)
        if isinstance(node, m.FieldAccess):
            if node.target is None or (isinstance(node.target, m.Ident) and node.target.name == row):
                if row is None:
                    raise Unsupported(f"{node.raw}: row fields are not available here")
                return ir.Col(node.name)
            raise Unsupported(f"{node.raw}: only fields of the current row are supported")
        if isinstance(node, m.Ident):
            if value is not None and node.name == value[0]:
                return ir.Col(value[1])
            return self.parameter(node.name)
        if isinstance(node, m.Unary):
            inner = self.expr(node.operand, ctx)
            if node.op == "not":
                return ir.Not(inner)
            if node.op == "-":
                if isinstance(inner, ir.Lit) and inner.kind == "number":
                    return ir.Lit(-inner.value, "number")
                return ir.Call("neg", (inner,))
            return inner
        if isinstance(node, m.BinOp):
            return self.binop(node, ctx)
        if isinstance(node, m.If):
            return ir.Case(self.expr(node.cond, ctx), self.expr(node.then, ctx), self.expr(node.else_, ctx))
        if isinstance(node, m.Invoke):
            return self.call(node, ctx)
        raise Unsupported(f"{node.raw} is not supported in expressions yet")

    def parameter(self, name: str) -> ir.Param:
        """A name an expression reads that isn't the row or value: a model parameter, or nothing pbt converts.

        With the model at hand (``pbt import``, ``pbt build``) only its parameters count. On its own (a
        single .m file) pbt can't tell, so any name that isn't a step of this query, or a library name
        such as ``Number.PI``, is taken for one: Power Query would refuse the query otherwise.
        """
        if name in self.bindings:
            raise Unsupported(f"refers to step '{name}' inside an expression; only parameters are supported there")
        known = getattr(self.lookup, "parameters", None)
        if known is not None:
            if name not in known:
                raise Unsupported(f"refers to '{name}' inside an expression, which isn't a parameter of the model "
                                  "(other queries aren't supported there)")
            self.q.parameters[name] = known[name]
        elif "." in name:
            raise Unsupported(f"{name} is not supported in expressions yet")
        else:
            self.q.parameters.setdefault(name, ir.Parameter(name))
        return ir.Param(name)

    def binop(self, node: m.BinOp, ctx: dict) -> ir.Expr:
        op = node.op
        if op in ("=", "<>"):
            for a, b in ((node.left, node.right), (node.right, node.left)):
                if isinstance(b, m.Literal) and b.kind == "null":
                    return ir.IsNull(self.expr(a, ctx), negated=(op == "<>"))
        left, right = self.expr(node.left, ctx), self.expr(node.right, ctx)
        if op == "&":
            return ir.BinOp("concat", left, right)
        if op == "??":
            return ir.Call("coalesce", (left, right))
        if op in ("=", "<>", "<", ">", "<=", ">=", "and", "or", "+", "-", "*", "/"):
            return ir.BinOp(op, left, right)
        raise Unsupported(f"operator '{op}' is not supported")

    def call(self, node: m.Invoke, ctx: dict) -> ir.Expr:
        fname = _func_name(node)
        args = node.args
        if fname in ("#date", "#datetime"):
            nums = [a.value for a in args if isinstance(a, m.Literal) and a.kind == "number"]
            if len(nums) != len(args):
                raise Unsupported(f"{node.raw}: only literal dates are supported")
            if fname == "#date":
                return ir.Lit(dt.date(*[int(n) for n in nums]).isoformat(), "date")
            nums = [int(n) for n in nums[:5]] + [nums[5]]
            sec = nums[5]
            value = dt.datetime(*nums[:5], int(sec), int(round((sec - int(sec)) * 1e6)))
            return ir.Lit(value.isoformat(sep=" "), "datetime")
        if fname in CAST_FUNCS and len(args) == 1:
            return ir.Cast(self.expr(args[0], ctx), CAST_FUNCS[fname])
        if fname in ("Text.Contains", "Text.StartsWith", "Text.EndsWith"):
            canon = {"Text.Contains": "contains", "Text.StartsWith": "startswith", "Text.EndsWith": "endswith"}[fname]
            a, b = self.expr(args[0], ctx), self.expr(args[1], ctx)
            if len(args) == 3:
                if isinstance(args[2], m.Ident) and args[2].name == "Comparer.OrdinalIgnoreCase":
                    return ir.Call(canon, (ir.Call("lower", (a,)), ir.Call("lower", (b,))))
                if not (isinstance(args[2], m.Ident) and args[2].name == "Comparer.Ordinal"):
                    raise Unsupported(f"{fname} with a custom comparer is not supported")
            return ir.Call(canon, (a, b))
        if fname in ("Text.Middle", "Text.Range") and len(args) == 3:
            start = self.expr(args[1], ctx)
            one_based = ir.Lit(start.value + 1, "number") if isinstance(start, ir.Lit) else ir.BinOp("+", start, ir.Lit(1, "number"))
            return ir.Call("substr", (self.expr(args[0], ctx), one_based, self.expr(args[2], ctx)))
        if fname == "Number.Round":
            x = self.expr(args[0], ctx)
            digits = self.expr(args[1], ctx) if len(args) > 1 else ir.Lit(0, "number")
            mode = "bround"
            if len(args) > 2:
                mode_node = args[2]
                if isinstance(mode_node, m.Ident) and mode_node.name == "RoundingMode.AwayFromZero":
                    mode = "round"
                elif not (isinstance(mode_node, m.Ident) and mode_node.name == "RoundingMode.ToEven"):
                    raise Unsupported(f"{mode_node.raw} is not supported")
            return ir.Call(mode, (x, digits))
        if fname == "Text.Combine":
            if not isinstance(args[0], m.ListExpr):
                raise Unsupported("Text.Combine needs a literal list of values")
            sep = self.expr(args[1], ctx) if len(args) > 1 else ir.Lit("", "text")
            return ir.Call("concat_ws", (sep, *[self.expr(x, ctx) for x in args[0].items]))
        if fname == "List.Contains" and len(args) == 2 and isinstance(args[0], m.ListExpr):
            return ir.InList(self.expr(args[1], ctx), tuple(self.expr(x, ctx) for x in args[0].items))
        if fname in SCALAR_FUNCS:
            canon = SCALAR_FUNCS[fname]
            arity = ir.FUNCTIONS[canon]
            if arity is not None and len(args) != arity:
                raise Unsupported(f"{fname} with {len(args)} arguments is not supported")
            return ir.Call(canon, tuple(self.expr(a, ctx) for a in args))
        if fname in UNSUPPORTED_REASONS:
            raise Unsupported(f"{fname}: {UNSUPPORTED_REASONS[fname]}")
        raise Unsupported(f"function {fname or node.func.raw} has no SQL translation yet")


def m_to_ir(src: str, name: str = "Query", lookup: ColumnLookup | None = None) -> ir.Query:
    """Convert M source text to a plan. Parse errors become a single flag.

    ``lookup`` gives the columns of other queries in the model, which
    Table.UnpivotOtherColumns needs when it reads one.
    """
    try:
        tree = parse(src)
    except MParseError as exc:
        q = ir.Query(name=name)
        q.flags.append(ir.Flag("(parse)", f"pbt couldn't parse this M: {exc}"))
        q.tail = ir.RawTail(after="", bindings=[], body=src.strip())
        return q
    return _Converter(name, lookup).convert(tree)


# A parameter's Type in its `meta` record -> pbt's canonical type. Others (Any, Time, Duration...) have none.
PARAMETER_TYPES = {"Text": "text", "Number": "number", "Decimal": "decimal", "Currency": "decimal",
                   "Date": "date", "DateTime": "datetime", "Logical": "bool"}


def read_parameter(name: str, text: str) -> ir.Parameter:
    """What a parameter's M (``#date(2024, 1, 1) meta [IsParameterQuery=true, Type="Date", ...]``) says.

    The type comes from ``Type`` in the meta record, the value from the literal before it;
    either is None when pbt can't read it.
    """
    try:
        tree = parse(text)
    except MParseError:
        return ir.Parameter(name)
    value_node, type_name = tree, None
    if isinstance(tree, m.BinOp) and tree.op == "meta":
        value_node = tree.left
        if isinstance(tree.right, m.RecordExpr):
            for key, v in tree.right.fields:
                if key == "Type" and isinstance(v, m.Literal) and v.kind == "text":
                    type_name = v.value
    try:
        value = _Converter(name).expr(value_node, {})
    except Unsupported:
        value = None
    if not isinstance(value, ir.Lit):
        value = None
    return ir.Parameter(name, PARAMETER_TYPES.get(type_name or ""), value)
