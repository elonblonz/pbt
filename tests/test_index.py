"""Index column after a sort: Table.Sort + Table.AddIndexColumn <-> ROW_NUMBER() OVER (ORDER BY …)."""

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
    #"Sorted Rows" = Table.Sort(dbo_Orders,{{"Sales", Order.Descending}, {"OrderID", Order.Ascending}}),
'''


def indexed(add_index: str, after: str = "") -> str:
    """A query that sorts dbo.Orders, then runs ``add_index`` (as the step #"Added Index")."""
    last = '#"Added Index"'
    if after:
        last = '#"Filtered Rows"'
        after = f',\n    #"Filtered Rows" = Table.SelectRows(#"Added Index", each {after})'
    return HEAD + f'    #"Added Index" = {add_index}{after}\nin\n    {last}'


DESKTOP = indexed('Table.AddIndexColumn(#"Sorted Rows", "Rank", 1, 1, Int64.Type)', after="[Rank] <= 3")

ORDERS = Table(["OrderID", "Region", "Sales", "CustomerID"], [
    (1, "North", 50, "C1"),
    (2, "South", 80, "C2"),
    (3, "North", None, "C1"),
    (4, "East", 80, "C3"),
    (5, "South", 20, "C2"),
])
CUSTOMERS = Table(["CustomerID", "Tier"], [("C1", "Gold"), ("C2", "Silver"), ("C3", "Gold")])
MODEL = {"Orders": ORDERS.columns, "Customers": CUSTOMERS.columns}
TABLES = {"dbo.Orders": ORDERS, "Orders": ORDERS, "Customers": CUSTOMERS}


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


def index_steps(q: ir.Query) -> list[ir.AddIndex]:
    return [s.op for s in q.steps if isinstance(s.op, ir.AddIndex)]


def hand(sql: str) -> ir.Query:
    return sql_to_ir(CONN + sql, lookup=MODEL.get)


# ---------------------------------------------------------------- M -> SQL -> M
def test_index_after_a_sort_converts_and_so_do_the_steps_after_it():
    q, sql1, m2, sql3 = roundtrip(DESKTOP)
    assert q.status == "full", q.flags
    assert q.tail is None
    assert index_steps(q) == [ir.AddIndex("Rank", [("Sales", True), ("OrderID", False)], 1, 1, "int")]
    assert "ROW_NUMBER() OVER (ORDER BY Sales DESC, OrderID) AS Rank" in flat(sql1)
    assert "pbt:untyped-index" not in sql1
    assert 'Table.AddIndexColumn(#"Sorted Rows", "Rank", 1, 1, Int64.Type)' in m2
    assert m2.count("Table.Sort(") == 1  # the index reuses the query's own sort
    assert sql1 == sql3
    sqlglot.parse_one(sql_body(sql1), read="databricks")


def test_desktop_query_numbers_rows_in_sort_order():
    q = m_to_ir(DESKTOP, "q")
    out = run(q, TABLES)
    # Sales descending, nulls last; ties broken by OrderID as the sort says.
    assert out.tuples("OrderID", "Rank") == [(2, 1), (4, 2), (1, 3)]


@pytest.mark.parametrize("args, sql, numbers", [
    ("0, 1, Int64.Type", "ROW_NUMBER() OVER (ORDER BY Sales DESC, OrderID) - 1 AS Rank", [0, 1, 2, 3, 4]),
    ("100, 10, Int64.Type", "(ROW_NUMBER() OVER (ORDER BY Sales DESC, OrderID) - 1) * 10 + 100 AS Rank",
     [100, 110, 120, 130, 140]),
    ("5, -1, Int64.Type", "(ROW_NUMBER() OVER (ORDER BY Sales DESC, OrderID) - 1) * -1 + 5 AS Rank",
     [5, 4, 3, 2, 1]),
    ("-1, 1, Int64.Type", "ROW_NUMBER() OVER (ORDER BY Sales DESC, OrderID) - 2 AS Rank", [-1, 0, 1, 2, 3]),
])
def test_start_and_increment_round_trip(args, sql, numbers):
    q, sql1, m2, sql3 = roundtrip(indexed(f'Table.AddIndexColumn(#"Sorted Rows", "Rank", {args})'))
    assert q.status == "full", q.flags
    assert sql in flat(sql1)
    assert f'"Rank", {args})' in m2
    assert sql1 == sql3
    assert run(sql_to_ir(sql1), TABLES).tuples("Rank") == [(n,) for n in numbers]


def test_defaults_are_start_0_and_increment_1():
    q = m_to_ir(indexed('Table.AddIndexColumn(#"Sorted Rows", "Index")'), "q")
    assert index_steps(q) == [ir.AddIndex("Index", [("Sales", True), ("OrderID", False)], 0, 1, None)]
    q = m_to_ir(indexed('Table.AddIndexColumn(#"Sorted Rows", "Index", null, null, Int64.Type)'), "q")
    assert index_steps(q)[0].start == 0 and index_steps(q)[0].increment == 1


def test_an_index_without_a_type_keeps_no_type():
    """Older Desktop versions wrote no type; building it back with Int64.Type would change the model."""
    q, sql1, m2, sql3 = roundtrip(indexed('Table.AddIndexColumn(#"Sorted Rows", "Index", 1, 1)'))
    assert q.status == "full", q.flags
    assert '-- pbt:untyped-index Added Index' in sql1
    assert 'Table.AddIndexColumn(#"Sorted Rows", "Index", 1, 1)' in m2
    assert sql1 == sql3


def test_an_index_of_another_number_type_is_cast():
    q, sql1, m2, sql3 = roundtrip(indexed('Table.AddIndexColumn(#"Sorted Rows", "Index", 1, 1, type number)'))
    assert "CAST(ROW_NUMBER() OVER (ORDER BY Sales DESC, OrderID) AS DOUBLE) AS Index" in flat(sql1)
    assert 'Table.AddIndexColumn(#"Sorted Rows", "Index", 1, 1, type number)' in m2
    assert sql1 == sql3


def test_index_after_a_dropped_buffer_converts():
    m_text = HEAD + '''    Buffered = Table.Buffer(#"Sorted Rows"),
    #"Added Index" = Table.AddIndexColumn(Buffered, "Index", 1, 1, Int64.Type)
in
    #"Added Index"'''
    q, sql1, m2, sql3 = roundtrip(m_text)
    assert q.status == "full", q.flags
    assert index_steps(q)[0].order == [("Sales", True), ("OrderID", False)]
    assert 'Table.AddIndexColumn(#"Sorted Rows", "Index", 1, 1, Int64.Type)' in m2
    assert sql_body(sql1) == sql_body(sql3)  # only the warning about the dropped buffer goes


@pytest.mark.parametrize("m_text, reason", [
    (HEAD.replace('#"Sorted Rows" = Table.Sort(dbo_Orders,{{"Sales", Order.Descending}, {"OrderID", Order.Ascending}})',
                  '#"Sorted Rows" = Table.SelectRows(dbo_Orders, each [Sales] > 0)')
     + '    #"Added Index" = Table.AddIndexColumn(#"Sorted Rows", "Index", 1, 1, Int64.Type)\nin\n    #"Added Index"',
     "sort the rows first"),
    (indexed('Table.AddIndexColumn(#"Sorted Rows", "Index", 1, 1, type text)'), "whole numbers"),
    (indexed('Table.AddIndexColumn(#"Sorted Rows", "Index", Start, 1, Int64.Type)'), "whole number"),
    (indexed('Table.AddIndexColumn(#"Sorted Rows", "Index", 1.5, 1, Int64.Type)'), "whole number"),
    (indexed('Table.AddIndexColumn(#"Sorted Rows", "Index", 1, 0, Int64.Type)'), "same number"),
])
def test_indexes_pbt_cannot_convert_are_flagged(m_text, reason):
    q = m_to_ir(m_text, "q")
    assert q.status == "partial"
    assert q.flags[0].step == "Added Index"
    assert reason in q.flags[0].reason
    assert q.tail is not None and "Table.AddIndexColumn" in q.tail.bindings[0]
    # Partly converted queries still build back to the same M.
    m2 = emit_m.emit(sql_to_ir(emit_sql.emit(q)))
    assert "Table.AddIndexColumn" in m2


def test_pyspark_view_numbers_rows_with_a_window():
    py = emit_pyspark.emit(m_to_ir(indexed('Table.AddIndexColumn(#"Sorted Rows", "Rank", 0, 1, Int64.Type)'), "q"))
    assert "from pyspark.sql import Window, functions as F" in py
    assert ("withColumn('Rank', F.row_number().over(Window.orderBy(F.col('Sales').desc(), "
            "F.col('OrderID').asc())) - 1)") in py
    compile(py, "<pyspark>", "exec")


# ---------------------------------------------------------- hand-written SQL -> M
def test_row_number_on_a_query_in_the_model():
    q = hand("SELECT OrderID, Sales, ROW_NUMBER() OVER (ORDER BY Sales DESC, OrderID) AS Rank FROM Orders")
    m_text = emit_m.emit(q)
    assert 'Table.Sort(Orders, {{"Sales", Order.Descending}, {"OrderID", Order.Ascending}})' in m_text
    assert 'Table.AddIndexColumn(#"Sorted Rows", "Rank", 1, 1, Int64.Type)' in m_text
    assert "Renamed Columns" not in m_text
    out = run(q, TABLES)
    assert out.columns == ["OrderID", "Sales", "Rank"]
    assert sorted(out.tuples("OrderID", "Rank")) == [(1, 3), (2, 1), (3, 5), (4, 2), (5, 4)]


def test_row_number_on_a_table_pbt_cannot_see_uses_a_temporary_name():
    """dbo.Orders may already have a Rank, and adding a second one would fail the refresh."""
    q = hand("SELECT OrderID, ROW_NUMBER() OVER (ORDER BY Sales DESC, OrderID) AS Rank FROM dbo.Orders")
    m_text = emit_m.emit(q)
    assert '"__pbt_Rank", 1, 1, Int64.Type)' in m_text
    assert '{"__pbt_Rank", "Rank"}' in m_text
    with_rank = Table([*ORDERS.columns, "Rank"], [(*r.values(), "old") for r in ORDERS.rows])
    out = run(q, {"dbo.Orders": with_rank})
    assert sorted(out.tuples()) == [(1, 3), (2, 1), (3, 5), (4, 2), (5, 4)]


def test_row_number_next_to_a_star_after_a_filter():
    q = hand("SELECT *, ROW_NUMBER() OVER (ORDER BY Sales) AS n FROM dbo.Orders WHERE Region <> 'East'")
    assert [type(s.op).__name__ for s in q.steps] == ["SourceTable", "Filter", "Sort", "AddIndex"]
    out = run(q, TABLES)
    assert out.columns == [*ORDERS.columns, "n"]
    assert out.tuples("OrderID", "n") == [(3, 1), (5, 2), (1, 3), (2, 4)]  # null sorts first going up


@pytest.mark.parametrize("item, start, increment, typ", [
    ("ROW_NUMBER() OVER (ORDER BY Sales) - 1", 0, 1, "int"),
    ("(ROW_NUMBER() OVER (ORDER BY Sales) - 1) * 10 + 100", 100, 10, "int"),
    ("100 + 10 * (ROW_NUMBER() OVER (ORDER BY Sales) - 1)", 100, 10, "int"),
    ("-ROW_NUMBER() OVER (ORDER BY Sales)", -1, -1, "int"),
    ("CAST(ROW_NUMBER() OVER (ORDER BY Sales) AS BIGINT)", 1, 1, "int"),
    ("CAST(ROW_NUMBER() OVER (ORDER BY Sales) + 1 AS DOUBLE)", 2, 1, "number"),
])
def test_row_number_arithmetic_becomes_start_and_increment(item, start, increment, typ):
    q = hand(f"SELECT *, {item} AS i FROM Orders")
    [index] = index_steps(q)
    assert (index.start, index.increment, index.type) == (start, increment, typ)


def test_hand_written_row_number_is_a_fixpoint():
    q1 = hand("SELECT OrderID, ROW_NUMBER() OVER (ORDER BY Sales DESC) - 1 AS Pos FROM Orders WHERE Sales > 10")
    m1 = emit_m.emit(q1)
    sql2 = emit_sql.emit(m_to_ir(m1, "q", lookup=MODEL.get))
    m2 = emit_m.emit(sql_to_ir(sql2, lookup=MODEL.get))
    assert m1 == m2
    assert run(q1, TABLES).tuples() == run(sql_to_ir(sql2, lookup=MODEL.get), TABLES).tuples()


def test_order_by_a_column_that_is_not_selected_sorts_after_the_index():
    q = hand("SELECT OrderID, ROW_NUMBER() OVER (ORDER BY Sales DESC, OrderID) AS Rank FROM Orders "
             "ORDER BY Region, OrderID")
    out = run(q, TABLES)
    # Numbered by Sales, returned in Region order.
    assert out.tuples() == [(4, 2), (1, 3), (3, 5), (2, 1), (5, 4)]


def test_order_by_the_row_number_itself():
    q = hand("SELECT OrderID, ROW_NUMBER() OVER (ORDER BY Sales) AS n FROM Orders ORDER BY n DESC LIMIT 2")
    assert run(q, TABLES).tuples() == [(4, 5), (2, 4)]


def test_row_number_by_a_joined_column():
    q = hand("SELECT o.OrderID, ROW_NUMBER() OVER (ORDER BY c.Tier, o.OrderID) AS n "
             "FROM Orders o JOIN Customers c ON o.CustomerID = c.CustomerID")
    out = run(q, TABLES)
    assert out.columns == ["OrderID", "n"]
    assert sorted(out.tuples()) == [(1, 1), (2, 4), (3, 2), (4, 3), (5, 5)]


def test_top_n_with_row_number_in_a_subquery():
    q = hand("SELECT OrderID FROM (SELECT *, ROW_NUMBER() OVER (ORDER BY Sales DESC, OrderID) AS rn "
             "FROM Orders) t WHERE rn <= 2")
    assert run(q, TABLES).tuples() == [(2,), (4,)]


def test_two_row_numbers_sort_twice():
    q = hand("SELECT OrderID, ROW_NUMBER() OVER (ORDER BY Sales) AS up, "
             "ROW_NUMBER() OVER (ORDER BY OrderID DESC) AS down FROM Orders")
    assert [type(s.op).__name__ for s in q.steps].count("Sort") == 2
    out = run(q, TABLES)
    assert sorted(out.tuples()) == [(1, 3, 5), (2, 4, 4), (3, 1, 3), (4, 5, 2), (5, 2, 1)]


def test_row_number_replacing_a_column_next_to_star_except():
    q = hand("SELECT * EXCEPT (Sales), ROW_NUMBER() OVER (ORDER BY Sales DESC, OrderID) AS Sales FROM Orders")
    out = run(q, TABLES)
    assert out.columns == ["OrderID", "Region", "CustomerID", "Sales"]
    assert sorted(out.tuples("OrderID", "Sales")) == [(1, 3), (2, 1), (3, 5), (4, 2), (5, 4)]


def test_untyped_index_line_only_applies_to_plain_row_number():
    sql = CONN + ("-- pbt:untyped-index Numbered\n"
                  "WITH Numbered AS (SELECT *, CAST(ROW_NUMBER() OVER (ORDER BY Sales) AS DOUBLE) AS i FROM dbo.Orders)\n"
                  "SELECT * FROM Numbered")
    assert index_steps(sql_to_ir(sql))[0].type == "number"
    assert index_steps(sql_to_ir(sql.replace("CAST(", "").replace(" AS DOUBLE)", "")))[0].type is None


@pytest.mark.parametrize("sql, reason", [
    ("SELECT *, ROW_NUMBER() OVER (PARTITION BY Region ORDER BY Sales) AS n FROM Orders", "PARTITION BY"),
    ("SELECT *, RANK() OVER (ORDER BY Sales) AS n FROM Orders", "only ROW_NUMBER()"),
    ("SELECT *, ROW_NUMBER() OVER () AS n FROM Orders", "without ORDER BY"),
    ("SELECT *, ROW_NUMBER() OVER (ORDER BY Sales * 2) AS n FROM Orders", "earlier CTE"),
    ("SELECT *, ROW_NUMBER() OVER (ORDER BY Sales NULLS LAST) AS n FROM Orders", "nulls first"),
    ("SELECT *, ROW_NUMBER() OVER (ORDER BY Sales DESC NULLS FIRST) AS n FROM Orders", "nulls first"),
    ("SELECT * FROM Orders QUALIFY ROW_NUMBER() OVER (ORDER BY Sales) = 1", "QUALIFY"),
    ("SELECT Region, SUM(Sales) AS s, ROW_NUMBER() OVER (ORDER BY Region) AS n FROM Orders GROUP BY Region",
     "later CTE"),
    ("SELECT *, CAST(ROW_NUMBER() OVER (ORDER BY Sales) AS STRING) AS n FROM Orders", "whole numbers"),
    ("SELECT *, ROW_NUMBER() OVER (ORDER BY Sales) * ROW_NUMBER() OVER (ORDER BY OrderID) AS n FROM Orders",
     "on its own"),
    ("SELECT *, ROW_NUMBER() OVER (ORDER BY Sales) / 2 AS n FROM Orders", "on its own"),
    ("SELECT *, ROW_NUMBER() OVER w AS n FROM Orders WINDOW w AS (ORDER BY Sales)", "WINDOW"),
])
def test_window_functions_pbt_cannot_convert_are_explained(sql, reason):
    with pytest.raises(ir.Unsupported) as exc:
        emit_m.emit(hand(sql))
    assert reason.lower() in exc.value.reason.lower()
