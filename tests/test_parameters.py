"""Model parameters read inside expressions: M `RangeStart` <-> SQL `:RangeStart` <-> PySpark `params['RangeStart']`."""

import ast
import shutil
from pathlib import Path

import pytest
import sqlglot
from typer.testing import CliRunner

from pbt import ir
from pbt.cli import app
from pbt.emit import pyspark as emit_pyspark
from pbt.lint import lint_text
from pbt.m.to_ir import m_to_ir, read_parameter
from pbt.project import compile_pyspark, compile_sql, convert_m
from pbt.schema import ModelColumns
from pbt.sql.to_ir import sql_to_ir

EXAMPLE = Path(__file__).parent.parent / "examples" / "Sample.SemanticModel"
runner = CliRunner()

SOURCE = '''Source = Sql.Database("srv", "db"),
    dbo_Orders = Source{[Schema="dbo",Item="Orders"]}[Data]'''


def query(*steps: str) -> str:
    """A query on dbo.Orders with the given steps; each step reads the one before as `prev`."""
    lines, prev = [SOURCE], "dbo_Orders"
    for i, step in enumerate(steps):
        name = f"Step{i + 1}"
        lines.append(f"{name} = {step.replace('prev', prev)}")
        prev = name
    return "let\n    " + ",\n    ".join(lines) + f"\nin\n    {prev}"


INCREMENTAL = query('Table.SelectRows(prev, each [OrderDate] >= RangeStart and [OrderDate] < RangeEnd)')

PARAMS_TMDL = '''
expression RangeStart = #datetime(2024, 1, 1, 0, 0, 0) meta [IsParameterQuery=true, Type="DateTime", IsParameterQueryRequired=true]
\tlineageTag: 1f2e3d

\tannotation PBI_ResultType = DateTime

expression RangeEnd = #datetime(2025, 1, 1, 0, 0, 0) meta [IsParameterQuery=true, Type="DateTime", IsParameterQueryRequired=true]
\tlineageTag: 4c5b6a

\tannotation PBI_ResultType = DateTime

expression 'Sales Region' = "North" meta [IsParameterQuery=true, Type="Text", IsParameterQueryRequired=true]
\tlineageTag: 7a8b9c

\tannotation PBI_ResultType = Text
'''


def m_sql_m(src: str, lookup=None) -> tuple[str, str]:
    sql, q = convert_m(src, "Orders", "sql", lookup)
    assert not q.flags, q.flags
    m, _ = compile_sql(sql, "Orders", lookup)
    return sql, m


# ------------------------------------------------------------------ M <-> SQL, no model

def test_incremental_refresh_filter_round_trips():
    sql, m = m_sql_m(INCREMENTAL)
    assert "OrderDate >= :RangeStart AND OrderDate < :RangeEnd" in sql
    assert "-- pbt:parameter :RangeStart\n-- pbt:parameter :RangeEnd\n" in sql
    assert m == INCREMENTAL


@pytest.mark.parametrize("step", [
    'Table.AddColumn(prev, "Net", each [Amount] * (1 - VatRate))',
    'Table.SelectRows(prev, each [Region] = #"Sales Region")',
    'Table.SelectRows(prev, each [Year] = Year)',  # a reserved word in SQL
    'Table.AddColumn(prev, "Due", each Date.AddDays([OrderDate], PaymentDays))',
    'Table.TransformColumns(prev, {{"Amount", each _ * Rate}})',
    'Table.SelectRows(prev, each List.Contains({Tier1, Tier2}, [Tier]))',
    'Table.AddColumn(prev, "Band", each if [Amount] > Threshold then "High" else "Low")',
])
def test_parameters_in_expressions_round_trip(step):
    src = query(step)
    sql, m = m_sql_m(src)
    assert m == src
    sql2, _ = convert_m(m, "Orders")
    assert sql2 == sql  # stable


def test_names_that_need_quoting():
    sql, _ = m_sql_m(query('Table.SelectRows(prev, each [Region] = #"Sales Region" and [Year] = Year)'))
    assert "Region = :`Sales Region` AND `Year` = :`Year`" in sql  # kept through pretty-printing
    assert "-- pbt:parameter :`Sales Region`" in sql
    markers = sqlglot.parse_one(sql, read="databricks").find_all(sqlglot.exp.Placeholder)
    assert sorted(p.name for p in markers) == ["Sales Region", "Year"]


def test_plan_knows_the_parameters_it_reads():
    q = m_to_ir(INCREMENTAL)
    assert q.used_parameters() == [ir.Parameter("RangeStart"), ir.Parameter("RangeEnd")]
    assert ir.params_in(q.steps[-1].op) == ["RangeStart", "RangeEnd"]


@pytest.mark.parametrize("step, reason", [
    ('Table.SelectRows(prev, each [A] > Source)', "refers to step 'Source'"),
    ('Table.SelectRows(prev, each [A] > dbo_Orders)', "only parameters"),
    ('Table.AddColumn(prev, "C", each [A] * Number.PI)', "Number.PI"),
])
def test_other_names_are_still_flagged(step, reason):
    q = m_to_ir(query(step))
    [flag] = q.flags
    assert reason in flag.reason


def test_a_flagged_step_doesnt_list_its_parameters():
    src = query('Table.SelectRows(prev, each [A] > Cap)', 'Table.AddColumn(prev, "C", each Text.Proper([A]) & Suffix)')
    sql, q = convert_m(src, "Orders")
    assert [f.step for f in q.flags] == ["Step2"]
    assert "-- pbt:parameter :Cap\n" in sql
    assert ":Suffix" not in sql  # that step stays as raw M


def test_hand_written_sql_with_parameters():
    sql = ('-- pbt:connection Sql.Database("srv", "db")\n'
           "SELECT * FROM dbo.Orders WHERE OrderDate >= :StartDate AND Region = :`Sales Region`")
    q = sql_to_ir(sql, "Orders")
    m, _ = compile_sql(sql, "Orders")
    assert 'each [OrderDate] >= StartDate and [Region] = #"Sales Region"' in m
    assert set(q.parameters) == {"StartDate", "Sales Region"}


def test_positional_markers_are_refused():
    with pytest.raises(ir.Unsupported, match="only named parameters"):
        sql_to_ir("SELECT * FROM dbo.Orders WHERE OrderDate >= ?", "Orders")


# ------------------------------------------------------------------ what the model says

@pytest.mark.parametrize("text, type_, value", [
    ('#date(2024, 1, 31) meta [IsParameterQuery=true, Type="Date", IsParameterQueryRequired=true]',
     "date", ir.Lit("2024-01-31", "date")),
    ('#datetime(2024, 1, 1, 6, 30, 0) meta [IsParameterQuery=true, Type="DateTime"]',
     "datetime", ir.Lit("2024-01-01 06:30:00", "datetime")),
    ('"North" meta [IsParameterQuery=true, Type="Text", IsParameterQueryRequired=true]', "text", ir.Lit("North", "text")),
    ('0.2 meta [IsParameterQuery=true, Type="Number", IsParameterQueryRequired=true]', "number", ir.Lit(0.2, "number")),
    ('true meta [IsParameterQuery=true, Type="Logical"]', "bool", ir.Lit(True, "bool")),
    ('"x" meta [IsParameterQuery=true, Type="Any"]', None, ir.Lit("x", "text")),
    ('List.Max(Dates[Date]) meta [IsParameterQuery=true, Type="Date"]', "date", None),
    ('this is not M (', None, None),
])
def test_reads_a_parameters_type_and_value(text, type_, value):
    assert read_parameter("P", text) == ir.Parameter("P", type_, value)


@pytest.fixture
def model(tmp_path, monkeypatch):
    target = tmp_path / "Sample.SemanticModel"
    shutil.copytree(EXAMPLE, target)
    expressions = target / "definition" / "expressions.tmdl"
    expressions.write_text(expressions.read_text() + PARAMS_TMDL)
    sales = target / "definition" / "tables" / "Sales.tmdl"
    sales.write_text(sales.read_text().replace(
        "each [Year] = 2026 and", "each [Order Date] >= RangeStart and [Order Date] < RangeEnd and [Year] = 2026 and"))
    monkeypatch.chdir(tmp_path)
    return target


def run(*args):
    return runner.invoke(app, list(args))


def test_model_parameters(model):
    lookup = ModelColumns(model)
    assert lookup.parameters["RangeStart"] == ir.Parameter(
        "RangeStart", "datetime", ir.Lit("2024-01-01 00:00:00", "datetime"))
    assert lookup.parameters["Sales Region"].value == ir.Lit("North", "text")
    assert lookup.parameters["ServerName"].type == "text"
    assert "Customers" not in lookup.parameters


def test_import_and_build(model):
    r = run("import", "Sample.SemanticModel")
    assert r.exit_code == 0, r.output
    sql_file = model.parent / "queries" / "Sales.sql"
    sql = sql_file.read_text()
    assert "-- pbt:parameter :RangeStart TIMESTAMP = TIMESTAMP '2024-01-01 00:00:00'" in sql
    assert "-- pbt:parameter :RangeEnd TIMESTAMP = TIMESTAMP '2025-01-01 00:00:00'" in sql
    assert "`Order Date` >= :RangeStart\n    AND `Order Date` < :RangeEnd\n" in sql

    sql_file.write_text(sql.replace("AND `Order Date` < :RangeEnd", "AND `Order Date` < :RangeEnd AND Region = :`Sales Region`"))
    r = run("build", "Sample.SemanticModel")
    assert r.exit_code == 0, r.output
    tmdl = (model / "definition" / "tables" / "Sales.tmdl").read_text()
    assert ('each [Order Date] >= RangeStart and [Order Date] < RangeEnd and [Region] = #"Sales Region" '
            'and [Year] = 2026') in tmdl
    assert run("check", "Sample.SemanticModel").exit_code == 0


def test_build_refuses_a_parameter_the_model_doesnt_have(model):
    assert run("import", "Sample.SemanticModel").exit_code == 0
    sql_file = model.parent / "queries" / "Sales.sql"
    sql_file.write_text(sql_file.read_text().replace("< :RangeEnd\n", "< :RangeEnds\n"))
    r = run("build", "Sample.SemanticModel")
    assert r.exit_code != 0
    assert ":RangeEnds isn't a parameter of the model" in r.output
    assert "RangeEnd, RangeStart, Sales Region, ServerName" in " ".join(r.output.split())


def test_with_the_model_another_query_is_not_a_parameter(model):
    lookup = ModelColumns(model)
    q = m_to_ir(query('Table.SelectRows(prev, each [A] > Customers)'), "Orders", lookup)
    [flag] = q.flags
    assert "isn't a parameter of the model" in flag.reason
    q = m_to_ir(INCREMENTAL, "Orders", lookup)
    assert not q.flags and [p.type for p in q.used_parameters()] == ["datetime", "datetime"]


def test_lint_and_lineage_accept_parameters(model):
    r = lint_text(INCREMENTAL, others={"RangeStart": "#datetime(2024,1,1,0,0,0) meta [IsParameterQuery=true]",
                                       "RangeEnd": "#datetime(2025,1,1,0,0,0) meta [IsParameterQuery=true]"})
    assert r.status == "folds" and r.findings == []
    r = run("lineage", "Sample.SemanticModel")
    assert r.exit_code == 0, r.output


# ------------------------------------------------------------------ PySpark

def test_pyspark_reads_parameters_from_a_dict(model):
    lookup = ModelColumns(model)
    src = query('Table.SelectRows(prev, each [OrderDate] >= RangeStart and [Region] = #"Sales Region")',
                'Table.AddColumn(prev, "Net", each [Amount] * (1 - VatRate))')
    q = m_to_ir(src, "Orders", lookup=None)
    q.parameters.update({k: v for k, v in lookup.parameters.items() if k in q.parameters})
    code = emit_pyspark.emit(q)
    assert "import datetime\nfrom pyspark.sql import functions as F" in code
    assert "    'RangeStart': datetime.datetime(2024, 1, 1, 0, 0),  # timestamp\n" in code
    assert "    'Sales Region': 'North',  # string\n" in code
    assert "    'VatRate': None,  # set this to the parameter's value in the model\n" in code
    assert "(F.col('OrderDate') >= F.lit(params['RangeStart']))" in code
    ast.parse(code)
    m, _ = compile_pyspark(code, "Orders")
    assert m == src


def test_pyspark_without_dates_needs_no_datetime_import():
    q = m_to_ir(query('Table.SelectRows(prev, each [Region] = Region)'))
    code = emit_pyspark.emit(q)
    assert "import datetime" not in code
    assert "params = {\n    'Region': None," in code


def test_hand_written_pyspark_with_parameters():
    code = '''# pbt:connection Sql.Database("srv", "db")
from pyspark.sql import functions as F

params = {"StartDate": "2024-01-01", "Top": 10}
orders = spark.table("dbo.Orders")
recent = orders.filter((F.col("OrderDate") >= params["StartDate"]) & (F.col("Rank") <= F.lit(params["Top"])))
'''
    m, _ = compile_pyspark(code, "Orders")
    assert "each [OrderDate] >= StartDate and [Rank] <= Top" in m


def test_pyspark_parameter_names_must_be_written_out():
    code = '''from pyspark.sql import functions as F

params = {"StartDate": "2024-01-01"}
orders = spark.table("dbo.Orders")
recent = orders.filter(F.col("OrderDate") >= params[0])
'''
    with pytest.raises(ir.Unsupported, match="parameter name in quotes"):
        compile_pyspark(code, "Orders")
