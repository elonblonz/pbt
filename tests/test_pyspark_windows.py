"""PySpark -> M: window functions (index columns, fill down / up, remove duplicates after a sort)."""

import json

import pytest
import test_distinct
import test_fill
import test_index
from plan_runner import run
from typer.testing import CliRunner

from pbt import ir
from pbt.cli import app
from pbt.emit import m as emit_m
from pbt.emit import pyspark as emit_pyspark
from pbt.emit import sql as emit_sql
from pbt.m.parser import parse
from pbt.m.to_ir import m_to_ir
from pbt.project import compile_pyspark
from pbt.pyspark.to_ir import pyspark_to_ir
from pbt.sql.to_ir import sql_to_ir

CONN = '# pbt:connection Sql.Database("srv", "db")\nfrom pyspark.sql import Window, functions as F\n'
TABLES = {**test_index.TABLES, "dbo.Budget": test_fill.BUDGET, "dbo.Sales": test_distinct.ORDERS}


def to_m(code: str) -> str:
    m_text, _ = compile_pyspark(code, "q", None)
    parse(m_text)
    assert m_to_ir(m_text, "q").flags == []
    return m_text


def steps(code: str) -> list[tuple[str, type]]:
    return [(s.name, type(s.op)) for s in pyspark_to_ir(code, "q").steps]


def refused(body: str, reason: str) -> None:
    with pytest.raises(ir.Unsupported) as exc:
        pyspark_to_ir(CONN + body, "q")
    assert reason in exc.value.reason


# ---------------------------------------------------------- the PySpark view
VIEWS = {
    "index": test_index.DESKTOP,
    "index-from-0": test_index.indexed('Table.AddIndexColumn(#"Sorted Rows", "Index", 0, 1, Int64.Type)'),
    "index-100-by-10": test_index.indexed('Table.AddIndexColumn(#"Sorted Rows", "Index", 100, 10, Int64.Type)'),
    "index-untyped": test_index.indexed('Table.AddIndexColumn(#"Sorted Rows", "Index", 1, 1)'),
    "index-number": test_index.indexed('Table.AddIndexColumn(#"Sorted Rows", "Index", 1, 1, type number)'),
    "fill": test_fill.DESKTOP,
    "fill-after-index": test_fill.query(
        '#"Added Index" = Table.AddIndexColumn(#"Sorted Rows", "Index", 1, 1, Int64.Type)',
        '#"Filled Down" = Table.FillDown(#"Added Index",{"Dept"})'),
    "fill-after-buffer": test_fill.query('Buffered = Table.Buffer(#"Sorted Rows")',
                                         '#"Filled Down" = Table.FillDown(Buffered,{"Dept"})'),
    "distinct": test_distinct.DESKTOP,
    "distinct-buffered": test_distinct.query(
        '#"Removed Duplicates" = Table.Distinct(Table.Buffer(#"Sorted Rows"), {"CustomerID", "Region"})'),
    "fill-then-distinct": test_distinct.query(
        '#"Filled Down" = Table.FillDown(#"Sorted Rows",{"Region"})',
        '#"Removed Duplicates" = Table.Distinct(#"Filled Down", {"CustomerID"})'),
}


@pytest.mark.parametrize("m_text", VIEWS.values(), ids=VIEWS.keys())
def test_pyspark_view_builds_the_m_the_sql_view_builds(m_text):
    q1 = m_to_ir(m_text, "q")
    assert q1.status == "full"
    py = emit_pyspark.emit(q1)
    m_text2 = to_m(py)
    assert m_text2 == emit_m.emit(sql_to_ir(emit_sql.emit(q1), "q"))  # PySpark gets exactly what SQL gets
    py2 = emit_pyspark.emit(m_to_ir(m_text2, "q"))
    assert emit_pyspark.emit(m_to_ir(to_m(py2), "q")) == py2  # ... and from there the view is a fixpoint


def test_untyped_index_keeps_its_line():
    py = emit_pyspark.emit(m_to_ir(VIEWS["index-untyped"], "q"))
    assert "# pbt:untyped-index Added Index" in py
    assert 'Table.AddIndexColumn(#"Sorted Rows", "Index", 1, 1)' in to_m(py)


# --------------------------------------------------------------- hand-written
def test_hand_written_index_column():
    code = CONN + """
orders = spark.table("dbo.Orders")
by_sales = Window.orderBy(F.desc("Sales"), "OrderID")
ranked = orders.withColumn("Rank", F.row_number().over(by_sales) - 1)
"""
    assert steps(code) == [("dbo_Orders", ir.SourceTable), ("Sorted Rows", ir.Sort), ("Ranked", ir.AddIndex)]
    assert "Table.AddIndexColumn(#\"Sorted Rows\", \"Rank\", 0, 1, Int64.Type)" in to_m(code)
    out = run(pyspark_to_ir(code, "q"), TABLES)
    assert out.tuples("OrderID", "Rank") == [(2, 0), (4, 1), (1, 2), (5, 3), (3, 4)]  # nulls last going down


def test_hand_written_fill_down_and_up():
    code = """# pbt:connection Sql.Database("srv", "db")
from pyspark.sql import functions as F
from pyspark.sql.window import Window as W

df = spark.table("dbo.Budget")
down = W.orderBy("LineNo").rowsBetween(W.unboundedPreceding, W.currentRow)
df = df.withColumn("Dept", F.last("Dept", True).over(down)).withColumn("Region", F.last("Region", ignorenulls=True).over(down))
df = df.withColumns({"Owner": F.first_value(F.col("Owner"), ignoreNulls=F.lit(True)).over(
    W.orderBy("LineNo").rowsBetween(0, W.unboundedFollowing))})
"""
    # Power Query's names: a second fill step is "Filled Down1".
    assert [n for n, _ in steps(code)] == ["dbo_Budget", "Sorted Rows", "Filled Down", "Filled Down1", "Filled Up"]
    assert 'Table.FillUp(#"Filled Down1", {"Owner"})' in to_m(code)
    out = run(pyspark_to_ir(code, "q"), TABLES)
    assert out.tuples("LineNo", "Dept", "Region", "Owner") == test_fill.FILLED


@pytest.mark.parametrize("keep", ["F.col('rn') == 1", "1 == F.col('rn')", "F.col('rn') <= 1", "'rn = 1'"])
def test_hand_written_keep_first_row_of_each_group(keep):
    code = CONN + f"""
orders = spark.table("dbo.Sales")
w = Window.partitionBy("CustomerID").orderBy(F.col("OrderDate").desc())
latest = orders.withColumn("rn", F.row_number().over(w)).filter({keep}).drop("rn")
"""
    assert steps(code)[1:] == [("Sorted Rows", ir.Sort), ("Latest", ir.DistinctBy)]
    out = run(pyspark_to_ir(code, "q"), TABLES)
    assert out.tuples("OrderID", "CustomerID") == test_distinct.LATEST
    assert 'Table.Distinct(Table.Buffer(#"Sorted Rows"), {"CustomerID"})' in to_m(code)


def test_keep_first_split_over_two_variables_is_refused():
    # The numbering on its own would be a step Power Query can't make (an index within groups).
    refused("""
orders = spark.table("dbo.Sales")
numbered = orders.withColumn("rn", F.row_number().over(Window.partitionBy("CustomerID").orderBy("OrderDate")))
latest = numbered.filter(F.col("rn") == 1).drop("rn")
""", "keep the first row of each group")


def test_reassigned_dataframe_gets_power_query_step_names():
    code = CONN + """
df = spark.table("dbo.Orders")
df = df.withColumn("Index", F.row_number().over(Window.orderBy("OrderID")))
df = df.withColumn("__pbt_row", F.row_number().over(Window.partitionBy("Region").orderBy("Index"))) \\
    .where(F.col("__pbt_row") == 1).drop("__pbt_row")
"""
    # The rows of each region are numbered by Index, so they're sorted by it before Remove Duplicates.
    assert steps(code)[1:] == [("Sorted Rows", ir.Sort), ("Added Index", ir.AddIndex), ("Sorted Rows1", ir.Sort),
                               ("Removed Duplicates", ir.DistinctBy)]


def test_a_window_variable_can_be_built_up():
    code = CONN + """
orders = spark.table("dbo.Orders")
base = Window.orderBy("OrderID")
w = base.partitionBy("Region")
first_per_region = orders.withColumn("n", F.row_number().over(w)).where("n = 1").drop("n")
"""
    out = run(pyspark_to_ir(code, "q"), TABLES)
    assert sorted(out.tuples("OrderID", "Region")) == [(1, "North"), (2, "South"), (4, "East")]


def test_a_column_already_there_isnt_taken_for_the_row_number():
    # rn is a column of Orders (pbt can see it): the withColumn replaces it, so this isn't remove-duplicates.
    code = CONN + """
orders = spark.table("Orders").withColumnRenamed("Sales", "rn")
latest = orders.withColumn("rn", F.row_number().over(Window.partitionBy("Region").orderBy("OrderID"))) \\
    .where(F.col("rn") == 1).drop("rn")
"""
    with pytest.raises(ir.Unsupported) as exc:
        pyspark_to_ir(code, "q", test_index.MODEL.get)
    assert "keep the first row of each group" in exc.value.reason


def test_lint_and_lineage_read_windows_in_pyspark(tmp_path):
    f = tmp_path / "q.py"
    f.write_text(CONN + """
orders = spark.table("dbo.Orders")
ranked = orders.withColumn("Rank", F.row_number().over(Window.orderBy(F.col("Sales").desc())))
""", encoding="utf-8")
    res = CliRunner().invoke(app, ["lineage", str(f), "--json"])
    assert res.exit_code == 0, res.output
    assert "generated" in json.dumps(json.loads(res.output))
    res = CliRunner().invoke(app, ["lint", str(f)])
    assert "Ranked: Table.AddIndexColumn" in res.output  # an index column stops folding


# ------------------------------------------------------------------- refused
@pytest.mark.parametrize("body, reason", [
    ("df = spark.table('dbo.Budget').withColumn('Dept', F.last('Dept').over("
     "Window.orderBy('LineNo').rowsBetween(Window.unboundedPreceding, Window.currentRow)))", "ignorenulls=True"),
    ("df = spark.table('dbo.Budget').withColumn('Dept', F.last('Dept', ignorenulls=True).over("
     "Window.orderBy('LineNo')))", ".rowsBetween(Window.unboundedPreceding, Window.currentRow)"),
    ("df = spark.table('dbo.Budget').withColumn('Owner', F.first('Owner', ignorenulls=True).over("
     "Window.orderBy('LineNo')))", ".rowsBetween(Window.currentRow, Window.unboundedFollowing)"),
    ("df = spark.table('dbo.Budget').withColumn('Dept', F.last('Dept', ignorenulls=True).over("
     "Window.orderBy('LineNo').rangeBetween(Window.unboundedPreceding, Window.currentRow)))", "write that frame"),
    ("df = spark.table('dbo.Budget').withColumn('Dept', F.last('Dept', ignorenulls=True).over("
     "Window.partitionBy('Region').orderBy('LineNo').rowsBetween(Window.unboundedPreceding, 0)))",
     "within groups (PARTITION BY)"),
    ("df = spark.table('dbo.Budget').withColumn('Dept', F.last('Dept', ignorenulls=True).over("
     "Window.orderBy('LineNo').rowsBetween(-9223372036854775808, 0)))", "Window.unboundedPreceding"),
    ("df = spark.table('dbo.Orders').withColumn('n', F.row_number().over(Window.partitionBy('Region')"
     ".orderBy('OrderID')))", "keep the first row of each group"),
    ("df = spark.table('dbo.Orders').withColumn('n', F.row_number().over(Window.partitionBy('Region')"
     ".orderBy('OrderID'))).where(F.col('n') == 2).drop('n')", "keep the first row of each group"),
    ("df = spark.table('dbo.Orders').withColumn('n', F.row_number().over(Window.orderBy('OrderID')"
     ".rowsBetween(Window.unboundedPreceding, Window.currentRow)))", "doesn't take a window frame"),
    ("df = spark.table('dbo.Orders').withColumn('n', F.row_number().over(Window.partitionBy('Region')))"
     ".where(F.col('n') == 1).drop('n')", "say which column"),
    ("df = spark.table('dbo.Orders').withColumn('n', F.rank().over(Window.orderBy('Sales')))", "F.row_number()"),
    ("df = spark.table('dbo.Orders').withColumn('n', F.sum('Sales').over(Window.orderBy('OrderID')))",
     "F.row_number()"),
    ("df = spark.table('dbo.Orders').withColumn('n', F.row_number().over('w'))", "expected a window"),
    ("w = Window.orderBy(F.col('Sales').asc_nulls_last())\n"
     "df = spark.table('dbo.Orders').withColumn('n', F.row_number().over(w))", "nulls first going up"),
    ("df = spark.table('dbo.Orders').withColumn('n', F.row_number().over(Window.orderBy('Sales').rowsBetween(0)))",
     "takes a start and an end"),
])
def test_refused_with_a_reason(body, reason):
    refused(body, reason)


def test_refusals_name_the_line():
    with pytest.raises(ir.Unsupported) as exc:
        pyspark_to_ir(CONN + "orders = spark.table('dbo.Orders')\n\n"
                      "x = orders.withColumn('n', F.rank().over(Window.orderBy('Sales')))\n", "q")
    assert exc.value.reason.startswith("line 5:")
