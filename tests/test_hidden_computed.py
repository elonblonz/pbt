"""A computed column named like one the table may already have, when pbt can't see its columns.

``SELECT UPPER(CName) AS Name FROM dbo.Orders`` is fine in SQL even if dbo.Orders
has a Name of its own. Adding a second Name in Power Query fails the refresh, so
pbt adds it under a temporary name and renames it once the table's other
columns are gone. When pbt can see the columns, the M stays as it was.
"""

import pytest
from plan_runner import Table, run
from test_hidden_clashes import CONN, FROM, HIDDEN
from test_roundtrip import roundtrip
from test_star_joins import TABLES, compile_

from pbt import ir
from pbt.emit import m as emit_m

ORDERS = HIDDEN["dbo.Orders"]  # OrderID, CustomerID, ProductID, Name, Tier, CName


@pytest.mark.parametrize("sql, columns, rows", [
    # The name is one dbo.Orders has, but the SQL doesn't mention
    ("SELECT OrderID, UPPER(CName) AS Name FROM dbo.Orders", ["OrderID", "Name"],
     [(1, "X"), (2, "Y"), (3, "Z")]),
    ("SELECT UPPER(CName) AS Name, OrderID FROM dbo.Orders WHERE OrderID < 3", ["Name", "OrderID"],
     [("X", 1), ("Y", 2)]),
    ("SELECT OrderID, CASE WHEN OrderID = 1 THEN 'new' ELSE 'old' END AS Tier FROM dbo.Orders",
     ["OrderID", "Tier"], [(1, "new"), (2, "old"), (3, "old")]),
    ("SELECT OrderID, CAST(CustomerID AS STRING) AS Name FROM dbo.Orders WHERE OrderID = 1",
     ["OrderID", "Name"], [(1, "10")]),
    # A name it doesn't have works the same way
    ("SELECT OrderID, OrderID * 10 AS Big FROM dbo.Orders WHERE OrderID = 2", ["OrderID", "Big"], [(2, 20)]),
    # ORDER BY the computed column, and by one the SELECT list leaves out
    ("SELECT OrderID, UPPER(CName) AS Name FROM dbo.Orders ORDER BY Name DESC", ["OrderID", "Name"],
     [(3, "Z"), (2, "Y"), (1, "X")]),
    ("SELECT UPPER(CName) AS Name FROM dbo.Orders ORDER BY OrderID DESC", ["Name"], [("Z",), ("Y",), ("X",)]),
    ("SELECT DISTINCT UPPER(Tier) AS Name FROM dbo.Orders", ["Name"], [("OLD",)]),
    # With a join: the left is still a table pbt can't see into
    ("SELECT o.OrderID, UPPER(c.Name) AS Tier " + FROM, ["OrderID", "Tier"], [(1, "ADA"), (2, "BO")]),
    ("SELECT o.OrderID, c.Name || '/' || c.Tier AS Name " + FROM, ["OrderID", "Name"],
     [(1, "Ada/Gold"), (2, "Bo/Silver")]),
])
def test_refreshes_when_the_table_has_the_same_name(sql, columns, rows):
    q = compile_(CONN + sql)
    t = run(q, HIDDEN)
    assert t.columns == columns
    assert t.tuples(*columns) == rows
    assert q.warnings == []


def test_m_adds_the_temporary_name_and_renames_it():
    m_text = emit_m.emit(compile_(CONN + "SELECT OrderID, UPPER(CName) AS Name FROM dbo.Orders"))
    assert '#"Added Name" = Table.AddColumn(dbo_Orders, "__pbt_Name", each Text.Upper([CName])' in m_text
    assert 'Table.SelectColumns(#"Added Name", {"OrderID", "__pbt_Name"})' in m_text
    assert '{{"__pbt_Name", "Name"}}' in m_text


def test_no_temporary_name_when_pbt_can_see_the_table():
    """Orders is a query in the model with known columns, so there's no Name to clash with."""
    m_text = emit_m.emit(compile_("SELECT OrderID, UPPER(Region) AS Name FROM Orders"))
    assert 'Table.AddColumn(Orders, "Name", each Text.Upper([Region])' in m_text
    assert "Table.RenameColumns" not in m_text


def test_no_temporary_name_for_a_column_the_table_has_lost():
    sql = CONN + ("WITH t AS (SELECT * EXCEPT (Name) FROM dbo.Orders) "
                  "SELECT OrderID, UPPER(CName) AS Name FROM t")
    q = compile_(sql)
    assert [s.op.name for s in q.steps if isinstance(s.op, ir.AddColumn)] == ["Name"]
    assert run(q, HIDDEN).tuples() == [(1, "X"), (2, "Y"), (3, "Z")]


def test_no_temporary_name_after_a_cte_that_lists_its_columns():
    sql = CONN + ("WITH t AS (SELECT OrderID, CName FROM dbo.Orders) "
                  "SELECT OrderID, UPPER(CName) AS Name FROM t")
    q = compile_(sql)
    assert [s.op.name for s in q.steps if isinstance(s.op, ir.AddColumn)] == ["Name"]
    assert run(q, HIDDEN).tuples() == [(1, "X"), (2, "Y"), (3, "Z")]


def test_changing_a_column_in_place_is_unchanged():
    """TRIM(Name) AS Name already changes Name in place, which can't clash."""
    q = compile_(CONN + "SELECT OrderID, UPPER(Name) AS Name FROM dbo.Orders WHERE OrderID = 1")
    assert not any(isinstance(s.op, ir.AddColumn) for s in q.steps)
    assert run(q, HIDDEN).tuples() == [(1, "ORDER ONE")]


def test_next_to_a_star_nothing_changes():
    """SELECT *, x AS Name returns two Names if the table has one, in SQL too, so a temporary name can't help."""
    q = compile_(CONN + "SELECT *, UPPER(CName) AS Upper FROM dbo.Orders")
    assert [s.op.name for s in q.steps if isinstance(s.op, ir.AddColumn)] == ["Upper"]


def test_imported_m_round_trips_unchanged():
    roundtrip('''let
    Source = Sql.Database("srv", "db"),
    dbo_Orders = Source{[Schema="dbo",Item="Orders"]}[Data],
    #"Added Name" = Table.AddColumn(dbo_Orders, "Upper", each Text.Upper([CName])),
    #"Removed Other Columns" = Table.SelectColumns(#"Added Name", {"OrderID", "Upper"})
in
    #"Removed Other Columns"''')
