"""A name the SELECT list gave further up, used again without a join: SELECT OrderID AS ID, ID * 2 AS Twice."""

import pytest
from plan_runner import Table, run
from test_sql_results import TABLES

from pbt.emit import m as emit_m
from pbt.m.to_ir import m_to_ir
from pbt.sql.to_ir import sql_to_ir


def lookup(name):
    return TABLES[name].columns if name in TABLES else None


def compile_(sql, columns=lookup):
    q = sql_to_ir(sql, lookup=columns)
    assert m_to_ir(emit_m.emit(q)).flags == []
    return q


@pytest.mark.parametrize("sql, columns, rows", [
    ("SELECT OrderID AS ID, ID * 2 AS Twice FROM Orders", ["ID", "Twice"], [(1, 2), (2, 4), (3, 6)]),
    ("SELECT UPPER(TRIM(Region)) AS Caps, Caps || '!' AS Loud FROM Orders WHERE OrderID = 2",
     ["Caps", "Loud"], [("SOUTH", "SOUTH!")]),
    ("SELECT TRIM(Region) AS R, UPPER(R) AS Caps, Caps || '!' AS Loud FROM Orders WHERE OrderID = 1",
     ["R", "Caps", "Loud"], [("north", "NORTH", "NORTH!")]),
    ("SELECT *, OrderID * 10 AS Big, Big + 1 AS Next FROM Orders WHERE OrderID = 3",
     ["OrderID", "CustomerID", "Region", "Qty", "Big", "Next"], [(3, 99, "east ", "1", 30, 31)]),
    ("SELECT CustomerID AS C, COUNT(*) AS N FROM Orders GROUP BY C", ["C", "N"], [(10, 1), (11, 1), (99, 1)]),
    # The table's own column wins, as in SQL
    ("SELECT TRIM(Region) AS Region, Region || '!' AS Loud FROM Orders WHERE OrderID = 2",
     ["Region", "Loud"], [("south", "south!")]),
    ("SELECT OrderID AS CustomerID, CustomerID AS OrderID FROM Orders WHERE OrderID = 1",
     ["CustomerID", "OrderID"], [(1, 10)]),
    ("SELECT CustomerID AS Tier, Tier || '' AS T FROM Customers WHERE Tier = 'Gold' AND CustomerID = 10",
     ["Tier", "T"], [(10, "Gold")]),
    ("SELECT CustomerID AS C, COUNT(*) AS N FROM Orders GROUP BY CustomerID", ["C", "N"], [(10, 1), (11, 1), (99, 1)]),
])
def test_results(sql, columns, rows):
    q = compile_(sql)
    t = run(q, TABLES)
    assert t.columns == columns
    assert t.tuples() == rows
    assert q.warnings == []


def test_a_subquery_has_its_own_names():
    q = compile_("SELECT ID * 2 AS Twice FROM (SELECT OrderID AS ID FROM Orders) s")
    assert run(q, TABLES).tuples() == [(2,), (4,), (6,)]


@pytest.mark.parametrize("sql", [
    "SELECT OrderID AS ID, ID * 2 AS Twice FROM dbo.Orders",
    "SELECT OrderID AS ID, ID * 2 AS Twice FROM Orders",  # a query pbt has no columns for
])
def test_warns_when_it_cannot_see_the_table(sql):
    q = sql_to_ir('-- pbt:connection Sql.Database("srv", "db")\n' + sql)
    assert len(q.warnings) == 1
    assert "reads ID from" in q.warnings[0] and "repeat OrderID" in q.warnings[0]
    # Writing the alias says which one is meant.
    assert sql_to_ir(sql.replace("ID * 2", "OrderID * 2")).warnings == []


def test_imported_steps_do_not_warn():
    """Renames that swap two names write the table's columns in the EXCEPT list, so pbt knows they are there."""
    m_text = """let
    Source = Sql.Database("srv", "db"),
    dbo_Orders = Source{[Schema="dbo",Item="Orders"]}[Data],
    #"Renamed Columns" = Table.RenameColumns(dbo_Orders, {{"A", "B"}, {"B", "C"}}),
    #"Grouped Rows" = Table.Group(#"Renamed Columns", {"C"}, {{"X", each List.Sum([B]), type nullable number}, {"Y", each List.Max([X]), type nullable number}})
in
    #"Grouped Rows\""""
    from pbt.emit import sql as emit_sql
    sql = emit_sql.emit(m_to_ir(m_text, "q"))
    q = sql_to_ir(sql)
    assert q.warnings == []
    assert emit_sql.emit(m_to_ir(emit_m.emit(q), "q")) == sql
