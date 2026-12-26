"""Hand-written SQL -> M."""

import pytest

from pbt import ir
from pbt.emit import m as emit_m
from pbt.m.parser import parse
from pbt.m.to_ir import m_to_ir
from pbt.sql.to_ir import sql_to_ir

CONN = '-- pbt:connection Sql.Database("srv", "db")\n'


def to_m(sql: str) -> str:
    m_text = emit_m.emit(sql_to_ir(sql))
    parse(m_text)
    # Whatever pbt writes, pbt must be able to read back without flags.
    assert m_to_ir(m_text).flags == []
    return m_text


def test_group_join_having_order_limit():
    m_text = to_m(CONN + """
        SELECT o.Region, c.Tier AS CustomerTier, SUM(o.Sales * o.Qty) AS Revenue
        FROM dbo.Orders o LEFT JOIN dbo.Customers c ON o.CustomerID = c.CustomerID
        WHERE o.Year = 2026 AND o.Product LIKE 'Bike%'
        GROUP BY o.Region, c.Tier
        HAVING SUM(o.Sales * o.Qty) > 1000
        ORDER BY Revenue DESC
        LIMIT 10""")
    assert 'Table.NestedJoin(dbo_Orders, {"CustomerID"}, dbo_Customers' in m_text
    # dbo.Orders may have its own Tier, so the expand uses a temporary name until the grouping is done.
    assert '"dbo_Customers", {"Tier"}, {"c.Tier"})' in m_text
    assert 'Table.Group(#"Added Custom", {"Region", "c.Tier"}' in m_text
    assert '{{"c.Tier", "CustomerTier"}}' in m_text
    assert 'Text.StartsWith([Product], "Bike")' in m_text
    assert "List.Sum([__pbt_agg1])" in m_text
    assert "each [Revenue] > 1000" in m_text
    assert "Table.FirstN" in m_text


def test_projection_with_expressions_and_renames():
    m_text = to_m("""SELECT Name AS FullName, UPPER(TRIM(Name)) AS Clean,
                      CASE WHEN Score >= 50 THEN 'Pass' ELSE 'Fail' END AS Result
                      FROM People WHERE Deleted IS NULL""")
    assert "Table.SelectRows(People, each [Deleted] = null)" in m_text
    # pbt can't see People's columns, so it may already have a Clean: added under a temporary name.
    assert '"__pbt_Clean", each Text.Upper(Text.Trim([Name]))' in m_text
    assert 'if [Score] >= 50 then "Pass" else "Fail"' in m_text
    assert '{"Name", "FullName"}' in m_text
    assert '{"__pbt_Clean", "Clean"}' in m_text and '{"__pbt_Result", "Result"}' in m_text


def test_select_star_except_and_casts():
    m_text = to_m("SELECT * EXCEPT (Notes, Amount), CAST(Amount AS BIGINT) AS Amount, Amount * 2 AS Doubled FROM Sales")
    assert 'Table.TransformColumnTypes(Sales, {{"Amount", Int64.Type}})' in m_text
    assert 'Table.RemoveColumns' in m_text and '{"Notes"}' in m_text


def test_count_star_and_distinct():
    m_text = to_m("SELECT DISTINCT Region FROM Sales")
    assert "Table.Distinct" in m_text
    m_text = to_m("SELECT Region, COUNT(*) AS N FROM Sales GROUP BY Region")
    assert "Table.RowCount(_)" in m_text


def test_missing_connection_is_explained():
    with pytest.raises(ValueError, match="pbt:connection"):
        emit_m.emit(sql_to_ir("SELECT * FROM dbo.Orders WHERE x = 1"))


@pytest.mark.parametrize("sql, reason", [
    # ROW_NUMBER() OVER (ORDER BY b) now becomes an index column (tests/test_index.py);
    # other window functions are still refused.
    ("SELECT a, SUM(b) OVER (ORDER BY a) AS running FROM t", "only ROW_NUMBER()"),
    ("SELECT * FROM a EXCEPT SELECT * FROM b", "EXCEPT"),
    ("SELECT * FROM a JOIN b ON a.k = b.k", "doesn't know b's columns"),
    ("SELECT a FROM t WHERE a = NULL", "IS NULL"),
    ("SELECT a FROM t WHERE b IN (SELECT b FROM u)", "subquery"),
    ("SELECT a FROM t WHERE a LIKE 'a_c'", "LIKE"),
    ("SELECT a, b FROM t GROUP BY a", "neither grouped nor aggregated"),
    ("SELECT ROUND(SUM(x), 2) AS s FROM t", "later step"),
    ("SELECT a FROM c.s.t", "three-part"),
])
def test_unsupported_sql_explains(sql, reason):
    with pytest.raises(ir.Unsupported) as exc:
        emit_m.emit(sql_to_ir(sql))
    assert reason.lower() in exc.value.reason.lower()
