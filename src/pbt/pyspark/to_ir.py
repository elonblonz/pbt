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

import sqlglot
from sqlglot import exp

from .. import ir
from ..columns import ColumnLookup, Columns, step_columns
from ..emit.pyspark import step_name  # filtered_rows -> "Filtered Rows", as the PySpark view expects
from ..emit.sql import ident
from ..emit.sql import literal as sql_literal
from ..ir import Unsupported
from ..sql.to_ir import sql_to_ir

_QUERY = re.compile(r"^#\s*(pbt: query .*?)\s*$", re.M)
_META = re.compile(r"^#\s*(pbt:(?:connection|view|lakehouse)\b.*?)\s*$", re.M)
_NAME = re.compile(r"^#\s*pbt:name\s+(?P<var>[A-Za-z_]\w*)\s*=\s*(?P<name>.+?)\s*$", re.M)
_RAW = re.compile(r"^#\s*(?:pbt:raw-m\b|Source steps kept as Power Query M:)", re.M)
_TYPE = re.compile(r"^\s*([A-Za-z_]+)\s*(\(\s*\d+\s*(?:,\s*\d+\s*)?\))?\s*$")

# DataFrame methods this reader turns into steps.
METHODS = ("filter", "where", "select", "withColumn", "withColumns", "withColumnRenamed", "drop")
HINT = "pbt reads filter/where, select, withColumn(s), withColumnRenamed and drop so far"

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

    def assign(self, var: str, value: ast.expr) -> None:
        if any(isinstance(n, ast.Name) and n.id == "SparkSession" for n in ast.walk(value)):
            self.spark.add(var)  # spark = SparkSession.builder.getOrCreate()
            return
        calls, root = self.unchain(value)
        ref = self.root(root, value)
        i = 0
        while i < len(calls):
            j = self.run_end(calls, i, ref)
            default, body = self.step(calls[i:j], ref)
            name = (self.target(var) if j == len(calls) else None) or default
            ref = ident(self.add(name, body, calls[i:j]))
            i = j
        self.frames[var] = ref
        self.last = ref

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

    # ----------------------------------------------------------------- steps
    def run_end(self, calls: list[ast.Call], i: int, src: str) -> int:
        """Where the step that starts at ``calls[i]`` ends: Power Query writes some chains as one step.

        Renames that don't touch each other's columns are one Renamed Columns step;
        withColumn calls that each change one column using only that column are one
        Changed Type step (all casts) or Transformed Columns step.
        """
        method = calls[i].func.attr
        j = i + 1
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
        # withColumn / withColumns: add a column, or replace one that's already there.
        items: list[tuple[str, str, set[str]]] = []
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
                items.append((self.literal_name(key, c), text, e.reads))
        # A column that's there gets replaced in place: one pbt can see, or one a value reads.
        known = self.columns(src)
        read = set().union(*(reads for _, _, reads in items))
        replaced = [n for n, _, _ in items if n in read or n in known.names]
        kind = self.in_place(calls[0]) if len(items) == len(calls) else None
        default = {"cast": "Changed Type", "transform": "Transformed Columns"}.get(kind) or \
            ("Transformed Columns" if replaced and len(replaced) == len(items) else "Added Custom")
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
        if name in ("asc", "desc", "over"):
            raise Unsupported(f"{snippet}: sorting and window functions can't be read back yet")
        raise Unsupported(f"{snippet}: .{name}() has no Power Query translation yet")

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
