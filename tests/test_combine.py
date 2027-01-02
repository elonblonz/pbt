"""Append queries: Table.Combine <-> UNION ALL (and UNION -> Combine + Distinct)."""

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
CONN = '-- pbt:connection Sql.Database("srv", "db")\n'


def roundtrip(m_text: str, name: str = "q"):
    q1 = m_to_ir(m_text, name)
    sql1 = emit_sql.emit(q1)
    m2 = emit_m.emit(sql_to_ir(sql1))
    q3 = m_to_ir(m2, name)
    sql3 = emit_sql.emit(q3)
    return q1, sql1, m2, sql3


def to_m(sql: str) -> str:
    m_text = emit_m.emit(sql_to_ir(sql))
    parse(m_text)
    assert m_to_ir(m_text).flags == []
    return m_text


def combines(q: ir.Query) -> list[ir.Step]:
    return [s for s in q.steps if isinstance(s.op, ir.Combine)]


# ------------------------------------------------------------------ M -> SQL -> M
def test_fixture_appends_convert_fully_and_round_trip():
    q, sql1, m2, sql3 = roundtrip((FIXTURES / "append.m").read_text())
    assert q.status == "full", q.flags
    [step] = combines(q)
    assert step.name == "Appended Query"
    assert step.input == "Filtered Rows"
    assert step.op.others == ["Sales 2025", "Sales Archive"]
    assert sql1 == sql3
    parse(m2)
    body = "\n".join(l for l in sql1.splitlines() if not l.startswith("--"))
    sqlglot.parse_one(body, read="databricks")


def test_sql_is_union_all_of_each_input():
    _, sql1, _, _ = roundtrip((FIXTURES / "append.m").read_text())
    flat = " ".join(sql1.split())
    assert "FROM `Filtered Rows` UNION ALL SELECT * FROM `Sales 2025` UNION ALL SELECT * FROM `Sales Archive`" in flat


def test_m_is_rebuilt_as_table_combine():
    _, _, m2, _ = roundtrip((FIXTURES / "append.m").read_text())
    assert '#"Appended Query" = Table.Combine({#"Filtered Rows", #"Sales 2025", #"Sales Archive"})' in m2
    # Other queries are referenced, not redefined.
    assert '#"Sales 2025" =' not in m2


def test_by_name_vs_by_position_is_warned_about():
    q = m_to_ir((FIXTURES / "append.m").read_text())
    assert any("Appended Query" in w and "by position" in w for w in q.warnings)
    assert "-- pbt:warning Appended Query" in emit_sql.emit(q)


def test_combine_as_first_step_of_a_query():
    m_text = '''let
    Source = Table.Combine({North, South})
in
    Source'''
    q, sql1, m2, sql3 = roundtrip(m_text)
    assert q.status == "full", q.flags
    assert [type(s.op) for s in q.steps] == [ir.SourceQuery, ir.SourceQuery, ir.Combine]
    assert sql1 == sql3
    assert "Source = Table.Combine({North, South})" in m2


def test_pyspark_uses_union_by_name():
    py = emit_pyspark.emit(m_to_ir((FIXTURES / "append.m").read_text()))
    assert ".unionByName(sales_2025, allowMissingColumns=True)" in py
    assert ".unionByName(sales_archive, allowMissingColumns=True)" in py


@pytest.mark.parametrize("step, reason", [
    ('Table.Combine({dbo_T, Other}, {"A", "B"})', "column list"),
    ("Table.Combine(Tables)", "literal list"),
    ("Table.Combine({dbo_T})", "single table"),
])
def test_unsupported_combine_shapes_are_flagged(step, reason):
    m_text = f'''let
    Source = Sql.Database("srv", "db"),
    dbo_T = Source{{[Schema="dbo",Item="T"]}}[Data],
    Step = {step}
in
    Step'''
    q = m_to_ir(m_text)
    assert q.flags and q.flags[0].step == "Step"
    assert reason in q.flags[0].reason
    assert step in emit_m.emit(sql_to_ir(emit_sql.emit(q)))  # kept as raw M


# ----------------------------------------------------------- hand-written SQL -> M
def test_union_all_of_tables_and_queries():
    m_text = to_m(CONN + """
        SELECT * FROM dbo.Orders2025
        UNION ALL SELECT * FROM dbo.Orders2026
        UNION ALL SELECT * FROM `Manual Orders`""")
    assert ('#"Appended Query" = Table.Combine({dbo_Orders2025, dbo_Orders2026, #"Manual Orders"})'
            in m_text)


def test_union_distinct_becomes_combine_then_remove_duplicates():
    m_text = to_m("SELECT * FROM A UNION SELECT * FROM B")
    assert "Table.Combine({A, B})" in m_text
    assert 'Table.Distinct(#"Appended Query")' in m_text


def test_union_branches_with_filters_become_their_own_steps():
    m_text = to_m(CONN + """
        SELECT Region, Sales FROM dbo.Orders WHERE Year = 2025
        UNION ALL
        SELECT Region, Sales FROM dbo.Orders WHERE Year = 2026""")
    # One source step, shared by both branches.
    assert m_text.count('Source{[Schema="dbo",Item="Orders"]}') == 1
    assert "each [Year] = 2025" in m_text and "each [Year] = 2026" in m_text
    assert 'Table.Combine({#"Selected Columns", #"Selected Columns1"})' in m_text


def test_union_inside_a_cte_takes_the_cte_name():
    m_text = to_m("""
        WITH `All Sales` AS (SELECT * FROM North UNION ALL SELECT * FROM South)
        SELECT * FROM `All Sales` WHERE Amount > 0""")
    assert '#"All Sales" = Table.Combine({North, South})' in m_text
    assert 'Table.SelectRows(#"All Sales", each [Amount] > 0)' in m_text


def test_order_by_and_limit_on_a_union():
    m_text = to_m("SELECT * FROM A UNION ALL SELECT * FROM B ORDER BY Amount DESC LIMIT 5")
    assert 'Table.Sort(#"Appended Query", {{"Amount", Order.Descending}})' in m_text
    assert "Table.FirstN" in m_text


def test_mixed_union_and_union_all_keep_their_meaning():
    # (A UNION ALL B) UNION C: duplicates are removed from the whole result.
    q = sql_to_ir("SELECT * FROM A UNION ALL SELECT * FROM B UNION SELECT * FROM C")
    ops = [type(s.op) for s in q.steps if not isinstance(s.op, ir.SOURCE_OPS)]
    assert ops == [ir.Combine, ir.Combine, ir.Distinct]
    inner, outer = combines(q)
    assert inner.input == "A" and inner.op.others == ["B"]
    assert outer.input == inner.name and outer.op.others == ["C"]


def test_union_all_by_name_is_accepted():
    m_text = to_m("SELECT * FROM A UNION ALL BY NAME SELECT * FROM B")
    assert "Table.Combine({A, B})" in m_text


def test_positional_union_with_different_column_names_is_rejected():
    with pytest.raises(ir.Unsupported, match="by position"):
        sql_to_ir("SELECT a, b FROM T1 UNION ALL SELECT b, a FROM T2")


def test_positional_union_with_matching_aliases_is_fine():
    m_text = to_m("SELECT x AS a, y AS b FROM T1 UNION ALL SELECT a, b FROM T2")
    assert "Table.Combine(" in m_text


@pytest.mark.parametrize("sql, match", [
    ("SELECT * FROM A EXCEPT SELECT * FROM B", "EXCEPT is not supported"),
    ("SELECT * FROM A INTERSECT SELECT * FROM B", "INTERSECT is not supported"),
    ("WITH x AS (SELECT * FROM A EXCEPT SELECT * FROM B) SELECT * FROM x", "EXCEPT is not supported"),
])
def test_other_set_operations_explain_themselves(sql, match):
    with pytest.raises(ir.Unsupported, match=match):
        sql_to_ir(sql)
