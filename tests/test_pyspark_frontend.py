"""PySpark DataFrame code -> M: the PySpark view pbt writes, and simple hand-written chains."""

from pathlib import Path

import pytest

from pbt import ir
from pbt.emit import m as emit_m
from pbt.emit import pyspark as emit_pyspark
from pbt.emit import sql as emit_sql
from pbt.m.parser import parse
from pbt.m.to_ir import m_to_ir
from pbt.project import compile_pyspark
from pbt.pyspark.to_ir import pyspark_to_ir

FIXTURES = Path(__file__).parent / "fixtures"
HEAD = """let
    Source = Sql.Database("srv", "db"),
    dbo_Orders = Source{[Schema="dbo",Item="Orders"]}[Data],
"""
CONN = '# pbt:connection Sql.Database("srv", "db")\nfrom pyspark.sql import functions as F\n'


def to_m(code: str, name: str = "q", lookup=None) -> str:
    m_text, _ = compile_pyspark(code, name, lookup)
    parse(m_text)
    return m_text


def steps(code: str) -> list[tuple[str, type]]:
    return [(s.name, type(s.op)) for s in pyspark_to_ir(code, "q").steps]


# ------------------------------------------------------------------ round trips
SIMPLE = HEAD + """    #"Filtered Rows" = Table.SelectRows(dbo_Orders, each [Year] = 2026 and [Order Date] >= #date(2026,1,1) and [Region] <> null),
    #"Added Custom" = Table.AddColumn(#"Filtered Rows", "Net", each [Sales] - [Discount], type number),
    #"Uppercased" = Table.TransformColumns(#"Added Custom", {{"Region", Text.Upper, type text}}),
    #"Changed Type" = Table.TransformColumnTypes(#"Uppercased",{{"Net", Currency.Type}, {"Year", Int64.Type}}),
    #"Renamed Columns" = Table.RenameColumns(#"Changed Type",{{"Net", "Net Sales"}, {"Region", "Area"}}),
    #"Removed Columns" = Table.RemoveColumns(#"Renamed Columns",{"Discount"}),
    #"Keep only 2026" = Table.SelectColumns(#"Removed Columns",{"Area", "Net Sales", "Order Date"})
in
    #"Keep only 2026"
"""

EXPRESSIONS = HEAD + """    #"Added Band" = Table.AddColumn(dbo_Orders, "Band", each if [Sales] > 1000 then "Big" else if [Sales] > 100 then "Mid" else "Small"),
    #"Added Flag" = Table.AddColumn(#"Added Band", "Big", each [Sales] - [Discount] > 100 and not ([Region] = "X"), type logical),
    #"Added Neg" = Table.AddColumn(#"Added Flag", "Neg", each -([Sales] + 1)),
    #"Added Code" = Table.AddColumn(#"Added Neg", "Code", each Text.Start([Region], 2) & "-" & Text.End([Region], 3)),
    #"Added Rounded" = Table.AddColumn(#"Added Code", "Rounded", each Number.Round([Sales] * 1.2, 2), type number),
    #"Filtered Rows" = Table.SelectRows(#"Added Rounded", each List.Contains({"North", "South"}, [Region]) or Text.Contains([Region], "st")),
    #"Filtered Rows1" = Table.SelectRows(#"Filtered Rows", each [Due] < Date.AddDays([Order Date], 30) and Date.Year([Order Date]) = 2026)
in
    #"Filtered Rows1"
"""

REFERENCE = """let
    #"Kept Gold" = Table.SelectRows(Customers, each [Tier] = "Gold"),
    #"Removed Other Columns" = Table.SelectColumns(#"Kept Gold",{"CustomerID", "Tier"})
in
    #"Removed Other Columns"
"""


@pytest.mark.parametrize("m_text", [SIMPLE, EXPRESSIONS, REFERENCE], ids=["simple", "expressions", "reference"])
def test_pyspark_view_reads_back_to_the_same_m(m_text):
    q1 = m_to_ir(m_text, "q")
    assert q1.status == "full"
    py = emit_pyspark.emit(q1)
    m2 = to_m(py)
    q2 = m_to_ir(m2, "q")
    assert emit_sql.emit(q2) == emit_sql.emit(q1)  # same steps, names and expressions
    assert emit_pyspark.emit(q2) == py  # and the PySpark view is a fixpoint


def test_step_names_variables_cant_spell_are_kept():
    py = emit_pyspark.emit(m_to_ir(SIMPLE, "q"))
    assert "# pbt:name keep_only_2026 = Keep only 2026" in py
    assert "# pbt:name filtered_rows" not in py  # "Filtered Rows" reads back from the variable alone
    assert '#"Keep only 2026" = Table.SelectColumns' in to_m(py)


@pytest.mark.parametrize("fixture", ["warehouse.m", "lakehouse_schemas.m"])
def test_fabric_fixtures_round_trip(fixture):
    q1 = m_to_ir((FIXTURES / fixture).read_text(), "q")
    py1 = emit_pyspark.emit(q1)
    m2 = to_m(py1)
    assert 'Table.SelectRows(' in m2 and '#"Filtered rows"' in m2
    # The navigation step takes pbt's own name (as through SQL); after that it's a fixpoint.
    py2 = emit_pyspark.emit(m_to_ir(m2, "q"))
    assert emit_pyspark.emit(m_to_ir(to_m(py2), "q")) == py2


def test_lakehouse_without_schemas_reads_its_tables():
    m_text = """let
    Source = Lakehouse.Contents([]),
    #"Navigation 1" = Source{[workspaceId = "00000000-0000-0000-0000-000000000001"]}[Data],
    #"Navigation 2" = #"Navigation 1"{[lakehouseId = "00000000-0000-0000-0000-000000000002"]}[Data],
    #"Navigation 3" = #"Navigation 2"{[Id = "orders", ItemKind = "Table"]}[Data],
    #"Filtered rows" = Table.SelectRows(#"Navigation 3", each [order_year] = 2026)
in
    #"Filtered rows"
"""
    py = emit_pyspark.emit(m_to_ir(m_text, "q"))
    assert "# pbt:lakehouse no-schemas" in py and "spark.table('orders')" in py
    m2 = to_m(py)
    assert 'dbo_orders = #"Navigation 2"{[Id = "orders", ItemKind = "Table"]}[Data]' in m2
    assert "Table.SelectRows(" in m2
    # A query the line marks as one stays a query, also in a lakehouse without schemas.
    code = py.replace("navigation_3 = spark.table('orders')",
                      "navigation_3 = spark.table('Archive')  # Power Query query 'Archive': point this at its table")
    assert "Table.SelectRows(Archive," in to_m(code)


def test_databricks_view_is_kept():
    m_text = """let
    Source = Databricks.Catalogs("adb-1111111111111111.1.azuredatabricks.net", "/sql/1.0/warehouses/0000000000000000", [Catalog=null, Database=null, EnableAutomaticProxyDiscovery=null]),
    main_Database = Source{[Name="main",Kind="Database"]}[Data],
    sales_Schema = main_Database{[Name="sales",Kind="Schema"]}[Data],
    v_orders_View = sales_Schema{[Name="v_orders",Kind="View"]}[Data],
    #"Filtered Rows" = Table.SelectRows(v_orders_View, each [order_year] = 2026)
in
    #"Filtered Rows"
"""
    py = emit_pyspark.emit(m_to_ir(m_text, "q"))
    assert "# pbt:view main.sales.v_orders" in py and "spark.table('main.sales.v_orders')" in py
    assert emit_pyspark.emit(m_to_ir(to_m(py), "q")) == py


def test_table_names_that_arent_plain_words_are_quoted_for_spark():
    m_text = """let
    Source = Sql.Database("srv", "db"),
    dbo_Order_Lines = Source{[Schema="dbo",Item="Order Lines"]}[Data],
    #"Filtered Rows" = Table.SelectRows(dbo_Order_Lines, each [Qty] > 0),
    #"Appended" = Table.SelectRows(#"Sales Targets", each [Qty] > 0)
in
    #"Filtered Rows"
"""
    py = emit_pyspark.emit(m_to_ir(m_text, "q"))
    assert "spark.table('dbo.`Order Lines`')" in py
    assert "spark.table('`Sales Targets`')" in py
    m2 = to_m(py)
    assert '[Schema="dbo",Item="Order Lines"]' in m2
    assert 'Table.SelectRows(#"Sales Targets"' in m2


# ------------------------------------------------- the PySpark view's brackets
def test_methods_on_compound_expressions_get_brackets():
    py = emit_pyspark.emit(m_to_ir(EXPRESSIONS, "q"))
    assert "-(F.col('Sales') + 1)" in py  # not -F.col('Sales') + 1
    assert "(((F.col('Sales') - F.col('Discount')) > 100) & (~(F.col('Region') == 'X'))).cast('boolean')" in py
    q = m_to_ir(HEAD + '    x = Table.AddColumn(dbo_Orders, "Net", each [Sales] - [Discount], type number)\nin\n    x', "q")
    assert "(F.col('Sales') - F.col('Discount')).cast('double')" in emit_pyspark.emit(q)


# --------------------------------------------------------------- hand-written
def test_hand_written_reassigned_dataframe_gets_power_query_step_names():
    code = CONN + """from pyspark.sql.functions import col, when

df = spark.table("dbo.Orders")
df = df.filter((col("Year") == 2026) & col("Region").isin("North", "South"))
df = df.withColumn("Band", when(col("Sales") > 1000, "Big").otherwise("Small"))
df = df.withColumn("Sales", col("Sales").cast("double"))
df = df.select("Region", "Band", F.col("Sales").alias("Amount"))
"""
    assert steps(code) == [
        ("dbo_Orders", ir.SourceTable), ("Filtered Rows", ir.Filter), ("Added Custom", ir.AddColumn),
        ("Changed Type", ir.ChangeTypes), ("Selected Columns", ir.SelectColumns), ("Renamed Columns", ir.RenameColumns)]
    m_text = to_m(code)
    assert 'List.Contains({"North", "South"}, [Region])' in m_text
    assert 'each if [Sales] > 1000 then "Big" else "Small"' in m_text
    assert '{{"Sales", type number}}' in m_text


def test_hand_written_chain_in_one_assignment():
    code = CONN + """
orders = (spark.table("dbo.Orders")
    .where("Year = 2026 AND Region IS NOT NULL")
    .withColumnRenamed("Cust", "CustomerID")
    .drop("Notes", "Internal")
    .withColumn("Name", F.trim(F.upper("Name"))))
"""
    assert steps(code) == [
        ("dbo_Orders", ir.SourceTable), ("Filtered Rows", ir.Filter), ("Renamed Columns", ir.RenameColumns),
        ("Removed Columns", ir.RemoveColumns), ("Orders", ir.ReplaceColumns)]
    assert '{{"Name", each Text.Trim(Text.Upper(_))' in to_m(code)


def test_with_column_adds_or_replaces_like_spark():
    code = CONN + """
orders = spark.table("dbo.Orders").select("Sales", "Discount", "Region")
added = orders.withColumn("Net", F.col("Sales") - F.col("Discount"))
replaced = added.withColumn("Region", F.lit("All"))
recomputed = replaced.withColumn("Sales", F.col("Sales") - F.col("Discount"))
"""
    m_text = to_m(code)
    assert 'Table.AddColumn(Orders, "Net", each [Sales] - [Discount])' in m_text
    # Region is known to be there (select), so withColumn replaces it rather than adding a second one.
    assert 'Table.TransformColumns(Added, {{"Region", each "All"' in m_text
    # Sales from other columns: worked out under a temporary name, then swapped in.
    assert '"__pbt_Sales", each [Sales] - [Discount]' in m_text
    assert 'Table.RenameColumns(' in m_text and '{{"__pbt_Sales", "Sales"}}' in m_text


def test_with_columns_and_functions():
    code = CONN + """from pyspark.sql import types as T
x = spark.table("dbo.Orders").withColumn("a", F.col("a").cast(T.DecimalType(19, 4))).withColumn("d", F.col("d").cast("date"))
y = x.withColumns({"e": F.lit(1), "f": F.concat_ws(", ", "a", "b"), "g": F.substring("c", 1, 3), "h": F.substring("c", -2, 2)})
z = y.withColumn("j", F.col("e").between(1, 5) & ~F.col("f").contains("x")).withColumn("k", F.expr("a * 2"))
"""
    m_text = to_m(code)
    assert 'X = Table.TransformColumnTypes(dbo_Orders, {{"a", Currency.Type}, {"d", type date}})' in m_text
    assert 'Text.Combine({[a], [b]}, ", ")' in m_text
    assert 'each Text.Start([c], 3)' in m_text and 'each Text.End([c], 2)' in m_text
    assert 'each [e] >= 1 and [e] <= 5 and not Text.Contains([f], "x")' in m_text
    assert '"k", each [a] * 2' in m_text


@pytest.mark.parametrize("imports, col", [
    ("import pyspark.sql.functions as fn", 'fn.col("Year")'),
    ("from pyspark.sql.functions import col as c", 'c("Year")'),
    ("from pyspark.sql import functions as F", 'orders["Year"]'),
    ("from pyspark.sql import functions as F", "orders.Year"),
])
def test_ways_to_name_a_column(imports, col):
    code = f"""# pbt:connection Sql.Database("srv", "db")
{imports}
orders = spark.read.table("dbo.Orders")
recent = orders.filter({col} >= 2025)
"""
    assert "each [Year] >= 2025" in to_m(code)


def test_reference_to_another_query_and_lookup():
    code = """from pyspark.sql import functions as F
gold = spark.table("Customers").filter(F.col("Tier") == "Gold")
tiers = gold.withColumn("Tier", F.lower("Tier"))
"""
    lookup = {"Customers": ["CustomerID", "Name", "Tier"]}.get
    m_text = to_m(code, lookup=lookup)
    assert "Table.SelectRows(Customers," in m_text
    assert 'Table.TransformColumns(Gold, {{"Tier", Text.Lower' in m_text


def test_a_step_never_takes_the_name_of_a_query_it_reads():
    code = """from pyspark.sql import functions as F
customers = spark.table("Customers").filter(F.col("Tier") == "Gold")
"""
    assert steps(code) == [("Customers", ir.SourceQuery), ("Customers1", ir.Filter)]


def test_result_names_the_output():
    code = CONN + """
orders = spark.table("dbo.Orders")
kept = orders.filter(F.col("Qty") > 0)
other = orders.filter(F.col("Qty") < 0)
result = kept
"""
    q = pyspark_to_ir(code, "q")
    assert q.output == "Kept"


def test_spark_session_and_display_lines_are_skipped():
    code = CONN + """from pyspark.sql import SparkSession
session = SparkSession.builder.getOrCreate()
orders = session.table("dbo.Orders").filter(F.col("Qty") > 0)
display(orders)
orders.show(5)
"""
    assert "each [Qty] > 0" in to_m(code)


def test_with_columns_swap_reads_the_input():
    code = CONN + """
orders = spark.table("dbo.Orders")
swapped = orders.withColumns({"a": F.col("b"), "b": F.col("a")})
"""
    m_text = to_m(code)
    # Both are read, so both are there: a swap, not two more columns called a and b.
    assert 'Swapped = Table.RenameColumns(dbo_Orders, {{"b", "a"}, {"a", "b"}})' in m_text


# --------------------------------------------------------------------- refused
@pytest.mark.parametrize("body, reason", [
    ('x = spark.table("dbo.Orders").filter((F.col("a") > 1) and (F.col("b") < 2))', "write (a) & (b)"),
    ('x = spark.table("dbo.Orders").sample(0.5)', "line 3: .sample(0.5) can't be read back"),
    ('x = spark.table("dbo.Orders").groupBy("Region").agg(F.sum("Sales"))', "line 3: agg(F.sum(\"Sales\")): name the "
                                                                             "aggregate with .alias('Name')"),
    ('x = spark.table("dbo.Orders").select("a", F.upper("b"))', ".alias('Name')"),
    ('x = spark.table("dbo.Orders").filter(F.col("a") == None)', "use .isNull()"),
    ('x = spark.table("dbo.Orders").filter(F.col("a") == limit)', "not Python variables"),
    ('x = spark.table("dbo.Orders").filter(F.col("a.b") == 1)', "in backticks"),
    ('x = spark.table("dbo.Orders").withColumn("y", F.sha2("a", 256))', "F.sha2 has no Power Query translation"),
    ('x = spark.table("dbo.Orders").filter(F.col("a").rlike("^x"))', ".rlike() has no Power Query translation"),
    ('x = y.filter(F.col("a") > 1)', "y isn't a DataFrame assigned above"),
    ('x = spark.table(name)', "give the table name as one string"),
    ('for t in ["a"]:\n    x = spark.table(t)', "pbt reads imports and DataFrame assignments"),
    ('x = spark.table("dbo.Orders").filter(F.col("a").cast("map<string,int>") == 1)', "pbt knows the types"),
    ('x = spark.table("dbo.Orders").select(F.col("a").alias("b"), F.col("c").alias("b"))', "line 3"),
])
def test_refused_with_a_reason(body, reason):
    with pytest.raises(ir.Unsupported) as exc:
        pyspark_to_ir(CONN + body + "\n", "q")
    assert reason in exc.value.reason


def test_raw_m_tail_is_refused():
    py = emit_pyspark.emit(m_to_ir((FIXTURES / "filldown.m").read_text(), "q"))
    with pytest.raises(ir.Unsupported, match="edit the query's SQL view instead"):
        pyspark_to_ir(py, "q")


def test_missing_connection_names_the_pyspark_line():
    with pytest.raises(ValueError, match=r"# pbt:connection Sql.Database"):
        compile_pyspark('x = spark.table("dbo.Orders").select("a")\n', "q")


def test_no_dataframe():
    with pytest.raises(ir.Unsupported, match="no DataFrame here"):
        pyspark_to_ir("from pyspark.sql import functions as F\n", "q")
