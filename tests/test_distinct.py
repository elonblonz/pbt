"""Remove duplicates on selected columns after a sort:
Table.Sort + Table.Distinct(t, {"a"}) <-> QUALIFY ROW_NUMBER() OVER (PARTITION BY a ORDER BY …) = 1."""

import pytest
import sqlglot

from pbt import ir
from pbt.emit import m as emit_m
from pbt.emit import pyspark as emit_pyspark
from pbt.emit import sql as emit_sql
from pbt.m.to_ir import m_to_ir
from pbt.sql.to_ir import sql_to_ir

from plan_runner import Table, run

CONN = '-- pbt:connection Sql.Database("srv", "db")\n'

HEAD = '''let
    Source = Sql.Database("srv", "db"),
    dbo_Orders = Source{[Schema="dbo",Item="Orders"]}[Data],
    #"Sorted Rows" = Table.Sort(dbo_Orders,{{"OrderDate", Order.Descending}}),
'''


def query(*steps: str) -> str:
    """dbo.Orders sorted by OrderDate (newest first), then ``steps``, returning the last one."""
    last = steps[-1].split(" = ", 1)[0]
    return HEAD + ",\n".join("    " + s for s in steps) + f"\nin\n    {last}"


DESKTOP = query('#"Removed Duplicates" = Table.Distinct(#"Sorted Rows", {"CustomerID"})')

# Stored out of order, so only the sort decides which row of each customer is kept.
ORDERS = Table(["OrderID", "CustomerID", "Region", "OrderDate", "Amount"], [
    (1, "C1", "North", 20260105, 10),
    (2, "C2", "South", 20260301, 20),
    (3, "C1", "North", 20260410, 30),
    (4, "C3", None, 20260202, 40),
    (5, "C2", "North", 20260120, 50),
    (6, None, "South", 20260115, 60),
    (7, None, "South", 20260520, 70),
])
LATEST = [(7, None), (3, "C1"), (2, "C2"), (4, "C3")]  # OrderID, CustomerID: each customer's newest order, newest first
MODEL = {"Orders": ORDERS.columns}
TABLES = {"dbo.Orders": ORDERS, "Orders": ORDERS}

QUALIFY = "QUALIFY ROW_NUMBER() OVER (PARTITION BY CustomerID ORDER BY OrderDate DESC) = 1"


def roundtrip(m_text: str, name: str = "q"):
    q1 = m_to_ir(m_text, name)
    sql1 = emit_sql.emit(q1)
    m2 = emit_m.emit(sql_to_ir(sql1))
    sql3 = emit_sql.emit(m_to_ir(m2, name))
    return q1, sql1, m2, sql3


def sql_body(sql: str) -> str:
    return "\n".join(l for l in sql.splitlines() if not l.startswith("--"))


def flat(text: str) -> str:
    return " ".join(text.split()).replace("( ", "(").replace(" )", ")")


def kinds(q: ir.Query) -> list[str]:
    return [type(s.op).__name__ for s in q.steps]


def distincts(q: ir.Query) -> list[ir.DistinctBy]:
    return [s.op for s in q.steps if isinstance(s.op, ir.DistinctBy)]


def hand(sql: str) -> ir.Query:
    return sql_to_ir(CONN + sql, lookup=MODEL.get)


# ---------------------------------------------------------------- M -> SQL -> M
def test_remove_duplicates_after_a_sort_converts():
    q, sql1, m2, sql3 = roundtrip(DESKTOP)
    assert q.status == "full", q.flags
    assert distincts(q) == [ir.DistinctBy(["CustomerID"], [("OrderDate", True)])]
    assert QUALIFY in flat(sql1)
    assert 'Table.Distinct(Table.Buffer(#"Sorted Rows"), {"CustomerID"})' in m2
    assert m2.count("Table.Sort(") == 1
    assert sql_body(sql1) == sql_body(sql3)
    sqlglot.parse_one(sql_body(sql1), read="databricks")


def test_desktop_query_without_a_buffer_is_warned_about():
    q = m_to_ir(DESKTOP, "q")
    assert any("Table.Buffer" in w and "Removed Duplicates" in w for w in q.warnings)
    # Once pbt has written the buffer back, there's nothing left to warn about.
    _, _, m2, _ = roundtrip(DESKTOP)
    assert m_to_ir(m2, "q").warnings == []


def test_buffered_forms_convert_without_warnings():
    inline = query('#"Removed Duplicates" = Table.Distinct(Table.Buffer(#"Sorted Rows"), {"CustomerID"})')
    step = query('Buffered = Table.Buffer(#"Sorted Rows")',
                 '#"Removed Duplicates" = Table.Distinct(Buffered, {"CustomerID"})')
    for m_text in (inline, step):
        q, sql1, m2, sql3 = roundtrip(m_text)
        assert q.status == "full", q.flags
        assert q.warnings == []  # the buffer isn't dropped: the build writes it back
        assert 'Table.Distinct(Table.Buffer(#"Sorted Rows"), {"CustomerID"})' in m2
        assert sql1 == sql3


def test_desktop_query_keeps_the_first_row_in_sort_order():
    out = run(m_to_ir(DESKTOP, "q"), TABLES)
    assert out.columns == ORDERS.columns
    assert out.tuples("OrderID", "CustomerID") == LATEST
    # The SQL pbt writes builds back to a query that returns the same.
    again = run(sql_to_ir(emit_sql.emit(m_to_ir(DESKTOP, "q"))), TABLES)
    assert again.tuples("OrderID", "CustomerID") == LATEST


def test_two_columns_two_sort_keys_and_a_single_column_name():
    m_text = HEAD.replace('{{"OrderDate", Order.Descending}}',
                          '{{"Amount", Order.Ascending}, {"OrderID", Order.Descending}}') \
        + '    #"Removed Duplicates" = Table.Distinct(#"Sorted Rows", {"CustomerID", "Region"})\nin\n' \
          '    #"Removed Duplicates"'
    q, sql1, m2, sql3 = roundtrip(m_text)
    assert distincts(q) == [ir.DistinctBy(["CustomerID", "Region"], [("Amount", False), ("OrderID", True)])]
    assert ("QUALIFY ROW_NUMBER() OVER (PARTITION BY CustomerID, Region ORDER BY Amount, OrderID DESC) = 1"
            in flat(sql1))
    assert sql_body(sql1) == sql_body(sql3)
    # A single column may be given as text rather than a list.
    single = m_to_ir(query('#"Removed Duplicates" = Table.Distinct(#"Sorted Rows", "CustomerID")'), "q")
    assert distincts(single) == [ir.DistinctBy(["CustomerID"], [("OrderDate", True)])]


def test_fill_and_index_after_remove_duplicates_keep_the_sort():
    m_text = query('#"Removed Duplicates" = Table.Distinct(Table.Buffer(#"Sorted Rows"), {"CustomerID"})',
                   '#"Filled Down" = Table.FillDown(#"Removed Duplicates",{"Region"})')
    q, sql1, m2, sql3 = roundtrip(m_text)
    assert q.status == "full", q.flags
    assert 'Table.FillDown(#"Removed Duplicates", {"Region"})' in m2
    assert m2.count("Table.Sort(") == 1
    assert sql1 == sql3
    # Each customer's newest order, newest first, then Region filled down: order 4's null takes order 2's South.
    out = run(sql_to_ir(sql1), TABLES)
    assert out.tuples("OrderID", "Region") == [(7, "South"), (3, "North"), (2, "South"), (4, "South")]


def test_plain_remove_duplicates_is_unchanged():
    q, sql1, m2, sql3 = roundtrip(query('#"Removed Duplicates" = Table.Distinct(#"Sorted Rows")'))
    assert kinds(q)[-1] == "Distinct"
    assert "SELECT DISTINCT" in sql1
    assert 'Table.Distinct(#"Sorted Rows")' in m2


@pytest.mark.parametrize("m_text, reason", [
    # No sort before it: which row is kept depends on the order rows arrive.
    (HEAD.replace('Table.Sort(dbo_Orders,{{"OrderDate", Order.Descending}})',
                  'Table.SelectRows(dbo_Orders, each [Amount] > 0)')
     + '    #"Removed Duplicates" = Table.Distinct(#"Sorted Rows", {"CustomerID"})\nin\n    #"Removed Duplicates"',
     "sort the rows first"),
    (query('#"Removed Duplicates" = Table.Distinct(dbo_Orders, {"CustomerID"})'), "row order"),
    (query('#"Removed Duplicates" = Table.Distinct(#"Sorted Rows", {"CustomerID", Comparer.OrdinalIgnoreCase})'),
     "comparer"),
    (query('#"Removed Duplicates" = Table.Distinct(#"Sorted Rows", {{"CustomerID", Comparer.OrdinalIgnoreCase}})'),
     "comparer"),
    (query('#"Removed Duplicates" = Table.Distinct(#"Sorted Rows", {})'), "no columns"),
    (query('#"Removed Duplicates" = Table.Distinct(#"Sorted Rows", {"CustomerID", "CustomerID"})'), "twice"),
])
def test_remove_duplicates_pbt_cannot_convert_is_flagged(m_text, reason):
    q = m_to_ir(m_text, "q")
    assert q.status == "partial"
    assert q.flags[0].step == "Removed Duplicates"
    assert reason.lower() in q.flags[0].reason.lower()
    m2 = emit_m.emit(sql_to_ir(emit_sql.emit(q)))
    assert "Table.Distinct(" in m2  # kept as raw M


def test_pyspark_view_numbers_each_group_and_keeps_the_first():
    py = emit_pyspark.emit(m_to_ir(DESKTOP, "q"))
    assert "from pyspark.sql import Window, functions as F" in py
    assert ("removed_duplicates_window = Window.partitionBy('CustomerID').orderBy(F.col('OrderDate').desc())"
            in py)
    assert ("removed_duplicates = sorted_rows.withColumn('__pbt_row', F.row_number().over(removed_duplicates_window))"
            ".where(F.col('__pbt_row') == 1).drop('__pbt_row')") in py
    compile(py, "<pyspark>", "exec")


# ---------------------------------------------------------- hand-written SQL -> M
@pytest.mark.parametrize("condition", [
    "ROW_NUMBER() OVER (PARTITION BY CustomerID ORDER BY OrderDate DESC) = 1",
    "1 = ROW_NUMBER() OVER (PARTITION BY CustomerID ORDER BY OrderDate DESC)",
    "ROW_NUMBER() OVER (PARTITION BY CustomerID ORDER BY OrderDate DESC) <= 1",
    "(ROW_NUMBER() OVER (PARTITION BY CustomerID ORDER BY OrderDate DESC NULLS LAST) = 1)",
])
def test_ways_to_write_keep_the_first_row(condition):
    q = hand(f"SELECT * FROM dbo.Orders QUALIFY {condition}")
    assert kinds(q) == ["SourceTable", "Sort", "DistinctBy"]
    assert distincts(q) == [ir.DistinctBy(["CustomerID"], [("OrderDate", True)])]
    assert run(q, TABLES).tuples("OrderID", "CustomerID") == LATEST


def test_qualify_with_a_column_list_and_where():
    """WHERE goes first, then QUALIFY, then the SELECT list, as in Spark; the ORDER BY column needn't be selected."""
    q = hand(f"SELECT OrderID, CustomerID FROM Orders WHERE Amount < 70 {QUALIFY}")
    assert kinds(q) == ["SourceQuery", "Filter", "Sort", "DistinctBy", "SelectColumns"]
    m_text = emit_m.emit(q)
    assert 'Table.Distinct(Table.Buffer(#"Sorted Rows"), {"CustomerID"})' in m_text
    assert run(q, TABLES).tuples() == [(3, "C1"), (2, "C2"), (4, "C3"), (6, None)]


def test_qualify_on_a_joined_column():
    sql = ("SELECT o.OrderID, c.Segment FROM Orders o JOIN Customers c ON o.CustomerID = c.CustomerID "
           "QUALIFY ROW_NUMBER() OVER (PARTITION BY c.Segment ORDER BY o.Amount DESC) = 1")
    customers = Table(["CustomerID", "Segment"], [("C1", "Retail"), ("C2", "Retail"), ("C3", "Trade")])
    q = sql_to_ir(CONN + sql, lookup={**MODEL, "Customers": customers.columns}.get)
    assert "DistinctBy" in kinds(q)
    out = run(q, {"Orders": ORDERS, "Customers": customers})
    assert sorted(out.tuples()) == [(4, "Trade"), (5, "Retail")]


def test_qualify_after_a_sort_cte_reuses_the_sort():
    q = hand("WITH s AS (SELECT * FROM Orders ORDER BY OrderDate DESC) "
             f"SELECT * FROM s {QUALIFY}")
    assert kinds(q).count("Sort") == 1


def test_order_by_and_distinct_come_after_qualify():
    q = hand(f"SELECT DISTINCT Region FROM Orders {QUALIFY} ORDER BY Region")
    assert kinds(q) == ["SourceQuery", "Sort", "DistinctBy", "SelectColumns", "Distinct", "Sort"]
    assert run(q, TABLES).tuples() == [(None,), ("North",), ("South",)]


def test_hand_written_qualify_is_a_fixpoint():
    q1 = hand(f"SELECT OrderID, CustomerID, Amount FROM Orders WHERE Amount > 10 {QUALIFY}")
    m1 = emit_m.emit(q1)
    sql2 = emit_sql.emit(m_to_ir(m1, "q", lookup=MODEL.get))
    assert QUALIFY in flat(sql2)
    m2 = emit_m.emit(sql_to_ir(sql2, lookup=MODEL.get))
    assert m1 == m2
    assert run(q1, TABLES).tuples() == run(sql_to_ir(sql2, lookup=MODEL.get), TABLES).tuples()


@pytest.mark.parametrize("sql, reason", [
    ("SELECT * FROM Orders QUALIFY ROW_NUMBER() OVER (PARTITION BY CustomerID ORDER BY OrderDate) = 2",
     "Remove Duplicates"),
    ("SELECT * FROM Orders QUALIFY ROW_NUMBER() OVER (PARTITION BY CustomerID ORDER BY OrderDate) < 3",
     "Remove Duplicates"),
    ("SELECT * FROM Orders QUALIFY RANK() OVER (PARTITION BY CustomerID ORDER BY OrderDate) = 1",
     "Remove Duplicates"),
    ("SELECT * FROM Orders QUALIFY Amount > 10", "Remove Duplicates"),
    ("SELECT * FROM Orders QUALIFY ROW_NUMBER() OVER (ORDER BY OrderDate) = 1", "LIMIT 1"),
    ("SELECT * FROM Orders QUALIFY ROW_NUMBER() OVER (PARTITION BY CustomerID) = 1", "without ORDER BY"),
    ("SELECT * FROM Orders QUALIFY ROW_NUMBER() OVER (PARTITION BY UPPER(CustomerID) ORDER BY OrderDate) = 1",
     "earlier CTE"),
    ("SELECT * FROM Orders QUALIFY ROW_NUMBER() OVER (PARTITION BY CustomerID ORDER BY Amount * 2) = 1",
     "earlier CTE"),
    ("SELECT * FROM Orders QUALIFY ROW_NUMBER() OVER (PARTITION BY CustomerID ORDER BY OrderDate NULLS LAST) = 1",
     "nulls first"),
    ("SELECT CustomerID, MAX(Amount) AS m FROM Orders GROUP BY CustomerID "
     "QUALIFY ROW_NUMBER() OVER (PARTITION BY CustomerID ORDER BY m) = 1", "GROUP BY"),
    ("SELECT *, ROW_NUMBER() OVER (ORDER BY Amount) AS n FROM Orders "
     f"{QUALIFY}", "CTE of its own"),
    ("SELECT OrderID, UPPER(Region) AS CustomerID FROM Orders "
     "QUALIFY ROW_NUMBER() OVER (PARTITION BY CustomerID ORDER BY OrderDate) = 1", "SELECT list"),
    # Numbering within groups in the SELECT list still has no Power Query step; the hint points at QUALIFY.
    ("SELECT *, ROW_NUMBER() OVER (PARTITION BY CustomerID ORDER BY OrderDate) AS n FROM Orders", "QUALIFY"),
])
def test_qualify_pbt_cannot_convert_is_explained(sql, reason):
    with pytest.raises(ir.Unsupported) as exc:
        emit_m.emit(hand(sql))
    assert reason.lower() in exc.value.reason.lower()


def test_m_emitter_refuses_remove_duplicates_without_its_sort():
    q = ir.Query(steps=[ir.Step("Orders", ir.SourceQuery("Orders")),
                        ir.Step("Removed Duplicates", ir.DistinctBy(["CustomerID"], [("OrderDate", True)]), "Orders")],
                 output="Removed Duplicates")
    with pytest.raises(ValueError):
        emit_m.emit(q)


def test_qualify_on_a_joined_column_only_qualify_reads():
    """Segment (no alias) is found in Customers, expanded under a temporary name next to dbo.Orders, and dropped."""
    sql = ("SELECT o.OrderID FROM dbo.Orders o JOIN Customers c ON o.CustomerID = c.CustomerID "
           "QUALIFY ROW_NUMBER() OVER (PARTITION BY Segment ORDER BY o.Amount DESC) = 1")
    customers = Table(["CustomerID", "Segment"], [("C1", "Retail"), ("C2", "Retail"), ("C3", "Trade")])
    q = sql_to_ir(CONN + sql, lookup={"Customers": customers.columns}.get)
    assert 'Table.Distinct(Table.Buffer(#"Sorted Rows"), {"c.Segment"})' in emit_m.emit(q)
    out = run(q, {"dbo.Orders": ORDERS, "Customers": customers})
    assert out.columns == ["OrderID"]
    assert out.tuples() == [(5,), (4,)]
