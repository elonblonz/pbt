"""Reorder columns: Table.ReorderColumns <-> SELECT a, b, * EXCEPT (a, b) or a full column list."""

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
    dbo_Orders = Source{[Schema="dbo",Item="Orders"]}[Data],
'''


def roundtrip(m_text: str, name: str = "q"):
    q1 = m_to_ir(m_text, name)
    sql1 = emit_sql.emit(q1)
    m2 = emit_m.emit(sql_to_ir(sql1))
    sql3 = emit_sql.emit(m_to_ir(m2, name))
    return q1, sql1, m2, sql3


def then(m_text: str, step: str, name: str) -> str:
    """Add a last step to a query whose body is its last step."""
    head, _, _ = m_text.rpartition("\nin\n")
    return f"{head},\n    {step}\nin\n    {name}"


def sql_body(sql: str) -> str:
    return "\n".join(l for l in sql.splitlines() if not l.startswith("--"))


def flat(text: str) -> str:
    return " ".join(text.split())


def reorders(q: ir.Query) -> list[ir.Step]:
    return [s for s in q.steps if isinstance(s.op, ir.ReorderColumns)]


# ------------------------------------------------------------------ semantics
def test_unlisted_columns_stay_where_they_are():
    # Microsoft's example: Name and Phone swap into the places they held.
    assert ir.reorder(["CustomerID", "Phone", "Name"], ["Name", "Phone"]) == ["CustomerID", "Name", "Phone"]
    assert ir.reorder(["SKU", "Product", "Qty"], ["Product", "SKU"]) == ["Product", "SKU", "Qty"]
    assert ir.reorder(["a", "b", "c", "d"], ["d", "a"]) == ["d", "b", "c", "a"]


def test_a_full_list_is_simply_the_new_order():
    assert ir.reorder(["a", "b", "c"], ["c", "a", "b"]) == ["c", "a", "b"]


def test_a_single_listed_column_stays_put():
    assert ir.reorder(["a", "b", "c"], ["c"]) == ["a", "b", "c"]


# ------------------------------------------------------- M -> SQL -> M, database table
REORDER_ON_TABLE = HEAD + '''    #"Reordered Columns" = Table.ReorderColumns(dbo_Orders,{"Region", "OrderID", "Amount"}),
    #"Filtered Rows" = Table.SelectRows(#"Reordered Columns", each [Amount] > 0)
in
    #"Filtered Rows"'''


def test_reorder_converts_and_the_steps_after_it_too():
    q, sql1, m2, sql3 = roundtrip(REORDER_ON_TABLE)
    assert q.status == "full", q.flags
    assert q.tail is None
    [step] = reorders(q)
    assert step.op.columns == ["Region", "OrderID", "Amount"]
    assert sql1 == sql3
    sqlglot.parse_one(sql_body(sql1), read="databricks")


def test_sql_keeps_columns_pbt_cant_see():
    _, sql1, _, _ = roundtrip(REORDER_ON_TABLE)
    assert ("SELECT Region, OrderID, Amount, * EXCEPT (Region, OrderID, Amount) FROM dbo.Orders"
            in flat(sql1))
    assert "pbt:reorder" not in sql1


def test_m_comes_back_unchanged():
    _, _, m2, _ = roundtrip(REORDER_ON_TABLE)
    assert '#"Reordered Columns" = Table.ReorderColumns(dbo_Orders, {"Region", "OrderID", "Amount"})' in m2
    parse(m2)


def test_no_warning_for_a_reorder_imported_from_m():
    q, sql1, _, _ = roundtrip(REORDER_ON_TABLE)
    assert q.warnings == []
    assert sql_to_ir(sql1).warnings == []


def test_reorder_as_the_last_step():
    m_text = HEAD + '''    #"Reordered Columns" = Table.ReorderColumns(dbo_Orders,{"Amount", "OrderID"})
in
    #"Reordered Columns"'''
    q, sql1, m2, sql3 = roundtrip(m_text)
    assert q.status == "full"
    assert sql1 == sql3
    assert 'Table.ReorderColumns(dbo_Orders, {"Amount", "OrderID"})' in m2


# ------------------------------------------------------ M -> SQL -> M, known columns
REORDER_KNOWN = HEAD + '''    #"Removed Other Columns" = Table.SelectColumns(dbo_Orders,{"OrderID", "Region", "Amount"}),
    #"Reordered Columns" = Table.ReorderColumns(#"Removed Other Columns",{"Amount", "Region", "OrderID"})
in
    #"Reordered Columns"'''


def test_known_columns_are_listed_in_full():
    q, sql1, m2, sql3 = roundtrip(REORDER_KNOWN)
    assert "-- pbt:reorder Reordered Columns" in sql1
    assert "SELECT Amount, Region, OrderID FROM `Removed Other Columns`" in flat(sql1)
    assert "EXCEPT" not in sql1
    assert '#"Reordered Columns" = Table.ReorderColumns(#"Removed Other Columns", {"Amount", "Region", "OrderID"})' in m2
    assert sql1 == sql3


def test_a_partial_list_on_known_columns_gives_power_querys_order():
    m_text = REORDER_KNOWN.replace('{"Amount", "Region", "OrderID"}', '{"Amount", "OrderID"}')
    q, sql1, m2, sql3 = roundtrip(m_text)
    # OrderID and Amount swap places; Region stays in the middle.
    assert "SELECT Amount, Region, OrderID FROM" in flat(sql1)
    assert 'Table.ReorderColumns(#"Removed Other Columns", {"Amount", "Region", "OrderID"})' in m2
    assert sql1 == sql3
    rows = Table(["OrderID", "Region", "Amount", "Notes"], [(1, "N", 10, "x")])
    for plan in (q, sql_to_ir(sql1)):
        out = run(plan, {"dbo.Orders": rows})
        assert out.columns == ["Amount", "Region", "OrderID"]
        assert out.tuples() == [(10, "N", 1)]


def test_step_columns_follow_the_reorder():
    q = m_to_ir(REORDER_KNOWN)
    cols = step_columns(q, "Reordered Columns")
    assert cols.complete
    assert cols.names == ["Amount", "Region", "OrderID"]


def test_later_steps_see_the_new_order():
    m_text = then(REORDER_KNOWN, '#"Kept First Rows" = Table.FirstN(#"Reordered Columns", 5)', '#"Kept First Rows"')
    q, sql1, m2, sql3 = roundtrip(m_text)
    assert q.status == "full"
    assert sql1 == sql3
    assert step_columns(q, "Kept First Rows").names == ["Amount", "Region", "OrderID"]


# --------------------------------------------------------------- refused in M
def test_missing_field_option_is_flagged():
    m_text = HEAD + '''    #"Reordered Columns" = Table.ReorderColumns(dbo_Orders,{"Amount", "Discount"}, MissingField.Ignore)
in
    #"Reordered Columns"'''
    q = m_to_ir(m_text)
    assert q.status == "failed"
    assert "MissingField" in q.flags[0].reason


def test_a_column_listed_twice_is_flagged():
    m_text = HEAD + '''    #"Reordered Columns" = Table.ReorderColumns(dbo_Orders,{"Amount", "Amount"})
in
    #"Reordered Columns"'''
    q = m_to_ir(m_text)
    assert q.flags and "twice" in q.flags[0].reason


# --------------------------------------------------------------- hand-written SQL
def test_columns_before_a_star_become_a_reorder():
    # This used to build M that left the columns where they were, without a word.
    q = sql_to_ir(CONN + "SELECT Region, OrderID, * EXCEPT (Region, OrderID) FROM dbo.Orders")
    [step] = reorders(q)
    assert step.op.columns == ["Region", "OrderID"]
    assert q.warnings == []
    m_text = emit_m.emit(q)
    assert 'Table.ReorderColumns(dbo_Orders, {"Region", "OrderID"})' in m_text
    assert m_to_ir(m_text).flags == []


def test_moving_one_column_on_a_table_pbt_cant_see_is_warned_about():
    q = sql_to_ir(CONN + "SELECT Region, * EXCEPT (Region) FROM dbo.Orders")
    [step] = reorders(q)
    assert step.op.columns == ["Region"]
    assert any("does nothing in Power Query" in w for w in q.warnings)


def test_on_known_columns_m_lists_them_all_in_the_sql_order():
    sql = CONN + """WITH base AS (SELECT OrderID, Region, Amount FROM dbo.Orders)
SELECT Amount, * EXCEPT (Amount) FROM base"""
    q = sql_to_ir(sql)
    [step] = reorders(q)
    assert step.op.columns == ["Amount", "OrderID", "Region"]
    out = run(q, {"dbo.Orders": Table(["OrderID", "Region", "Amount"], [(1, "N", 10)])})
    assert out.columns == ["Amount", "OrderID", "Region"]


def test_columns_already_in_front_add_no_step():
    sql = CONN + """WITH base AS (SELECT OrderID, Region, Amount FROM dbo.Orders)
SELECT OrderID, * EXCEPT (OrderID) FROM base"""
    assert reorders(sql_to_ir(sql)) == []


def test_other_excepted_columns_are_still_removed():
    q = sql_to_ir(CONN + "SELECT Region, * EXCEPT (Region, Notes) FROM dbo.Orders")
    assert [type(s.op) for s in q.steps[1:]] == [ir.RemoveColumns, ir.ReorderColumns]
    assert q.step("Removed Columns").op.columns == ["Notes"]
    out = run(q, {"dbo.Orders": Table(["OrderID", "Notes", "Region"], [(1, "x", "N")])})
    assert out.columns == ["OrderID", "Region"]


def test_left_columns_before_a_star_in_a_join():
    sql = CONN + ("SELECT o.OrderID, o.* EXCEPT (OrderID), c.Name FROM dbo.Orders o "
                  "JOIN Customers c ON o.CustomerID = c.CustomerID")
    q = sql_to_ir(sql)
    assert [type(s.op) for s in q.steps if not isinstance(s.op, ir.SOURCE_OPS)] == [ir.Join, ir.ReorderColumns]
    assert reorders(q)[0].op.columns == ["OrderID"]


@pytest.mark.parametrize("sql", [
    "SELECT UPPER(Region) AS R, * EXCEPT (Region) FROM dbo.Orders",  # computed, not moved
    "SELECT Region AS R, * EXCEPT (Region) FROM dbo.Orders",  # renamed
    "SELECT * EXCEPT (Region), Region FROM dbo.Orders",  # after the star
])
def test_other_shapes_are_not_reorders(sql):
    assert reorders(sql_to_ir(CONN + sql)) == []


def test_marker_is_ignored_when_the_cte_doesnt_list_every_column():
    sql = CONN + """-- pbt:reorder picked
WITH base AS (SELECT OrderID, Region, Amount FROM dbo.Orders),
picked AS (SELECT Amount, OrderID FROM base)
SELECT * FROM picked"""
    q = sql_to_ir(sql)
    assert isinstance(q.step("picked").op, ir.SelectColumns)


def test_a_full_column_list_without_the_marker_stays_a_select():
    sql = CONN + """WITH base AS (SELECT OrderID, Region, Amount FROM dbo.Orders),
picked AS (SELECT Amount, Region, OrderID FROM base)
SELECT * FROM picked"""
    assert isinstance(sql_to_ir(sql).step("picked").op, ir.SelectColumns)


# --------------------------------------------------------------------- PySpark
class _FakeDF:
    def __init__(self, columns):
        self.columns = columns

    def select(self, *cols):
        return _FakeDF(list(cols))


def test_pyspark_helper_matches_power_query():
    two = then(REORDER_KNOWN, 'Again = Table.ReorderColumns(#"Reordered Columns",{"OrderID", "Amount"})', "Again")
    code = emit_pyspark.emit(m_to_ir(two))
    assert code.count("def reorder_columns") == 1
    assert "reorder_columns(removed_other_columns, ['Amount', 'Region', 'OrderID'])" in code
    helper = "\n".join(emit_pyspark.REORDER_HELPER)
    env: dict = {}
    exec(helper, env)
    for columns, order in ((["CustomerID", "Phone", "Name"], ["Name", "Phone"]),
                           (["a", "b", "c", "d"], ["d", "a"]),
                           (["SKU", "Product", "Qty"], ["Product", "Discount", "SKU"])):
        assert env["reorder_columns"](_FakeDF(columns), order).columns == ir.reorder(columns, order)


def test_pyspark_has_no_helper_without_a_reorder():
    assert "reorder_columns" not in emit_pyspark.emit(m_to_ir(HEAD + "    x = dbo_Orders\nin\n    x"))


# --------------------------------------------------------------------- project
def test_import_build_check_with_a_reorder(tmp_path, monkeypatch):
    import shutil
    from pathlib import Path

    from typer.testing import CliRunner

    from pbt.cli import app

    model = tmp_path / "Sample.SemanticModel"
    shutil.copytree(Path(__file__).parent.parent / "examples" / "Sample.SemanticModel", model)
    monkeypatch.chdir(tmp_path)
    expressions = model / "definition" / "expressions.tmdl"
    text = expressions.read_text()
    text = text.replace(
        '#"Removed Other Columns" = Table.SelectColumns(dbo_Customers,',
        '#"Reordered Columns" = Table.ReorderColumns(dbo_Customers,{"Tier", "Name", "CustomerID"}),\n'
        '\t\t    #"Removed Other Columns" = Table.SelectColumns(#"Reordered Columns",')
    expressions.write_text(text)

    runner = CliRunner()
    r = runner.invoke(app, ["import", "Sample.SemanticModel"])
    assert r.exit_code == 0, r.output
    sql = (tmp_path / "queries" / "Customers.sql").read_text()
    assert "SELECT Tier, Name, CustomerID, * EXCEPT (Tier, Name, CustomerID) FROM dbo.Customers" in flat(sql)
    assert "pbt:raw-m" not in sql

    r = runner.invoke(app, ["build", "Sample.SemanticModel"])
    assert r.exit_code == 0, r.output
    built = expressions.read_text()
    assert '#"Reordered Columns" = Table.ReorderColumns(dbo_Customers, {"Tier", "Name", "CustomerID"})' in built
    assert runner.invoke(app, ["check", "Sample.SemanticModel"]).exit_code == 0
