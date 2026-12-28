"""PySpark -> M: groupBy().agg(), join, orderBy/sort, limit, distinct and unionByName."""

import pytest
from plan_runner import Table, run

from pbt import ir
from pbt.emit import m as emit_m
from pbt.emit import pyspark as emit_pyspark
from pbt.emit import sql as emit_sql
from pbt.m.parser import parse
from pbt.m.to_ir import m_to_ir
from pbt.project import compile_pyspark
from pbt.pyspark.to_ir import pyspark_to_ir
from pbt.sql.to_ir import sql_to_ir

CONN = '# pbt:connection Sql.Database("srv", "db")\nfrom pyspark.sql import functions as F\n'
HEAD = """let
    Source = Sql.Database("srv", "db"),
    dbo_Orders = Source{[Schema="dbo",Item="Orders"]}[Data],
    dbo_Customers = Source{[Schema="dbo",Item="Customers"]}[Data],
"""
# Other queries in the model, for code that reads them with spark.table("Orders").
LOOKUP = {"Orders": ["OrderID", "CustomerID", "Region", "Amount"], "Customers": ["CustomerID", "Name", "Tier"]}.get
TABLES = {
    "Orders": Table(["OrderID", "CustomerID", "Region", "Amount"],
                    [(1, 10, "North", 5), (2, 11, "South", 7), (3, 99, "North", 1), (4, 10, "North", 2)]),
    "Customers": Table(["CustomerID", "Name", "Tier"],
                       [(10, "Ada", "Gold"), (11, "Bo", "Silver"), (12, "Cy", "Gold")]),
}


def to_m(code: str, lookup=LOOKUP) -> str:
    m_text, _ = compile_pyspark(code, "q", lookup)
    parse(m_text)
    assert m_to_ir(m_text, "q").flags == []  # whatever pbt writes, it reads back without flags
    return m_text


def rows(code: str) -> Table:
    return run(pyspark_to_ir(code, "q", LOOKUP), TABLES)


# ---------------------------------------------------------- the PySpark view
MERGE_GROUP = HEAD + """    #"Merged Queries" = Table.NestedJoin(dbo_Orders, {"CustomerID"}, dbo_Customers, {"CustomerID"}, "dbo_Customers", JoinKind.LeftOuter),
    #"Expanded dbo_Customers" = Table.ExpandTableColumn(#"Merged Queries", "dbo_Customers", {"Tier", "Name"}, {"Tier", "Customer Name"}),
    #"Grouped Rows" = Table.Group(#"Expanded dbo_Customers", {"Region", "Tier"}, {{"Sales", each List.Sum([Amount]), type number}, {"Rows", each Table.RowCount(_), Int64.Type}, {"Top", each List.Max([Amount]), type number}}),
    #"Sorted Rows" = Table.Sort(#"Grouped Rows",{{"Sales", Order.Descending}, {"Region", Order.Ascending}}),
    #"Kept First Rows" = Table.FirstN(#"Sorted Rows",10),
    #"Removed Duplicates" = Table.Distinct(#"Kept First Rows")
in
    #"Removed Duplicates"
"""

ANTI_APPEND = HEAD + """    dbo_Archive = Source{[Schema="dbo",Item="Archive"]}[Data],
    #"Appended Query" = Table.Combine({dbo_Orders, dbo_Archive}),
    #"Merged Queries" = Table.NestedJoin(#"Appended Query", {"CustomerID", "Region"}, dbo_Customers, {"CustomerID", "Region"}, "dbo_Customers", JoinKind.LeftAnti),
    #"Removed Columns" = Table.RemoveColumns(#"Merged Queries",{"dbo_Customers"}),
    #"Grouped Rows" = Table.Group(#"Removed Columns", {}, {{"Total", each List.Sum([Amount]), type number}, {"Lowest", each List.Min([Amount]), type number}})
in
    #"Grouped Rows"
"""

INNER_COUNT = HEAD + """    #"Merged Queries" = Table.NestedJoin(dbo_Orders, {"CustomerID"}, dbo_Customers, {"CustomerID"}, "dbo_Customers", JoinKind.Inner),
    #"Expanded dbo_Customers" = Table.ExpandTableColumn(#"Merged Queries", "dbo_Customers", {"Tier"}, {"Tier"}),
    #"Grouped Rows" = Table.Group(#"Expanded dbo_Customers", {"Tier"}, {{"Count", each Table.RowCount(_), Int64.Type}})
in
    #"Grouped Rows"
"""


@pytest.mark.parametrize("m_text", [MERGE_GROUP, ANTI_APPEND, INNER_COUNT], ids=["merge-group", "anti-append", "inner"])
def test_pyspark_view_builds_the_m_the_sql_view_builds(m_text):
    q1 = m_to_ir(m_text, "q")
    assert q1.status == "full"
    py = emit_pyspark.emit(q1)
    m_text2 = to_m(py, lookup=None)
    assert m_text2 == emit_m.emit(sql_to_ir(emit_sql.emit(q1), "q"))  # PySpark gets exactly what SQL gets
    # ... and from there the PySpark view is a fixpoint.
    py2 = emit_pyspark.emit(m_to_ir(m_text2, "q"))
    assert emit_pyspark.emit(m_to_ir(to_m(py2, lookup=None), "q")) == py2


def test_the_merge_comes_back_as_one_expand():
    m_text = to_m(emit_pyspark.emit(m_to_ir(MERGE_GROUP, "q")), lookup=None)
    assert ('#"Merged Queries" = Table.NestedJoin(dbo_Orders, {"CustomerID"}, dbo_Customers, {"CustomerID"}, '
            '"dbo_Customers", JoinKind.LeftOuter)') in m_text
    assert ('#"Expanded dbo_Customers" = Table.ExpandTableColumn(#"Merged Queries", "dbo_Customers", '
            '{"Tier", "Name"}, {"Tier", "Customer Name"})') in m_text
    assert "__r_" not in m_text


def test_pyspark_view_leaves_out_the_positional_union_warning():
    q = m_to_ir(ANTI_APPEND, "q")
    assert any("UNION ALL matches them by position" in w for w in q.warnings)  # true of the SQL view
    assert "by position" in emit_sql.emit(q)
    assert "by position" not in emit_pyspark.emit(q)  # unionByName matches by name, as Table.Combine does


# ------------------------------------------------------------- hand-written
def test_group_by_and_agg():
    code = CONN + """
df = spark.table("dbo.Orders")
df = df.groupBy("Region", F.col("Year")).agg(
    F.sum("Amount").alias("Sales"),
    F.count("*").alias("Rows"),
    F.count(F.lit(1)).alias("Rows2"),
    F.count("CustomerID").alias("With customer"),
    F.countDistinct(F.col("CustomerID")).alias("Customers"),
    F.mean("Amount").alias("Average"),
    F.max(F.col("Amount") * 2).alias("Top2"),
)
"""
    m_text = to_m(code)
    assert 'Table.Group(#"Added Custom", {"Region", "Year"}, {{"Sales", each List.Sum([Amount])' in m_text
    assert '{"Rows", each Table.RowCount(_), Int64.Type}, {"Rows2", each Table.RowCount(_), Int64.Type}' in m_text
    assert '{"With customer", each List.NonNullCount([CustomerID])' in m_text
    assert '{"Customers", each List.NonNullCount(List.Distinct([CustomerID]))' in m_text
    assert '{"Average", each List.Average([Amount])' in m_text
    assert '"__pbt_agg1", each [Amount] * 2' in m_text and 'List.Max([__pbt_agg1])' in m_text


def test_group_by_count_and_whole_table_agg():
    code = CONN + """
by_region = spark.table("dbo.Orders").groupby(["Region"]).count()
totals = spark.table("dbo.Orders").agg(F.sum("Amount").alias("Total"))
also = spark.table("dbo.Orders").groupBy().agg(F.min("Amount").alias("Lowest"))
result = by_region
"""
    q = pyspark_to_ir(code, "q")
    assert [(s.name, type(s.op)) for s in q.steps if not isinstance(s.op, ir.SOURCE_OPS)] == [
        ("By Region", ir.Group), ("Totals", ir.Group), ("Also", ir.Group)]
    by_region, totals, also = (q.step(n).op for n in ("By Region", "Totals", "Also"))
    assert by_region.keys == ["Region"] and [(a.name, a.func) for a in by_region.aggregates] == [("count", "count_star")]
    assert totals.keys == [] and [(a.name, a.func, a.column) for a in totals.aggregates] == [("Total", "sum", "Amount")]
    assert also.keys == [] and [(a.name, a.func) for a in also.aggregates] == [("Lowest", "min")]


@pytest.mark.parametrize("sort", [
    'orderBy("Region", F.desc("Amount"))',
    'orderBy(F.col("Region"), F.col("Amount").desc())',
    'sort(["Region", "Amount"], ascending=[True, False])',
    'orderBy(F.asc("Region"), F.col("Amount").desc_nulls_last())',
    'orderBy(F.col("Region").asc_nulls_first(), df["Amount"].desc())',
])
def test_sort(sort):
    code = CONN + f'df = spark.table("dbo.Orders")\nx = df.{sort}\n'
    assert 'X = Table.Sort(dbo_Orders, {{"Region", Order.Ascending}, {"Amount", Order.Descending}})' in to_m(code)


def test_sort_descending_everything():
    code = CONN + 'x = spark.table("dbo.Orders").orderBy("Region", "Amount", ascending=False)\n'
    assert '{{"Region", Order.Descending}, {"Amount", Order.Descending}}' in to_m(code)


def test_limit_and_distinct():
    code = CONN + """
df = spark.table("dbo.Orders")
df = df.select("Region").distinct().limit(3).dropDuplicates().drop_duplicates(subset=None)
"""
    q = pyspark_to_ir(code, "q")
    assert [(s.name, type(s.op)) for s in q.steps] == [
        ("dbo_Orders", ir.SourceTable), ("Selected Columns", ir.SelectColumns), ("Removed Duplicates", ir.Distinct),
        ("Kept First Rows", ir.Limit), ("Removed Duplicates1", ir.Distinct), ("Removed Duplicates2", ir.Distinct)]
    assert q.step("Kept First Rows").op.count == 3


def test_union_by_name_is_one_append():
    code = CONN + """
a = spark.table("dbo.Orders")
b = spark.table("dbo.Orders2")
all_orders = a.unionByName(b, allowMissingColumns=True).unionByName(spark.table("dbo.Orders3"))
"""
    assert "#\"All Orders\" = Table.Combine({dbo_Orders, dbo_Orders2, dbo_Orders3})" in to_m(code)


def test_join_using_a_key():
    code = CONN + """
orders = spark.table("Orders")
customers = spark.table("Customers")
joined = orders.join(customers, "CustomerID", "left")
also = orders.join(customers, on=["CustomerID"], how="left_outer")
result = joined
"""
    m_text = to_m(code)
    assert ('Table.NestedJoin(Orders, {"CustomerID"}, Customers, {"CustomerID"}, "Customers", JoinKind.LeftOuter)'
            in m_text)
    assert 'Joined = Table.ExpandTableColumn(#"Merged Queries", "Customers", {"Name", "Tier"}, {"Name", "Tier"})' in m_text
    assert rows(code).tuples() == [(1, 10, "North", 5, "Ada", "Gold"), (2, 11, "South", 7, "Bo", "Silver"),
                               (3, 99, "North", 1, None, None), (4, 10, "North", 2, "Ada", "Gold")]


def test_join_on_columns_and_drop_the_right_key():
    code = CONN + """
o = spark.table("Orders")
c = spark.table("Customers")
joined = o.join(c, (o.CustomerID == c["CustomerID"]) & (o.Region == F.col("Tier")), "inner").drop(c.CustomerID)
"""
    m_text = to_m(code)
    assert ('Table.NestedJoin(Orders, {"CustomerID", "Region"}, Customers, {"CustomerID", "Tier"}, "Customers", '
            'JoinKind.Inner)') in m_text
    assert '{"Name", "Tier"}, {"Name", "Tier"})' in m_text  # F.col("Tier") is the right's: only it has one
    assert "Table.RemoveColumns" not in m_text  # the drop is the right-hand key, which the merge never adds


def test_join_to_named_right_hand_columns():
    code = CONN + """
orders = spark.table("dbo.Orders")
customers = spark.table("dbo.Customers")
joined = orders.join(
    F.broadcast(customers.select(F.col("CustomerID").alias("CID"), "Tier", F.col("Name").alias("Customer"))),
    F.col("CustomerID") == F.col("CID"),
    "left",
).drop("CID")
"""
    m_text = to_m(code)
    assert 'Table.NestedJoin(dbo_Orders, {"CustomerID"}, dbo_Customers, {"CustomerID"}' in m_text
    assert '{"Tier", "Name"}, {"Tier", "Customer"})' in m_text
    assert "CID" not in m_text and "Table.SelectColumns" not in m_text


def test_a_drop_that_could_be_on_the_left_is_a_step_of_its_own():
    code = CONN + """
o = spark.table("dbo.Orders")
c = spark.table("dbo.Customers")
joined = o.join(c.select(F.col("CustomerID").alias("CID"), "Tier"), F.col("CustomerID") == F.col("CID")).drop("Tier")
"""
    q = pyspark_to_ir(code, "q")
    # Spark's drop("Tier") would also drop a Tier the left has, and pbt can't see dbo.Orders.
    assert [type(s.op) for s in q.steps[-2:]] == [ir.Join, ir.RemoveColumns]
    assert q.steps[-2].op.columns == [("CustomerID", "CID"), ("Tier", "Tier")]


def test_join_to_a_chain_and_anti_join():
    code = CONN + """
orders = spark.table("Orders")
customers = spark.table("Customers")
no_gold = orders.join(customers.filter(F.col("Tier") == "Gold"), "CustomerID", "leftanti")
"""
    m_text = to_m(code)
    assert '#"Filtered Rows" = Table.SelectRows(Customers, each [Tier] = "Gold")' in m_text
    assert 'JoinKind.LeftAnti' in m_text and '#"No Gold" = Table.RemoveColumns(' in m_text
    assert rows(code).tuples() == [(2, 11, "South", 7), (3, 99, "North", 1)]


@pytest.mark.parametrize("how, kind", [("inner", "Inner"), ("left_outer", "LeftOuter"), ("RIGHT", "RightOuter"),
                                       ("outer", "FullOuter"), ("full_outer", "FullOuter"), ("anti", "LeftAnti")])
def test_join_kinds(how, kind):
    code = CONN + f"""
o = spark.table("Orders")
c = spark.table("Customers").select(F.col("CustomerID").alias("CID"), "Tier")
j = o.join(c, o.CustomerID == F.col("CID"), {how!r}).drop("CID")
"""
    assert f"JoinKind.{kind})" in to_m(code)


def test_right_join_with_two_keys_of_one_name_is_refused():
    # Spark returns both CustomerID columns; a Power Query merge can't, and which one to keep is a choice.
    code = CONN + """
o = spark.table("Orders")
c = spark.table("Customers")
j = o.join(c, o.CustomerID == c.CustomerID, "right")
"""
    with pytest.raises(ir.Unsupported, match=r"line 6: this right join returns two columns called CustomerID, which a Power Query merge can't; "
                                             r"rename the right-hand one"):
        pyspark_to_ir(code, "q", LOOKUP)


# ------------------------------------------------------------------ refused
@pytest.mark.parametrize("body, reason", [
    ('x = o.groupBy("Region")', ".groupBy(…) needs .agg(…) after it"),
    ('x = o.groupBy("Region").agg(F.sum("Amount"))', "name the aggregate with .alias('Name')"),
    ('x = o.groupBy("Region").agg({"Amount": "sum"})', ".agg({…}) names its columns"),
    ('x = o.groupBy("Region").sum("Amount")', ".agg(F.sum('column').alias('Name'))"),
    ('x = o.groupBy("Region").pivot("Year")', "pbt reads .agg(…) and .count() after .groupBy(…)"),
    ('x = o.groupBy(F.upper("Region")).count()', "group by columns"),
    ('x = o.withColumn("All", F.sum("Amount"))', "an aggregate only works inside .agg(...)"),
    ('x = o.orderBy(F.col("Amount").desc_nulls_first())', "Power Query sorts nulls first going up"),
    ('x = o.orderBy(F.col("Amount").asc_nulls_last())', "Power Query sorts nulls first going up"),
    ('x = o.orderBy(F.col("Amount").desc(), ascending=False)', "not both"),
    ('x = o.orderBy("Region", "Amount", ascending=[True])', "one per column"),
    ('x = o.orderBy(F.col("Amount") * 2)', "only columns are supported"),
    ('x = o.limit(n)', ".limit() takes a number of rows"),
    ('x = o.dropDuplicates(["CustomerID"])', "keeps any one row of each group"),
    ('x = o.join(c)', "a cross join"),
    ('x = o.join(c, "CustomerID", "cross")', "a cross join"),
    ('x = o.join(c, o.CustomerID == c.CustomerID, "left_semi")', "a semi join has no Power Query merge"),
    ('x = o.join(c, o.CustomerID == c.CustomerID, "sideways")', "pbt reads inner, left, right"),
    ('x = o.join(c, o.Amount > c.CustomerID)', "matches keys that are equal"),
    ('x = o.join(c, o.CustomerID == o.Region)', "both columns are from the left-hand DataFrame"),
    ('x = o.join(c, F.col("CustomerID") == F.col("CustomerID"))', "is in both DataFrames"),
    ('x = o.join(o, o.CustomerID == o.CustomerID)', "on both sides of the join"),
    ('x = o.crossJoin(c)', ".crossJoin(c) can't be read back"),
])
def test_refused_with_a_reason(body, reason):
    code = CONN + 'o = spark.table("Orders")\nc = spark.table("Customers")\n' + body + "\n"
    with pytest.raises(ir.Unsupported) as exc:
        pyspark_to_ir(code, "q", LOOKUP)
    assert reason in exc.value.reason
    assert exc.value.reason.startswith("line 5")


def test_a_column_pbt_cant_place_names_the_way_out():
    code = CONN + """
o = spark.table("dbo.Orders")
c = spark.table("dbo.Customers")
x = o.join(c, F.col("CustomerID") == F.col("CustID"))
"""
    with pytest.raises(ir.Unsupported, match=r"pbt can't tell which DataFrame F.col\('CustomerID'\) is from; "
                                             r"write left\['CustomerID'\]"):
        pyspark_to_ir(code, "q")


# --------------------------------------------------- SQL: NULLS FIRST / LAST
@pytest.mark.parametrize("order", ["Amount DESC NULLS FIRST", "Amount NULLS LAST", "Amount ASC NULLS LAST"])
def test_sql_sort_with_nulls_power_query_cant_match_is_refused(order):
    # Before, NULLS FIRST / LAST was dropped without a word, and M sorted the nulls the other way.
    sql = f'-- pbt:connection Sql.Database("srv", "db")\nSELECT * FROM dbo.Orders ORDER BY {order}\n'
    with pytest.raises(ir.Unsupported, match="leave out NULLS FIRST / NULLS LAST"):
        sql_to_ir(sql, "q")


@pytest.mark.parametrize("order", ["Amount DESC NULLS LAST", "Amount ASC NULLS FIRST", "Amount NULLS FIRST"])
def test_sql_sort_with_power_querys_own_null_order_is_kept(order):
    sql = f'-- pbt:connection Sql.Database("srv", "db")\nSELECT * FROM dbo.Orders ORDER BY {order}\n'
    q = sql_to_ir(sql, "q")
    assert q.step(q.output).op.keys == [("Amount", "DESC" in order)]
