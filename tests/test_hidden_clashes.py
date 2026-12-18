"""Joined columns whose name the left table may already have, when pbt can't see its columns.

``SELECT o.Region, c.Name FROM dbo.Orders o JOIN Customers c …`` is fine in SQL
even if dbo.Orders has a Name of its own. A Power Query expand of a second
Name fails the refresh, so pbt expands it as c.Name and renames it once the
left's other columns are gone.
"""

import pytest
from plan_runner import Table, run
from test_roundtrip import roundtrip
from test_star_joins import TABLES, compile_

from pbt import ir
from pbt.emit import m as emit_m

CONN = '-- pbt:connection Sql.Database("srv", "db")\n'
# What dbo.Orders really holds: pbt only sees the columns the SQL names.
HIDDEN = {**TABLES, "dbo.Orders": Table(
    ["OrderID", "CustomerID", "ProductID", "Name", "Tier", "CName"],
    [(1, 10, 7, "order one", "old", "x"), (2, 11, 8, "order two", "old", "y"), (3, 99, 7, "order three", "old", "z")])}
FROM = "FROM dbo.Orders o JOIN Customers c ON o.CustomerID = c.CustomerID"
LEFT = "FROM dbo.Orders o LEFT JOIN Customers c ON o.CustomerID = c.CustomerID"
PRODUCTS = " JOIN Products p ON o.ProductID = p.ProductID"


@pytest.mark.parametrize("sql, columns, rows", [
    ("SELECT o.OrderID, c.Name " + FROM, ["OrderID", "Name"], [(1, "Ada"), (2, "Bo")]),
    ("SELECT o.OrderID, c.Name AS CName " + FROM, ["OrderID", "CName"], [(1, "Ada"), (2, "Bo")]),
    ("SELECT o.OrderID, Tier " + LEFT, ["OrderID", "Tier"], [(1, "Gold"), (2, "Silver"), (3, None)]),
    ("SELECT c.Name, o.OrderID " + FROM + " ORDER BY c.Name DESC", ["Name", "OrderID"], [("Bo", 2), ("Ada", 1)]),
    ("SELECT c.Name, o.OrderID " + FROM + " ORDER BY Name DESC", ["Name", "OrderID"], [("Bo", 2), ("Ada", 1)]),
    ("SELECT o.OrderID " + FROM + " ORDER BY c.Name DESC", ["OrderID"], [(2,), (1,)]),
    ("SELECT UPPER(c.Name) AS Name " + FROM, ["Name"], [("ADA",), ("BO",)]),
    # Only WHERE needs it
    ("SELECT o.OrderID " + FROM + " WHERE c.Tier = 'Gold'", ["OrderID"], [(1,)]),
    ("SELECT o.* " + FROM + " WHERE c.Tier = 'Gold'", HIDDEN["dbo.Orders"].columns,
     [(1, 10, 7, "order one", "old", "x")]),
    # Grouping
    ("SELECT c.Tier, COUNT(*) AS N " + FROM + " GROUP BY c.Tier", ["Tier", "N"], [("Gold", 1), ("Silver", 1)]),
    ("SELECT c.Tier AS T, COUNT(*) AS N " + LEFT + " GROUP BY c.Tier HAVING T = 'Gold'", ["T", "N"], [("Gold", 1)]),
    # Two joined tables that both have a Name
    ("SELECT o.OrderID, c.Name AS Customer, p.Name AS Product " + FROM + PRODUCTS,
     ["OrderID", "Customer", "Product"], [(1, "Ada", "Bike"), (2, "Bo", "Bell")]),
    ("SELECT o.OrderID, c.Name, p.Price " + FROM + PRODUCTS, ["OrderID", "Name", "Price"], [(1, "Ada", 500), (2, "Bo", 5)]),
])
def test_refreshes_when_the_left_has_the_same_name(sql, columns, rows):
    q = compile_(CONN + sql)
    t = run(q, HIDDEN)
    assert t.columns == columns
    assert t.tuples(*columns) == rows
    assert q.warnings == []


def test_unaliased_aggregate_keeps_its_name():
    q = compile_(CONN + "SELECT c.Tier, SUM(c.CustomerID), COUNT(c.Name) " + FROM + " GROUP BY c.Tier")
    assert run(q, HIDDEN).columns == ["Tier", "sum_CustomerID", "count_Name"]


def test_no_temporary_name_when_pbt_can_see_the_left():
    """Orders is a query in the model with known columns, so Name can't already be there."""
    m_text = emit_m.emit(compile_("SELECT o.OrderID, c.Name FROM Orders o JOIN Customers c ON o.CustomerID = c.CustomerID"))
    assert '"Customers", {"Name"}, {"Name"})' in m_text
    assert "Table.RenameColumns" not in m_text


def test_no_temporary_name_for_a_column_the_left_has_lost():
    sql = CONN + ("WITH t AS (SELECT * EXCEPT (Name) FROM dbo.Orders) "
                  "SELECT t.OrderID, c.Name FROM t JOIN Customers c ON t.CustomerID = c.CustomerID")
    q = compile_(sql)
    assert next(s.op for s in q.steps if isinstance(s.op, ir.Join)).columns == [("Name", "Name")]
    assert run(q, HIDDEN).tuples("OrderID", "Name") == [(1, "Ada"), (2, "Bo")]


def test_next_to_a_star_the_name_stays_as_written():
    """SELECT o.*, c.Tier returns o's own Tier too, in SQL as in M, so a temporary name wouldn't help."""
    q = compile_(CONN + "SELECT o.*, c.Tier " + FROM)
    assert next(s.op for s in q.steps if isinstance(s.op, ir.Join)).columns == [("Tier", "Tier")]


def test_imported_merge_still_round_trips():
    m_text = """let
    Source = Sql.Database("srv", "db"),
    dbo_Orders = Source{[Schema="dbo",Item="Orders"]}[Data],
    #"Merged Queries" = Table.NestedJoin(dbo_Orders, {"CustomerID"}, Customers, {"CustomerID"}, "Customers", JoinKind.LeftOuter),
    #"Expanded Customers" = Table.ExpandTableColumn(#"Merged Queries", "Customers", {"Name", "Tier"}, {"Customer Name", "Tier"})
in
    #"Expanded Customers\""""
    q1, sql1, m2, sql3 = roundtrip(m_text)
    assert q1.status == "full"
    assert sql1 == sql3
    assert "Table.RenameColumns" not in m2


@pytest.mark.parametrize("sql", [
    "SELECT c.Tier, COUNT(o.Name), COUNT(c.Name) " + FROM + " GROUP BY c.Tier",
    "SELECT COUNT(*) AS Region FROM Orders GROUP BY Region",  # Table.Group returns the key Region too
])
def test_two_aggregates_with_one_name_are_refused(sql):
    with pytest.raises(ir.Unsupported, match="two columns called"):
        compile_(CONN + sql)


def test_aggregate_named_like_a_key_under_a_temporary_name():
    """The key is c.Tier inside the M, so the count can be called Tier, as in SQL."""
    q = compile_(CONN + "SELECT COUNT(*) AS Tier " + FROM + " GROUP BY c.Tier")
    assert run(q, HIDDEN).tuples("Tier") == [(1,), (1,)]


def test_cast_of_a_joined_column_keeps_its_name():
    q = compile_(CONN + "SELECT o.OrderID, CAST(c.CustomerID AS TEXT) AS CustomerID " + FROM)
    assert run(q, HIDDEN).tuples("OrderID", "CustomerID") == [(1, "10"), (2, "11")]
