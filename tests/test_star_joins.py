"""SELECT * across joins, using the columns pbt knows."""

import shutil
from pathlib import Path

import pytest
from plan_runner import Table, run
from typer.testing import CliRunner

from pbt import ir
from pbt.cli import app
from pbt.emit import m as emit_m
from pbt.m.to_ir import m_to_ir
from pbt.schema import ModelColumns
from pbt.sql.to_ir import sql_to_ir

TABLES = {
    "Orders": Table(["OrderID", "CustomerID", "ProductID", "Region"],
                    [(1, 10, 7, "north"), (2, 11, 8, "south"), (3, 99, 7, "east")]),
    "Customers": Table(["CustomerID", "Name", "Tier"], [(10, "Ada", "Gold"), (11, "Bo", "Silver"), (12, "Cy", "Gold")]),
    "Products": Table(["ProductID", "Name", "Price"], [(7, "Bike", 500), (8, "Bell", 5)]),
    "Regions": Table(["Region", "Boss"], [("north", "Di"), ("south", "Ed")]),
    "Notes": Table(["CustID", "Note"], [(10, "vip"), (11, None)]),
}
LEFT = "FROM Orders o LEFT JOIN Customers c ON o.CustomerID = c.CustomerID"
INNER = "FROM Orders o JOIN Customers c ON o.CustomerID = c.CustomerID"
O = ["OrderID", "CustomerID", "ProductID", "Region"]


def lookup(name):
    return TABLES[name].columns if name in TABLES else None


def compile_(sql, columns=lookup):
    q = sql_to_ir(sql, lookup=columns)
    assert m_to_ir(emit_m.emit(q)).flags == []
    return q


@pytest.mark.parametrize("sql, columns, rows", [
    ("SELECT * " + LEFT, O + ["Name", "Tier"],
     [(1, 10, 7, "north", "Ada", "Gold"), (2, 11, 8, "south", "Bo", "Silver"), (3, 99, 7, "east", None, None)]),
    ("SELECT o.*, c.* " + INNER, O + ["Name", "Tier"],
     [(1, 10, 7, "north", "Ada", "Gold"), (2, 11, 8, "south", "Bo", "Silver")]),
    ("SELECT * FROM Orders o JOIN Customers USING (CustomerID) WHERE Tier = 'Gold'", O + ["Name", "Tier"],
     [(1, 10, 7, "north", "Ada", "Gold")]),
    # Keys with different names are both returned
    ("SELECT * FROM Customers c JOIN Notes n ON c.CustomerID = n.CustID",
     ["CustomerID", "Name", "Tier", "CustID", "Note"], [(10, "Ada", "Gold", 10, "vip"), (11, "Bo", "Silver", 11, None)]),
    # Only one side's columns
    ("SELECT o.* " + INNER + " WHERE c.Tier = 'Gold'", O, [(1, 10, 7, "north")]),
    ("SELECT c.* " + INNER, ["CustomerID", "Name", "Tier"], [(10, "Ada", "Gold"), (11, "Bo", "Silver")]),
    ("SELECT c.* " + LEFT + " WHERE o.OrderID = 3", ["CustomerID", "Name", "Tier"], [(None, None, None)]),
    ("SELECT o.OrderID, o.CustomerID, c.* " + INNER + " WHERE o.OrderID = 1",
     ["OrderID", "CustomerID", "Name", "Tier"], [(1, 10, "Ada", "Gold")]),
    ("SELECT c.*, o.CustomerID AS CID " + INNER + " WHERE o.OrderID = 1",
     ["CustomerID", "Name", "Tier", "CID"], [(10, "Ada", "Gold", 10)]),
    # EXCEPT
    ("SELECT o.* EXCEPT (ProductID, Region), c.* EXCEPT (Name) " + INNER,
     ["OrderID", "CustomerID", "Tier"], [(1, 10, "Gold"), (2, 11, "Silver")]),
    ("SELECT * EXCEPT (c.Name, o.Region, Tier) " + INNER,
     ["OrderID", "CustomerID", "ProductID"], [(1, 10, 7), (2, 11, 8)]),
    ("SELECT * EXCEPT (CustomerID, ProductID, Region) " + INNER,
     ["OrderID", "Name", "Tier"], [(1, "Ada", "Gold"), (2, "Bo", "Silver")]),
    ("SELECT * EXCEPT (Tier, Name, ProductID, Region) " + INNER + " WHERE c.Tier = 'Gold'",
     ["OrderID", "CustomerID"], [(1, 10)]),
    # Items next to the star
    ("SELECT *, c.Tier AS T, o.OrderID * 2 AS Twice " + INNER + " WHERE o.OrderID = 1", O + ["Name", "Tier", "T", "Twice"],
     [(1, 10, 7, "north", "Ada", "Gold", "Gold", 2)]),
    ("SELECT * EXCEPT (c.Tier), UPPER(c.Tier) AS Tier " + INNER + " WHERE o.OrderID = 1", O + ["Name", "Tier"],
     [(1, 10, 7, "north", "Ada", "GOLD")]),
    ("SELECT o.*, c.CustomerID " + INNER + " WHERE o.OrderID = 1", O, [(1, 10, 7, "north")]),
    ("SELECT *, c.CustomerID AS Matched " + LEFT, O + ["Name", "Tier", "Matched"],
     [(1, 10, 7, "north", "Ada", "Gold", 10), (2, 11, 8, "south", "Bo", "Silver", 11),
      (3, 99, 7, "east", None, None, None)]),
    # The right-hand key stays null where nothing matched, so this still finds the unmatched rows
    ("SELECT * " + LEFT + " WHERE c.CustomerID IS NULL", O + ["Name", "Tier"], [(3, 99, 7, "east", None, None)]),
    # Sorting by a column the star doesn't return
    ("SELECT o.* EXCEPT (ProductID, Region) " + INNER + " ORDER BY c.Name DESC LIMIT 1", ["OrderID", "CustomerID"], [(2, 11)]),
    ("SELECT o.OrderID, c.Tier, c.Tier AS T " + INNER, ["OrderID", "Tier", "T"], [(1, "Gold", "Gold"), (2, "Silver", "Silver")]),
    ("SELECT * EXCEPT (Region), c.Tier AS T, Region " + INNER + " WHERE o.OrderID = 1",
     O + ["Name", "Tier", "T"], [(1, 10, 7, "north", "Ada", "Gold", "Gold")]),
    ("SELECT o.OrderID, COALESCE(c.Tier, 'none') AS Region " + LEFT, ["OrderID", "Region"],
     [(1, "Gold"), (2, "Silver"), (3, "none")]),
    ("SELECT o.* EXCEPT (ProductID, Region), c.Tier AS T, c.Tier " + INNER, ["OrderID", "CustomerID", "T", "Tier"],
     [(1, 10, "Gold", "Gold"), (2, 11, "Silver", "Silver")]),
    # Several joins
    ("SELECT * EXCEPT (c.Name) " + INNER + " JOIN Products p ON o.ProductID = p.ProductID JOIN Regions r USING (Region)",
     O + ["Tier", "Name", "Price", "Boss"],
     [(1, 10, 7, "north", "Gold", "Bike", 500, "Di"), (2, 11, 8, "south", "Silver", "Bell", 5, "Ed")]),
    ("SELECT * EXCEPT (p.Name), p.Name AS Product " + INNER + " JOIN Products p ON o.ProductID = p.ProductID",
     O + ["Name", "Tier", "Price", "Product"],
     [(1, 10, 7, "north", "Ada", "Gold", 500, "Bike"), (2, 11, 8, "south", "Bo", "Silver", 5, "Bell")]),
    ("SELECT o.OrderID, c2.* " + INNER + " JOIN Customers c2 ON c.CustomerID = c2.CustomerID",
     ["OrderID", "CustomerID", "Name", "Tier"], [(1, 10, "Ada", "Gold"), (2, 11, "Bo", "Silver")]),
    ("SELECT o.*, c2.* " + INNER + " JOIN Customers c2 ON c.CustomerID = c2.CustomerID", O + ["Name", "Tier"],
     [(1, 10, 7, "north", "Ada", "Gold"), (2, 11, 8, "south", "Bo", "Silver")]),
    # A full join, written out
    ("SELECT o.* EXCEPT (CustomerID, ProductID, Region), c.* EXCEPT (CustomerID), "
     "COALESCE(o.CustomerID, c.CustomerID) AS CustomerID FROM Orders o FULL JOIN Customers c ON o.CustomerID = c.CustomerID",
     ["OrderID", "Name", "Tier", "CustomerID"],
     [(1, "Ada", "Gold", 10), (2, "Bo", "Silver", 11), (3, None, None, 99), (None, "Cy", "Gold", 12)]),
    # CTEs and anti joins
    ("WITH c AS (SELECT CustomerID, UPPER(Name) AS Caps FROM Customers) "
     "SELECT * FROM Orders o JOIN c ON o.CustomerID = c.CustomerID", O + ["Caps"],
     [(1, 10, 7, "north", "ADA"), (2, 11, 8, "south", "BO")]),
    ("SELECT * FROM Orders o LEFT ANTI JOIN Customers c ON o.CustomerID = c.CustomerID", O, [(3, 99, 7, "east")]),
])
def test_results(sql, columns, rows):
    q = compile_(sql)
    t = run(q, TABLES)
    assert sorted(t.columns) == sorted(columns)  # SQL's column order isn't kept; the model doesn't use it
    assert t.tuples(*columns) == rows
    assert q.warnings == []


def test_m_lists_the_columns():
    m_text = emit_m.emit(compile_("SELECT * " + LEFT))
    assert m_text == """let
    #"Merged Queries" = Table.NestedJoin(Orders, {"CustomerID"}, Customers, {"CustomerID"}, "Customers", JoinKind.LeftOuter),
    #"Expanded Customers" = Table.ExpandTableColumn(#"Merged Queries", "Customers", {"Name", "Tier"}, {"Name", "Tier"})
in
    #"Expanded Customers\""""


@pytest.mark.parametrize("sql, reason", [
    ("SELECT * FROM Orders o JOIN Mystery m ON o.CustomerID = m.CustomerID", "doesn't know m's columns"),
    ("SELECT * FROM Orders o JOIN (SELECT *, 1 AS One FROM Mystery) m ON o.CustomerID = m.CustomerID", "doesn't know m's"),
    ("SELECT * FROM Customers c JOIN Products p ON c.CustomerID = p.ProductID", "two columns called Name"),
    ("SELECT * FROM Orders o FULL JOIN Customers c ON o.CustomerID = c.CustomerID", r"COALESCE\(o.CustomerID"),
    ("SELECT * FROM Orders o RIGHT JOIN Customers c ON o.CustomerID = c.CustomerID", "RIGHT JOIN would return two"),
    ("SELECT o.*, c.Name AS Region " + INNER, "already returns a column called Region"),
    ("SELECT o.*, UPPER(c.Name) AS Region " + INNER, "already returns a column called Region"),
    ("SELECT c.*, p.Name " + INNER + " JOIN Products p ON o.ProductID = p.ProductID", "two columns called Name"),
    ("SELECT * EXCEPT (Tier), c.Tier, UPPER(c.Tier) AS Tier " + INNER, "two columns called Tier"),
    ("SELECT c.*, o.CustomerID, o.CustomerID " + INNER, "two columns called CustomerID"),
    ("SELECT OrderID, OrderID FROM Orders", "two columns called OrderID"),
    ("SELECT o.*, c.* EXCEPT (Nmae) " + INNER, "c has no such column"),
    ("SELECT x.* " + INNER, "there is no x"),
    ("SELECT * EXCEPT (x.Tier) " + INNER, "there is no x"),
    ("SELECT c.* FROM Orders o LEFT ANTI JOIN Customers c ON o.CustomerID = c.CustomerID", "ANTI JOIN"),
])
def test_refused_with_a_reason(sql, reason):
    with pytest.raises(ir.Unsupported, match=reason):
        sql_to_ir(sql, lookup=lookup)


def test_warns_when_the_left_columns_are_unknown():
    sql = ('-- pbt:connection Sql.Database("srv", "db")\n'
           "SELECT * FROM dbo.Orders o LEFT JOIN Customers c ON o.CustomerID = c.CustomerID")
    q = compile_(sql)
    assert len(q.warnings) == 1 and "Name, Tier" in q.warnings[0] and "EXCEPT (c.<column>)" in q.warnings[0]
    # What the query does say about the left side still counts.
    with pytest.raises(ir.Unsupported, match="two columns called Name"):
        sql_to_ir(sql + " WHERE o.Name = 'x'", lookup=lookup)


# ------------------------------------------------------------------ in a model
EXAMPLE = Path(__file__).parent.parent / "examples" / "Sample.SemanticModel"
STORES = """table Stores
\tcolumn StoreID
\t\tdataType: int64
\t\tsourceColumn: StoreID

\tcolumn City
\t\tdataType: string
\t\tsourceColumn: City

\tpartition Stores = m
\t\tmode: import
\t\tsource =
\t\t\t\tlet
\t\t\t\t    Source = Sql.Database("srv", "db"),
\t\t\t\t    dbo_Stores = Source{[Schema="dbo",Item="Stores"]}[Data]
\t\t\t\tin
\t\t\t\t    dbo_Stores
"""
SALES = """-- pbt:connection Sql.Database("srv", "db")
SELECT * FROM dbo.Orders o
LEFT JOIN Customers c ON o.CustomerID = c.CustomerID
JOIN Stores s ON o.StoreID = s.StoreID
"""


@pytest.fixture
def project(tmp_path, monkeypatch):
    shutil.copytree(EXAMPLE, tmp_path / "Sample.SemanticModel")
    (tmp_path / "Sample.SemanticModel/definition/tables/Stores.tmdl").write_text(STORES)
    (tmp_path / "queries").mkdir()
    (tmp_path / "queries/Sales.sql").write_text(SALES)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def cli(*args):
    return CliRunner().invoke(app, list(args))


def sales_m(project):
    return (project / "Sample.SemanticModel/definition/tables/Sales.tmdl").read_text()


def test_lookup_reads_steps_then_tmdl(project):
    columns = ModelColumns(project / "Sample.SemanticModel")
    assert columns("Customers") == ["CustomerID", "Name", "Tier"]  # its M selects them
    assert columns("Stores") == ["StoreID", "City"]  # only TMDL knows
    assert columns("Sales Targets") is None  # raw M and no column definitions
    assert columns("ServerName") is None and columns("Nope") is None


def test_lookup_applies_edits_not_refreshed_yet(project):
    (project / "queries/Stores.sql").write_text(
        '-- pbt:connection Sql.Database("srv", "db")\n'
        "SELECT * EXCEPT (City), City AS Town, StoreID * 10 AS Code FROM dbo.Stores")
    columns = ModelColumns(project / "Sample.SemanticModel", project / "queries")
    assert sorted(columns("Stores")) == ["Code", "StoreID", "Town"]


def test_lookup_survives_queries_that_refer_to_each_other(project):
    (project / "queries/Stores.sql").write_text("SELECT * FROM Customers")
    (project / "queries/Customers.sql").write_text("SELECT * FROM Stores")
    assert ModelColumns(project / "Sample.SemanticModel", project / "queries")("Customers") is not None


def test_build_and_check(project):
    r = cli("build", "Sample.SemanticModel")
    assert r.exit_code == 0, r.output
    assert "warning: SELECT * across the join to c" in r.output
    assert '"Customers", {"Name", "Tier"}, {"Name", "Tier"})' in sales_m(project)
    assert '{"City"}, {"City"})' in sales_m(project)
    assert cli("check", "Sample.SemanticModel").exit_code == 0

    # A new column in a joined table: the M is out of date, though nobody edited it.
    stores = project / "Sample.SemanticModel/definition/tables/Stores.tmdl"
    stores.write_text(stores.read_text().replace(
        "\tpartition", "\tcolumn Opened\n\t\tdataType: dateTime\n\t\tsourceColumn: Opened\n\n\tpartition"))
    r = cli("check", "Sample.SemanticModel")
    assert r.exit_code == 1 and "stale" in r.output and "edited" not in r.output
    cli("build", "Sample.SemanticModel")
    assert '{"City", "Opened"}' in sales_m(project)
    assert cli("check", "Sample.SemanticModel").exit_code == 0

    # A hand edit is still reported as one.
    path = project / "Sample.SemanticModel/definition/tables/Sales.tmdl"
    path.write_text(path.read_text().replace("JoinKind.LeftOuter", "JoinKind.Inner"))
    r = cli("check", "Sample.SemanticModel")
    assert r.exit_code == 1 and "edited by hand" in r.output and "stale" not in r.output


def test_built_query_imports_back_to_the_same_m(project):
    cli("build", "Sample.SemanticModel")
    before = sales_m(project).split("\n", 1)[1]
    r = cli("import", "Sample.SemanticModel", "--force")
    assert r.exit_code == 0, r.output
    cli("build", "Sample.SemanticModel")
    strip = lambda t: [l for l in t.splitlines() if "pbt:generated" not in l]  # noqa: E731
    assert strip(sales_m(project).split("\n", 1)[1]) == strip(before)


def test_model_built_by_an_older_pbt(project):
    """Headers without the M hash still pass, and a difference says what it may be."""
    cli("build", "Sample.SemanticModel")
    path = project / "Sample.SemanticModel/definition/tables/Sales.tmdl"
    import re
    path.write_text(re.sub(r" m:[0-9a-f]{12}", "", path.read_text()))
    assert cli("check", "Sample.SemanticModel").exit_code == 0
    path.write_text(path.read_text().replace("JoinKind.LeftOuter", "JoinKind.Inner"))
    assert "older pbt" in cli("check", "Sample.SemanticModel").output


def test_convert_with_a_model(project):
    r = cli("convert", "queries/Sales.sql")
    assert r.exit_code == 1 and "doesn't know c's columns" in r.output
    r = cli("convert", "queries/Sales.sql", "--model", "Sample.SemanticModel")
    assert r.exit_code == 0, r.output
    assert '{"Name", "Tier"}' in r.output
