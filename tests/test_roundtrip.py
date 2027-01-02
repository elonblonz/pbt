"""M -> SQL -> M round trips, and the flags for things pbt can't convert."""

from pathlib import Path

import pytest
import sqlglot

from pbt import ir
from pbt.emit import m as emit_m
from pbt.emit import sql as emit_sql
from pbt.m.parser import parse
from pbt.m.to_ir import m_to_ir
from pbt.sql.to_ir import sql_to_ir

FIXTURES = Path(__file__).parent / "fixtures"


def roundtrip(m_text: str, name: str = "q"):
    q1 = m_to_ir(m_text, name)
    sql1 = emit_sql.emit(q1)
    m2 = emit_m.emit(sql_to_ir(sql1))
    q3 = m_to_ir(m2, name)
    sql3 = emit_sql.emit(q3)
    return q1, sql1, m2, sql3


@pytest.mark.parametrize("fixture", ["sales.m", "filldown.m"])
def test_fixture_roundtrip_is_a_fixpoint(fixture):
    _, sql1, m2, sql3 = roundtrip((FIXTURES / fixture).read_text())
    assert sql1 == sql3
    parse(m2)  # the regenerated M is valid M


def test_sales_converts_fully_and_sql_parses():
    q, sql1, _, _ = roundtrip((FIXTURES / "sales.m").read_text())
    assert q.status == "full"
    assert q.connection == 'Sql.Database("srv", "db")'
    body = "\n".join(l for l in sql1.splitlines() if not l.startswith("--"))
    sqlglot.parse_one(body, read="databricks")
    assert "LEFT JOIN Customers AS r" in sql1
    assert "GROUP BY" in sql1


def test_step_names_survive_roundtrip():
    q1, _, m2, _ = roundtrip((FIXTURES / "sales.m").read_text())
    q2 = m_to_ir(m2)
    assert [s.name for s in q1.steps] == [s.name for s in q2.steps]


def test_unsupported_step_is_flagged_and_kept_as_m():
    q, sql1, m2, _ = roundtrip((FIXTURES / "filldown.m").read_text())
    assert q.status == "partial"
    assert q.flags[0].step == "Filled Down"
    assert "row order" in q.flags[0].reason
    assert "pbt:raw-m after Changed Type" in sql1
    assert 'Table.FillDown(#"Changed Type",{"Region"})' in m2
    assert m2.rstrip().endswith('#"Removed Columns"')


def test_excel_source_kept_as_prelude():
    q = m_to_ir((FIXTURES / "filldown.m").read_text())
    assert isinstance(q.steps[0].op, ir.SourcePrelude)
    assert q.steps[0].name == "Promoted Headers"


SIMPLE = '''let
    Source = Sql.Database("srv", "db"),
    dbo_T = Source{[Schema="dbo",Item="T"]}[Data],
    Step = {step}
in
    Step'''


@pytest.mark.parametrize("step", [
    'Table.SelectRows(dbo_T, each [A] > 1 or not ([B] = "x"))',
    'Table.SelectRows(dbo_T, each [A] = null)',
    'Table.SelectRows(dbo_T, each Text.Contains([Name], "bike", Comparer.OrdinalIgnoreCase))',
    'Table.SelectRows(dbo_T, each List.Contains({"a", "b"}, [Code]))',
    'Table.AddColumn(dbo_T, "C", each if [A] > 10 then "big" else if [A] > 5 then "mid" else "small")',
    'Table.AddColumn(dbo_T, "C", each Text.Middle([Code], 2, 3) & "-" & Text.From([A]))',
    'Table.AddColumn(dbo_T, "C", each Number.Round([A], 2))',
    'Table.AddColumn(dbo_T, "C", each Number.Round([A], 2, RoundingMode.AwayFromZero))',
    'Table.AddColumn(dbo_T, "C", each [A] ?? 0)',
    'Table.AddColumn(dbo_T, "C", each Text.Combine({[First], [Last]}, " "))',
    'Table.AddColumn(dbo_T, "C", each Date.AddDays([D], 7) >= #datetime(2026, 1, 1, 9, 30, 0))',
    'Table.RenameColumns(dbo_T, {{"A", "Alpha"}, {"B", "Beta"}})',
    'Table.RemoveColumns(dbo_T, {"A", "B"})',
    'Table.TransformColumnTypes(dbo_T, {{"A", Int64.Type}, {"D", type date}, {"F", type logical}})',
    'Table.TransformColumns(dbo_T, {{"Name", each Text.Upper(Text.Trim(_)), type text}})',
    'Table.ReplaceValue(dbo_T, "N/A", null, Replacer.ReplaceValue, {"Code"})',
    'Table.ReplaceValue(dbo_T, "-", "_", Replacer.ReplaceText, {"Code"})',
    'Table.Group(dbo_T, {"K"}, {{"N", each Table.RowCount(_), Int64.Type}, {"D", each List.NonNullCount(List.Distinct([X])), Int64.Type}, {"Mx", each List.Max([X])}})',
    'Table.Sort(dbo_T, {{"A", Order.Ascending}, {"B", Order.Descending}})',
    'Table.FirstN(dbo_T, 100)',
    'Table.Distinct(dbo_T)',
])
def test_single_step_roundtrips(step):
    q1, sql1, m2, sql3 = roundtrip(SIMPLE.replace("{step}", step))
    assert q1.status == "full", q1.flags
    assert sql1 == sql3


@pytest.mark.parametrize("step, reason", [
    ('Table.AddIndexColumn(dbo_T, "Index", 0, 1)', "ROW_NUMBER"),
    ('Table.Pivot(dbo_T, {"a"}, "K", "V")', "pivot"),
    ('Table.Group(dbo_T, {"K"}, {{"All", each _, type table}})', "nested table"),
    ('Table.Distinct(dbo_T, {"K"})', "row order"),
    # A bare name is a model parameter (test_parameters.py); another step is not.
    ('Table.SelectRows(dbo_T, each [A] > Source)', "only parameters"),
    ('Table.AddColumn(dbo_T, "C", each Text.Proper([A]))', "Text.Proper"),
    ('Table.NestedJoin(dbo_T, {"K"}, Other, {"K"}, "Other", JoinKind.LeftOuter)', "expand it"),
    ('MyFunction(dbo_T)', "custom function"),
])
def test_flags_explain_why(step, reason):
    src = SIMPLE.replace("{step}", step)
    q = m_to_ir(src)
    assert q.flags, "expected a flag"
    assert reason.lower() in q.flags[0].reason.lower()
    m2 = emit_m.emit(sql_to_ir(emit_sql.emit(q)))
    parse(m2)


def test_parse_error_becomes_flag():
    q = m_to_ir("let Source = in Source")
    assert q.status == "failed"
    assert "couldn't parse" in q.flags[0].reason


@pytest.mark.parametrize("src", [
    'let\n    Source = Sql.Database("srv", "db")\nin\n    Source',          # nothing to translate
    'let\n    Source = Sql.Database("srv", "db"),\n    N = Table.RowCount(Source)\nin\n    N',
    "let Source = in Source",                                            # M pbt can't parse
])
def test_fully_untranslated_query_builds_back_unchanged(src):
    q = m_to_ir(src)
    assert q.status == "failed"
    sql1 = emit_sql.emit(q)
    m2 = emit_m.emit(sql_to_ir(sql1))
    assert m2.strip() == src.strip()
    assert emit_sql.emit(m_to_ir(m2)) == sql1


def test_untranslated_placeholder_without_raw_m_is_explained():
    with pytest.raises(ir.Unsupported, match="raw-m"):
        sql_to_ir("SELECT NULL AS pbt_untranslated")


def test_anti_join_roundtrip():
    src = '''let
    Source = Sql.Database("srv", "db"),
    dbo_T = Source{[Schema="dbo",Item="T"]}[Data],
    #"Merged Queries" = Table.NestedJoin(dbo_T, {"K"}, Blocked, {"K"}, "Blocked", JoinKind.LeftAnti),
    #"Removed Columns" = Table.RemoveColumns(#"Merged Queries", {"Blocked"})
in
    #"Removed Columns"'''
    q1, sql1, m2, sql3 = roundtrip(src)
    assert q1.status == "full"
    assert "LEFT ANTI JOIN" in sql1
    assert sql1 == sql3


def test_added_column_type_is_kept():
    src = SIMPLE.replace("{step}", 'Table.AddColumn(dbo_T, "C", each [A] * 2, Int64.Type)')
    q1, sql1, m2, sql3 = roundtrip(src)
    assert "CAST(A * 2 AS BIGINT) AS C" in sql1
    assert m2.count("Int64.Type") == 1 and '"C", each Int64.From([A] * 2), Int64.Type)' in m2
    assert sql1 == sql3


def test_merged_columns_keep_their_order():
    src = '''let
    Source = Sql.Database("srv", "db"),
    dbo_T = Source{[Schema="dbo",Item="T"]}[Data],
    #"Merged Queries" = Table.NestedJoin(dbo_T, {"K"}, Other, {"K"}, "Other", JoinKind.LeftOuter),
    #"Expanded Other" = Table.ExpandTableColumn(#"Merged Queries", "Other", {"A", "B", "C"}, {"Other.A", "B", "Other.C"})
in
    #"Expanded Other"'''
    _, sql1, m2, sql3 = roundtrip(src)
    assert '{"A", "B", "C"}, {"Other.A", "B", "Other.C"}' in m2
    assert sql1 == sql3
