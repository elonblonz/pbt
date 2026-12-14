"""import / build / check against the example PBIP model."""

import ast
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from pbt.cli import app
from pbt.tmdl import model_blocks

EXAMPLE = Path(__file__).parent.parent / "examples" / "Sample.SemanticModel"
runner = CliRunner()


@pytest.fixture
def project(tmp_path, monkeypatch):
    shutil.copytree(EXAMPLE, tmp_path / "Sample.SemanticModel")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def run(*args):
    return runner.invoke(app, list(args))


def test_reads_partitions_and_expressions(project):
    blocks = model_blocks(project / "Sample.SemanticModel")
    names = {(b.kind, b.table, b.name) for b in blocks}
    assert ("partition", "Sales", "Sales") in names
    assert ("partition", "Sales Targets", "Sales Targets") in names
    assert ("expression", None, "Customers") in names
    param = next(b for b in blocks if b.name == "ServerName")
    assert param.is_parameter


def test_import_build_check_cycle(project):
    r = run("import", "Sample.SemanticModel")
    assert r.exit_code == 0, r.output
    assert "2 converted, 1 partly converted" in r.output
    assert "Filled Down" in r.output
    assert (project / "queries" / "Sales.sql").exists()

    # Nothing generated yet: check has nothing to compare.
    assert run("check", "Sample.SemanticModel").exit_code == 0

    sql = project / "queries" / "Sales.sql"
    sql.write_text(sql.read_text().replace("`Year` = 2026", "`Year` >= 2025"))
    r = run("build", "Sample.SemanticModel")
    assert r.exit_code == 0, r.output
    tmdl = (project / "Sample.SemanticModel/definition/tables/Sales.tmdl").read_text()
    assert "// pbt:generated from queries/Sales.sql" in tmdl
    assert "each [Year] >= 2025" in tmdl
    assert "annotation PBI_ResultType = Table" in tmdl  # rest of the file untouched
    assert "\t\t\t\tlet" in tmdl  # indentation kept

    assert run("check", "Sample.SemanticModel").exit_code == 0

    # Source changed without a build -> stale
    sql.write_text(sql.read_text() + "\n-- tweak\n")
    r = run("check", "Sample.SemanticModel")
    assert r.exit_code == 1 and "stale" in r.output
    run("build", "Sample.SemanticModel")

    # Generated M edited by hand -> edited
    path = project / "Sample.SemanticModel/definition/tables/Sales.tmdl"
    path.write_text(path.read_text().replace(">= 2025", ">= 2024"))
    r = run("check", "Sample.SemanticModel")
    assert r.exit_code == 1 and "edited" in r.output


def test_build_is_idempotent(project):
    run("import", "Sample.SemanticModel")
    run("build", "Sample.SemanticModel")
    before = {p: p.read_text() for p in project.rglob("*.tmdl")}
    r = run("build", "Sample.SemanticModel")
    assert "unchanged" in r.output
    assert before == {p: p.read_text() for p in project.rglob("*.tmdl")}


def test_reimport_of_generated_model(project):
    run("import", "Sample.SemanticModel")
    first = (project / "queries" / "Sales.sql").read_text()
    run("build", "Sample.SemanticModel")
    run("import", "Sample.SemanticModel", "--out", "again")
    assert (project / "again" / "Sales.sql").read_text() == first


def test_import_pyspark(project):
    r = run("import", "Sample.SemanticModel", "--lang", "pyspark")
    assert r.exit_code == 0, r.output
    for f in (project / "queries").glob("*.py"):
        ast.parse(f.read_text())


def test_convert_command(project, tmp_path):
    (tmp_path / "q.sql").write_text("SELECT Region, SUM(Sales) AS Sales FROM Orders GROUP BY Region")
    r = run("convert", str(tmp_path / "q.sql"))
    assert r.exit_code == 0, r.output
    assert "Table.Group(Orders" in r.output
    (tmp_path / "bad.sql").write_text("SELECT * FROM a EXCEPT SELECT * FROM b")
    r = run("convert", str(tmp_path / "bad.sql"))
    assert r.exit_code == 1


DATABRICKS_TABLE = """table 'Order Lines'
\tlineageTag: 9f8e7d

\tpartition 'Order Lines' = m
\t\tmode: import
\t\tsource =
{m}

\tannotation PBI_ResultType = Table
"""


def test_databricks_table_import_build_check(project):
    m_src = (Path(__file__).parent / "fixtures" / "databricks.m").read_text().strip()
    indented = "\n".join("\t\t\t\t" + line for line in m_src.splitlines())
    tables = project / "Sample.SemanticModel" / "definition" / "tables"
    (tables / "Order Lines.tmdl").write_text(DATABRICKS_TABLE.format(m=indented))

    r = run("import", "Sample.SemanticModel")
    assert r.exit_code == 0, r.output
    sql = project / "queries" / "Order Lines.sql"
    text = sql.read_text()
    assert "FROM main.sales.orders" in text and "-- pbt:view main.sales.v_customers" in text

    sql.write_text(text.replace("order_year = 2026", "order_year >= 2025"))
    r = run("build", "Sample.SemanticModel")
    assert r.exit_code == 0, r.output
    tmdl = (tables / "Order Lines.tmdl").read_text()
    assert 'sales_Schema{[Name="v_customers",Kind="View"]}[Data]' in tmdl
    assert "each [order_year] >= 2025" in tmdl
    assert run("check", "Sample.SemanticModel").exit_code == 0
