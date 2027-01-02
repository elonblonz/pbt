"""PySpark DataFrame code -> shared plan.

Reads the PySpark view that ``pbt import --lang pyspark`` writes, or simple
DataFrame code written by hand: assignments whose right-hand side is a chain of
DataFrame methods starting at ``spark.table("schema.table")`` or at a DataFrame
assigned above.

Each method call becomes one Spark SQL CTE, which the SQL frontend compiles. A
DataFrame method and the SQL written for it run the same way in Spark, so
PySpark gets exactly the Power Query steps, and the checks, that the same query
written as SQL gets.

Step names: the last call of an assignment gives its step the variable's name
(``filtered_rows`` -> "Filtered Rows"), or the name a ``# pbt:name var = Step``
line gives it. Calls earlier in a chain, and variables assigned more than once
(``df = df.filter(...)``), get the names Power Query's UI would use.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from dataclasses import dataclass, replace

import sqlglot
from sqlglot import exp

from .. import ir
from ..columns import ColumnLookup, Columns, step_columns
from ..emit.pyspark import step_name  # filtered_rows -> "Filtered Rows", as the PySpark view expects
from ..emit.sql import ident
from ..emit.sql import param as sql_param
from ..emit.sql import literal as sql_literal
from ..ir import Unsupported
from ..sql.to_ir import sql_to_ir

_QUERY = re.compile(r"^#\s*(pbt: query .*?)\s*$", re.M)
_META = re.compile(r"^#\s*(pbt:(?:connection|view|lakehouse|untyped-index)\b.*?)\s*$", re.M)
_NAME = re.compile(r"^#\s*pbt:name\s+(?P<var>[A-Za-z_]\w*)\s*=\s*(?P<name>.+?)\s*$", re.M)
_RAW = re.compile(r"^#\s*(?:pbt:raw-m\b|Source steps kept as Power Query M:)", re.M)
_TYPE = re.compile(r"^\s*([A-Za-z_]+)\s*(\(\s*\d+\s*(?:,\s*\d+\s*)?\))?\s*$")

# DataFrame methods this reader turns into steps.
GROUP_BY = ("groupBy", "groupby")
SORT = ("orderBy", "sort")
DISTINCT = ("distinct", "dropDuplicates", "drop_duplicates")
UNION = ("unionByName", "union", "unionAll")
METHODS = ("filter", "where", "select", "withColumn", "withColumns", "withColumnRenamed", "drop", "agg", "join",
           "limit", *GROUP_BY, *SORT, *DISTINCT, *UNION)
HINT = ("pbt reads filter/where, select, withColumn(s), withColumnRenamed, drop, groupBy().agg(), join, "
        "orderBy/sort, limit, distinct and unionByName so far")
WINDOW_HINT = ("pbt reads F.row_number() (an index column, or keeping the first row of each group) and "
               "F.last / F.first(…, ignorenulls=True) (fill down / up) over a window so far")

# Window.rowsBetween bounds -> SQL.
BOUNDS = {"unboundedPreceding": "UNBOUNDED PRECEDING", "unboundedFollowing": "UNBOUNDED FOLLOWING",
          "currentRow": "CURRENT ROW"}
# Window functions that fill: the function, the name of its ignore-nulls argument, and whether it fills up.
FILLS = {"last": ("ignorenulls", False), "first": ("ignorenulls", True),
         "last_value": ("ignoreNulls", False), "first_value": ("ignoreNulls", True)}

# A join's ``how`` (Spark ignores case and underscores: left_outer = leftouter) -> SQL.
JOIN_KINDS = {
    "inner": "INNER JOIN",
    "left": "LEFT JOIN", "leftouter": "LEFT JOIN",
    "right": "RIGHT JOIN", "rightouter": "RIGHT JOIN",
    "outer": "FULL OUTER JOIN", "full": "FULL OUTER JOIN", "fullouter": "FULL OUTER JOIN",
    "anti": "LEFT ANTI JOIN", "leftanti": "LEFT ANTI JOIN",
}

# Column.asc() and so on (and F.asc(...)): sort descending? None: an order Power Query can't sort in.
SORT_ORDERS = {"asc": False, "desc": True, "asc_nulls_first": False, "desc_nulls_last": True,
               "asc_nulls_last": None, "desc_nulls_first": None}

# pyspark.sql.functions aggregates -> SQL. They only work inside .agg(...).
AGGREGATES = {"sum": "SUM", "avg": "AVG", "mean": "AVG", "min": "MIN", "max": "MAX", "count": "COUNT",
              "countDistinct": "COUNT", "count_distinct": "COUNT"}

# Spark's type names (DataType.simpleString and the short forms .cast accepts) -> SQL.
TYPE_NAMES = {
    "string": "STRING", "double": "DOUBLE", "float": "FLOAT", "long": "BIGINT", "bigint": "BIGINT",
    "int": "INT", "integer": "INT", "short": "SMALLINT", "smallint": "SMALLINT", "byte": "TINYINT",
    "tinyint": "TINYINT", "decimal": "DECIMAL", "date": "DATE", "timestamp": "TIMESTAMP",
    "timestamp_ntz": "TIMESTAMP_NTZ", "boolean": "BOOLEAN", "bool": "BOOLEAN",
}
TYPE_CLASSES = {
    "StringType": "STRING", "DoubleType": "DOUBLE", "FloatType": "FLOAT", "LongType": "BIGINT",
    "IntegerType": "INT", "ShortType": "SMALLINT", "ByteType": "TINYINT", "DecimalType": "DECIMAL",
    "DateType": "DATE", "TimestampType": "TIMESTAMP", "TimestampNTZType": "TIMESTAMP_NTZ",
    "BooleanType": "BOOLEAN",
}

# pyspark.sql.functions that take columns (or column names) and have the same name in SQL.
SAME_IN_SQL = {"upper": "UPPER", "lower": "LOWER", "trim": "TRIM", "length": "LENGTH", "abs": "ABS",
               "year": "YEAR", "month": "MONTH", "dayofmonth": "DAY", "coalesce": "COALESCE",
               "concat": "CONCAT", "replace": "REPLACE"}

COMPARE = {ast.Eq: "=", ast.NotEq: "<>", ast.Lt: "<", ast.Gt: ">", ast.LtE: "<=", ast.GtE: ">="}
ARITHMETIC = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/", ast.BitAnd: "AND", ast.BitOr: "OR"}


def spark_column(text: str) -> str:
    """The column a name string means where Spark parses it (``F.col``, ``select``)."""
    if len(text) > 1 and text.startswith("`") and text.endswith("`"):
        return text[1:-1].replace("``", "`")
    if "." in text:
        raise Unsupported(f"{text!r}: Spark reads a dot in a column name as a struct field or a table alias; "
                          f"if it's the column's name, put it in backticks: '`{text}`'")
    return text


@dataclass(frozen=True)
class _Window:
    """A ``Window`` spec as SQL: ``PARTITION BY … ORDER BY … ROWS BETWEEN …``."""

    partition: tuple[str, ...] = ()
    order: str | None = None
    frame: str | None = None

    @property
    def sql(self) -> str:
        parts = []
        if self.partition:
            parts.append(f"PARTITION BY {', '.join(self.partition)}")
        if self.order:
            parts.append(f"ORDER BY {self.order}")
        if self.frame:
            parts.append(self.frame)
        return " ".join(parts)

    @property
    def reads(self) -> set[str]:
        tree = sqlglot.parse_one(f"SELECT ROW_NUMBER() OVER ({self.sql}) FROM t", read="databricks")
        return {c.name for c in tree.find_all(exp.Column)}


class _Reader:
    def __init__(self, text: str, name: str | None, lookup: ColumnLookup | None):
        if _RAW.search(text):
            raise Unsupported("this file keeps steps as Power Query M (a pbt:raw-m block, or source steps pbt "
                              "can't convert), which pbt can't read back from PySpark yet; edit the query's SQL "
                              "view instead (pbt import writes it by default)")
        self.text = text
        self.name = name
        self.lookup = lookup
        header = _QUERY.search(text)
        self.header = ([f"-- {header.group(1)}"] if header else []) + \
                      [f"-- {mt.group(1)}" for mt in _META.finditer(text)]
        self.step_names = {mt.group("var"): mt.group("name") for mt in _NAME.finditer(text)}
        try:
            self.tree = ast.parse(text)
        except SyntaxError as exc:
            raise Unsupported(f"couldn't parse the Python: {exc.msg} (line {exc.lineno})") from exc
        self.functions = {"F"}  # names that stand for pyspark.sql.functions
        self.types = {"T"}  # names that stand for pyspark.sql.types
        self.bare_functions: dict[str, str] = {}  # from pyspark.sql.functions import col as c -> {"c": "col"}
        self.bare_types: dict[str, str] = {}
        self.spark = {"spark"}
        self.window_classes = {"Window"}  # names that stand for pyspark.sql.Window
        self.param_dicts: set[str] = set()  # params = {"StartDate": ...}: params["StartDate"] is that parameter
        self.windows: dict[str, _Window] = {}  # window variable -> its spec
        self.frames: dict[str, str] = {}  # DataFrame variable -> what the SQL calls it
        self.ctes: list[tuple[str, str]] = []  # (step name, SQL)
        self.taken: set[str] = set()
        self.last: str | None = None
        self.counts = Counter(t.id for s in self.tree.body if isinstance(s, ast.Assign)
                              for t in s.targets if isinstance(t, ast.Name))
        # Other queries the code reads: no step may take their names, or the SQL would read the step instead.
        self.queries: set[str] = set()
        for node in ast.walk(self.tree):
            try:
                table = self.table_arg(node)
            except Unsupported:
                continue  # reported where it's read
            if table is not None and len(ir.split_dotted(table)) == 1:
                self.queries.add(ir.split_dotted(table)[0])

    # ------------------------------------------------------------ statements
    def read(self) -> ir.Query:
        for stmt in self.tree.body:
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                self.imports(stmt)
            elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) \
                    and isinstance(stmt.value.value, str):
                continue  # a docstring
            elif isinstance(stmt, ast.Expr) and _is_display(stmt.value):
                continue  # display(df), df.show(): looking at the data changes nothing
            elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                self.assign(stmt.targets[0].id, stmt.value)
            else:
                raise Unsupported(f"line {stmt.lineno}: {self.snippet(stmt)}: pbt reads imports and DataFrame "
                                  "assignments such as orders = spark.table('dbo.Orders') or "
                                  "x = orders.filter(...), nothing else")
        if self.last is None:
            raise Unsupported("no DataFrame here; start with a line like orders = spark.table('dbo.Orders')")
        return self.compile(self.frames.get("result", self.last))

    def imports(self, stmt: ast.Import | ast.ImportFrom) -> None:
        if isinstance(stmt, ast.Import):
            for a in stmt.names:
                if a.name == "pyspark.sql.functions" and a.asname:
                    self.functions.add(a.asname)
                elif a.name == "pyspark.sql.types" and a.asname:
                    self.types.add(a.asname)
            return
        for a in stmt.names:
            local = a.asname or a.name
            if stmt.module == "pyspark.sql" and a.name == "functions":
                self.functions.add(local)
            elif stmt.module == "pyspark.sql" and a.name == "types":
                self.types.add(local)
            elif stmt.module == "pyspark.sql.functions":
                self.bare_functions[local] = a.name
            elif stmt.module == "pyspark.sql.types":
                self.bare_types[local] = a.name
            if stmt.module in ("pyspark.sql", "pyspark.sql.window") and a.name == "Window":
                self.window_classes.add(local)

    def assign(self, var: str, value: ast.expr) -> None:
        if any(isinstance(n, ast.Name) and n.id == "SparkSession" for n in ast.walk(value)):
            self.spark.add(var)  # spark = SparkSession.builder.getOrCreate()
            return
        if isinstance(value, ast.Dict) and value.keys and all(_is_str(k) for k in value.keys):
            self.param_dicts.add(var)  # params = {"StartDate": ...}: the values only matter in Spark
            self.frames.pop(var, None)
            return
        if self.is_window(value):
            self.windows[var] = self.window(value)  # w = Window.orderBy(...): used by .over(w) below
            self.frames.pop(var, None)
            return
        ref = self.chain(value, var)
        self.frames[var] = ref
        self.windows.pop(var, None)
        self.last = ref

    def chain(self, value: ast.expr, var: str | None = None) -> str:
        """The steps of one DataFrame chain; returns what the SQL calls its result.

        ``var`` names the last step (see ``target``); a chain inside a call (the
        right-hand side of a join) gets Power Query's names throughout.
        """
        calls, root = self.unchain(value)
        ref = self.root(root, value)
        i = 0
        while i < len(calls):
            j = self.run_end(calls, i, ref)
            default, body = self.step(calls[i:j], ref)
            name = (self.target(var) if var is not None and j == len(calls) else None) or default
            ref = ident(self.add(name, body, calls[i:j]))
            i = j
        return ref

    def target(self, var: str) -> str | None:
        if var in self.step_names:
            return self.step_names[var]
        if self.counts[var] == 1 and var != "result":
            return step_name(var)
        return None  # df = df.filter(...): name the steps as Power Query would

    def unchain(self, value: ast.expr) -> tuple[list[ast.Call], ast.expr]:
        """``a.filter(x).select(y)`` -> ([filter call, select call], a)."""
        calls = []
        node = value
        while isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and self.table_arg(node) is None:
            calls.append(node)
            node = node.func.value
        return calls[::-1], node

    def root(self, node: ast.expr, whole: ast.expr) -> str:
        if isinstance(node, ast.Name):
            if node.id in self.frames:
                return self.frames[node.id]
            raise Unsupported(f"line {node.lineno}: {node.id} isn't a DataFrame assigned above")
        table = self.table_arg(node)
        if table is None:
            raise Unsupported(f"line {whole.lineno}: {self.snippet(whole)}: a DataFrame has to start at "
                              "spark.table('schema.table') or at a DataFrame assigned above")
        parts = ir.split_dotted(table)
        if not parts or not all(p.strip() for p in parts):
            raise Unsupported(f"line {node.lineno}: spark.table({table!r}): expected a table name")
        if len(parts) == 1 and self.no_schemas and not self.is_query(node, parts[0]):
            parts = [ir.DEFAULT_SCHEMA, *parts]  # a table of a lakehouse without schemas, as the SQL names it
        return ".".join(ident(p) for p in parts)

    @property
    def no_schemas(self) -> bool:
        return any(h.startswith("-- pbt:lakehouse no-schemas") for h in self.header)

    def is_query(self, node: ast.Call, name: str) -> bool:
        """In a lakehouse without schemas, ``spark.table("orders")`` reads a table, unless it reads another query.

        That's a query the model has, or one the line marks as pbt's PySpark view does.
        """
        line = self.text.splitlines()[node.lineno - 1] if node.lineno <= len(self.text.splitlines()) else ""
        if re.search(r"#\s*Power Query query\b", line):
            return True
        return self.lookup is not None and self.lookup(name) is not None

    def table_arg(self, node: ast.AST) -> str | None:
        """The table name in ``spark.table("dbo.Orders")`` or ``spark.read.table(...)``, else None."""
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "table"):
            return None
        on = node.func.value
        if isinstance(on, ast.Attribute) and on.attr == "read":
            on = on.value
        if not (isinstance(on, ast.Name) and on.id in self.spark):
            return None
        if len(node.args) != 1 or node.keywords or not _is_str(node.args[0]):
            raise Unsupported(f"line {node.lineno}: {self.snippet(node)}: give the table name as one string")
        return node.args[0].value

    # --------------------------------------------------------------- windows
    def is_window(self, node: ast.expr) -> bool:
        """``Window.orderBy(…)…``, or a chain on a window assigned above."""
        while isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            node = node.func.value
        return isinstance(node, ast.Name) and (node.id in self.window_classes or node.id in self.windows)

    def window(self, node: ast.expr) -> _Window:
        """A window spec: ``Window.partitionBy(…).orderBy(…).rowsBetween(…)``, or a variable holding one."""
        if isinstance(node, ast.Name) and node.id in self.windows:
            return self.windows[node.id]
        calls = []
        root = node
        while isinstance(root, ast.Call) and isinstance(root.func, ast.Attribute):
            calls.append(root)
            root = root.func.value
        if not (isinstance(root, ast.Name) and (root.id in self.window_classes or root.id in self.windows)) \
                or (not calls and root.id in self.window_classes):
            raise Unsupported(f"line {node.lineno}: {self.snippet(node)}: expected a window, such as "
                              "Window.orderBy('LineNo'), or a variable holding one")
        spec = self.windows.get(root.id, _Window())
        for call in reversed(calls):
            method = call.func.attr
            if method == "partitionBy":
                if call.keywords or not call.args:
                    raise Unsupported(f"line {call.lineno}: .partitionBy() takes the columns to group by")
                spec = replace(spec, partition=tuple(self.window_column(a, call) for a in _flatten(call.args)))
            elif method == "orderBy":
                if call.keywords:
                    raise Unsupported(f"line {call.lineno}: Window.orderBy() takes the columns; use .desc() "
                                      "for descending")
                spec = replace(spec, order=self.sort_keys(call))
            elif method in ("rowsBetween", "rangeBetween"):
                if len(call.args) != 2 or call.keywords:
                    raise Unsupported(f"line {call.lineno}: .{method}() takes a start and an end")
                start, end = (self.bound(a, call) for a in call.args)
                kind = "ROWS" if method == "rowsBetween" else "RANGE"
                spec = replace(spec, frame=f"{kind} BETWEEN {start} AND {end}")
            else:
                raise Unsupported(f"line {call.lineno}: Window .{method}() can't be read back into Power Query; "
                                  "pbt reads partitionBy, orderBy and rowsBetween")
        return spec

    def window_column(self, node: ast.expr, call: ast.Call) -> str:
        if _is_str(node):
            return ident(self.at(call, spark_column, node.value))
        e = _Expr(self)
        if e.is_column(node):
            return self.expr(node, call, e)
        raise Unsupported(f"line {node.lineno}: partitionBy({self.snippet(node)}): partition by columns; add a "
                          "computed one with .withColumn(…) first")

    def bound(self, node: ast.expr, call: ast.Call) -> str:
        """``Window.unboundedPreceding``, ``Window.currentRow`` (or 0), ``-2``, … as SQL."""
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) \
                and node.value.id in self.window_classes and node.attr in BOUNDS:
            return BOUNDS[node.attr]
        try:
            n = _Expr(self).integer(node, self.snippet(node))
        except Unsupported:
            n = None
        if n is None or abs(n) > 2 ** 31:
            raise Unsupported(f"line {call.lineno}: .{call.func.attr}({self.args(call)}): write the bounds as "
                              "Window.unboundedPreceding, Window.currentRow or Window.unboundedFollowing")
        return "CURRENT ROW" if n == 0 else f"{-n} PRECEDING" if n < 0 else f"{n} FOLLOWING"

    def keep_first(self, calls: list[ast.Call], src: str) -> str | None:
        """The window of ``.withColumn(rn, F.row_number().over(w)).where(F.col(rn) == 1).drop(rn)``, else None.

        That keeps the first row of each of ``w``'s groups, in its order: QUALIFY … = 1 in SQL,
        a sort and Remove Duplicates in Power Query. ``w`` must have partitionBy; the SQL checks the rest.
        """
        if len(calls) != 3 or calls[0].func.attr != "withColumn" \
                or calls[1].func.attr not in ("filter", "where") or calls[2].func.attr != "drop":
            return None
        add, cond, drop = calls
        if len(add.args) != 2 or add.keywords or not _is_str(add.args[0]):
            return None
        name, value = add.args[0].value, add.args[1]
        e = _Expr(self)
        if not (isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute) and value.func.attr == "over"
                and e.function(value.func) is None and len(value.args) == 1 and not value.keywords
                and isinstance(value.func.value, ast.Call) and e.function(value.func.value.func) == "row_number"):
            return None
        if len(drop.args) != 1 or drop.keywords or len(cond.args) != 1 or cond.keywords:
            return None
        try:
            if self.literal_name(drop.args[0], drop) != name or not _is_first_row(self, cond.args[0], name):
                return None
            if not self.window(value.args[0]).partition or name in self.columns(src).names:
                return None
            return self.expr(value, add)
        except Unsupported:
            return None  # reported when the calls are read one by one

    # ----------------------------------------------------------------- steps
    def run_end(self, calls: list[ast.Call], i: int, src: str) -> int:
        """Where the step that starts at ``calls[i]`` ends: Power Query writes some chains as one step.

        Renames that don't touch each other's columns are one Renamed Columns step;
        withColumn calls that each change one column using only that column are one
        Changed Type step (all casts) or Transformed Columns step.
        """
        method = calls[i].func.attr
        j = i + 1
        if self.keep_first(calls[i:i + 3], src) is not None:
            return i + 3  # number the rows, keep row 1, drop the number: as pbt's PySpark view writes Remove Duplicates
        if method in GROUP_BY:
            return min(i + 2, len(calls))  # groupBy(...) returns grouped data; the next call aggregates it
        if method in UNION:  # a.unionByName(b).unionByName(c): one Appended Query step, as Desktop writes it
            while j < len(calls) and calls[j].func.attr == method:
                j += 1
            return j
        if method == "join" and j < len(calls) and calls[j].func.attr == "drop":
            try:
                if self.join_drop(calls[i], calls[j], src) is not None:
                    return j + 1  # dropping the right-hand key, as pbt's PySpark view does
            except Unsupported:
                pass  # reported when the join is read
            return j
        if method == "withColumnRenamed":
            olds, news = set(), set()
            for k in range(i, len(calls)):
                if calls[k].func.attr != method or len(calls[k].args) != 2 or not all(map(_is_str, calls[k].args)):
                    break
                old, new = (a.value for a in calls[k].args)
                if old in olds | news or new in olds | news:
                    break
                olds.add(old)
                news.add(new)
                j = k + 1
            return max(j, i + 1)
        if method == "withColumn":
            kinds, names = set(), set()
            for k in range(i, len(calls)):
                kind = self.in_place(calls[k])
                if kind is None or calls[k].args[0].value in names:
                    break
                kinds.add(kind)
                names.add(calls[k].args[0].value)
                if len(kinds) > 1:
                    break
                j = k + 1
            return max(j, i + 1)
        return j

    def in_place(self, call: ast.Call) -> str | None:
        """"cast" or "transform" for withColumn(c, <uses only c, and does>), else None."""
        if call.func.attr != "withColumn" or len(call.args) != 2 or call.keywords or not _is_str(call.args[0]):
            return None
        name, value = call.args[0].value, call.args[1]
        if any(isinstance(n, ast.Attribute) and n.attr == "over" for n in ast.walk(value)):
            return None  # a window: index or fill steps, never a change in place
        try:
            e = _Expr(self)
            e.sql(value)
        except Unsupported:
            return None
        if e.reads != {name}:
            return None
        if isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute) \
                and value.func.attr in ("cast", "astype"):
            inner = _Expr(self)
            if inner.is_column(value.func.value):
                return "cast"
        return "transform"

    def step(self, calls: list[ast.Call], src: str) -> tuple[str, str]:
        """The default step name and the SQL for a run of calls (see ``run_end``)."""
        call = calls[0]
        method = call.func.attr
        if method not in METHODS:
            raise Unsupported(f"line {call.lineno}: .{method}({self.args(call)}) can't be read back into Power "
                              f"Query yet; {HINT}")
        if len(calls) == 3 and method == "withColumn" and calls[1].func.attr in ("filter", "where"):
            window = self.keep_first(calls, src)
            return "Removed Duplicates", f"SELECT * FROM {src} QUALIFY {window} = 1"
        if method in ("filter", "where"):
            arg = self.one_arg(call)
            cond = f"({arg.value})" if _is_str(arg) else self.expr(arg, call)
            return "Filtered Rows", f"SELECT * FROM {src} WHERE {cond}"
        if method == "select":
            items, kinds = [], set()
            for arg in _flatten(call.args):
                item, kind = self.select_item(arg, call)
                items.append(item)
                kinds.add(kind)
            if not items or call.keywords:
                raise Unsupported(f"line {call.lineno}: .select() needs the columns to keep")
            # Named after the last step the SQL frontend makes of it, as Power Query's UI would.
            default = "Renamed Columns" if "renamed" in kinds else \
                "Removed Other Columns" if "computed" in kinds else "Selected Columns"
            return default, f"SELECT {', '.join(items)} FROM {src}"
        if method == "drop":
            names = [self.literal_name(a, call) for a in call.args]
            if not names or call.keywords:
                raise Unsupported(f"line {call.lineno}: .drop() needs the columns to remove")
            return "Removed Columns", f"SELECT * EXCEPT ({', '.join(ident(n) for n in names)}) FROM {src}"
        if method == "withColumnRenamed":
            pairs = []
            for c in calls:
                if len(c.args) != 2 or c.keywords:
                    raise Unsupported(f"line {c.lineno}: .withColumnRenamed() takes the old and the new name")
                pairs.append((self.literal_name(c.args[0], c), self.literal_name(c.args[1], c)))
            olds = ", ".join(ident(a) for a, _ in pairs)
            items = ", ".join(f"{ident(a)} AS {ident(b)}" for a, b in pairs)
            return "Renamed Columns", f"SELECT * EXCEPT ({olds}), {items} FROM {src}"
        if method in GROUP_BY or method == "agg":
            return "Grouped Rows", self.group(calls, src)
        if method in SORT:
            return "Sorted Rows", f"SELECT * FROM {src} ORDER BY {self.sort_keys(call)}"
        if method == "limit":
            if len(call.args) != 1 or call.keywords or not isinstance(call.args[0], ast.Constant) \
                    or type(call.args[0].value) is not int or call.args[0].value < 0:
                raise Unsupported(f"line {call.lineno}: .limit() takes a number of rows, written out")
            return "Kept First Rows", f"SELECT * FROM {src} LIMIT {call.args[0].value}"
        if method in DISTINCT:
            subset = list(_flatten(call.args)) + [k.value for k in call.keywords if k.arg == "subset"]
            if method == "distinct" and (call.args or call.keywords):
                raise Unsupported(f"line {call.lineno}: .distinct() takes no arguments")
            if subset and not (len(subset) == 1 and isinstance(subset[0], ast.Constant) and subset[0].value is None):
                raise Unsupported(
                    f"line {call.lineno}: .{method}({self.args(call)}) keeps any one row of each group, which "
                    "Power Query can't promise to match; to say which row, number the rows of each group in order "
                    "and keep row 1: .withColumn('rn', F.row_number().over(Window.partitionBy(…).orderBy(…)))"
                    ".where(F.col('rn') == 1).drop('rn')")
            return "Removed Duplicates", f"SELECT DISTINCT * FROM {src}"
        if method in UNION:
            parts = [src]
            for c in calls:
                if len(c.args) != 1 or any(k.arg != "allowMissingColumns" for k in c.keywords):
                    raise Unsupported(f"line {c.lineno}: .{method}() takes the DataFrame to append")
                parts.append(self.frame_arg(c.args[0], c))
            # unionByName matches columns by name, as Table.Combine does; union / unionAll go by position.
            union = " UNION ALL BY NAME " if method == "unionByName" else " UNION ALL "
            return "Appended Query", union.join(f"SELECT * FROM {p}" for p in parts)
        if method == "join":
            return self.join(calls, src)
        # withColumn / withColumns: add a column, or replace one that's already there.
        items: list[tuple[str, str, set[str]]] = []
        windows: list[str | None] = []  # what each value is: "index", "down", "up", or None (no window)
        for c in calls:
            if c.func.attr == "withColumns":
                if len(c.args) != 1 or c.keywords or not isinstance(c.args[0], ast.Dict):
                    raise Unsupported(f"line {c.lineno}: .withColumns() takes a dict of column name -> value")
                pairs = list(zip(c.args[0].keys, c.args[0].values))
            else:
                if len(c.args) != 2 or c.keywords:
                    raise Unsupported(f"line {c.lineno}: .withColumn() takes a column name and a value")
                pairs = [(c.args[0], c.args[1])]
            for key, value in pairs:
                if key is None:
                    raise Unsupported(f"line {c.lineno}: write out the columns of .withColumns() one by one")
                e = _Expr(self)
                text = self.expr(value, c, e)
                if e.grouped_row_number:
                    raise Unsupported(
                        f"line {c.lineno}: {self.snippet(value)}: numbering rows within groups (partitionBy) reads "
                        "back only to keep the first row of each group: .withColumn('rn', F.row_number().over(w))"
                        ".where(F.col('rn') == 1).drop('rn'), which becomes Remove Duplicates")
                items.append((self.literal_name(key, c), text, e.reads))
                windows.append(e.window_kinds[0] if len(e.window_kinds) == 1 else None)
        # A column that's there gets replaced in place: one pbt can see, or one a value reads.
        known = self.columns(src)
        read = set().union(*(reads for _, _, reads in items))
        replaced = [n for n, _, _ in items if n in read or n in known.names]
        kind = self.in_place(calls[0]) if len(items) == len(calls) else None
        default = {"cast": "Changed Type", "transform": "Transformed Columns"}.get(kind) or \
            ("Transformed Columns" if replaced and len(replaced) == len(items) else "Added Custom")
        if len(set(windows)) == 1 and windows[0] is not None:  # as Power Query's UI names these steps
            default = {"index": "Added Index", "down": "Filled Down", "up": "Filled Up"}[windows[0]]
        values = ", ".join(f"{text} AS {ident(n)}" for n, text, _ in items)
        if replaced:
            return default, f"SELECT * EXCEPT ({', '.join(ident(n) for n in replaced)}), {values} FROM {src}"
        return default, f"SELECT *, {values} FROM {src}"

    def select_item(self, arg: ast.expr, call: ast.Call) -> tuple[str, str]:
        """One ``select`` argument as SQL, and what it is: "column", "renamed" (column) or "computed"."""
        if _is_str(arg):
            return ("*" if arg.value == "*" else ident(self.at(call, spark_column, arg.value))), "column"
        if isinstance(arg, ast.Call) and isinstance(arg.func, ast.Attribute) and arg.func.attr in ("alias", "name") \
                and _Expr(self).function(arg.func) is None:
            if len(arg.args) != 1 or arg.keywords or not _is_str(arg.args[0]):
                raise Unsupported(f"line {arg.lineno}: .{arg.func.attr}() takes one name")
            value, name = arg.func.value, arg.args[0].value
            e = _Expr(self)
            text = self.expr(value, call, e)
            kind = "computed" if not e.is_column(value) else "column" if e.reads == {name} else "renamed"
            return f"{text} AS {ident(name)}", kind
        e = _Expr(self)
        if e.is_column(arg):
            return self.expr(arg, call), "column"
        raise Unsupported(f"line {arg.lineno}: select({self.snippet(arg)}): name the new column with "
                          ".alias('Name'); Spark would make up a name for it")

    # ------------------------------------------------------------- grouping
    def group(self, calls: list[ast.Call], src: str) -> str:
        """``groupBy(keys).agg(F.sum("x").alias("n"), …)``, ``groupBy(keys).count()`` or ``df.agg(…)``."""
        first = calls[0]
        keys: list[str] = []
        agg = first
        if first.func.attr in GROUP_BY:
            if first.keywords:
                raise Unsupported(f"line {first.lineno}: .{first.func.attr}() takes the columns to group by")
            keys = [self.key(a, first) for a in _flatten(first.args)]
            if len(calls) < 2:
                raise Unsupported(f"line {first.lineno}: .{first.func.attr}(…) needs .agg(…) after it")
            agg = calls[1]
        method = agg.func.attr
        if method == "count" and not agg.args and not agg.keywords:
            items = [f"COUNT(*) AS {ident('count')}"]  # Spark names it count
        elif method == "agg":
            if agg.keywords or not agg.args:
                raise Unsupported(f"line {agg.lineno}: .agg() needs the aggregates, such as F.sum('Sales').alias('Sales')")
            if any(isinstance(a, ast.Dict) for a in agg.args):
                raise Unsupported(f"line {agg.lineno}: .agg({{…}}) names its columns sum(Sales) and so on; write "
                                  ".agg(F.sum('Sales').alias('Sales'), …) to name them")
            items = [self.aggregate(a) for a in _flatten(agg.args)]
        elif method in ("sum", "avg", "mean", "min", "max"):
            raise Unsupported(f"line {agg.lineno}: .{method}(…) names its columns {method}(column); write "
                              f".agg(F.{method}('column').alias('Name')) to name them")
        else:
            raise Unsupported(f"line {agg.lineno}: .{first.func.attr}(…).{method}() can't be read back into Power "
                              "Query yet; pbt reads .agg(…) and .count() after .groupBy(…)")
        group = f" GROUP BY {', '.join(keys)}" if keys else ""
        return f"SELECT {', '.join(keys + items)} FROM {src}{group}"

    def key(self, node: ast.expr, call: ast.Call) -> str:
        """A column to group by: a name, or ``F.col(…)`` / ``df["…"]``."""
        if _is_str(node):
            return ident(self.at(call, spark_column, node.value))
        e = _Expr(self)
        if e.is_column(node):
            return self.expr(node, call, e)
        raise Unsupported(f"line {node.lineno}: groupBy({self.snippet(node)}): group by columns; add a computed "
                          "key with .withColumn(…) first")

    def aggregate(self, node: ast.expr) -> str:
        """One ``.agg`` argument: an aggregate named with ``.alias``."""
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("alias", "name") and _Expr(self).function(node.func) is None):
            raise Unsupported(f"line {node.lineno}: agg({self.snippet(node)}): name the aggregate with "
                              ".alias('Name'); Spark would make up a name for it")
        if len(node.args) != 1 or node.keywords or not _is_str(node.args[0]):
            raise Unsupported(f"line {node.lineno}: .{node.func.attr}() takes one name")
        e = _Expr(self)
        e.aggregates = True
        return f"{e.sql(node.func.value)} AS {ident(node.args[0].value)}"

    # -------------------------------------------------------------- sorting
    def sort_keys(self, call: ast.Call) -> str:
        """``orderBy("a", F.col("b").desc(), F.desc("c"), ascending=…)`` -> ``a, b DESC, c DESC``."""
        kw = {k.arg: k.value for k in call.keywords}
        if set(kw) - {"ascending"}:
            raise Unsupported(f"line {call.lineno}: .{call.func.attr}() takes the columns and ascending=")
        items = list(_flatten(call.args))
        if not items:
            raise Unsupported(f"line {call.lineno}: .{call.func.attr}() needs the columns to sort by")
        flags = None
        if "ascending" in kw:
            asc = kw["ascending"]
            values = asc.elts if isinstance(asc, (ast.List, ast.Tuple)) else [asc] * len(items)
            if len(values) != len(items) or not all(
                    isinstance(v, ast.Constant) and type(v.value) in (bool, int) for v in values):
                raise Unsupported(f"line {call.lineno}: ascending= takes True/False, or a list of them, one per column")
            flags = [bool(v.value) for v in values]
        keys = []
        for k, node in enumerate(items):
            direction = None
            e = _Expr(self)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and e.function(node.func) is None \
                    and node.func.attr in SORT_ORDERS:
                if node.args or node.keywords:
                    raise Unsupported(f"line {node.lineno}: .{node.func.attr}() takes no arguments")
                direction, node = node.func.attr, node.func.value
            elif isinstance(node, ast.Call) and e.function(node.func) in SORT_ORDERS:
                if len(node.args) != 1 or node.keywords:
                    raise Unsupported(f"line {node.lineno}: F.{e.function(node.func)}() takes one column")
                direction, node = e.function(node.func), node.args[0]
            if direction is not None and flags is not None:
                raise Unsupported(f"line {call.lineno}: give the order with ascending= or with .asc() / .desc(), "
                                  "not both")
            if SORT_ORDERS.get(direction, False) is None:
                raise Unsupported(f"line {call.lineno}: {direction}: Power Query sorts nulls first going up and last "
                                  "going down; use .asc() or .desc()")
            desc = SORT_ORDERS[direction] if direction else (flags is not None and not flags[k])
            text = ident(self.at(call, spark_column, node.value)) if _is_str(node) else self.expr(node, call, e)
            keys.append(text + (" DESC" if desc else ""))
        return ", ".join(keys)

    # -------------------------------------------------------------- joining
    def join(self, calls: list[ast.Call], src: str) -> tuple[str, str]:
        """``a.join(b, on, how)``, and a ``.drop`` of the right-hand key straight after it (see ``run_end``)."""
        call = calls[0]
        other, on, how = self.join_args(call)
        kind = self.join_kind(how, call)
        if on is None:
            raise Unsupported(f"line {call.lineno}: a join without keys (a cross join) has no Power Query merge; "
                              "give the keys: .join(other, 'CustomerID', 'left')")
        names = [on] if _is_str(on) else on.elts if isinstance(on, (ast.List, ast.Tuple)) else None
        if names and all(map(_is_str, names)):
            right = self.frame_arg(other, call)
            using = ", ".join(ident(self.at(call, spark_column, n.value)) for n in names)
            return self.join_name(kind, right), f"SELECT * FROM {src} AS l {kind} {right} AS r USING ({using})"
        j = self.on_join(call, src, other, on, evaluate=True)
        dropped = (self.join_drop(call, calls[1], src) or set()) if len(calls) > 1 else set()
        same = [a for a, b in j.pairs if a == b and b not in dropped]
        if kind in ("RIGHT JOIN", "FULL OUTER JOIN") and j.mapping is None and same:
            raise Unsupported(
                f"line {call.lineno}: this {kind.split()[0].lower()} join returns two columns called {same[0]}, which "
                "a Power Query merge can't; rename the right-hand one, as in "
                f"other.select(F.col('{same[0]}').alias('{same[0]}2'), …), and drop it after the join if you "
                "don't need it")
        on_sql = " AND ".join(f"l.{ident(a)} = r.{ident(b)}" for a, b in j.pairs)
        items = ["l.*"]
        if kind != "LEFT ANTI JOIN":  # an anti join returns the left-hand columns only
            if j.mapping is not None:
                items += [f"r.{ident(s)}" + (f" AS {ident(o)}" if o != s else "") for s, o in j.mapping
                          if o not in dropped]
            elif dropped:
                items.append(f"r.* EXCEPT ({', '.join(ident(d) for d in sorted(dropped))})")
            else:
                items.append("r.*")
        return self.join_name(kind, j.right), \
            f"SELECT {', '.join(items)} FROM {src} AS l {kind} {j.right} AS r ON {on_sql}"

    @staticmethod
    def join_name(kind: str, right: str) -> str:
        """The name Power Query's UI gives the step: the expand of the merged table's column."""
        if kind == "LEFT ANTI JOIN":
            return "Removed Columns"
        return "Expanded " + "_".join(ir.split_dotted(right))

    def join_args(self, call: ast.Call) -> tuple[ast.expr, ast.expr | None, str]:
        if len(call.args) > 3:
            raise Unsupported(f"line {call.lineno}: .join() takes the other DataFrame, on and how")
        given = dict(zip(("other", "on", "how"), call.args))
        for k in call.keywords:
            if k.arg not in ("other", "on", "how") or k.arg in given:
                raise Unsupported(f"line {call.lineno}: .join() takes the other DataFrame, on and how")
            given[k.arg] = k.value
        if "other" not in given:
            raise Unsupported(f"line {call.lineno}: .join() needs the DataFrame to join")
        on = given.get("on")
        if isinstance(on, ast.Constant) and on.value is None:
            on = None
        how = given.get("how")
        if how is None or (isinstance(how, ast.Constant) and how.value is None):
            return given["other"], on, "inner"
        if not _is_str(how):
            raise Unsupported(f"line {call.lineno}: give how as a string, such as 'left'")
        return given["other"], on, how.value

    def join_kind(self, how: str, call: ast.Call) -> str:
        key = how.lower().replace("_", "")
        if key in ("semi", "leftsemi"):
            raise Unsupported(f"line {call.lineno}: how={how!r}: a semi join has no Power Query merge; join to the "
                              "distinct keys instead, other.select('Key').distinct()")
        if key == "cross":
            raise Unsupported(f"line {call.lineno}: how={how!r}: a cross join has no Power Query merge")
        if key not in JOIN_KINDS:
            raise Unsupported(f"line {call.lineno}: how={how!r}: pbt reads inner, left, right, full (outer) and "
                              "left_anti joins")
        return JOIN_KINDS[key]

    def frame_arg(self, node: ast.expr, call: ast.Call) -> str:
        """A DataFrame given as an argument: a variable, or a chain (which becomes steps of its own)."""
        node = self.unbroadcast(node)
        if isinstance(node, ast.Name):
            if node.id not in self.frames:
                raise Unsupported(f"line {node.lineno}: {node.id} isn't a DataFrame assigned above")
            return self.frames[node.id]
        return self.chain(node)

    def unbroadcast(self, node: ast.expr) -> ast.expr:
        """``F.broadcast(df)`` is a hint to Spark; the rows are those of ``df``."""
        if isinstance(node, ast.Call) and _Expr(self).function(node.func) == "broadcast" and len(node.args) == 1:
            return node.args[0]
        return node

    def on_join(self, call: ast.Call, src: str, other: ast.expr, on: ast.expr, evaluate: bool) -> _On | None:
        """A join on a condition: what the right-hand side is, and the pairs of keys.

        pbt's PySpark view joins to ``right.select(F.col("k").alias("__r_k"), …)``: that's read as
        naming the right-hand columns, not as a step of its own. With ``evaluate=False`` nothing
        is added, and a right-hand side that would need steps of its own gives None.
        """
        other = self.unbroadcast(other)
        mapping = None
        right_vars = set()
        if isinstance(other, ast.Name):
            if other.id not in self.frames:
                raise Unsupported(f"line {other.lineno}: {other.id} isn't a DataFrame assigned above")
            right, right_vars = self.frames[other.id], {other.id}
        elif isinstance(other, ast.Call) and isinstance(other.func, ast.Attribute) and other.func.attr == "select" \
                and isinstance(other.func.value, ast.Name) and other.func.value.id in self.frames \
                and (named := self.renames(other)) is not None:
            right, right_vars, mapping = self.frames[other.func.value.id], {other.func.value.id}, named
        elif not evaluate:
            return None
        else:
            root = self.unchain(other)[1]
            right_vars = {root.id} if isinstance(root, ast.Name) else set()
            right = self.chain(other)
        left_root = self.unchain(call.func.value)[1]
        left_vars = {left_root.id} if isinstance(left_root, ast.Name) else set()
        sides = _On(right, mapping, [], self, src, left_vars, right_vars)
        for cond in (on.elts if isinstance(on, (ast.List, ast.Tuple)) else [on]):
            sides.add(cond)
        return sides

    def renames(self, select: ast.Call) -> list[tuple[str, str]] | None:
        """``df.select("a", F.col("b").alias("c"))`` -> [("a", "a"), ("b", "c")]; None if it computes anything."""
        if select.keywords:
            return None
        out = []
        for arg in _flatten(select.args):
            name = None
            if isinstance(arg, ast.Call) and isinstance(arg.func, ast.Attribute) and arg.func.attr in ("alias", "name") \
                    and _Expr(self).function(arg.func) is None:
                if len(arg.args) != 1 or arg.keywords or not _is_str(arg.args[0]):
                    return None
                arg, name = arg.func.value, arg.args[0].value
            column = _column_ref(self, arg)
            if column is None or column[1] == "*":
                return None
            out.append((column[1], name or column[1]))
        return out

    def join_drop(self, join: ast.Call, drop: ast.Call, src: str) -> set[str] | None:
        """The right-hand columns a ``.drop`` straight after a join on a condition removes, or None.

        Only columns that can't be on the left as well: a right-hand key named for the join
        (``__r_CustomerID``), a right-hand column the left is known not to have, or one named
        through the right-hand DataFrame (``customers["CustomerID"]``).
        """
        other, on, _ = self.join_args(join)
        if on is None or _is_str(on) or (isinstance(on, (ast.List, ast.Tuple)) and all(map(_is_str, on.elts))):
            return None
        j = self.on_join(join, src, other, on, evaluate=False)
        if j is None or not drop.args or drop.keywords:
            return None
        out = set()
        for arg in drop.args:
            if j.mapping is not None and _is_str(arg):
                outs = {o for _, o in j.mapping}
                left = self.columns(src)
                if arg.value not in outs or not (arg.value in j.right_outs or
                                                 (left.complete and arg.value not in left.names)):
                    return None
                out.add(arg.value)
                continue
            column = _column_ref(self, arg)
            if j.mapping is None and column is not None and column[0] is not None and column[0] in j.right_vars \
                    and column[0] not in j.left_vars:
                out.add(column[1])
                continue
            return None
        return out

    def literal_name(self, node: ast.expr, call: ast.Call) -> str:
        """A column name given as a string (drop, withColumn, withColumnRenamed take it as written)."""
        if _is_str(node):
            return node.value
        e = _Expr(self)
        if isinstance(node, ast.Call) and e.function(node.func) in ("col", "column"):
            text = self.expr(node, call, e)
            return next(iter(e.reads)) if e.reads else text
        raise Unsupported(f"line {node.lineno}: {self.snippet(node)}: expected a column name")

    def one_arg(self, call: ast.Call) -> ast.expr:
        if len(call.args) != 1 or call.keywords:
            raise Unsupported(f"line {call.lineno}: .{call.func.attr}() takes one condition")
        return call.args[0]

    def expr(self, node: ast.expr, call: ast.Call, e: _Expr | None = None) -> str:
        return (e or _Expr(self)).sql(node)

    def at(self, node: ast.AST, fn, *args):
        try:
            return fn(*args)
        except Unsupported as exc:
            raise Unsupported(f"line {node.lineno}: {exc.reason}") from exc

    # -------------------------------------------------------------- the SQL
    def add(self, name: str, body: str, calls: list[ast.Call]) -> str:
        """Add a CTE, and check that the SQL frontend takes it."""
        step = ir.unique_name(name, self.taken | self.queries)
        self.taken.add(step)
        self.ctes.append((step, body))
        try:
            self.compile(ident(step))
        except Unsupported as exc:
            what = "".join(f".{c.func.attr}({self.args(c)})" for c in calls)
            raise Unsupported(f"line {calls[0].lineno}: {what}: {exc.reason}") from exc
        return step

    def sql(self, output: str) -> str:
        lines = list(self.header)
        if self.ctes:
            with_ = ",\n".join(f"{ident(n)} AS (\n  {b}\n)" for n, b in self.ctes)
            lines.append(f"WITH {with_}\nSELECT * FROM {output}")
        else:
            lines.append(f"SELECT * FROM {output}")
        return "\n".join(lines) + "\n"

    def compile(self, output: str) -> ir.Query:
        try:
            return sql_to_ir(self.sql(output), self.name, self.lookup)
        except (Unsupported, ValueError) as exc:
            reason = getattr(exc, "reason", None) or str(exc)
            raise Unsupported(reason.replace("-- pbt:", "# pbt:")) from exc

    def columns(self, ref: str) -> Columns:
        q = self.compile(ref)
        return step_columns(q, q.output, self.lookup)

    # --------------------------------------------------------------- errors
    def snippet(self, node: ast.AST) -> str:
        text = " ".join((ast.get_source_segment(self.text, node) or type(node).__name__).split())
        return text if len(text) <= 80 else text[:77] + "..."

    def args(self, call: ast.Call) -> str:
        parts = [self.snippet(a) for a in call.args] + [f"{k.arg}={self.snippet(k.value)}" for k in call.keywords]
        text = ", ".join(parts)
        return text if len(text) <= 60 else text[:57] + "..."


class _Expr:
    """A PySpark Column expression -> Spark SQL, and the columns it reads."""

    def __init__(self, reader: _Reader):
        self.r = reader
        self.reads: set[str] = set()
        self.aggregates = False  # inside .agg(...), where F.sum and the like are allowed
        self.window_kinds: list[str] = []  # each window function read: "index", "down" or "up"
        self.grouped_row_number = False  # F.row_number() over a window with partitionBy

    def function(self, func: ast.expr) -> str | None:
        """``F.upper`` or ``upper`` (imported from pyspark.sql.functions) -> "upper"."""
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id in self.r.functions:
            return func.attr
        if isinstance(func, ast.Name) and func.id in self.r.bare_functions:
            return self.r.bare_functions[func.id]
        return None

    def is_column(self, node: ast.expr) -> bool:
        """``F.col("a")``, ``df["a"]`` or ``df.a``."""
        if isinstance(node, ast.Call) and self.function(node.func) in ("col", "column"):
            return True
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id in self.r.frames:
            return True
        return isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in self.r.frames

    def column(self, name: str) -> str:
        self.reads.add(name)
        return ident(name)

    def sql(self, node: ast.expr, strings: str = "literal") -> str:
        """``strings`` says what a plain string means here: a "literal", or a "column" name."""
        try:
            return self._sql(node, strings)
        except Unsupported as exc:
            if exc.reason.startswith("line "):
                raise
            raise Unsupported(f"line {node.lineno}: {exc.reason}") from exc

    def _sql(self, node: ast.expr, strings: str) -> str:
        if isinstance(node, ast.Constant):
            v = node.value
            if isinstance(v, str) and strings == "column":
                return self.column(spark_column(v))
            return _literal(v)
        if isinstance(node, ast.UnaryOp):
            if isinstance(node.op, ast.USub):
                if isinstance(node.operand, ast.Constant) and type(node.operand.value) in (int, float):
                    return _literal(-node.operand.value)
                return f"(-{self._sql(node.operand, 'literal')})"
            if isinstance(node.op, ast.Invert):
                return f"(NOT {self._sql(node.operand, 'literal')})"
            if isinstance(node.op, ast.Not):
                raise Unsupported("`not` doesn't work on a PySpark column; write ~(...)")
            raise Unsupported(f"{self.r.snippet(node)} has no Power Query translation")
        if isinstance(node, ast.BoolOp):
            raise Unsupported(f"{self.r.snippet(node)}: `and` / `or` don't work on PySpark columns; "
                              "write (a) & (b) or (a) | (b)")
        if isinstance(node, ast.BinOp):
            op = ARITHMETIC.get(type(node.op))
            if op is None:
                raise Unsupported(f"{self.r.snippet(node)}: the operator has no Power Query translation yet")
            return f"({self._sql(node.left, 'literal')} {op} {self._sql(node.right, 'literal')})"
        if isinstance(node, ast.Compare):
            if len(node.ops) != 1:
                raise Unsupported(f"{self.r.snippet(node)}: write a chained comparison as (a < b) & (b < c)")
            op = COMPARE.get(type(node.ops[0]))
            if op is None:
                raise Unsupported(f"{self.r.snippet(node)}: use .isin(...) or .isNull() for this")
            if any(isinstance(x, ast.Constant) and x.value is None for x in (node.left, node.comparators[0])):
                raise Unsupported(f"{self.r.snippet(node)} is never true in Spark; use .isNull() or .isNotNull()")
            return f"({self._sql(node.left, 'literal')} {op} {self._sql(node.comparators[0], 'literal')})"
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) \
                and node.value.id in self.r.param_dicts and node.value.id not in self.r.frames:
            if not _is_str(node.slice):
                raise Unsupported(f"{self.r.snippet(node)}: expected a parameter name in quotes")
            return sql_param(node.slice.value)
        if self.is_column(node) and not isinstance(node, ast.Call):
            if isinstance(node, ast.Subscript):
                key = node.slice
                if not _is_str(key):
                    raise Unsupported(f"{self.r.snippet(node)}: expected a column name in quotes")
                return self.column(spark_column(key.value))
            return self.column(node.attr)
        if isinstance(node, ast.Call):
            name = self.function(node.func)
            if name is not None:
                return self.call(name, node)
            if isinstance(node.func, ast.Attribute):
                return self.method(node.func.attr, node.func.value, node)
        if isinstance(node, ast.Name):
            raise Unsupported(f"{node.id}: pbt reads values written out in the code, not Python variables")
        raise Unsupported(f"{self.r.snippet(node)} has no Power Query translation yet")

    # ------------------------------------------------------------ functions
    def call(self, name: str, node: ast.Call) -> str:
        args, kw = node.args, {k.arg: k.value for k in node.keywords}
        if any(isinstance(a, ast.Starred) for a in args) or None in kw:
            raise Unsupported(f"{self.r.snippet(node)}: write the arguments out one by one")
        snippet = self.r.snippet(node)

        def arity(lo: int, hi: int | None = None) -> None:
            n = len(args) + len(kw)
            if n < lo or (hi is not None and n > hi):
                raise Unsupported(f"{snippet}: unexpected number of arguments")

        if name in ("col", "column"):
            arity(1, 1)
            if not _is_str(args[0]):
                raise Unsupported(f"{snippet}: expected a column name in quotes")
            return self.column(spark_column(args[0].value))
        if name in AGGREGATES:
            return self.aggregate(name, node)
        if name == "lit":
            arity(1, 1)
            return self._sql(args[0], "literal")
        if name in ("to_date", "to_timestamp"):
            inner = args[0] if len(args) == 1 and not kw else None
            if isinstance(inner, ast.Call) and self.function(inner.func) == "lit" and len(inner.args) == 1 \
                    and _is_str(inner.args[0]):
                kind = "date" if name == "to_date" else "datetime"
                return sql_literal(ir.Lit(inner.args[0].value, kind))
            raise Unsupported(f"{snippet}: only a date written out, as F.{name}(F.lit('2026-01-31')), "
                              "converts so far")
        if name == "when":
            return self.case(node)
        if name == "expr":
            arity(1, 1)
            if not _is_str(args[0]):
                raise Unsupported(f"{snippet}: expected the SQL in quotes")
            try:
                tree = sqlglot.parse_one(args[0].value, read="databricks")
            except sqlglot.errors.ParseError as exc:
                raise Unsupported(f"{snippet}: couldn't parse the SQL: {exc}") from exc
            self.reads.update(c.name for c in tree.find_all(exp.Column))
            return f"({args[0].value})"
        if name == "isnull":
            arity(1, 1)
            return f"({self._sql(args[0], 'column')} IS NULL)"
        if name in SAME_IN_SQL:
            if kw or not args:
                raise Unsupported(f"{snippet}: unexpected arguments")
            if name in ("upper", "lower", "trim", "length", "abs", "year", "month", "dayofmonth"):
                arity(1, 1)
            if name == "replace":
                arity(2, 3)
            return f"{SAME_IN_SQL[name]}({', '.join(self._sql(a, 'column') for a in args)})"
        if name == "concat_ws":
            if kw or len(args) < 2 or not _is_str(args[0]):
                raise Unsupported(f"{snippet}: expected a separator in quotes, then the columns")
            return f"CONCAT_WS({_literal(args[0].value)}, {', '.join(self._sql(a, 'column') for a in args[1:])})"
        if name in ("round", "bround"):
            arity(1, 2)
            scale = args[1] if len(args) > 1 else kw.get("scale")
            if len(args) == 1 and kw and "scale" not in kw:
                raise Unsupported(f"{snippet}: unexpected arguments")
            digits = self.integer(scale, snippet) if scale is not None else 0
            return f"{name.upper()}({self._sql(args[0], 'column')}, {digits})"
        if name == "substring":
            arity(3, 3)
            if kw:
                raise Unsupported(f"{snippet}: give the arguments in order")
            text, pos, length = self._sql(args[0], "column"), self.integer(args[1], snippet), \
                self.integer(args[2], snippet)
            if pos == 1:
                return f"LEFT({text}, {length})"
            if pos == -length:
                return f"RIGHT({text}, {length})"
            if pos > 1:
                return f"SUBSTRING({text}, {pos}, {length})"
            raise Unsupported(f"{snippet}: a start before the end of the text other than -length "
                              "has no Power Query translation yet")
        if name == "date_add":
            arity(2, 2)
            if kw:
                raise Unsupported(f"{snippet}: give the arguments in order")
            return f"DATE_ADD({self._sql(args[0], 'column')}, {self._sql(args[1], 'literal')})"
        raise Unsupported(f"F.{name} has no Power Query translation yet")

    def aggregate(self, name: str, node: ast.Call) -> str:
        """``F.sum("Sales")`` -> ``SUM(Sales)``; ``F.count("*")`` and ``F.count(F.lit(1))`` count the rows."""
        snippet = self.r.snippet(node)
        if not self.aggregates:
            raise Unsupported(f"{snippet}: an aggregate only works inside .agg(...), after .groupBy(...)")
        args = node.args
        distinct = name in ("countDistinct", "count_distinct")
        if node.keywords or not args or (len(args) > 1 and not distinct) \
                or any(isinstance(a, ast.Starred) for a in args):
            raise Unsupported(f"{snippet}: unexpected arguments")
        if name == "count" and _counts_rows(self, args[0]):
            return "COUNT(*)"
        self.aggregates = False  # no aggregate inside an aggregate
        try:
            inner = ", ".join(self._sql(a, "column") for a in args)
        finally:
            self.aggregates = True
        return f"{AGGREGATES[name]}({'DISTINCT ' if distinct else ''}{inner})"

    def integer(self, node: ast.expr | None, snippet: str) -> int:
        if isinstance(node, ast.Constant) and type(node.value) is int:
            return node.value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub) and isinstance(node.operand, ast.Constant) \
                and type(node.operand.value) is int:
            return -node.operand.value
        raise Unsupported(f"{snippet}: expected a whole number written out")

    def case(self, node: ast.Call) -> str:
        """``F.when(c, v).when(...).otherwise(d)`` -> CASE WHEN ... END."""
        default = "NULL"
        if isinstance(node.func, ast.Attribute) and node.func.attr == "otherwise" and self.function(node.func) is None:
            if len(node.args) != 1 or node.keywords:
                raise Unsupported(f"{self.r.snippet(node)}: .otherwise() takes one value")
            default = self._sql(node.args[0], "literal")
            node = node.func.value
        branches = []
        while True:
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute | ast.Name)):
                raise Unsupported(f"{self.r.snippet(node)}: expected F.when(...)")
            if len(node.args) != 2 or node.keywords:
                raise Unsupported(f"{self.r.snippet(node)}: .when() takes a condition and a value")
            branches.append((self._sql(node.args[0], "literal"), self._sql(node.args[1], "literal")))
            if self.function(node.func) == "when":
                break
            if not (isinstance(node.func, ast.Attribute) and node.func.attr == "when"):
                raise Unsupported(f"{self.r.snippet(node)}: expected F.when(...)")
            node = node.func.value
        whens = " ".join(f"WHEN {c} THEN {v}" for c, v in reversed(branches))
        return f"(CASE {whens} ELSE {default} END)"

    # -------------------------------------------------------------- methods
    def method(self, name: str, receiver: ast.expr, node: ast.Call) -> str:
        if name in ("when", "otherwise"):
            return self.case(node)
        if isinstance(receiver, ast.Constant):
            raise Unsupported(f"{self.r.snippet(node)}: wrap the value in F.lit(...) or F.col(...)")
        snippet = self.r.snippet(node)
        args = node.args
        if node.keywords or any(isinstance(a, ast.Starred) for a in args):
            raise Unsupported(f"{snippet}: give the arguments in order, written out")
        if name in ("isNull", "isNotNull"):
            if args:
                raise Unsupported(f"{snippet}: .{name}() takes no arguments")
            return f"({self._sql(receiver, 'literal')} IS {'NOT ' if name == 'isNotNull' else ''}NULL)"
        if name == "isin":
            items = list(_flatten(args))
            if not items:
                raise Unsupported(f"{snippet}: .isin() needs at least one value")
            return f"({self._sql(receiver, 'literal')} IN ({', '.join(self._sql(a, 'literal') for a in items)}))"
        if name in ("cast", "astype"):
            if len(args) != 1:
                raise Unsupported(f"{snippet}: .cast() takes one type")
            return f"CAST({self._sql(receiver, 'literal')} AS {self.cast_type(args[0])})"
        if name in ("contains", "startswith", "endswith"):
            if len(args) != 1:
                raise Unsupported(f"{snippet}: .{name}() takes one value")
            return f"{name.upper()}({self._sql(receiver, 'literal')}, {self._sql(args[0], 'literal')})"
        if name == "like":
            if len(args) != 1 or not _is_str(args[0]):
                raise Unsupported(f"{snippet}: .like() takes a pattern in quotes")
            return f"({self._sql(receiver, 'literal')} LIKE {_literal(args[0].value)})"
        if name == "between":
            if len(args) != 2:
                raise Unsupported(f"{snippet}: .between() takes a lower and an upper bound")
            value = self._sql(receiver, "literal")
            return f"(({value} >= {self._sql(args[0], 'literal')}) AND ({value} <= {self._sql(args[1], 'literal')}))"
        if name in ("alias", "name"):
            raise Unsupported(f"{snippet}: .{name}() only names a column in select(...)")
        if name == "over":
            return self.over(receiver, node)
        if name in ("asc", "desc"):
            raise Unsupported(f"{snippet}: .{name}() only says how to sort, in orderBy(...)")
        raise Unsupported(f"{snippet}: .{name}() has no Power Query translation yet")

    def over(self, func: ast.expr, node: ast.Call) -> str:
        """``F.row_number().over(w)`` and ``F.last(c, ignorenulls=True).over(w)`` (or ``F.first``) as SQL."""
        snippet = self.r.snippet(node)
        name = self.function(func.func) if isinstance(func, ast.Call) else None
        if name not in ("row_number", *FILLS):
            raise Unsupported(f"{snippet}: {WINDOW_HINT}")
        if len(node.args) != 1 or node.keywords:
            raise Unsupported(f"{snippet}: .over() takes a window")
        spec = self.r.window(node.args[0])
        self.reads |= spec.reads
        if name == "row_number":
            if func.args or func.keywords:
                raise Unsupported(f"{snippet}: F.row_number() takes no arguments")
            if spec.frame:
                raise Unsupported(f"{snippet}: F.row_number() doesn't take a window frame; leave out "
                                  ".rowsBetween(…)")
            self.window_kinds.append("index")
            self.grouped_row_number |= bool(spec.partition)
            return f"ROW_NUMBER() OVER ({spec.sql})"
        flag_name, up = FILLS[name]
        args, kw = func.args, {k.arg: k.value for k in func.keywords}
        if not 1 <= len(args) <= 2 or set(kw) - {flag_name} or len(args) + len(kw) > 2:
            raise Unsupported(f"{snippet}: F.{name}() takes a column and {flag_name}=True")
        flag = args[1] if len(args) == 2 else kw.get(flag_name)
        if isinstance(flag, ast.Call) and self.function(flag.func) == "lit" and len(flag.args) == 1:
            flag = flag.args[0]
        column = self._sql(args[0], "column")
        what = "fill up" if up else "fill down"
        if not (isinstance(flag, ast.Constant) and flag.value is True):
            raise Unsupported(f"{snippet}: without {flag_name}=True this takes nulls too, so it's the column "
                              f"unchanged (or a null); to {what}, write F.{name}(…, {flag_name}=True)")
        if spec.frame is None:
            bounds = "Window.currentRow, Window.unboundedFollowing" if up else \
                "Window.unboundedPreceding, Window.currentRow"
            raise Unsupported(f"{snippet}: to {what}, add .rowsBetween({bounds}) to the window; without it, rows "
                              "that tie on the orderBy columns see each other's values")
        self.window_kinds.append("up" if up else "down")
        return f"{'FIRST_VALUE' if up else 'LAST_VALUE'}({column}) IGNORE NULLS OVER ({spec.sql})"

    def cast_type(self, node: ast.expr) -> str:
        if _is_str(node):
            mt = _TYPE.match(node.value)
            if mt and mt.group(1).lower() in TYPE_NAMES and (mt.group(2) is None or mt.group(1).lower() == "decimal"):
                return TYPE_NAMES[mt.group(1).lower()] + re.sub(r"\s+", "", mt.group(2) or "")
        elif isinstance(node, ast.Call) and not node.keywords:
            func = node.func
            cls = None
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id in self.r.types:
                cls = func.attr
            elif isinstance(func, ast.Name) and func.id in self.r.bare_types:
                cls = self.r.bare_types[func.id]
            if cls in TYPE_CLASSES:
                if cls == "DecimalType" and node.args:
                    digits = [self.integer(a, self.r.snippet(node)) for a in node.args]
                    return f"DECIMAL({','.join(map(str, digits))})"
                if not node.args:
                    return TYPE_CLASSES[cls]
        raise Unsupported(f".cast({self.r.snippet(node)}): pbt knows the types string, double, float, bigint, "
                          "int, decimal(p,s), date, timestamp and boolean (as names or pyspark.sql.types classes)")


def _column_ref(reader: _Reader, node: ast.expr) -> tuple[str | None, str] | None:
    """(DataFrame variable or None, column) for ``"a"``, ``F.col("a")``, ``df["a"]`` or ``df.a``; else None."""
    if _is_str(node):
        return None, reader.at(node, spark_column, node.value)
    if isinstance(node, ast.Call) and _Expr(reader).function(node.func) in ("col", "column") \
            and len(node.args) == 1 and not node.keywords and _is_str(node.args[0]):
        return None, reader.at(node, spark_column, node.args[0].value)
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id in reader.frames \
            and _is_str(node.slice):
        return node.value.id, reader.at(node, spark_column, node.slice.value)
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in reader.frames:
        return node.value.id, node.attr
    return None


class _On:
    """The keys of a join on a condition, as (left column, right column) pairs."""

    def __init__(self, right: str, mapping: list[tuple[str, str]] | None, pairs: list[tuple[str, str]],
                 reader: _Reader, src: str, left_vars: set[str], right_vars: set[str]):
        self.right, self.mapping, self.pairs = right, mapping, pairs
        self.r, self.src = reader, src
        self.left_vars, self.right_vars = left_vars, right_vars
        self.right_outs: set[str] = set()  # right-hand names (after the select) the condition uses

    def add(self, cond: ast.expr) -> None:
        if isinstance(cond, ast.BinOp) and isinstance(cond.op, ast.BitAnd):
            self.add(cond.left)
            self.add(cond.right)
            return
        if not (isinstance(cond, ast.Compare) and len(cond.ops) == 1 and isinstance(cond.ops[0], ast.Eq)):
            raise Unsupported(f"line {cond.lineno}: join on {self.r.snippet(cond)}: a Power Query merge matches "
                              "keys that are equal; join on column == column, and filter the rest after the join")
        a, b = self.side(cond.left, cond), self.side(cond.comparators[0], cond)
        if a[0] == b[0]:
            raise Unsupported(f"line {cond.lineno}: join on {self.r.snippet(cond)}: both columns are from the "
                              f"{'left' if a[0] == 'l' else 'right'}-hand DataFrame")
        (_, left), (_, right) = (a, b) if a[0] == "l" else (b, a)
        self.pairs.append((left, right))

    def side(self, node: ast.expr, cond: ast.expr) -> tuple[str, str]:
        """("l" or "r", the column as that DataFrame's SQL calls it)."""
        column = _column_ref(self.r, node) if not _is_str(node) else None
        if column is None:
            raise Unsupported(f"line {cond.lineno}: join on {self.r.snippet(cond)}: compare columns, such as "
                              "orders['CustomerID'] == customers['CustomerID']")
        var, name = column
        if var is not None:
            if var in self.left_vars and var in self.right_vars:
                raise Unsupported(f"line {cond.lineno}: {var} is on both sides of the join, so pbt can't tell which "
                                  f"{name} this is; assign one side to a variable of its own")
            return ("r", name) if var in self.right_vars else ("l", name)
        if self.mapping is not None:  # the right-hand side names its columns: F.col("__r_k") is one of them
            for s, o in self.mapping:
                if o == name:
                    self.right_outs.add(o)
                    return "r", s
            return "l", name
        left, right = self.r.columns(self.src), self.r.columns(self.right)
        in_left, in_right = name in left.names, name in right.names
        if in_left != in_right and (left.complete if in_right else right.complete):
            return ("l", name) if in_left else ("r", name)
        hint = "write left['{0}'] == right['{0}'], naming the DataFrames".format(name)
        if in_left and in_right:
            raise Unsupported(f"line {cond.lineno}: F.col({name!r}) is in both DataFrames; {hint}")
        raise Unsupported(f"line {cond.lineno}: pbt can't tell which DataFrame F.col({name!r}) is from; {hint}")


def _counts_rows(e: _Expr, node: ast.expr) -> bool:
    """``"*"`` or a value that's never null (``F.lit(1)``): F.count of it counts every row."""
    if _is_str(node) and node.value == "*":
        return True
    if isinstance(node, ast.Call) and e.function(node.func) == "lit" and len(node.args) == 1:
        return isinstance(node.args[0], ast.Constant) and node.args[0].value is not None
    return isinstance(node, ast.Constant) and node.value is not None and not isinstance(node.value, str)


def _is_first_row(reader: _Reader, node: ast.expr, name: str) -> bool:
    """``F.col(name) == 1`` (or ``<= 1``, ``1 == …``, or the SQL string ``"name = 1"``): row 1 of each group."""
    if _is_str(node):
        try:
            cond = sqlglot.parse_one(node.value, read="databricks")
        except sqlglot.errors.ParseError:
            return False
        while isinstance(cond, exp.Paren):
            cond = cond.this
        one = lambda x: isinstance(x, exp.Literal) and x.is_number and x.this == "1"  # noqa: E731
        col = lambda x: isinstance(x, exp.Column) and not x.table and x.name == name  # noqa: E731
        return (isinstance(cond, (exp.EQ, exp.LTE)) and col(cond.this) and one(cond.expression)) or \
            (isinstance(cond, (exp.EQ, exp.GTE)) and one(cond.this) and col(cond.expression))
    if not (isinstance(node, ast.Compare) and len(node.ops) == 1):
        return False
    left, op, right = node.left, type(node.ops[0]), node.comparators[0]

    def one(x: ast.expr) -> bool:
        return isinstance(x, ast.Constant) and type(x.value) is int and x.value == 1

    def col(x: ast.expr) -> bool:
        ref = _column_ref(reader, x) if not _is_str(x) else None
        return ref is not None and ref[1] == name

    return (op in (ast.Eq, ast.LtE) and col(left) and one(right)) or (op in (ast.Eq, ast.GtE) and one(left) and col(right))


def _is_display(node: ast.expr) -> bool:
    """``display(df)`` (Databricks and Fabric notebooks), ``df.show()``, ``df.printSchema()``."""
    if not isinstance(node, ast.Call):
        return False
    if isinstance(node.func, ast.Name):
        return node.func.id == "display"
    return isinstance(node.func, ast.Attribute) and node.func.attr in ("show", "display", "printSchema")


def _is_str(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _flatten(args: list[ast.expr]):
    """``select("a", "b")`` and ``select(["a", "b"])`` take the same columns."""
    for a in args:
        if isinstance(a, (ast.List, ast.Tuple)):
            yield from a.elts
        elif isinstance(a, ast.Starred):
            raise Unsupported(f"line {a.lineno}: write the columns out one by one")
        else:
            yield a


def _literal(v: object) -> str:
    if v is None:
        return sql_literal(ir.Lit(None, "null"))
    if isinstance(v, bool):
        return sql_literal(ir.Lit(v, "bool"))
    if isinstance(v, (int, float)):
        return sql_literal(ir.Lit(v, "number"))
    if isinstance(v, str):
        return sql_literal(ir.Lit(v, "text"))
    raise Unsupported(f"{v!r}: pbt reads numbers, text, True/False and None here")


def pyspark_to_ir(text: str, name: str | None = None, lookup: ColumnLookup | None = None) -> ir.Query:
    """Read PySpark DataFrame code (see the module docstring) into a plan.

    ``lookup`` gives the columns of other queries in the model, as for SQL.
    Raises ``ir.Unsupported`` with a reason, naming the line, for code pbt can't read.
    """
    return _Reader(text, name, lookup).read()
