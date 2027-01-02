"""Fold linter: find the steps of a Power Query that stop query folding.

Query folding is Power Query turning steps into one query that the source runs
(SQL, for a database). At the first step that can't fold, Power Query reads
everything up to there and does that step, and every step after it, itself.
This module works on the M of each query, step by step, and reports:

- the step where folding stops, with the reason and how many later steps run in
  Power Query because of it;
- queries whose source never folds (Excel, CSV, web), as a note, since there is
  nothing to fix there;
- steps pbt can't judge (an unfamiliar function or connector), as a note, after
  which it stops checking rather than guess.

It looks at the shape of each step, not at every function inside it: a filter
that calls a text function the connector can't translate still passes here.
Power BI Desktop's *View Native Query* and the folding indicators are the final
word; this finds the usual suspects across a whole model at once.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .m import ast as m
from .m.parser import MParseError, parse

# Connectors whose tables fold (SQL-style sources). A `Query` option makes them native queries.
FOLDING_SOURCES = {
    "Sql.Database", "Sql.Databases", "Oracle.Database", "PostgreSQL.Database", "MySQL.Database",
    "Snowflake.Databases", "GoogleBigQuery.Database", "AmazonRedshift.Database", "Teradata.Database",
    "SapHana.Database", "DB2.Database", "Databricks.Catalogs", "DatabricksMultiCloud.Catalogs",
    "Lakehouse.Contents", "Fabric.Warehouse",
}

# Sources that never fold: Power Query reads the whole file or response and does every step itself.
NO_FOLD_SOURCES = {
    "Excel.Workbook": "Excel files don't fold",
    "Excel.CurrentWorkbook": "Excel tables don't fold",
    "Csv.Document": "CSV files don't fold",
    "Json.Document": "JSON doesn't fold",
    "Xml.Tables": "XML doesn't fold",
    "Xml.Document": "XML doesn't fold",
    "Pdf.Tables": "PDF files don't fold",
    "Folder.Files": "folders of files don't fold",
    "Folder.Contents": "folders of files don't fold",
    "SharePoint.Files": "SharePoint files don't fold",
    "SharePoint.Contents": "SharePoint files don't fold",
    "Web.Page": "web pages don't fold",
    "Table.FromRows": "a table typed into the query doesn't fold",
    "Table.FromRecords": "a table typed into the query doesn't fold",
    "Table.FromList": "a table built from a list doesn't fold",
    "Table.FromColumns": "a table typed into the query doesn't fold",
    "Table.FromValue": "a table built from a value doesn't fold",
    "#table": "a table typed into the query doesn't fold",
}

# Steps that stop folding on SQL-style sources, and why.
BREAKS = {
    "Table.Buffer": "Table.Buffer loads the rows into memory, so nothing after it folds",
    "Table.AddIndexColumn": "index columns don't fold: Power Query numbers the rows itself",
    "Table.FillDown": "fill down doesn't fold: it depends on row order, which a database doesn't keep",
    "Table.FillUp": "fill up doesn't fold: it depends on row order, which a database doesn't keep",
    "Table.LastN": "keeping the bottom rows doesn't fold: SQL has no clause for the last rows "
                   "(sort the other way and keep the top rows instead)",
    "Table.RemoveLastN": "removing the bottom rows doesn't fold: SQL has no clause for the last rows",
    "Table.ReverseRows": "reversing the rows doesn't fold (sort the other way instead)",
    "Table.Transpose": "transposing doesn't fold",
    "Table.PromoteHeaders": "promoting headers doesn't fold: it reads the first row",
    "Table.DemoteHeaders": "demoting headers doesn't fold",
    "Table.InsertRows": "inserting rows typed into the query doesn't fold",
    "Table.SplitColumn": "splitting a column usually doesn't fold",
}

# Steps that fold on SQL-style sources (their row-level expressions are checked separately).
FOLDS = {
    "Table.SelectRows", "Table.SelectColumns", "Table.RemoveColumns", "Table.RenameColumns",
    "Table.TransformColumnTypes", "Table.AddColumn", "Table.TransformColumns", "Table.ReplaceValue",
    "Table.Group", "Table.Sort", "Table.FirstN", "Table.Distinct", "Table.NestedJoin", "Table.Join",
    "Table.ExpandTableColumn", "Table.Combine", "Table.Unpivot", "Table.UnpivotOtherColumns",
    "Table.ReorderColumns", "Table.DuplicateColumn",
}

# Table functions that return a value rather than a table.
TABLE_SCALARS = {
    "Table.RowCount", "Table.Column", "Table.ColumnNames", "Table.IsEmpty", "Table.First", "Table.Last",
    "Table.Max", "Table.Min", "Table.ToRecords", "Table.ToList", "Table.ToRows", "Table.ToColumns",
    "Table.Contains", "Table.ContainsAll", "Table.ContainsAny", "Table.HasColumns", "Table.Keys",
    "Table.MatchesAllRows", "Table.MatchesAnyRows", "Table.PositionOf", "Table.FindText", "Table.Schema",
    "Table.Profile", "Table.ColumnCount", "Table.SingleRow",
}

# Library namespaces whose functions work on values, not tables from a source.
VALUE_NAMESPACES = {
    "List", "Text", "Number", "Date", "DateTime", "DateTimeZone", "Time", "Duration", "Record", "Value",
    "Byte", "Int8", "Int16", "Int32", "Int64", "Logical", "Character", "Binary", "BinaryFormat", "Lines",
    "Splitter", "Combiner", "Comparer", "Replacer", "Uri", "Expression", "Function", "Type", "Guid",
    "Currency", "Decimal", "Double", "Percentage", "Single", "Error", "Diagnostics", "File", "Web",
    "Order", "JoinKind", "JoinAlgorithm", "MissingField", "RoundingMode", "Occurrence", "Culture",
    "QuoteStyle", "ExtraValues", "GroupKind", "Precision", "TextEncoding", "Compression", "Day",
    "Variable", "Character",
}

# Which arguments of a Table function are tables (default: the first).
TABLE_ARGS = {
    "Table.NestedJoin": (0, 2), "Table.Join": (0, 2), "Table.FuzzyNestedJoin": (0, 2),
    "Table.FuzzyJoin": (0, 2), "Table.AddJoinColumn": (0, 2),
}

# Navigation fields that pick a different database or lakehouse, so belong to the source's identity.
_IDENTITY_FIELDS = {"workspaceId", "workspaceName", "lakehouseId", "lakehouseName", "warehouseId", "warehouseName"}

_PARAM = re.compile(r'^\s*(?P<value>"(?:[^"]|"")*"|[-\d.]+|true|false)\s+meta\b', re.S)
_GENERATED = re.compile(r"^// pbt:generated .*$", re.M)


@dataclass
class Finding:
    step: str
    level: str  # "warning" (folding stops here) | "also" (would stop it, after an earlier one)
    #             | "note" (nothing to fix, or pbt can't tell)
    reason: str
    later: int = 0  # later steps that run in Power Query because of this one

    def __str__(self) -> str:
        text = f"{self.step}: {self.reason}"
        if self.level == "warning" and self.later:
            text += f"; the {self.later} step{'s' if self.later > 1 else ''} after it run{'' if self.later > 1 else 's'} in Power Query too"
        return text


@dataclass
class QueryLint:
    name: str
    status: str  # folds | breaks | no-fold | unknown | skipped | error
    findings: list[Finding] = field(default_factory=list)

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings if f.level == "warning"]

    def as_dict(self) -> dict:
        return {"query": self.name, "status": self.status,
                "findings": [{"step": f.step, "level": f.level, "reason": f.reason, "later_steps": f.later}
                             for f in self.findings]}


@dataclass(frozen=True)
class _State:
    kind: str  # fold | native | local | nofold | unknown | value
    key: str = ""  # source identity (fold, native)
    origin: str = ""  # step in this query where folding stopped (local)
    label: str = ""  # where the native query / non-folding data comes from, for messages


_VALUE = _State("value")


def _norm(text: str) -> str:
    return " ".join(text.split())


class _QueryRun:
    """Works out, step by step, whether one query folds."""

    def __init__(self, linter: Linter, name: str, tree: m.Node):
        self.linter = linter
        self.name = name
        if isinstance(tree, m.Let):
            self.steps = {b.name: b.expr for b in tree.bindings}
            self.body = tree.body
        else:
            self.steps = {name: tree}
            self.body = m.Ident(name)
        self.states: dict[str, _State] = {}
        self.order: list[str] = []
        self.findings: list[Finding] = []
        self._active: set[str] = set()
        self.step = ""

    # ------------------------------------------------------------ helpers
    def _finding(self, level: str, reason: str) -> None:
        f = Finding(self.step, level, reason)
        if not any(x.step == f.step and x.reason == f.reason for x in self.findings):
            self.findings.append(f)

    def _break(self, reason: str) -> _State:
        self._finding("warning", reason)
        return _State("local", origin=self.step)

    def _unknown(self, reason: str) -> _State:
        self._finding("note", reason + "; pbt stops checking here (View Native Query in Desktop will tell)")
        return _State("unknown", origin=self.step)

    def _is_function(self, name: str) -> bool:
        if name in self.steps:
            return isinstance(self.steps[name], m.Func)
        return self.linter.is_function(name)

    def _custom(self, name: str) -> bool:
        """Whether a called name is a function the user wrote rather than one from the M library."""
        if name in self.steps or name in self.linter.texts:
            return True
        return "." not in name and not name.startswith("#")

    # ------------------------------------------------------------ evaluation
    def run(self) -> _State:
        self.step = "(result)"
        return self.eval(self.body)

    def eval_step(self, name: str) -> _State:
        if name in self.states:
            return self.states[name]
        if name in self._active:
            return _State("unknown", origin=name)
        self._active.add(name)
        outer, self.step = self.step, name
        state = self.eval(self.steps[name])
        self.step = outer
        self._active.discard(name)
        self.states[name] = state
        self.order.append(name)
        return state

    def eval(self, node: m.Node) -> _State:
        if isinstance(node, m.Ident):
            if node.name in self.steps:
                return self.eval_step(node.name)
            if node.name in self.linter.texts:
                return self.linter.reference(node.name)
            return _VALUE
        if isinstance(node, m.FieldAccess) and node.target is not None:
            return self.eval(node.target)
        if isinstance(node, m.ItemAccess):
            state = self.eval(node.target)
            if state.kind == "fold" and isinstance(node.key, m.RecordExpr):
                picked = [f"{k}={_norm(v.raw)}" for k, v in node.key.fields
                          if k in _IDENTITY_FIELDS or (k == "Name" and state.key.startswith("Sql.Databases("))]
                if picked:
                    return _State("fold", key=f"{state.key}{{{', '.join(picked)}}}")
            return state
        if isinstance(node, m.Invoke):
            return self.invoke(node)
        return _VALUE

    def source_key(self, name: str, args: list[m.Node]) -> str:
        parts = []
        cross_db = any(isinstance(a, m.RecordExpr) and any(
            k == "EnableCrossDatabaseFolding" and isinstance(v, m.Literal) and v.value is True for k, v in a.fields)
            for a in args)
        for a in args:
            if isinstance(a, m.RecordExpr):
                continue
            if isinstance(a, m.Literal):
                parts.append(f'"{a.value}"' if a.kind == "text" else _norm(a.raw))
            elif isinstance(a, m.Ident) and a.name in self.linter.params:
                parts.append(self.linter.params[a.name])
            else:
                parts.append(_norm(a.raw))
        if cross_db and name == "Sql.Database":
            parts = parts[:1]  # databases on one server fold together with this option
        return f"{name}({', '.join(parts)})"

    def invoke(self, node: m.Invoke) -> _State:
        if not isinstance(node.func, m.Ident):
            inner = self.eval(node.func)
            return _State("unknown", origin=self.step) if inner.kind != "value" else _VALUE
        name = node.func.name
        args = node.args
        if self._custom(name):
            tables = [s for s in (self.eval(a) for a in args) if s.kind != "value"]
            if not tables:
                if self._is_function(name):
                    return self._unknown(f"reads its data through the custom function {name}; "
                                         "pbt can't tell whether that folds")
                return _VALUE
            if tables[0].kind == "fold":
                return self._unknown(f"passes the table to the custom function {name}; "
                                     "pbt can't tell whether the steps inside it fold")
            return tables[0]
        if name == "Value.NativeQuery":
            target = self.eval(args[0]) if args else _VALUE
            if target.kind != "fold":
                return target
            options = args[3] if len(args) > 3 else None
            if isinstance(options, m.RecordExpr) and any(
                    k == "EnableFolding" and isinstance(v, m.Literal) and v.value is True for k, v in options.fields):
                return _State("fold", key=target.key + "+native")
            return _State("native", key=target.key, label=f'the native query in step "{self.step}"')
        if name in FOLDING_SOURCES:
            key = self.source_key(name, args)
            if any(isinstance(a, m.RecordExpr) and any(k == "Query" for k, _ in a.fields) for a in args):
                return _State("native", key=key, label=f'the native query in step "{self.step}" ([Query=…])')
            return _State("fold", key=key)
        if name in NO_FOLD_SOURCES:
            return _State("nofold", label=NO_FOLD_SOURCES[name], origin=self.step)
        if name.startswith("Table."):
            return self.table_step(name, args)
        namespace = name.split(".", 1)[0]
        if namespace in VALUE_NAMESPACES or name.startswith("#"):
            return _VALUE
        return self._unknown(f"pbt doesn't know whether {name} folds")

    def table_step(self, name: str, args: list[m.Node]) -> _State:
        if name in TABLE_SCALARS:
            return _VALUE
        if name == "Table.Combine":
            table_nodes = args[0].items if args and isinstance(args[0], m.ListExpr) else args[:1]
        else:
            table_nodes = [args[i] for i in TABLE_ARGS.get(name, (0,)) if i < len(args)]
        inputs = [self.eval(a) for a in table_nodes]
        others = [a for i, a in enumerate(args) if not any(a is t for t in table_nodes)]
        if not inputs:
            return _VALUE
        if any(s.kind in ("unknown", "value") for s in inputs):
            return next(s for s in inputs if s.kind == "unknown") if any(
                s.kind == "unknown" for s in inputs) else _State("unknown", origin=self.step)
        first = inputs[0]
        if first.kind == "local":
            own = (f"{name}: {BREAKS[name]}" if name in BREAKS else None) or self.row_level(name, others)
            if own:
                self._finding("also", f'{own} (folding already stopped at "{first.origin}"; '
                                      "this step would stop it next)")
            return first
        if first.kind == "nofold":
            return first
        if first.kind == "native":
            return self._break(f"comes after {first.label}; steps after a native query don't fold unless it's "
                               "Value.NativeQuery(…, [EnableFolding=true]), on connectors that support it "
                               "(SQL Server, PostgreSQL, Snowflake, Google BigQuery, Amazon Redshift, SAP HANA)")
        # The first input folds.
        verb = "appends" if name == "Table.Combine" else "joins"
        for other in inputs[1:]:
            if other.kind == "native":
                return self._break(f"{verb} the result of {other.label}, which can't be folded into")
            if other.kind in ("local", "nofold"):
                where = other.label or f'folding stopped at step "{other.origin}"'
                return self._break(f"{verb} data that doesn't fold ({where}), so Power Query does the {verb[:-1]} itself")
            if other.key != first.key:
                hint = ""
                if first.key.startswith("Sql.Database(") and other.key.startswith("Sql.Database("):
                    hint = ("; for two databases on one server, [EnableCrossDatabaseFolding=true] on both "
                            "Sql.Database calls lets this fold")
                return self._break(f"{verb} two different sources ({first.key} and {other.key}), "
                                   f"so Power Query does the {verb[:-1]} itself{hint}")
        if name in BREAKS:
            return self._break(f"{name}: {BREAKS[name]}")
        row = self.row_level(name, others)
        if row:
            return self._break(row)
        if name == "Table.FirstN" and len(args) > 1 and isinstance(args[1], m.Each):
            return self._unknown("Table.FirstN with a condition (keep rows while …) may not fold")
        if name in FOLDS:
            return first
        return self._unknown(f"pbt doesn't know whether {name} folds")

    def row_level(self, name: str, args: list[m.Node]) -> str | None:
        """A reason why a step's per-row expressions stop folding, if there is one."""
        for node in args:
            for sub, inside_each in _walk(node):
                if isinstance(sub, m.Invoke) and isinstance(sub.func, m.Ident) and self._custom(sub.func.name):
                    return (f"calls the custom function {sub.func.name} for each row; Power Query runs it itself, "
                            "so this step doesn't fold")
                if isinstance(sub, m.Ident) and sub.name not in ("_",) and self._is_function(sub.name):
                    return (f"applies the custom function {sub.name} to each value; Power Query runs it itself, "
                            "so this step doesn't fold")
                if (name == "Table.AddColumn" and inside_each and isinstance(sub, m.Ident)
                        and sub.name != self.step and self._is_table(sub.name)):
                    return (f"looks up {sub.name} for each row; Power Query does that itself "
                            "(a merge, Table.NestedJoin, folds instead)")
                if (name == "Table.Group" and isinstance(sub, m.Each) and isinstance(sub.body, m.Ident)
                        and sub.body.name == "_"):
                    return 'an "All Rows" aggregation keeps every row of each group as a nested table, which doesn\'t fold'
        return None

    def _is_table(self, name: str) -> bool:
        if name in self.steps:
            return self.eval_step(name).kind != "value"
        if name in self.linter.texts and not self.linter.is_function(name):
            return self.linter.reference(name).kind != "value"
        return False

    def result(self, final: _State) -> QueryLint:
        for f in self.findings:
            if f.level == "warning":
                f.later = sum(1 for s in self.order
                              if s != f.step and self.states[s].kind == "local" and self.states[s].origin == f.step)
        if final.kind == "value" and not self.findings:
            return QueryLint(self.name, "skipped", [Finding("(query)", "note", "not a table (a function or a value)")])
        if any(f.level == "warning" for f in self.findings):
            return QueryLint(self.name, "breaks", self.findings)
        if final.kind == "nofold":
            note = Finding(final.origin or "(query)", "note",
                           f"{final.label}, so Power Query does every step itself; nothing to fix here")
            return QueryLint(self.name, "no-fold", self.findings + [note])
        if final.kind == "unknown":
            notes = self.findings or [Finding("(query)", "note", "reads a query or value pbt can't judge, "
                                                                   "so it can't tell whether this folds")]
            return QueryLint(self.name, "unknown", notes)
        return QueryLint(self.name, "folds", self.findings)


def _walk(node: m.Node, inside_each: bool = False):
    """Every node under ``node``, with whether it sits inside an ``each`` or function body."""
    yield node, inside_each
    if isinstance(node, (m.Each, m.Func)):
        yield from _walk(node.body, True)
        return
    for child in _children(node):
        yield from _walk(child, inside_each)


def _children(node: m.Node) -> list[m.Node]:
    if isinstance(node, m.ListExpr):
        return list(node.items)
    if isinstance(node, m.RecordExpr):
        return [v for _, v in node.fields]
    if isinstance(node, (m.FieldAccess, m.Projection)):
        return [node.target] if node.target is not None else []
    if isinstance(node, m.ItemAccess):
        return [node.target, node.key]
    if isinstance(node, m.Invoke):
        return [node.func, *node.args]
    if isinstance(node, m.BinOp):
        return [node.left, node.right]
    if isinstance(node, m.Unary):
        return [node.operand]
    if isinstance(node, m.If):
        return [node.cond, node.then, node.else_]
    if isinstance(node, m.Let):
        return [b.expr for b in node.bindings] + [node.body]
    return []


class Linter:
    """Lints the queries of one model (or a single query), resolving references between them."""

    def __init__(self, texts: dict[str, str]):
        self.texts: dict[str, str] = {}
        self.params: dict[str, str] = {}
        for name, text in texts.items():
            mp = _PARAM.match(text)
            if mp:
                self.params[name] = mp.group("value")
            else:
                self.texts[name] = _GENERATED.sub("", text, count=1)
        self._trees: dict[str, m.Node | Exception] = {}
        self._results: dict[str, tuple[QueryLint, _State]] = {}
        self._active: set[str] = set()

    def _tree(self, name: str) -> m.Node | Exception:
        if name not in self._trees:
            try:
                self._trees[name] = parse(self.texts[name])
            except MParseError as exc:
                self._trees[name] = exc
        return self._trees[name]

    def is_function(self, name: str) -> bool:
        return name in self.texts and isinstance(self._tree(name), m.Func)

    def _run(self, name: str) -> tuple[QueryLint, _State]:
        if name in self._results:
            return self._results[name]
        tree = self._tree(name)
        if isinstance(tree, Exception):
            out = (QueryLint(name, "error", [Finding("(query)", "note", f"can't read the M: {tree}")]),
                   _State("unknown"))
        elif isinstance(tree, m.Func):
            out = (QueryLint(name, "skipped", [Finding("(query)", "note", "a custom function; checked where it's used")]),
                   _VALUE)
        else:
            self._active.add(name)
            run = _QueryRun(self, name, tree)
            final = run.run()
            self._active.discard(name)
            out = (run.result(final), final)
        self._results[name] = out
        return out

    def reference(self, name: str) -> _State:
        """The state of another query, as seen by a query that reads it."""
        if name in self._active:
            return _State("unknown")
        lint, final = self._run(name)
        if final.kind == "fold":
            return final
        if final.kind == "native":
            return _State("native", key=final.key, label=f'the native query in query "{name}"')
        if final.kind in ("local", "nofold"):
            return _State("nofold", label=f'the query "{name}" doesn\'t fold all the way')
        if final.kind == "value":
            return _VALUE
        return _State("unknown")

    def lint(self, name: str) -> QueryLint:
        return self._run(name)[0]

    def lint_all(self) -> list[QueryLint]:
        return [self.lint(n) for n in self.texts]


def lint_text(text: str, name: str = "query", others: dict[str, str] | None = None) -> QueryLint:
    """Lint one query's M. ``others`` are the model's other queries (name -> M), for references."""
    texts = dict(others or {})
    texts[name] = text
    return Linter(texts).lint(name)
