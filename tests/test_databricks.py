"""Databricks (Unity Catalog) sources: Name/Kind navigation <-> catalog.schema.table."""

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
CONN_M = ('Databricks.Catalogs("adb-1111111111111111.1.azuredatabricks.net", '
          '"/sql/1.0/warehouses/0000000000000000", '
          '[Catalog=null, Database=null, EnableAutomaticProxyDiscovery=null])')
CONN = f"-- pbt:connection {CONN_M}\n"


def roundtrip(m_text: str, name: str = "q"):
    q1 = m_to_ir(m_text, name)
    sql1 = emit_sql.emit(q1)
    m2 = emit_m.emit(sql_to_ir(sql1))
    q3 = m_to_ir(m2, name)
    sql3 = emit_sql.emit(q3)
    return q1, sql1, m2, sql3


def sources(q: ir.Query) -> list[ir.SourceTable]:
    return [s.op for s in q.steps if isinstance(s.op, ir.SourceTable)]


def test_fixture_converts_fully_to_three_part_names():
    q, sql1, m2, sql3 = roundtrip((FIXTURES / "databricks.m").read_text())
    assert q.status == "full", q.flags
    assert ir.is_databricks(q.connection)
    tables = sources(q)
    assert [(t.catalog, t.schema, t.table, t.kind) for t in tables] == [
        ("main", "sales", "orders", "Table"), ("main", "sales", "v_customers", "View")]
    assert "FROM main.sales.orders" in sql1
    assert "LEFT JOIN main.sales.v_customers AS r" in sql1
    assert "-- pbt:view main.sales.v_customers" in sql1
    body = "\n".join(l for l in sql1.splitlines() if not l.startswith("--"))
    sqlglot.parse_one(body, read="databricks")
    assert sql1 == sql3
    parse(m2)


def test_navigation_steps_are_rebuilt_power_query_style():
    _, _, m2, _ = roundtrip((FIXTURES / "databricks.m").read_text())
    assert 'main_Database = Source{[Name="main",Kind="Database"]}[Data]' in m2
    assert 'sales_Schema = main_Database{[Name="sales",Kind="Schema"]}[Data]' in m2
    assert 'orders_Table = sales_Schema{[Name="orders",Kind="Table"]}[Data]' in m2
    assert 'v_customers_View = sales_Schema{[Name="v_customers",Kind="View"]}[Data]' in m2
    # Catalog and schema steps are shared, not repeated per table.
    assert m2.count('Kind="Database"') == 1 and m2.count('Kind="Schema"') == 1


def test_step_names_survive_roundtrip():
    q1, _, m2, _ = roundtrip((FIXTURES / "databricks.m").read_text())
    q2 = m_to_ir(m2)
    assert {s.name for s in q1.steps} == {s.name for s in q2.steps}


def test_chained_navigation_in_one_step():
    src = f'''let
    Source = {CONN_M},
    orders = Source{{[Name="main",Kind="Database"]}}[Data]{{[Name="sales",Kind="Schema"]}}[Data]{{[Name="orders",Kind="Table"]}}[Data],
    #"Kept First Rows" = Table.FirstN(orders, 10)
in
    #"Kept First Rows"'''
    q1, sql1, _, sql3 = roundtrip(src)
    assert q1.status == "full", q1.flags
    assert "FROM main.sales.orders" in sql1
    assert sql1 == sql3


def test_multicloud_connector_and_quoted_names():
    src = '''let
    Source = DatabricksMultiCloud.Catalogs("host.cloud.databricks.com", "/sql/1.0/warehouses/abc", [Catalog=null, Database=null]),
    #"dev catalog_Database" = Source{[Name="dev catalog",Kind="Database"]}[Data],
    #"raw-data_Schema" = #"dev catalog_Database"{[Name="raw-data",Kind="Schema"]}[Data],
    #"order lines_Table" = #"raw-data_Schema"{[Name="order lines",Kind="Table"]}[Data]
in
    #"order lines_Table"'''
    q1, sql1, m2, sql3 = roundtrip(src)
    assert q1.status == "full", q1.flags
    assert "FROM `dev catalog`.`raw-data`.`order lines`" in sql1
    assert m2.strip() == src.strip()
    assert sql1 == sql3


def test_hand_written_sql_joins_two_unity_catalog_tables():
    m_text = emit_m.emit(sql_to_ir(CONN + """
        SELECT o.region, c.segment, SUM(o.amount) AS revenue
        FROM main.sales.orders o
        JOIN main.sales.customers c ON o.customer_id = c.customer_id
        GROUP BY o.region, c.segment"""))
    parse(m_text)
    assert m_to_ir(m_text).flags == []
    assert m_text.count('Kind="Database"') == 1
    assert 'customers_Table = sales_Schema{[Name="customers",Kind="Table"]}[Data]' in m_text
    assert "Table.NestedJoin(orders_Table" in m_text


def test_tables_in_different_catalogs_get_their_own_navigation():
    m_text = emit_m.emit(sql_to_ir(CONN + """
        SELECT a.id, b.label FROM prod.sales.orders a
        LEFT JOIN ref.lookups.labels b ON a.label_id = b.label_id"""))
    assert 'prod_Database = Source{[Name="prod",Kind="Database"]}[Data]' in m_text
    assert 'ref_Database = Source{[Name="ref",Kind="Database"]}[Data]' in m_text
    assert 'lookups_Schema = ref_Database{[Name="lookups",Kind="Schema"]}[Data]' in m_text


def test_pyspark_reads_three_part_name():
    q = m_to_ir((FIXTURES / "databricks.m").read_text())
    assert "spark.table('main.sales.orders')" in emit_pyspark.emit(q)


@pytest.mark.parametrize("sql, reason", [
    ("SELECT * FROM main.sales.orders", "Databricks connection"),
    (CONN + "SELECT * FROM sales.orders", "catalog.schema.table"),
])
def test_wrong_name_shape_for_connection_is_explained(sql, reason):
    with pytest.raises(ir.Unsupported) as exc:
        sql_to_ir(sql)
    assert reason in exc.value.reason


def test_three_part_name_on_sql_server_connection_is_explained():
    sql = '-- pbt:connection Sql.Database("srv", "db")\nSELECT * FROM main.sales.orders'
    with pytest.raises(ir.Unsupported, match="Databricks connection"):
        sql_to_ir(sql)


def test_unrecognised_navigation_is_kept_as_raw_m():
    # Navigation without Kind isn't the Unity Catalog shape: keep it all as source M.
    src = f'''let
    Source = {CONN_M},
    main = Source{{[Name="main"]}}[Data],
    #"Kept First Rows" = Table.FirstN(main, 5)
in
    #"Kept First Rows"'''
    q = m_to_ir(src)
    assert isinstance(q.steps[0].op, ir.SourcePrelude)
    assert q.connection is None
    m2 = emit_m.emit(sql_to_ir(emit_sql.emit(q)))
    assert 'Source{[Name="main"]}[Data]' in m2


def test_query_that_stops_at_a_schema_is_kept_as_m():
    src = f'''let
    Source = {CONN_M},
    main_Database = Source{{[Name="main",Kind="Database"]}}[Data],
    sales_Schema = main_Database{{[Name="sales",Kind="Schema"]}}[Data]
in
    sales_Schema'''
    q = m_to_ir(src)
    assert q.flags
    m2 = emit_m.emit(sql_to_ir(emit_sql.emit(q)))
    parse(m2)
    assert 'Kind="Schema"' in m2


def test_sql_server_navigation_unchanged():
    src = '''let
    Source = Sql.Database("srv", "db"),
    dbo_T = Source{[Schema="dbo",Item="T"]}[Data]
in
    dbo_T'''
    q = m_to_ir(src)
    assert [(t.catalog, t.schema, t.table) for t in sources(q)] == [(None, "dbo", "T")]
    assert "FROM dbo.T" in emit_sql.emit(q)
