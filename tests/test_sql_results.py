"""Hand-written SQL: check the rows and columns the compiled steps return."""

import pytest
from plan_runner import Table, run

from pbt import ir
from pbt.emit import m as emit_m
from pbt.m.to_ir import m_to_ir
from pbt.sql.to_ir import sql_to_ir

TABLES = {
    "Orders": Table(["OrderID", "CustomerID", "Region", "Qty"],
                    [(1, 10, " north", "5"), (2, 11, "south", "7"), (3, 99, "east ", "1")]),
    "Customers": Table(["CustomerID", "Name", "Tier"],
                       [(10, "Ada", "Gold"), (11, "Bo", "Silver"), (12, "Cy", "Gold")]),
}


def result(sql: str) -> Table:
    q = sql_to_ir(sql)
    assert m_to_ir(emit_m.emit(q)).flags == []
    return run(q, TABLES)


@pytest.mark.parametrize("sql, columns, rows", [
    # An alias that reuses its input column's name
    ("SELECT TRIM(Region) AS Region, OrderID FROM Orders",
     ["Region", "OrderID"], [("north", 1), ("south", 2), ("east", 3)]),
    ("SELECT OrderID, CAST(Qty AS BIGINT) AS Qty FROM Orders",
     ["OrderID", "Qty"], [(1, 5), (2, 7), (3, 1)]),
    ("SELECT TRIM(Region) AS Region, Region AS Raw FROM Orders WHERE OrderID = 1",
     ["Region", "Raw"], [("north", " north")]),
    ("SELECT UPPER(Region) AS Region, Region || '!' AS Loud FROM Orders WHERE OrderID = 2",
     ["Region", "Loud"], [("SOUTH", "south!")]),
    ("SELECT 'all' AS Region, OrderID FROM Orders WHERE Region = 'south'",
     ["Region", "OrderID"], [("all", 2)]),
    ("SELECT OrderID AS CustomerID, CustomerID AS OrderID FROM Orders WHERE OrderID = 1",
     ["CustomerID", "OrderID"], [(1, 10)]),
    ("SELECT OrderID, OrderID AS Copy FROM Orders WHERE OrderID = 1",
     ["OrderID", "Copy"], [(1, 1)]),
    ("SELECT * EXCEPT (Region, CustomerID, Qty), Region AS Raw, TRIM(Region) AS Region FROM Orders WHERE OrderID = 1",
     ["OrderID", "Raw", "Region"], [(1, " north", "north")]),
    ("SELECT * EXCEPT (Region, CustomerID, Qty), TRIM(Region) AS Region, Region AS Raw FROM Orders WHERE OrderID = 1",
     ["OrderID", "Raw", "Region"], [(1, " north", "north")]),
    ("SELECT * EXCEPT (Region, CustomerID, Qty), CAST(Qty AS BIGINT) AS Qty, Qty AS Raw FROM Orders WHERE OrderID = 1",
     ["OrderID", "Raw", "Qty"], [(1, "5", 5)]),
    ("SELECT * EXCEPT (Region, CustomerID, Qty), Region AS Raw, Region FROM Orders WHERE OrderID = 1",
     ["OrderID", "Region", "Raw"], [(1, " north", " north")]),
    # ORDER BY a column that was renamed, replaced or not selected at all
    ("SELECT Region AS R FROM Orders ORDER BY Region", ["R"], [(" north",), ("east ",), ("south",)]),
    ("SELECT Region AS R FROM Orders ORDER BY Orders.Region", ["R"], [(" north",), ("east ",), ("south",)]),
    ("SELECT TRIM(Region) AS Region FROM Orders ORDER BY Region", ["Region"], [("east",), ("north",), ("south",)]),
    ("SELECT TRIM(Region) AS Region FROM Orders ORDER BY Orders.Region",
     ["Region"], [("north",), ("east",), ("south",)]),
    ("SELECT OrderID FROM Orders ORDER BY Region DESC LIMIT 2", ["OrderID"], [(2,), (3,)]),
    ("SELECT OrderID AS ID FROM Orders ORDER BY Region, ID", ["ID"], [(1,), (3,), (2,)]),
    ("SELECT * EXCEPT (Region, Qty) FROM Orders ORDER BY Region", ["OrderID", "CustomerID"], [(1, 10), (3, 99), (2, 11)]),
    ("SELECT Region AS R, COUNT(*) AS N FROM Orders GROUP BY Region ORDER BY Region",
     ["R", "N"], [(" north", 1), ("east ", 1), ("south", 1)]),
    # The way to write a full join's shared key
    ("SELECT COALESCE(o.CustomerID, c.CustomerID) AS CustomerID, o.OrderID, c.Tier "
     "FROM Orders o FULL JOIN Customers c ON o.CustomerID = c.CustomerID",
     ["CustomerID", "OrderID", "Tier"], [(10, 1, "Gold"), (11, 2, "Silver"), (99, 3, None), (12, None, "Gold")]),
    ("SELECT CustomerID, c.Tier FROM Orders o LEFT JOIN Customers c USING (CustomerID)",
     ["CustomerID", "Tier"], [(10, "Gold"), (11, "Silver"), (99, None)]),
])
def test_results(sql, columns, rows):
    t = result(sql)
    assert t.columns == columns
    assert t.tuples() == rows


@pytest.mark.parametrize("sql, reason", [
    ("SELECT CustomerID, c.Tier FROM Orders o FULL JOIN Customers c USING (CustomerID)", "COALESCE"),
    ("SELECT CustomerID, c.Tier FROM Orders o RIGHT JOIN Customers c USING (CustomerID)", "COALESCE"),
    ("SELECT DISTINCT OrderID FROM Orders ORDER BY Region", "isn't in the SELECT list"),
    ("SELECT COUNT(*) AS N FROM Orders GROUP BY Region ORDER BY Region", "isn't in the SELECT list"),
    ("SELECT UPPER(Region) AS R FROM Orders ORDER BY R, OrderID", "computed column R"),
])
def test_refused_with_a_reason(sql, reason):
    with pytest.raises(ir.Unsupported, match=reason):
        sql_to_ir(sql)
