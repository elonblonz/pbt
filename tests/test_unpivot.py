"""Unpivot: Table.Unpivot <-> Spark UNPIVOT (value FOR attribute IN (...))."""

import pytest
import sqlglot

from pbt import ir
from pbt.columns import step_columns
from pbt.emit import m as emit_m
from pbt.emit import pyspark as emit_pyspark
from pbt.emit import sql as emit_sql
from pbt.m.parser import parse
from pbt.m.to_ir import m_to_ir
from pbt.sql.to_ir import sql_to_ir

from plan_runner import Table, run

CONN = '-- pbt:connection Sql.Database("srv", "db")\n'

HEAD = '''let
    Source = Sql.Database("srv", "db"),
    dbo_Budget = Source{[Schema="dbo",Item="Budget"]}[Data],
'''

UNPIVOT = HEAD + '''    #"Unpivoted Only Selected Columns" = Table.Unpivot(dbo_Budget, {"Jan", "Feb", "Mar 2026"}, "Month", "Amount"),
    #"Filtered Rows" = Table.SelectRows(#"Unpivoted Only Selected Columns", each [Amount] > 0)
in
    #"Filtered Rows"'''


def roundtrip(m_text: str, name: str = "q"):
    q1 = m_to_ir(m_text, name)
    sql1 = emit_sql.emit(q1)
    m2 = emit_m.emit(sql_to_ir(sql1))
    sql3 = emit_sql.emit(m_to_ir(m2, name))
    return q1, sql1, m2, sql3


def sql_body(sql: str) -> str:
    return "\n".join(l for l in sql.splitlines() if not l.startswith("--"))


def flat(text: str) -> str:
    return " ".join(text.split())


def unpivots(q: ir.Query) -> list[ir.Step]:
    return [s for s in q.steps if isinstance(s.op, ir.Unpivot)]


BUDGET = Table(["Dept", "Jan", "Feb", "Region"], [
    ("Sales", 10, None, "North"),
    ("Ops", None, 5, "South"),
    ("IT", None, None, "East"),
])


# ------------------------------------------------------------------ semantics
def test_nulls_are_left_out_and_the_new_columns_go_last():
    q = sql_to_ir(CONN + "SELECT * FROM dbo.Budget UNPIVOT (Amount FOR Month IN (Jan, Feb))")
    out = run(q, {"dbo.Budget": BUDGET})
    assert out.columns == ["Dept", "Region", "Month", "Amount"]
    assert out.tuples() == [("Sales", "North", "Jan", 10), ("Ops", "South", "Feb", 5)]


def test_columns_after_an_unpivot():
    assert ir.unpivot(["Dept", "Jan", "Feb", "Region"], ir.Unpivot(["Jan", "Feb"], "Month", "Amount")) \
        == ["Dept", "Region", "Month", "Amount"]


# ---------------------------------------------------------------- M -> SQL -> M
def test_unpivot_converts_and_the_steps_after_it_too():
    q, sql1, m2, sql3 = roundtrip(UNPIVOT)
    assert q.status == "full", q.flags
    assert q.tail is None
    [step] = unpivots(q)
    assert step.op == ir.Unpivot(["Jan", "Feb", "Mar 2026"], "Month", "Amount")
    assert sql1 == sql3
    sqlglot.parse_one(sql_body(sql1), read="databricks")


def test_sql_uses_unpivot_with_its_default_exclude_nulls():
    _, sql1, _, _ = roundtrip(UNPIVOT)
    assert "FROM dbo.Budget UNPIVOT(Amount FOR `Month` IN (Jan, Feb, `Mar 2026`))" in flat(sql1)
    assert "INCLUDE NULLS" not in sql1


def test_m_comes_back_unchanged():
    _, _, m2, _ = roundtrip(UNPIVOT)
    assert m2.strip() == UNPIVOT.strip()
    parse(m2)


def test_unpivot_as_the_last_step_of_another_step():
    m_text = HEAD + '''    #"Removed Columns" = Table.RemoveColumns(dbo_Budget, {"Notes"}),
    #"Unpivoted Columns" = Table.Unpivot(#"Removed Columns", {"Q1", "Q2"}, "Attribute", "Value")
in
    #"Unpivoted Columns"'''
    q, sql1, m2, sql3 = roundtrip(m_text)
    assert q.status == "full"
    assert sql1 == sql3
    assert m2.strip() == m_text.strip()


def test_a_single_column_written_as_text():
    m_text = HEAD + '''    #"Unpivoted Columns" = Table.Unpivot(dbo_Budget, "Jan", "Attribute", "Value")
in
    #"Unpivoted Columns"'''
    q, _, m2, _ = roundtrip(m_text)
    assert unpivots(q)[0].op.columns == ["Jan"]
    assert 'Table.Unpivot(dbo_Budget, {"Jan"}, "Attribute", "Value")' in m2


def test_steps_after_an_unpivot_see_its_columns():
    m_text = HEAD + '''    #"Removed Other Columns" = Table.SelectColumns(dbo_Budget, {"Dept", "Jan", "Feb"}),
    #"Unpivoted Columns" = Table.Unpivot(#"Removed Other Columns", {"Jan", "Feb"}, "Month", "Amount")
in
    #"Unpivoted Columns"'''
    q = m_to_ir(m_text)
    cols = step_columns(q, "Unpivoted Columns")
    assert cols.complete and cols.names == ["Dept", "Month", "Amount"]


def test_columns_on_a_table_pbt_cant_see():
    q = m_to_ir(UNPIVOT)
    cols = step_columns(q, "Unpivoted Only Selected Columns")
    assert not cols.complete
    assert cols.names == ["Month", "Amount"]
    assert {"Jan", "Feb", "Mar 2026"} <= cols.gone


@pytest.mark.parametrize("step, reason", [
    ('Table.Unpivot(dbo_Budget, {"Jan", "Jan"}, "A", "V")', "twice"),
    ('Table.Unpivot(dbo_Budget, {}, "A", "V")', "no columns"),
    ('Table.Unpivot(dbo_Budget, {"Jan"}, "X", "X")', "both X"),
    ('Table.Unpivot(dbo_Budget, List.RemoveItems(Table.ColumnNames(dbo_Budget), {"Dept"}), "A", "V")',
     "expected a list"),
])
def test_unpivots_pbt_flags(step, reason):
    q = m_to_ir(HEAD + f"    #\"Unpivoted Columns\" = {step}\nin\n    #\"Unpivoted Columns\"")
    assert q.flags and reason in q.flags[0].reason
    assert q.tail is not None  # kept as raw M


def test_pyspark_drops_nulls_like_power_query():
    py = emit_pyspark.emit(m_to_ir(UNPIVOT))
    assert ("dbo_budget.unpivot([c for c in dbo_budget.columns if c not in ('Jan', 'Feb', 'Mar 2026',)], "
            "['Jan', 'Feb', 'Mar 2026'], 'Month', 'Amount').where(F.col('Amount').isNotNull())") in py
    compile(py, "<pyspark>", "exec")


# ------------------------------------------------------------- hand-written SQL
def test_hand_written_unpivot_becomes_table_unpivot():
    q = sql_to_ir(CONN + "SELECT Dept, Month, Amount FROM dbo.Budget UNPIVOT (Amount FOR Month IN (Jan, Feb))")
    assert q.flags == []
    m = emit_m.emit(q)
    assert '#"Unpivoted Columns" = Table.Unpivot(dbo_Budget, {"Jan", "Feb"}, "Month", "Amount")' in m
    assert 'Table.SelectColumns(#"Unpivoted Columns", {"Dept", "Month", "Amount"})' in m
    out = run(q, {"dbo.Budget": BUDGET})
    assert out.tuples() == [("Sales", "Jan", 10), ("Ops", "Feb", 5)]


def test_unpivot_in_a_cte_takes_the_cte_name():
    q = sql_to_ir(CONN + """WITH Kept AS (SELECT Dept, Jan, Feb FROM dbo.Budget),
    `By Month` AS (SELECT * FROM Kept UNPIVOT (Amount FOR Month IN (Jan, Feb)))
    SELECT * FROM `By Month` WHERE Amount > 1""")
    assert q.flags == []
    m = emit_m.emit(q)
    assert '#"By Month" = Table.Unpivot(Kept, {"Jan", "Feb"}, "Month", "Amount")' in m
    assert run(q, {"dbo.Budget": BUDGET}).tuples() == [("Sales", "Jan", 10), ("Ops", "Feb", 5)]


def test_unpivot_with_an_alias_and_qualified_columns():
    q = sql_to_ir(CONN + "SELECT u.Dept, u.Amount FROM dbo.Budget b "
                         "UNPIVOT (Amount FOR Month IN (b.Jan, b.Feb)) AS u WHERE u.Amount > 6")
    assert q.flags == []
    assert run(q, {"dbo.Budget": BUDGET}).tuples() == [("Sales", 10)]


def test_unpivot_on_a_subquery():
    q = sql_to_ir(CONN + "SELECT * FROM (SELECT Dept, Jan, Feb FROM dbo.Budget) "
                         "UNPIVOT (Amount FOR Month IN (Jan, Feb))")
    assert q.flags == []
    out = run(q, {"dbo.Budget": BUDGET})
    assert out.columns == ["Dept", "Month", "Amount"]


def test_unpivot_on_the_joined_table():
    q = sql_to_ir(CONN + """WITH Depts AS (SELECT Dept, Jan, Feb FROM dbo.Budget)
    SELECT t.Dept, Month, Amount, t.Manager FROM dbo.Teams t
    JOIN Depts UNPIVOT (Amount FOR Month IN (Jan, Feb)) AS u ON t.Dept = u.Dept""")
    assert q.flags == [], q.flags
    teams = Table(["Dept", "Manager"], [("Sales", "Ana"), ("Ops", "Bo")])
    out = run(q, {"dbo.Budget": BUDGET, "dbo.Teams": teams})
    assert out.columns == ["Dept", "Month", "Amount", "Manager"]
    assert sorted(out.tuples()) == [("Ops", "Feb", 5, "Bo"), ("Sales", "Jan", 10, "Ana")]


def test_hand_written_sql_round_trips():
    sql = CONN + "SELECT * FROM dbo.Budget UNPIVOT (Amount FOR Month IN (Jan, Feb))"
    m = emit_m.emit(sql_to_ir(sql, "q"))
    q = m_to_ir(m, "q")
    assert q.status == "full"
    assert "UNPIVOT(Amount FOR `Month` IN (Jan, Feb))" in flat(emit_sql.emit(q))


@pytest.mark.parametrize("sql, reason", [
    ("SELECT * FROM dbo.Budget UNPIVOT INCLUDE NULLS (Amount FOR Month IN (Jan, Feb))", "INCLUDE NULLS"),
    ("SELECT * FROM dbo.Budget UNPIVOT ((A, B) FOR Month IN ((Jan, Feb) AS x, (Mar, Apr) AS y))",
     "several value columns"),
    ("SELECT * FROM dbo.Budget UNPIVOT (Amount FOR Month IN (Jan AS January, Feb))", "rename the column"),
    ("SELECT * FROM dbo.Budget UNPIVOT (Amount FOR Month IN (Jan, Jan))", "twice"),
    ("SELECT * FROM dbo.Budget UNPIVOT (Month FOR Month IN (Jan, Feb))", "both Month"),
    ("SELECT * FROM dbo.Budget PIVOT (SUM(Amount) FOR Month IN ('Jan', 'Feb'))", "PIVOT is not supported"),
    ("WITH k AS (SELECT Dept, Jan FROM dbo.Budget) SELECT * FROM k UNPIVOT (A FOR M IN (Jan, Feb))",
     "no column Feb"),
    ("WITH k AS (SELECT Dept, Jan FROM dbo.Budget) SELECT * FROM k UNPIVOT (Dept FOR M IN (Jan))",
     "already has a column Dept"),
    ("SELECT * FROM (SELECT * EXCEPT (Feb) FROM dbo.Budget) UNPIVOT (A FOR M IN (Jan, Feb))",
     "Feb was removed"),
])
def test_unpivots_pbt_refuses(sql, reason):
    with pytest.raises(ir.Unsupported) as exc:
        sql_to_ir(CONN + sql)
    assert reason in exc.value.reason


def test_pivot_is_no_longer_silently_dropped():
    # It used to build M that returned the table as it was.
    with pytest.raises(ir.Unsupported, match="PIVOT"):
        sql_to_ir(CONN + "SELECT * FROM dbo.Budget PIVOT (SUM(Amount) FOR Month IN ('Jan', 'Feb'))")


# ------------------------------------------------- Table.UnpivotOtherColumns
OTHERS_KNOWN = HEAD + '''    #"Removed Other Columns" = Table.SelectColumns(dbo_Budget, {"Dept", "Jan", "Feb", "Region"}),
    #"Unpivoted Other Columns" = Table.UnpivotOtherColumns(#"Removed Other Columns", {"Dept", "Region"}, "Month", "Amount")
in
    #"Unpivoted Other Columns"'''


def test_unpivot_others_converts_when_pbt_sees_every_column():
    q, sql1, m2, sql3 = roundtrip(OTHERS_KNOWN)
    assert q.status == "full", q.flags
    [step] = unpivots(q)
    assert step.op == ir.Unpivot(["Jan", "Feb"], "Month", "Amount", keep=["Dept", "Region"])
    assert "UNPIVOT(Amount FOR `Month` IN (Jan, Feb))" in flat(sql1)
    assert '-- pbt:unpivot-others Unpivoted Other Columns keep {"Dept", "Region"}' in sql1
    assert m2.strip() == OTHERS_KNOWN.strip()
    assert sql1 == sql3


def test_unpivot_others_keeps_columns_in_table_order():
    m_text = OTHERS_KNOWN.replace('{"Dept", "Region"}, "Month"', '{"Region", "Dept"}, "Month"')
    _, _, m2, _ = roundtrip(m_text)
    assert 'Table.UnpivotOtherColumns(#"Removed Other Columns", {"Dept", "Region"}, "Month", "Amount")' in m2


def test_unpivot_others_gives_the_same_rows_as_m():
    q = m_to_ir(OTHERS_KNOWN)
    expected = run(q, {"dbo.Budget": BUDGET})
    rebuilt = run(sql_to_ir(emit_sql.emit(q)), {"dbo.Budget": BUDGET})
    assert expected.columns == rebuilt.columns == ["Dept", "Region", "Month", "Amount"]
    assert expected.tuples() == rebuilt.tuples() == [("Sales", "North", "Jan", 10), ("Ops", "South", "Feb", 5)]


def test_unpivot_others_on_a_table_pbt_cant_see_stays_m():
    m_text = HEAD + '''    #"Unpivoted Other Columns" = Table.UnpivotOtherColumns(dbo_Budget, {"Dept"}, "Month", "Amount")
in
    #"Unpivoted Other Columns"'''
    q = m_to_ir(m_text)
    assert q.status == "failed"
    assert "can't see them for dbo_Budget" in q.flags[0].reason


def test_unpivot_others_on_another_query_uses_the_model():
    m_text = '''let
    Source = #"Budget Raw",
    #"Unpivoted Other Columns" = Table.UnpivotOtherColumns(Source, {"Dept"}, "Month", "Amount")
in
    #"Unpivoted Other Columns"'''
    lookup = {"Budget Raw": ["Dept", "Jan", "Feb"]}.get
    assert m_to_ir(m_text).status == "failed"
    q = m_to_ir(m_text, "q", lookup)
    assert q.status == "full", q.flags
    sql = emit_sql.emit(q)
    assert "UNPIVOT(Amount FOR `Month` IN (Jan, Feb))" in flat(sql)
    m2 = emit_m.emit(sql_to_ir(sql, "q", lookup))
    assert '#"Unpivoted Other Columns" = Table.UnpivotOtherColumns(#"Budget Raw", {"Dept"}, "Month", "Amount")' in m2


def test_unpivot_others_falls_back_to_the_listed_columns_with_a_warning():
    sql = CONN + """-- pbt:unpivot-others Unpivoted
WITH Unpivoted AS (SELECT * FROM `Budget Raw` UNPIVOT (Amount FOR Month IN (Jan, Feb)))
SELECT * FROM Unpivoted"""
    q = sql_to_ir(sql)  # no model to look Budget Raw up in
    assert 'Table.Unpivot(#"Budget Raw", {"Jan", "Feb"}, "Month", "Amount")' in emit_m.emit(q)
    assert any("Table.UnpivotOtherColumns" in w for w in q.warnings)
    q = sql_to_ir(sql, lookup={"Budget Raw": ["Dept", "Jan", "Feb"]}.get)
    assert 'Table.UnpivotOtherColumns(#"Budget Raw", {"Dept"}, "Month", "Amount")' in emit_m.emit(q)
    assert q.warnings == []


OTHERS_SQL = CONN + """-- pbt:unpivot-others Unpivoted keep {"Dept"}
WITH Unpivoted AS (SELECT * FROM `Budget Raw` UNPIVOT (Amount FOR Month IN (Jan, Feb)))
SELECT * FROM Unpivoted"""


def test_a_column_added_to_the_input_after_import_is_not_silently_kept():
    # UnpivotOtherColumns would unpivot Mar; the SQL keeps it. pbt writes what the SQL says.
    q = sql_to_ir(OTHERS_SQL, lookup={"Budget Raw": ["Dept", "Jan", "Feb", "Mar"]}.get)
    assert 'Table.Unpivot(#"Budget Raw", {"Jan", "Feb"}, "Month", "Amount")' in emit_m.emit(q)
    [w] = q.warnings
    assert "now also has Mar" in w


def test_a_kept_column_gone_from_the_input():
    q = sql_to_ir(OTHERS_SQL.replace('keep {"Dept"}', 'keep {"Dept", "Region"}'),
                  lookup={"Budget Raw": ["Dept", "Jan", "Feb"]}.get)
    assert 'Table.Unpivot(#"Budget Raw"' in emit_m.emit(q)
    assert "no longer has Region" in q.warnings[0]


def test_quotes_in_kept_column_names():
    sql = OTHERS_SQL.replace('keep {"Dept"}', 'keep {"Dept ""A"""}').replace("`Budget Raw`", "Raw")
    q = sql_to_ir(sql, lookup={"Raw": ['Dept "A"', "Jan", "Feb"]}.get)
    assert q.warnings == []
    assert 'Table.UnpivotOtherColumns(Raw, {"Dept ""A"""}, "Month", "Amount")' in emit_m.emit(q)


def test_pyspark_unpivots_every_other_column_at_run_time():
    py = emit_pyspark.emit(m_to_ir(OTHERS_KNOWN))
    assert ("removed_other_columns.unpivot(['Dept', 'Region'], [c for c in removed_other_columns.columns "
            "if c not in ('Dept', 'Region',)], 'Month', 'Amount')") in py
    compile(py, "<pyspark>", "exec")


@pytest.mark.parametrize("step, reason", [
    ('Table.UnpivotOtherColumns(#"Removed Other Columns", {"Dept", "Dept"}, "A", "V")', "twice"),
    ('Table.UnpivotOtherColumns(#"Removed Other Columns", {"Nope"}, "A", "V")', "doesn't have"),
    ('Table.UnpivotOtherColumns(#"Removed Other Columns", {"Dept", "Jan", "Feb", "Region"}, "A", "V")',
     "nothing to unpivot"),
])
def test_unpivot_others_pbt_flags(step, reason):
    m_text = OTHERS_KNOWN.replace(
        'Table.UnpivotOtherColumns(#"Removed Other Columns", {"Dept", "Region"}, "Month", "Amount")', step)
    q = m_to_ir(m_text)
    assert q.flags and reason in q.flags[0].reason, q.flags


# ------------------------------------------------------- import / build / check
RAW_TMDL = """table 'Budget Raw'
\tlineageTag: 1

\tcolumn Dept
\t\tdataType: string
\t\tsourceColumn: Dept

\tcolumn Jan
\t\tdataType: double
\t\tsourceColumn: Jan

\tcolumn Feb
\t\tdataType: double
\t\tsourceColumn: Feb

\tpartition 'Budget Raw' = m
\t\tmode: import
\t\tsource =
\t\t\t\tlet
\t\t\t\t    Source = Sql.Database("srv", "db"),
\t\t\t\t    dbo_Budget = Source{[Schema="dbo",Item="Budget"]}[Data]
\t\t\t\tin
\t\t\t\t    dbo_Budget

"""

LONG_TMDL = """table 'Budget Long'
\tlineageTag: 2

\tpartition 'Budget Long' = m
\t\tmode: import
\t\tsource =
\t\t\t\tlet
\t\t\t\t    Source = #"Budget Raw",
\t\t\t\t    #"Unpivoted Other Columns" = Table.UnpivotOtherColumns(Source, {"Dept"}, "Month", "Amount")
\t\t\t\tin
\t\t\t\t    #"Unpivoted Other Columns"

"""


def test_import_build_check_with_unpivot_others(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from pbt.cli import app

    tables = tmp_path / "Budget.SemanticModel" / "definition" / "tables"
    tables.mkdir(parents=True)
    (tables / "Budget Raw.tmdl").write_text(RAW_TMDL)
    (tables / "Budget Long.tmdl").write_text(LONG_TMDL)
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()

    r = runner.invoke(app, ["import", "Budget.SemanticModel"])
    assert r.exit_code == 0, r.output
    assert "2 converted" in r.output
    sql = (tmp_path / "queries" / "Budget Long.sql").read_text()
    assert "UNPIVOT(Amount FOR `Month` IN (Jan, Feb))" in flat(sql)

    r = runner.invoke(app, ["build", "Budget.SemanticModel"])
    assert r.exit_code == 0, r.output
    tmdl = (tables / "Budget Long.tmdl").read_text()
    assert 'Table.UnpivotOtherColumns(#"Budget Raw", {"Dept"}, "Month", "Amount")' in tmdl
    assert "warning" not in r.output
    assert runner.invoke(app, ["check", "Budget.SemanticModel"]).exit_code == 0

    # Budget Raw gets a new column at the next refresh: the SQL still lists Jan and Feb only.
    raw = tables / "Budget Raw.tmdl"
    raw.write_text(raw.read_text().replace(
        "\tpartition", "\tcolumn Mar\n\t\tdataType: double\n\t\tsourceColumn: Mar\n\n\tpartition"))
    r = runner.invoke(app, ["check", "Budget.SemanticModel"])
    assert r.exit_code == 1 and "stale" in r.output, r.output
    r = runner.invoke(app, ["build", "Budget.SemanticModel"])
    assert "now also has Mar" in r.output
    assert 'Table.Unpivot(#"Budget Raw", {"Jan", "Feb"}, "Month", "Amount")' in (tables / "Budget Long.tmdl").read_text()
