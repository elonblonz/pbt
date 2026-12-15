"""Microsoft Fabric sources (Lakehouse, Warehouse, SQL endpoint) and Sql.Databases <-> schema.table."""

from pathlib import Path

import pytest
import sqlglot

from pbt import ir
from pbt.emit import m as emit_m
from pbt.emit import pyspark as emit_pyspark
from pbt.emit import sql as emit_sql
from pbt.m.parser import parse
from pbt.m.to_ir import m_to_ir
from pbt.sql.to_ir import sql_to_ir

FIXTURES = Path(__file__).parent / "fixtures"
WS = '{[workspaceId = "00000000-0000-0000-0000-000000000001"]}[Data]'
LH = '{[lakehouseId = "00000000-0000-0000-0000-000000000002"]}[Data]'
WH = '{[warehouseId = "00000000-0000-0000-0000-000000000003"]}[Data]'
LAKEHOUSE = f"-- pbt:connection Lakehouse.Contents([]){WS}{LH}\n"
WAREHOUSE = f"-- pbt:connection Fabric.Warehouse([]){WS}{WH}\n"


def roundtrip(m_text: str, name: str = "q"):
    q1 = m_to_ir(m_text, name)
    sql1 = emit_sql.emit(q1)
    m2 = emit_m.emit(sql_to_ir(sql1))
    q3 = m_to_ir(m2, name)
    sql3 = emit_sql.emit(q3)
    return q1, sql1, m2, sql3


def tables(q: ir.Query) -> list[tuple]:
    return [(s.op.schema, s.op.table) for s in q.steps if isinstance(s.op, ir.SourceTable)]


@pytest.mark.parametrize("fixture, expected, sql_name", [
    ("lakehouse.m", [(None, "orders"), (None, "customers")], "FROM dbo.orders"),
    ("lakehouse_schemas.m", [("gold", "orders")], "FROM gold.orders"),
    ("warehouse.m", [("sales", "orders")], "FROM sales.orders"),
])
def test_fixture_converts_fully_and_is_a_fixpoint(fixture, expected, sql_name):
    q, sql1, m2, sql3 = roundtrip((FIXTURES / fixture).read_text())
    assert q.status == "full", q.flags
    assert not any(isinstance(s.op, ir.SourcePrelude) for s in q.steps)
    assert tables(q) == expected
    assert sql_name in sql1
    body = "\n".join(l for l in sql1.splitlines() if not l.startswith("--"))
    sqlglot.parse_one(body, read="databricks")
    assert sql1 == sql3
    parse(m2)


# ------------------------------------------------------------------- lakehouse
def test_lakehouse_without_schemas_navigates_straight_to_the_table():
    _, sql1, m2, _ = roundtrip((FIXTURES / "lakehouse.m").read_text())
    assert "-- pbt:lakehouse no-schemas" in sql1
    assert "LEFT JOIN dbo.customers AS r" in sql1
    assert "Source = Lakehouse.Contents([])," in m2
    assert f'#"Navigation 1" = Source{WS}' in m2
    assert f'#"Navigation 2" = #"Navigation 1"{LH}' in m2
    assert 'dbo_orders = #"Navigation 2"{[Id = "orders", ItemKind = "Table"]}[Data]' in m2
    assert 'dbo_customers = #"Navigation 2"{[Id = "customers", ItemKind = "Table"]}[Data]' in m2
    assert 'ItemKind = "Schema"' not in m2


def test_lakehouse_with_schemas_navigates_through_the_schema():
    _, sql1, m2, _ = roundtrip((FIXTURES / "lakehouse_schemas.m").read_text())
    assert "no-schemas" not in sql1
    assert "Source = Lakehouse.Contents([HierarchicalNavigation = true])," in m2
    assert '{[workspaceId = "."]}[Data]' in m2
    assert '{[lakehouseName = "SalesLakehouse"]}[Data]' in m2
    assert 'gold_Schema = #"Navigation 2"{[Id = "gold", ItemKind = "Schema"]}[Data]' in m2
    assert 'gold_orders = gold_Schema{[Id = "orders", ItemKind = "Table"]}[Data]' in m2


def test_hand_written_sql_on_a_lakehouse_shares_navigation():
    m_text = emit_m.emit(sql_to_ir(LAKEHOUSE + """
        SELECT o.region, c.segment, SUM(o.amount) AS revenue
        FROM gold.orders o JOIN gold.customers c ON o.customer_id = c.customer_id
        GROUP BY o.region, c.segment"""))
    q = m_to_ir(m_text)
    assert q.flags == [] and tables(q) == [("gold", "orders"), ("gold", "customers")]
    for key in ("workspaceId", "lakehouseId", 'ItemKind = "Schema"'):
        assert m_text.count(key) == 1


def test_bare_name_on_a_lakehouse_is_still_another_query():
    m_text = emit_m.emit(sql_to_ir(LAKEHOUSE + "SELECT o.id, c.tier FROM gold.orders o JOIN Customers c ON o.cid = c.cid"))
    assert 'Table.NestedJoin(gold_orders, {"cid"}, Customers,' in m_text


def test_no_schemas_marker_rejects_other_schemas():
    sql = LAKEHOUSE + "-- pbt:lakehouse no-schemas\nSELECT * FROM gold.orders"
    with pytest.raises(ir.Unsupported, match="no-schemas"):
        sql_to_ir(sql)


def test_lakehouse_files_are_kept_as_raw_m():
    src = f'''let
    Source = Lakehouse.Contents([]),
    N1 = Source{WS},
    N2 = N1{LH},
    Files = N2{{[Id = "Files", ItemKind = "Folder"]}}[Data],
    #"Kept First Rows" = Table.FirstN(Files, 5)
in
    #"Kept First Rows"'''
    q = m_to_ir(src)
    assert isinstance(q.steps[0].op, ir.SourcePrelude)
    assert q.connection is None
    m2 = emit_m.emit(sql_to_ir(emit_sql.emit(q)))
    assert 'Files = N2{[Id = "Files", ItemKind = "Folder"]}[Data]' in m2


def test_pyspark_reads_the_lakehouse_table():
    assert "spark.table('orders')" in emit_pyspark.emit(m_to_ir((FIXTURES / "lakehouse.m").read_text()))
    assert "spark.table('gold.orders')" in emit_pyspark.emit(m_to_ir((FIXTURES / "lakehouse_schemas.m").read_text()))


# ------------------------------------------------------- warehouse, SQL endpoint
def test_warehouse_keeps_parameters_in_the_connection():
    _, sql1, m2, _ = roundtrip((FIXTURES / "warehouse.m").read_text())
    assert ("-- pbt:connection Fabric.Warehouse([]){[workspaceId = WorkspaceId]}[Data]"
            "{[warehouseId = WarehouseId]}[Data]") in sql1
    assert "{[workspaceId = WorkspaceId]}[Data]" in m2
    assert '#"Navigation 2"{[Schema="sales",Item="orders"]}[Data]' in m2


def test_fabric_sql_endpoint_through_sql_database():
    src = '''let
    Source = Sql.Database("example.datawarehouse.fabric.microsoft.com", "SalesLakehouse"),
    dbo_orders = Source{[Schema="dbo",Item="orders"]}[Data]
in
    dbo_orders'''
    q, sql1, m2, _ = roundtrip(src)
    assert q.status == "full" and "FROM dbo.orders" in sql1
    assert m2 == src


def test_sql_databases_navigates_to_the_database_first():
    src = '''let
    Source = Sql.Databases("srv"),
    #"Sales DW" = Source{[Name="Sales DW"]}[Data],
    dbo_Orders = #"Sales DW"{[Schema="dbo",Item="Orders"]}[Data],
    dbo_Customers = #"Sales DW"{[Schema="dbo",Item="Customers"]}[Data],
    #"Merged Queries" = Table.NestedJoin(dbo_Orders, {"cid"}, dbo_Customers, {"cid"}, "c", JoinKind.Inner),
    #"Expanded c" = Table.ExpandTableColumn(#"Merged Queries", "c", {"tier"}, {"tier"})
in
    #"Expanded c"'''
    q, sql1, m2, sql3 = roundtrip(src)
    assert q.status == "full", q.flags
    assert '-- pbt:connection Sql.Databases("srv"){[Name="Sales DW"]}[Data]' in sql1
    assert "FROM dbo.Orders" in sql1
    assert '#"Sales DW" = Source{[Name="Sales DW"]}[Data]' in m2
    assert 'dbo_Orders = #"Sales DW"{[Schema="dbo",Item="Orders"]}[Data]' in m2
    assert sql1 == sql3


def test_two_databases_in_one_query_lose_nothing():
    src = '''let
    Source = Sql.Databases("srv"),
    A = Source{[Name="A"]}[Data],
    B = Source{[Name="B"]}[Data],
    t = A{[Schema="dbo",Item="t"]}[Data],
    u = B{[Schema="dbo",Item="u"]}[Data],
    #"Kept First Rows" = Table.FirstN(u, 5)
in
    #"Kept First Rows"'''
    q, _, m2, _ = roundtrip(src)
    assert isinstance(q.steps[0].op, ir.SourcePrelude)
    for line in src.splitlines()[1:-2]:
        assert line.strip().rstrip(",") in m2


# ------------------------------------------------------------------- mistakes
@pytest.mark.parametrize("connection, expected", [
    ("Lakehouse.Contents([])", 'lakehouseId = "..."'),
    (f"Lakehouse.Contents([]){WS}", 'lakehouseId = "..."'),
    (f"Lakehouse.Contents([]){WS}{WH}", 'lakehouseId = "..."'),
    ("Fabric.Warehouse([])", 'warehouseId = "..."'),
    ('Sql.Databases("srv")', 'Name = "..."'),
    ("Lakehouse.Contents([", "pbt:connection"),
])
def test_incomplete_connection_is_explained(connection, expected):
    with pytest.raises(ValueError) as exc:
        emit_m.emit(sql_to_ir(f"-- pbt:connection {connection}\nSELECT * FROM dbo.orders"))
    assert expected in str(exc.value)


def test_three_part_name_on_fabric_is_explained():
    with pytest.raises(ir.Unsupported, match="Databricks connection"):
        sql_to_ir(WAREHOUSE + "SELECT * FROM SalesWarehouse.dbo.orders")
