"""Fill down / up after a sort: Table.Sort + Table.FillDown <-> LAST_VALUE(c) IGNORE NULLS OVER (ORDER BY …)."""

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
    dbo_Budget = Source{[Schema="dbo",Item="Budget"]}[Data],
    #"Sorted Rows" = Table.Sort(dbo_Budget,{{"LineNo", Order.Ascending}}),
'''


def query(*steps: str) -> str:
    """dbo.Budget sorted by LineNo, then ``steps`` (``name = expr`` texts), returning the last one."""
    last = steps[-1].split(" = ", 1)[0]
    return HEAD + ",\n".join("    " + s for s in steps) + f"\nin\n    {last}"


DESKTOP = query('#"Filled Down" = Table.FillDown(#"Sorted Rows",{"Dept", "Region"})',
                '#"Filled Up" = Table.FillUp(#"Filled Down",{"Owner"})')

# Stored out of order, so only the sort decides which value fills which row.
BUDGET = Table(["LineNo", "Dept", "Region", "Owner", "Amount"], [
    (3, None, "South", None, 30),
    (1, "Sales", "North", None, 10),
    (5, None, None, None, 50),
    (2, None, None, "Ann", 20),
    (4, "Ops", None, "Bo", 40),
])
FILLED = [  # LineNo, Dept, Region, Owner
    (1, "Sales", "North", "Ann"),
    (2, "Sales", "North", "Ann"),
    (3, "Sales", "South", "Bo"),
    (4, "Ops", "South", "Bo"),
    (5, "Ops", "South", None),  # nothing below to fill up from
]
MODEL = {"Budget": BUDGET.columns}
TABLES = {"dbo.Budget": BUDGET, "Budget": BUDGET}

DOWN = "ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW"
UP = "ROWS BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING"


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


def fills(q: ir.Query) -> list[ir.FillDown]:
    return [s.op for s in q.steps if isinstance(s.op, ir.FillDown)]


def kinds(q: ir.Query) -> list[str]:
    return [type(s.op).__name__ for s in q.steps]


def hand(sql: str) -> ir.Query:
    return sql_to_ir(CONN + sql, lookup=MODEL.get)


# ---------------------------------------------------------------- M -> SQL -> M
def test_fill_down_and_up_after_a_sort_convert():
    q, sql1, m2, sql3 = roundtrip(DESKTOP)
    assert q.status == "full", q.flags
    assert fills(q) == [ir.FillDown(["Dept", "Region"], [("LineNo", False)]),
                        ir.FillDown(["Owner"], [("LineNo", False)], up=True)]
    assert f"LAST_VALUE(Dept) IGNORE NULLS OVER (ORDER BY LineNo {DOWN}) AS Dept" in flat(sql1)
    assert f"LAST_VALUE(Region) IGNORE NULLS OVER (ORDER BY LineNo {DOWN}) AS Region" in flat(sql1)
    assert f"FIRST_VALUE(Owner) IGNORE NULLS OVER (ORDER BY LineNo {UP}) AS Owner" in flat(sql1)
    assert 'Table.FillDown(#"Sorted Rows", {"Dept", "Region"})' in m2
    assert 'Table.FillUp(#"Filled Down", {"Owner"})' in m2
    assert m2.count("Table.Sort(") == 1  # both fills reuse the query's own sort
    assert sql1 == sql3
    sqlglot.parse_one(sql_body(sql1), read="databricks")


def test_desktop_query_fills_in_sort_order():
    out = run(m_to_ir(DESKTOP, "q"), TABLES)
    assert out.tuples("LineNo", "Dept", "Region", "Owner") == FILLED
    # The SQL pbt writes builds back to a query that returns the same.
    again = run(sql_to_ir(emit_sql.emit(m_to_ir(DESKTOP, "q"))), TABLES)
    assert again.tuples("LineNo", "Dept", "Region", "Owner") == FILLED


def test_fill_after_a_descending_sort_on_two_columns():
    m_text = HEAD.replace('{{"LineNo", Order.Ascending}}', '{{"Region", Order.Descending}, {"LineNo", Order.Ascending}}') \
        + '    #"Filled Down" = Table.FillDown(#"Sorted Rows",{"Owner"})\nin\n    #"Filled Down"'
    q, sql1, m2, sql3 = roundtrip(m_text)
    assert fills(q)[0].order == [("Region", True), ("LineNo", False)]
    assert f"OVER (ORDER BY Region DESC, LineNo {DOWN})" in flat(sql1)
    assert sql1 == sql3


def test_fill_after_a_dropped_buffer_converts():
    q, sql1, m2, sql3 = roundtrip(query('Buffered = Table.Buffer(#"Sorted Rows")',
                                        '#"Filled Down" = Table.FillDown(Buffered,{"Dept"})'))
    assert q.status == "full", q.flags
    assert 'Table.FillDown(#"Sorted Rows", {"Dept"})' in m2
    assert sql_body(sql1) == sql_body(sql3)  # only the warning about the dropped buffer goes


def test_fill_after_an_index_column_keeps_the_sort():
    q, sql1, m2, sql3 = roundtrip(query('#"Added Index" = Table.AddIndexColumn(#"Sorted Rows", "Index", 1, 1, Int64.Type)',
                                        '#"Filled Down" = Table.FillDown(#"Added Index",{"Dept"})'))
    assert q.status == "full", q.flags
    assert 'Table.FillDown(#"Added Index", {"Dept"})' in m2
    assert m2.count("Table.Sort(") == 1
    assert sql1 == sql3


def test_filling_a_sort_column_is_fine_in_its_own_step():
    """Sorting by Region and then filling Region down: the sort comes first, in both languages."""
    m_text = HEAD.replace('{{"LineNo", Order.Ascending}}', '{{"Region", Order.Ascending}}') \
        + '    #"Filled Down" = Table.FillDown(#"Sorted Rows",{"Region"})\nin\n    #"Filled Down"'
    q, sql1, m2, sql3 = roundtrip(m_text)
    assert q.status == "full", q.flags
    assert sql1 == sql3


@pytest.mark.parametrize("m_text, step, reason", [
    (HEAD.replace('Table.Sort(dbo_Budget,{{"LineNo", Order.Ascending}})', 'Table.SelectRows(dbo_Budget, each [Amount] > 0)')
     + '    #"Filled Down" = Table.FillDown(#"Sorted Rows",{"Dept"})\nin\n    #"Filled Down"', "Filled Down", "sort the rows first"),
    (query('#"Filled Up" = Table.FillUp(dbo_Budget,{"Dept"})'), "Filled Up", "FIRST_VALUE"),
    (query('#"Filled Down" = Table.FillDown(#"Sorted Rows",{})'), "Filled Down", "no columns"),
    (query('#"Filled Down" = Table.FillDown(#"Sorted Rows",{"Dept", "Dept"})'), "Filled Down", "twice"),
    # The second fill would sort by the Region the first one filled; SQL's ORDER BY Region sees the filled values.
    (HEAD.replace('{{"LineNo", Order.Ascending}}', '{{"Region", Order.Ascending}}')
     + '    #"Filled Down" = Table.FillDown(#"Sorted Rows",{"Region"}),\n'
     + '    #"Filled Up" = Table.FillUp(#"Filled Down",{"Owner"})\nin\n    #"Filled Up"', "Filled Up", "sort the rows first"),
])
def test_fills_pbt_cannot_convert_are_flagged(m_text, step, reason):
    q = m_to_ir(m_text, "q")
    assert q.status == "partial"
    assert q.flags[0].step == step
    assert reason in q.flags[0].reason
    # Partly converted queries still build back to the same M.
    m2 = emit_m.emit(sql_to_ir(emit_sql.emit(q)))
    assert "Table.Fill" in m2


def test_pyspark_view_fills_over_a_window():
    py = emit_pyspark.emit(m_to_ir(DESKTOP, "q"))
    assert "from pyspark.sql import Window, functions as F" in py
    assert ("filled_down_window = Window.orderBy(F.col('LineNo').asc())"
            ".rowsBetween(Window.unboundedPreceding, Window.currentRow)") in py
    assert ("filled_down = sorted_rows.withColumns({'Dept': F.last('Dept', ignorenulls=True).over(filled_down_window), "
            "'Region': F.last('Region', ignorenulls=True).over(filled_down_window)})") in py
    assert ".rowsBetween(Window.currentRow, Window.unboundedFollowing)" in py
    assert "F.first('Owner', ignorenulls=True)" in py
    compile(py, "<pyspark>", "exec")


# ---------------------------------------------------------- hand-written SQL -> M
@pytest.mark.parametrize("item", [
    f"LAST_VALUE(Dept) IGNORE NULLS OVER (ORDER BY LineNo {DOWN}) AS Dept",
    f"LAST_VALUE(Dept, true) OVER (ORDER BY LineNo {DOWN}) AS Dept",
    "LAST_VALUE(Dept, TRUE) OVER (ORDER BY LineNo ROWS UNBOUNDED PRECEDING) AS Dept",
    f"LAST(Dept) IGNORE NULLS OVER (ORDER BY LineNo {DOWN}) AS Dept",
])
def test_ways_to_write_fill_down(item):
    q = hand(f"SELECT LineNo, {item} FROM dbo.Budget")
    assert kinds(q) == ["SourceTable", "Sort", "FillDown", "SelectColumns"]
    assert fills(q) == [ir.FillDown(["Dept"], [("LineNo", False)])]
    assert run(q, TABLES).tuples() == [(n, d) for n, d, _, _ in FILLED]


def test_fill_up_next_to_star_except():
    q = hand(f"SELECT * EXCEPT (Owner), FIRST_VALUE(Owner, true) OVER (ORDER BY LineNo {UP}) AS Owner FROM Budget")
    assert kinds(q) == ["SourceQuery", "Sort", "FillDown"]
    m_text = emit_m.emit(q)
    assert 'Table.FillUp(#"Sorted Rows", {"Owner"})' in m_text
    out = run(q, TABLES)
    assert out.columns == BUDGET.columns  # filled in place
    assert out.tuples("LineNo", "Owner") == [(n, o) for n, _, _, o in FILLED]


def test_fills_with_one_order_share_a_step_and_others_sort_again():
    q = hand(f"SELECT LineNo, LAST_VALUE(Dept) IGNORE NULLS OVER (ORDER BY LineNo {DOWN}) AS Dept, "
             f"LAST_VALUE(Region) IGNORE NULLS OVER (ORDER BY LineNo {DOWN}) AS Region, "
             f"FIRST_VALUE(Owner) IGNORE NULLS OVER (ORDER BY LineNo DESC {UP}) AS Owner FROM Budget")
    assert fills(q) == [ir.FillDown(["Dept", "Region"], [("LineNo", False)]),
                        ir.FillDown(["Owner"], [("LineNo", True)], up=True)]
    assert kinds(q).count("Sort") == 2
    out = run(q, TABLES)
    # Filling up in descending order takes the value from the row with the next lower LineNo.
    assert sorted(out.tuples()) == [(1, "Sales", "North", None), (2, "Sales", "North", "Ann"),
                                    (3, "Sales", "South", "Ann"), (4, "Ops", "South", "Bo"),
                                    (5, "Ops", "South", "Bo")]


def test_fill_and_row_number_in_one_select_both_see_the_rows_as_they_came():
    q = hand(f"SELECT LineNo, ROW_NUMBER() OVER (ORDER BY Region, LineNo) AS n, "
             f"LAST_VALUE(Region) IGNORE NULLS OVER (ORDER BY LineNo {DOWN}) AS Region FROM Budget")
    assert kinds(q) == ["SourceQuery", "Sort", "AddIndex", "Sort", "FillDown", "SelectColumns"]
    out = run(q, TABLES)
    # Numbered by the Region as stored (nulls first), filled by LineNo.
    assert sorted(out.tuples()) == [(1, 4, "North"), (2, 1, "North"), (3, 5, "South"),
                                    (4, 2, "South"), (5, 3, "South")]


def test_order_by_a_column_that_is_not_selected_sorts_after_the_fill():
    q = hand(f"SELECT Dept FROM (SELECT LineNo, LAST_VALUE(Dept) IGNORE NULLS OVER (ORDER BY LineNo {DOWN}) AS Dept "
             "FROM Budget) t")
    assert run(q, TABLES).tuples() == [("Sales",), ("Sales",), ("Sales",), ("Ops",), ("Ops",)]
    q = hand(f"SELECT LineNo, LAST_VALUE(Dept) IGNORE NULLS OVER (ORDER BY LineNo {DOWN}) AS Dept FROM Budget "
             "ORDER BY Amount DESC")
    assert run(q, TABLES).tuples() == [(5, "Ops"), (4, "Ops"), (3, "Sales"), (2, "Sales"), (1, "Sales")]


def test_where_filters_before_the_fill():
    q = hand(f"SELECT LineNo, LAST_VALUE(Dept) IGNORE NULLS OVER (ORDER BY LineNo {DOWN}) AS Dept "
             "FROM Budget WHERE LineNo <> 1")
    assert kinds(q)[:3] == ["SourceQuery", "Filter", "Sort"]
    assert run(q, TABLES).tuples() == [(2, None), (3, None), (4, "Ops"), (5, "Ops")]


def test_fill_a_joined_column_on_a_table_pbt_cannot_see():
    """c.Region is expanded under a temporary name (dbo.Budget may have a Region), filled, then renamed."""
    sql = (f"SELECT b.LineNo, LAST_VALUE(c.Region) IGNORE NULLS OVER (ORDER BY b.LineNo {DOWN}) AS Region "
           "FROM dbo.Budget b LEFT JOIN Regions c ON b.Dept = c.Dept")
    q = sql_to_ir(CONN + sql, lookup={"Regions": ["Dept", "Region"]}.get)
    regions = Table(["Dept", "Region"], [("Sales", "West"), ("Ops", None)])
    out = run(q, {"dbo.Budget": BUDGET, "Regions": regions})
    assert out.columns == ["LineNo", "Region"]
    assert out.tuples() == [(1, "West"), (2, "West"), (3, "West"), (4, "West"), (5, "West")]


def test_hand_written_fill_is_a_fixpoint():
    q1 = hand(f"SELECT LineNo, Amount, LAST_VALUE(Dept, true) OVER (ORDER BY LineNo {DOWN}) AS Dept "
              "FROM Budget WHERE Amount > 10")
    m1 = emit_m.emit(q1)
    sql2 = emit_sql.emit(m_to_ir(m1, "q", lookup=MODEL.get))
    m2 = emit_m.emit(sql_to_ir(sql2, lookup=MODEL.get))
    assert m1 == m2
    assert run(q1, TABLES).tuples() == run(sql_to_ir(sql2, lookup=MODEL.get), TABLES).tuples()


@pytest.mark.parametrize("sql, reason", [
    (f"SELECT LineNo, LAST_VALUE(Dept) OVER (ORDER BY LineNo {DOWN}) AS Dept FROM Budget", "IGNORE NULLS"),
    (f"SELECT LineNo, LAST_VALUE(Dept) RESPECT NULLS OVER (ORDER BY LineNo {DOWN}) AS Dept FROM Budget",
     "IGNORE NULLS"),
    ("SELECT LineNo, LAST_VALUE(Dept) IGNORE NULLS OVER (ORDER BY LineNo) AS Dept FROM Budget", DOWN),
    ("SELECT LineNo, LAST_VALUE(Dept) IGNORE NULLS OVER (ORDER BY LineNo RANGE BETWEEN UNBOUNDED PRECEDING "
     "AND CURRENT ROW) AS Dept FROM Budget", DOWN),
    (f"SELECT LineNo, FIRST_VALUE(Dept) IGNORE NULLS OVER (ORDER BY LineNo {DOWN}) AS Dept FROM Budget", UP),
    ("SELECT LineNo, LAST_VALUE(Dept) IGNORE NULLS OVER (ORDER BY LineNo ROWS BETWEEN 1 PRECEDING "
     "AND CURRENT ROW) AS Dept FROM Budget", DOWN),
    (f"SELECT LineNo, LAST_VALUE(Dept) IGNORE NULLS OVER (PARTITION BY Region ORDER BY LineNo {DOWN}) AS Dept "
     "FROM Budget", "PARTITION BY"),
    (f"SELECT LineNo, LAST_VALUE(Dept) IGNORE NULLS OVER ({DOWN}) AS Dept FROM Budget", "without ORDER BY"),
    (f"SELECT LineNo, LAST_VALUE(Dept) IGNORE NULLS OVER (ORDER BY LineNo NULLS LAST {DOWN}) AS Dept FROM Budget",
     "nulls first"),
    (f"SELECT LineNo, LAST_VALUE(UPPER(Dept)) IGNORE NULLS OVER (ORDER BY LineNo {DOWN}) AS Dept FROM Budget",
     "earlier CTE"),
    (f"SELECT LineNo, LAST_VALUE(Dept) IGNORE NULLS OVER (ORDER BY LineNo {DOWN}) AS Team FROM Budget", "in place"),
    (f"SELECT LineNo, Dept AS Raw, LAST_VALUE(Dept) IGNORE NULLS OVER (ORDER BY LineNo {DOWN}) AS Dept FROM Budget",
     "before it's filled"),
    (f"SELECT *, LAST_VALUE(Dept) IGNORE NULLS OVER (ORDER BY LineNo {DOWN}) AS Dept FROM dbo.Budget", "EXCEPT"),
    (f"SELECT LineNo, COALESCE(LAST_VALUE(Dept) IGNORE NULLS OVER (ORDER BY LineNo {DOWN}), 'none') AS Dept "
     "FROM Budget", "on its own"),
    (f"SELECT LineNo, LAST_VALUE(Region) IGNORE NULLS OVER (ORDER BY LineNo {DOWN}) AS Region, "
     f"LAST_VALUE(Dept) IGNORE NULLS OVER (ORDER BY Region, LineNo {DOWN}) AS Dept FROM Budget", "later CTE"),
    (f"SELECT Dept, SUM(Amount) AS s, LAST_VALUE(Region) IGNORE NULLS OVER (ORDER BY Dept {DOWN}) AS Region "
     "FROM Budget GROUP BY Dept, Region", "later CTE"),
    (f"SELECT * FROM Budget WHERE LAST_VALUE(Dept) IGNORE NULLS OVER (ORDER BY LineNo {DOWN}) = 'Ops'",
     "SELECT list"),
    (f"SELECT LineNo, NTH_VALUE(Dept, 2) OVER (ORDER BY LineNo {DOWN}) AS Dept FROM Budget", "FIRST_VALUE"),
])
def test_fills_pbt_cannot_convert_are_explained(sql, reason):
    with pytest.raises(ir.Unsupported) as exc:
        emit_m.emit(hand(sql))
    assert reason.lower() in exc.value.reason.lower()


def test_grouping_still_works_next_to_window_aggregates_elsewhere():
    """LAST_VALUE is an aggregate function to sqlglot; a plain GROUP BY query must still group."""
    q = hand("SELECT Dept, SUM(Amount) AS Total FROM Budget GROUP BY Dept")
    assert "Group" in kinds(q)


def test_filling_a_joined_column_next_to_a_star_is_explained():
    sql = (f"SELECT b.*, LAST_VALUE(c.Region) IGNORE NULLS OVER (ORDER BY b.LineNo {DOWN}) AS Region "
           "FROM dbo.Budget b JOIN Regions c ON b.Dept = c.Dept")
    with pytest.raises(ir.Unsupported) as exc:
        sql_to_ir(CONN + sql, lookup={"Regions": ["Dept", "Region"]}.get)
    assert "later CTE" in exc.value.reason
