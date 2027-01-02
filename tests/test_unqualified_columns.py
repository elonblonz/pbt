"""Columns written without a table alias in a join: Tier instead of c.Tier."""

import pytest
from plan_runner import Table, run
from test_star_joins import INNER, LEFT, TABLES, O, compile_, lookup
from test_star_joins import cli, project, sales_m  # noqa: F401 (project is a fixture)

from pbt import ir
from pbt.emit import m as emit_m
from pbt.sql.to_ir import sql_to_ir

PRODUCTS = " JOIN Products p ON o.ProductID = p.ProductID"
CONN = '-- pbt:connection Sql.Database("srv", "db")\n'


@pytest.mark.parametrize("sql, columns, rows", [
    # Every clause can use the joined table's columns
    ("SELECT Region, Tier " + INNER, ["Region", "Tier"], [("north", "Gold"), ("south", "Silver")]),
    ("SELECT OrderID " + INNER + " WHERE Tier = 'Gold'", ["OrderID"], [(1,)]),
    ("SELECT OrderID, UPPER(Tier) AS Tier " + INNER, ["OrderID", "Tier"], [(1, "GOLD"), (2, "SILVER")]),
    ("SELECT Tier, COUNT(*) AS N, MAX(Price) AS Top " + INNER + PRODUCTS + " GROUP BY Tier HAVING MAX(Price) > 5",
     ["Tier", "N", "Top"], [("Gold", 1, 500)]),
    ("SELECT Tier " + INNER + " ORDER BY Tier DESC", ["Tier"], [("Silver",), ("Gold",)]),
    ("SELECT OrderID " + INNER + " ORDER BY Tier DESC", ["OrderID"], [(2,), (1,)]),
    ("SELECT UPPER(Tier) AS Tier " + INNER + " ORDER BY Tier DESC", ["Tier"], [("SILVER",), ("GOLD",)]),
    # Next to a star
    ("SELECT o.*, Tier " + INNER + " WHERE Name = 'Bo'", O + ["Tier"], [(2, 11, 8, "south", "Silver")]),
    ("SELECT *, Tier AS T " + INNER + " WHERE OrderID = 1", O + ["Name", "Tier", "T"],
     [(1, 10, 7, "north", "Ada", "Gold", "Gold")]),
    # The key of an inner or left join is the left one
    ("SELECT OrderID, CustomerID, Tier " + LEFT, ["OrderID", "CustomerID", "Tier"],
     [(1, 10, "Gold"), (2, 11, "Silver"), (3, 99, None)]),
    ("SELECT OrderID, CustomerID, Tier FROM Orders LEFT JOIN Customers USING (CustomerID)",
     ["OrderID", "CustomerID", "Tier"], [(1, 10, "Gold"), (2, 11, "Silver"), (3, 99, None)]),
    # Join conditions
    ("SELECT OrderID, Note FROM Orders o JOIN Notes n ON CustomerID = CustID", ["OrderID", "Note"], [(1, "vip"), (2, None)]),
    ("SELECT OrderID, Note FROM Orders o JOIN Notes n ON CustID = CustomerID", ["OrderID", "Note"], [(1, "vip"), (2, None)]),
    ("SELECT OrderID, Note FROM Orders o JOIN Notes n ON o.CustomerID = CustID", ["OrderID", "Note"], [(1, "vip"), (2, None)]),
    ("SELECT OrderID, Tier FROM Orders o JOIN Customers c ON CustomerID = c.CustomerID", ["OrderID", "Tier"],
     [(1, "Gold"), (2, "Silver")]),
    # A key that comes from an earlier join, not from the FROM table
    ("SELECT OrderID, Boss FROM Notes n JOIN Orders o ON CustID = CustomerID JOIN Regions r ON Region = r.Region",
     ["OrderID", "Boss"], [(1, "Di"), (2, "Ed")]),
    ("SELECT OrderID, Region, Boss FROM Notes n JOIN Orders o ON CustID = CustomerID JOIN Regions USING (Region)",
     ["OrderID", "Region", "Boss"], [(1, "north", "Di"), (2, "south", "Ed")]),
    ("SELECT * FROM Notes n JOIN Orders o ON CustID = CustomerID JOIN Regions USING (Region) WHERE OrderID = 1",
     ["CustID", "Note"] + O + ["Boss"], [(10, "vip", 1, 10, 7, "north", "Di")]),
    ("SELECT OrderID FROM Orders o LEFT ANTI JOIN Notes n ON CustomerID = CustID", ["OrderID"], [(3,)]),
    # Names the SELECT list gives
    ("SELECT Tier AS T, UPPER(T) AS Caps " + INNER, ["T", "Caps"], [("Gold", "GOLD"), ("Silver", "SILVER")]),
    ("SELECT OrderID AS ID, ID * 2 AS Twice " + INNER, ["ID", "Twice"], [(1, 2), (2, 4)]),
    ("SELECT UPPER(Tier) AS Caps, Caps || '!' AS Loud " + INNER, ["Caps", "Loud"], [("GOLD", "GOLD!"), ("SILVER", "SILVER!")]),
    ("SELECT UPPER(Tier) AS Caps, Caps AS Copy, Copy || '!' AS Loud " + INNER, ["Caps", "Copy", "Loud"],
     [("GOLD", "GOLD", "GOLD!"), ("SILVER", "SILVER", "SILVER!")]),
    ("SELECT Name AS Region, UPPER(Region) AS Caps " + INNER, ["Region", "Caps"], [("Ada", "NORTH"), ("Bo", "SOUTH")]),
    ("SELECT Tier AS T, COUNT(*) AS N " + INNER + " GROUP BY T HAVING T = 'Gold'", ["T", "N"], [("Gold", 1)]),
    ("SELECT Region AS R, COUNT(*) AS N " + INNER + " GROUP BY R HAVING R = 'south' AND N > 0", ["R", "N"], [("south", 1)]),
    # SQL ignores the case of an alias
    ("SELECT O.OrderID, C.Tier " + INNER, ["OrderID", "Tier"], [(1, "Gold"), (2, "Silver")]),
    # A subquery has its own names
    ("SELECT OrderID, T FROM Orders o JOIN (SELECT c.CustomerID, c.Tier AS T FROM Customers c) c "
     "ON o.CustomerID = c.CustomerID", ["OrderID", "T"], [(1, "Gold"), (2, "Silver")]),
    ("WITH g AS (SELECT CustomerID, Tier AS Level FROM Customers) SELECT OrderID, Level FROM Orders o "
     "JOIN g ON o.CustomerID = g.CustomerID", ["OrderID", "Level"], [(1, "Gold"), (2, "Silver")]),
])
def test_results(sql, columns, rows):
    q = compile_(sql)
    t = run(q, TABLES)
    assert sorted(t.columns) == sorted(columns)
    assert t.tuples(*columns) == rows
    assert q.warnings == []


def test_same_m_as_with_the_alias():
    with_alias = "SELECT o.Region, c.Tier, SUM(o.OrderID) AS S {} WHERE c.Name <> 'x' GROUP BY o.Region, c.Tier ORDER BY c.Tier"
    without = with_alias.replace("o.Region", "Region").replace("c.Tier", "Tier").replace("c.Name", "Name")
    m_text = emit_m.emit(compile_(without.format(LEFT)))
    assert m_text == emit_m.emit(compile_(with_alias.format(LEFT)))
    assert '"Customers", {"Tier", "Name"}, {"Tier", "Name"})' in m_text


def test_source_steps_stay_next_to_the_join_that_reads_them():
    q = sql_to_ir(CONN + "SELECT o.A, b.B, c.C FROM dbo.Orders o JOIN dbo.B b ON o.K = b.K JOIN dbo.C c ON o.K = c.K")
    assert [s.name for s in q.steps][:5] == ["dbo_Orders", "dbo_B", "Expanded dbo_B", "dbo_C", "Expanded dbo_C"]


@pytest.mark.parametrize("sql, reason", [
    ("SELECT OrderID, Name " + INNER + PRODUCTS, "Name is in both c and p; write c.Name or p.Name"),
    # Two left joins on the same key: where only one matched, the two copies differ
    ("SELECT n.Note, c.Name FROM Notes n LEFT JOIN Customers c ON n.CustID = c.CustomerID "
     "LEFT JOIN Orders o ON n.CustID = o.CustomerID WHERE CustomerID = 10", "CustomerID is in both c and o"),
    ("SELECT CustomerID, Tier FROM Orders o FULL JOIN Customers c ON o.CustomerID = c.CustomerID",
     r"COALESCE\(o.CustomerID, c.CustomerID\) AS CustomerID"),
    ("SELECT OrderID, Teir " + INNER, "no column Teir in o or c"),
    ("SELECT OrderID, tier " + INNER, "case-sensitive, so write c.Tier"),
    ("SELECT OrderID, x.Tier " + INNER, r"no x in FROM or JOIN \(only o, c\)"),
    ("SELECT OrderID FROM Orders o LEFT ANTI JOIN Customers c ON o.CustomerID = c.CustomerID WHERE Tier = 'Gold'",
     "no column Tier in o"),
    ("SELECT OrderID FROM Orders o JOIN Customers c ON CustomerID = CustomerID", "can't tell which column is c's"),
    ("SELECT OrderID FROM Orders o JOIN Orders o ON o.OrderID = o.OrderID", "use the name o twice"),
    ("SELECT OrderID, Colour FROM Orders o JOIN Mystery m ON o.OrderID = m.ID JOIN Riddle r ON o.OrderID = r.ID",
     "write m.Colour or r.Colour"),
    ("SELECT Code AS Z, UPPER(Z) AS Caps FROM Mystery m JOIN Customers c ON m.ID = c.CustomerID",
     "can't tell whether this is m.Z or Code AS Z"),
    ("SELECT UPPER(Tier) AS Caps, Caps || '!' AS Loud FROM Mystery m JOIN Customers c ON m.ID = c.CustomerID",
     r"write m.Caps or repeat UPPER\(c.Tier\)"),
    ("SELECT Tier AS T, T " + INNER, "two columns called T"),
    ("SELECT UPPER(Tier) AS Caps, COUNT(*) AS N " + INNER + " GROUP BY Caps", "add the column in an earlier step"),
])
def test_refused_with_a_reason(sql, reason):
    with pytest.raises(ir.Unsupported, match=reason):
        sql_to_ir(sql, lookup=lookup)


def test_works_out_the_one_table_it_cannot_see():
    """Orders and Customers have no Colour, so it must be in dbo.Paint."""
    q = compile_(CONN + "SELECT OrderID, Tier, Colour " + INNER + " JOIN dbo.Paint x ON o.ProductID = x.ProductID")
    joins = [s.op for s in q.steps if isinstance(s.op, ir.Join)]
    assert [j.columns for j in joins] == [[("Tier", "Tier")], [("Colour", "Colour")]]
    assert q.warnings == []


def test_warns_when_it_has_to_guess():
    sql = CONN + "SELECT Region, {} FROM dbo.Orders o JOIN dbo.Customers c ON o.CustomerID = c.CustomerID WHERE {} = 'Gold'"
    q = compile_(sql.format("Tier", "Tier"))
    assert len(q.warnings) == 1
    assert "can't see the columns of o or c" in q.warnings[0] and "reads Region, Tier from o" in q.warnings[0]
    # One c.Tier is enough to know where Tier is.
    q = compile_(sql.format("Tier", "c.Tier").replace("Region", "o.Region"))
    assert q.warnings == []
    # From Customers, under a temporary name: pbt can't see whether dbo.Orders has a Tier too.
    assert next(s.op for s in q.steps if isinstance(s.op, ir.Join)).columns == [("Tier", "c.Tier")]


def test_an_alias_does_not_hide_the_column_it_reads():
    """The second Region is the original, as in SQL, although pbt can't see that dbo.Orders has one."""
    q = compile_(CONN + "SELECT TRIM(Region) AS Region, Region || '!' AS Loud, c.Tier FROM dbo.Orders o "
                 "JOIN Customers c ON o.CustomerID = c.CustomerID")
    tables = {**TABLES, "dbo.Orders": Table(["CustomerID", "Region"], [(10, " n ")])}
    assert run(q, tables).tuples("Region", "Loud", "Tier") == [("n", " n !", "Gold")]


def test_having_on_a_renamed_key_without_a_join():
    q = compile_("SELECT Region AS R, COUNT(*) AS N FROM Orders GROUP BY Region HAVING R = 'south'")
    assert run(q, TABLES).tuples("R", "N") == [("south", 1)]


def test_with_inside_a_subquery_is_refused():
    """It used to be dropped, leaving M that referred to a query called a."""
    with pytest.raises(ir.Unsupported, match="move its CTEs to the top"):
        sql_to_ir("SELECT * FROM (WITH a AS (SELECT OrderID FROM Orders) SELECT * FROM a) z")


def test_build_uses_the_models_columns(project):  # noqa: F811
    (project / "queries/Sales.sql").write_text(
        CONN + "SELECT o.OrderID, Tier, City FROM dbo.Orders o "
        "LEFT JOIN Customers c ON o.CustomerID = c.CustomerID JOIN Stores s ON o.StoreID = s.StoreID")
    r = cli("build", "Sample.SemanticModel")
    assert r.exit_code == 0 and "warning" not in r.output, r.output
    assert '"Customers", {"Tier"}, {"c.Tier"})' in sales_m(project)
    assert '"Stores", {"City"}, {"s.City"})' in sales_m(project)
    assert '{{"c.Tier", "Tier"}, {"s.City", "City"}}' in sales_m(project)
    assert cli("check", "Sample.SemanticModel").exit_code == 0
