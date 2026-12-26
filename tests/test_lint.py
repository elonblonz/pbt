"""pbt lint: the steps that stop query folding."""

import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from pbt.cli import app
from pbt.lint import Linter, lint_text

EXAMPLE = Path(__file__).parent.parent / "examples" / "Sample.SemanticModel"
runner = CliRunner()

SQL_SOURCE = '''Source = Sql.Database("srv", "db"),
    dbo_Orders = Source{[Schema="dbo",Item="Orders"]}[Data]'''


def query(*steps: str, source: str = SQL_SOURCE) -> str:
    """A query on dbo.Orders with the given steps; each step reads the one before as `prev`."""
    lines, prev = [source], "dbo_Orders"
    for i, step in enumerate(steps):
        name = f"Step{i + 1}"
        lines.append(f"{name} = {step.replace('prev', prev)}")
        prev = name
    return "let\n    " + ",\n    ".join(lines) + f"\nin\n    {prev}"


def warnings(result):
    return [(f.step, f.reason) for f in result.findings if f.level == "warning"]


# ------------------------------------------------------------------ queries that fold

def test_ordinary_steps_fold():
    r = lint_text(query(
        'Table.SelectRows(prev, each [Year] = 2026 and [Region] <> null)',
        'Table.AddColumn(prev, "Net", each [Sales] - [Discount])',
        'Table.TransformColumns(prev, {{"Region", Text.Upper, type text}})',
        'Table.Group(prev, {"Region"}, {{"Sales", each List.Sum([Net]), type number}})',
        'Table.Sort(prev, {{"Sales", Order.Descending}})',
        'Table.FirstN(prev, 10)',
    ))
    assert r.status == "folds"
    assert r.findings == []


def test_example_model():
    res = runner.invoke(app, ["lint", str(EXAMPLE)])
    assert res.exit_code == 0, res.output
    assert "Sales          folds" in res.output
    assert "Customers      folds" in res.output
    assert "Sales Targets  no-fold" in res.output
    assert "Excel files don't fold" in res.output
    assert "ServerName" not in res.output  # parameters aren't queries


# ------------------------------------------------------------------ steps that stop folding

def test_index_column_stops_folding_and_counts_later_steps():
    r = lint_text(query(
        'Table.Sort(prev, {{"Sales", Order.Descending}})',
        'Table.AddIndexColumn(prev, "Rank", 1, 1, Int64.Type)',
        'Table.RemoveColumns(prev, {"Notes"})',
        'Table.SelectRows(prev, each [Rank] <= 10)',
    ))
    assert r.status == "breaks"
    [f] = r.warnings
    assert f.step == "Step2"
    assert "index columns don't fold" in f.reason
    assert f.later == 2
    assert str(f).endswith("the 2 steps after it run in Power Query too")


@pytest.mark.parametrize("step, words", [
    ('Table.Buffer(prev)', "Table.Buffer loads the rows into memory"),
    ('Table.FillDown(prev, {"Dept"})', "fill down doesn't fold"),
    ('Table.FillUp(prev, {"Dept"})', "fill up doesn't fold"),
    ('Table.LastN(prev, 10)', "keeping the bottom rows doesn't fold"),
    ('Table.RemoveLastN(prev, 1)', "removing the bottom rows"),
    ('Table.ReverseRows(prev)', "reversing the rows"),
    ('Table.Transpose(prev)', "transposing"),
    ('Table.PromoteHeaders(prev, [PromoteAllScalars=true])', "promoting headers"),
    ('Table.SplitColumn(prev, "Name", Splitter.SplitTextByDelimiter(" "), {"First", "Last"})', "splitting"),
])
def test_known_breakers(step, words):
    r = lint_text(query(step))
    assert r.status == "breaks"
    [(where, reason)] = warnings(r)
    assert where == "Step1" and words in reason


def test_buffer_inside_a_step_is_reported_at_that_step():
    # What pbt build writes for QUALIFY ROW_NUMBER() ... = 1.
    r = lint_text(query(
        'Table.Sort(prev, {{"OrderDate", Order.Descending}})',
        'Table.Distinct(Table.Buffer(prev), {"CustomerID"})',
    ))
    assert warnings(r) == [("Step2", "Table.Buffer: Table.Buffer loads the rows into memory, so nothing after it folds")]


def test_later_breakers_are_listed_as_also():
    r = lint_text(query(
        'Table.AddIndexColumn(prev, "Index", 0, 1, Int64.Type)',
        'Table.FillDown(prev, {"Dept"})',
        'Table.SelectRows(prev, each [Index] > 0)',
    ))
    assert [f.step for f in r.warnings] == ["Step1"]
    assert r.warnings[0].later == 2
    [also] = [f for f in r.findings if f.level == "also"]
    assert also.step == "Step2"
    assert 'folding already stopped at "Step1"' in also.reason


def test_unused_steps_are_not_checked():
    text = '''let
    Source = Sql.Database("srv", "db"),
    dbo_Orders = Source{[Schema="dbo",Item="Orders"]}[Data],
    Debug = Table.Buffer(dbo_Orders),
    Filtered = Table.SelectRows(dbo_Orders, each [Year] = 2026)
in
    Filtered'''
    assert lint_text(text).status == "folds"


def test_later_count_only_follows_the_broken_branch():
    text = '''let
    Source = Sql.Database("srv", "db"),
    dbo_Orders = Source{[Schema="dbo",Item="Orders"]}[Data],
    dbo_Lines = Source{[Schema="dbo",Item="Lines"]}[Data],
    Indexed = Table.AddIndexColumn(dbo_Lines, "Index", 1, 1, Int64.Type),
    Kept = Table.SelectColumns(Indexed, {"OrderID", "Index"}),
    Filtered = Table.SelectRows(dbo_Orders, each [Year] = 2026),
    Merged = Table.NestedJoin(Filtered, {"OrderID"}, Kept, {"OrderID"}, "Lines", JoinKind.LeftOuter)
in
    Merged'''
    r = lint_text(text)
    # The join is where the folding left side meets the non-folding right side.
    steps = [(f.step, f.later) for f in r.warnings]
    assert steps == [("Indexed", 1), ("Merged", 0)]
    assert "joins data that doesn't fold" in r.warnings[1].reason


# ------------------------------------------------------------------ native queries

def test_steps_after_a_native_query():
    native = '''Source = Sql.Database("srv", "db"),
    dbo_Orders = Value.NativeQuery(Source, "SELECT * FROM dbo.Orders", null)'''
    r = lint_text(query('Table.SelectRows(prev, each [Year] = 2026)', source=native))
    [(step, reason)] = warnings(r)
    assert step == "Step1"
    assert 'comes after the native query in step "dbo_Orders"' in reason
    assert "EnableFolding=true" in reason


def test_native_query_with_enable_folding():
    native = '''Source = Sql.Database("srv", "db"),
    dbo_Orders = Value.NativeQuery(Source, "SELECT * FROM dbo.Orders", null, [EnableFolding = true])'''
    assert lint_text(query('Table.SelectRows(prev, each [Year] = 2026)', source=native)).status == "folds"


def test_native_query_on_its_own_folds():
    text = 'let Source = Sql.Database("srv", "db", [Query="SELECT 1 AS x"]) in Source'
    assert lint_text(text).status == "folds"


def test_query_option_is_a_native_query():
    native = '''Source = Sql.Database("srv", "db", [Query="SELECT * FROM dbo.Orders"]),
    dbo_Orders = Source'''
    [(_, reason)] = warnings(lint_text(query('Table.SelectRows(prev, each [Year] = 2026)', source=native)))
    assert "([Query=…])" in reason


# ------------------------------------------------------------------ custom functions and lookups

def test_custom_function_from_the_model_called_per_row():
    r = lint_text(query('Table.AddColumn(prev, "Clean", each fnClean([Name]))'),
                  others={"fnClean": "(t as text) => Text.Trim(t)"})
    [(step, reason)] = warnings(r)
    assert step == "Step1" and "custom function fnClean for each row" in reason


def test_custom_function_defined_in_the_query():
    text = '''let
    Source = Sql.Database("srv", "db"),
    dbo_Orders = Source{[Schema="dbo",Item="Orders"]}[Data],
    Clean = (t) => Text.Trim(t),
    Cleaned = Table.TransformColumns(dbo_Orders, {{"Name", Clean, type text}})
in
    Cleaned'''
    [(step, reason)] = warnings(lint_text(text))
    assert step == "Cleaned" and "applies the custom function Clean" in reason


def test_custom_function_on_the_whole_table_is_unclear():
    r = lint_text(query('fnTidy(prev)'), others={"fnTidy": "(t as table) => Table.SelectRows(t, each true)"})
    assert r.status == "unknown"
    assert "custom function fnTidy" in r.findings[0].reason


def test_function_queries_are_skipped():
    linter = Linter({"fnClean": "(t as text) => Text.Trim(t)"})
    assert linter.lint("fnClean").status == "skipped"


def test_lookup_into_another_table_for_each_row():
    r = lint_text(query('Table.AddColumn(prev, "Tier", each Table.SelectRows(Customers, (c) => c[ID] = [CustomerID]))'),
                  others={"Customers": 'let Source = Sql.Database("srv", "db"), C = Source{[Schema="dbo",Item="C"]}[Data] in C'})
    [(_, reason)] = warnings(r)
    assert "looks up Customers for each row" in reason


def test_all_rows_grouping():
    r = lint_text(query('Table.Group(prev, {"Region"}, {{"Rows", each _, type table}})'))
    [(_, reason)] = warnings(r)
    assert '"All Rows"' in reason


# ------------------------------------------------------------------ several sources

CUSTOMERS_SQL = '''let
    Source = Sql.Database("srv", "db"),
    dbo_Customers = Source{[Schema="dbo",Item="Customers"]}[Data]
in
    dbo_Customers'''
CUSTOMERS_EXCEL = '''let
    Source = Excel.Workbook(File.Contents("C:\\data\\customers.xlsx"), null, true),
    Sheet = Source{[Item="Customers",Kind="Sheet"]}[Data]
in
    Sheet'''
MERGE = 'Table.NestedJoin(prev, {"CustomerID"}, Customers, {"CustomerID"}, "Customers", JoinKind.LeftOuter)'


def test_merge_with_a_query_on_the_same_database_folds():
    assert lint_text(query(MERGE), others={"Customers": CUSTOMERS_SQL}).status == "folds"


def test_merge_with_an_excel_query():
    r = lint_text(query(MERGE), others={"Customers": CUSTOMERS_EXCEL})
    [(_, reason)] = warnings(r)
    assert "joins data that doesn't fold" in reason
    assert 'the query "Customers" doesn\'t fold all the way' in reason


def test_merge_across_two_databases():
    other = CUSTOMERS_SQL.replace('"db"', '"crm"')
    [(_, reason)] = warnings(lint_text(query(MERGE), others={"Customers": other}))
    assert 'two different sources (Sql.Database("srv", "db") and Sql.Database("srv", "crm"))' in reason
    assert "EnableCrossDatabaseFolding" in reason


def test_cross_database_folding_option():
    option = '[EnableCrossDatabaseFolding=true]'
    mine = SQL_SOURCE.replace('"db")', f'"db", {option})')
    other = CUSTOMERS_SQL.replace('"db")', f'"crm", {option})')
    assert lint_text(query(MERGE, source=mine), others={"Customers": other}).status == "folds"


def test_parameters_count_as_their_value():
    other = CUSTOMERS_SQL.replace('"srv"', "ServerName")
    others = {"Customers": other,
              "ServerName": '"srv" meta [IsParameterQuery=true, Type="Text", IsParameterQueryRequired=true]'}
    assert lint_text(query(MERGE), others=others).status == "folds"


def test_append():
    combine = 'Table.Combine({prev, Customers})'
    assert lint_text(query(combine), others={"Customers": CUSTOMERS_SQL}).status == "folds"
    [(_, reason)] = warnings(lint_text(query(combine), others={"Customers": CUSTOMERS_EXCEL}))
    assert reason.startswith("appends data that doesn't fold")


def test_two_lakehouses_are_two_sources():
    def lake(ws: str, result: str = "T") -> str:
        return f'''let
    Source = Lakehouse.Contents([]),
    W = Source{{[workspaceId = "{ws}"]}}[Data],
    L = W{{[lakehouseId = "00000000-0000-0000-0000-000000000002"]}}[Data],
    T = L{{[Id = "orders", ItemKind = "Table"]}}[Data],
    Combined = Table.Combine({{T, Other}})
in
    {result}'''
    mine = lake("ws-1", "Combined")
    assert lint_text(mine, others={"Other": lake("ws-1")}).status == "folds"
    r = lint_text(mine, others={"Other": lake("ws-2")})
    [(_, reason)] = warnings(r)
    assert "two different sources" in reason and "ws-2" in reason


def test_reading_a_query_that_breaks():
    others = {"Base": query('Table.AddIndexColumn(prev, "Index", 1, 1, Int64.Type)')}
    r = lint_text('let Source = Base, Filtered = Table.SelectRows(Source, each [Index] > 1) in Filtered',
                  others=others)
    assert r.status == "no-fold"
    assert r.warnings == []
    assert 'the query "Base" doesn\'t fold all the way' in r.findings[0].reason


# ------------------------------------------------------------------ what pbt can't judge

def test_unknown_table_function_stops_checking():
    r = lint_text(query('Table.Pivot(prev, {"A", "B"}, "Attribute", "Value")', 'Table.Buffer(prev)'))
    assert r.status == "unknown"
    assert r.warnings == []
    assert "pbt doesn't know whether Table.Pivot folds" in r.findings[0].reason


def test_unknown_connector():
    r = lint_text('let Source = Salesforce.Data(), Accounts = Source{[Name="Account"]}[Data] in Accounts')
    assert r.status == "unknown"
    assert "Salesforce.Data" in r.findings[0].reason


def test_m_that_does_not_parse():
    r = lint_text("let Source = in Source")
    assert r.status == "error"
    assert "can't read the M" in r.findings[0].reason


# ------------------------------------------------------------------ command line

@pytest.fixture
def project(tmp_path, monkeypatch):
    shutil.copytree(EXAMPLE, tmp_path / "Sample.SemanticModel")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_cli_exit_code_and_json(project):
    tmdl = project / "Sample.SemanticModel" / "definition" / "tables" / "Sales.tmdl"
    text = tmdl.read_text(encoding="utf-8")
    text = text.replace('#"Sorted Rows" = Table.Sort(#"Changed Type",{{"Sales", Order.Descending}})',
                        '#"Sorted Rows" = Table.Sort(Table.Buffer(#"Changed Type"),{{"Sales", Order.Descending}})')
    tmdl.write_text(text, encoding="utf-8")
    res = runner.invoke(app, ["lint", "Sample.SemanticModel"])
    assert res.exit_code == 1
    assert "! Sales          breaks" in res.output
    assert "Sorted Rows: Table.Buffer: Table.Buffer loads the rows into memory" in res.output
    assert "0 fold" not in res.output and "1 stop folding" in res.output
    res = runner.invoke(app, ["lint", "Sample.SemanticModel", "--json"])
    data = json.loads(res.output)
    sales = next(q for q in data if q["query"] == "Sales")
    assert sales["status"] == "breaks"
    assert sales["findings"][0] == {"step": "Sorted Rows", "level": "warning", "later_steps": 0,
                                    "reason": "Table.Buffer: Table.Buffer loads the rows into memory, "
                                              "so nothing after it folds"}


def test_cli_lints_a_sql_file(project):
    sql = project / "Latest.sql"
    sql.write_text("-- pbt:connection Sql.Database(\"srv\", \"db\")\n"
                   "SELECT * FROM dbo.Orders\n"
                   "QUALIFY ROW_NUMBER() OVER (PARTITION BY CustomerID ORDER BY OrderDate DESC) = 1\n",
                   encoding="utf-8")
    res = runner.invoke(app, ["lint", str(sql)])
    assert res.exit_code == 1, res.output
    assert "Table.Buffer" in res.output


def test_cli_lints_an_m_file_against_the_model(project):
    m = project / "Merge.m"
    m.write_text(query(MERGE), encoding="utf-8")
    res = runner.invoke(app, ["lint", str(m), "--model", "Sample.SemanticModel"])
    assert res.exit_code == 0, res.output
    assert "Merge  folds" in res.output
