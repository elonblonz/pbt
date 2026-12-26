"""pbt lineage: where each output column comes from."""

import json
import shutil
from pathlib import Path

from typer.testing import CliRunner

from pbt.cli import app
from pbt.lineage import OTHER, Tracer, columns_in
from pbt import ir
from pbt.m.to_ir import m_to_ir
from pbt.sql.to_ir import sql_to_ir

EXAMPLE = Path(__file__).parent.parent / "examples" / "Sample.SemanticModel"
runner = CliRunner()

SQL_SOURCE = '''Source = Sql.Database("srv", "db"),
    dbo_Orders = Source{[Schema="dbo",Item="Orders"]}[Data]'''
CONN = '-- pbt:connection Sql.Database("srv", "db")\n'


def query(*steps: str, source: str = SQL_SOURCE) -> str:
    """A query on dbo.Orders with the given steps; each step reads the one before as `prev`."""
    lines, prev = [source], "dbo_Orders"
    for i, step in enumerate(steps):
        name = f"Step{i + 1}"
        lines.append(f"{name} = {step.replace('prev', prev)}")
        prev = name
    return "let\n    " + ",\n    ".join(lines) + f"\nin\n    {prev}"


def trace_m(text: str, others: dict[str, str] | None = None, columns: dict[str, list[str]] | None = None,
            name: str = "q"):
    others = others or {}
    columns = columns or {}
    tracer = Tracer(lambda n: m_to_ir(others[n], n) if n in others else None,
                    last_refresh=lambda n: columns.get(n))
    return tracer.query(m_to_ir(text, name))


def trace_sql(sql: str):
    return Tracer().query(sql_to_ir(CONN + sql, "q"))


def by_name(result):
    return {c.column: c for c in result.columns}


def origins(c):
    return [str(o) for o in c.origins]


def steps(c):
    return [(t.step, t.what) for t in c.touches]


# ---------------------------------------------------------------- the example model

def test_example_model():
    res = runner.invoke(app, ["lineage", str(EXAMPLE)])
    assert res.exit_code == 0, res.output
    assert "✔ Sales  traced" in res.output
    assert "ServerName" not in res.output  # parameters aren't queries
    assert "Tier    ← dbo.Customers.Tier via Customers" in res.output
    assert "Grouped Rows: SUM(Net) AS Sales" in res.output
    assert "◐ Sales Targets  partial" in res.output


def test_example_sales_columns():
    res = runner.invoke(app, ["lineage", str(EXAMPLE), "--query", "Sales", "--json"])
    assert res.exit_code == 0, res.output
    [sales] = json.loads(res.output)
    cols = {c["column"]: c for c in sales["columns"]}
    assert list(cols) == ["Region", "Tier", "Sales", "Orders"]
    assert cols["Region"]["kind"] == "derived"
    assert cols["Region"]["steps"] == [{"query": "Sales", "step": "Uppercased", "what": "UPPER(Region)",
                                        "category": "derive"}]
    assert cols["Tier"]["kind"] == "direct"
    assert cols["Tier"]["origins"] == [{"kind": "table", "name": "dbo.Customers", "column": "Tier",
                                        "via": ["Customers"]}]
    assert cols["Sales"]["kind"] == "aggregated"
    assert [o["column"] for o in cols["Sales"]["origins"]] == ["Sales", "Discount"]
    assert [s["step"] for s in cols["Sales"]["steps"]] == ["Added Custom", "Grouped Rows", "Changed Type"]
    assert cols["Orders"]["kind"] == "aggregated"
    assert cols["Orders"]["origins"] == []


def test_unknown_query_name():
    res = runner.invoke(app, ["lineage", str(EXAMPLE), "--query", "Nope"])
    assert res.exit_code == 2
    assert "no query named 'Nope'" in res.output


def test_queries_folder_counts_instead_of_m(tmp_path):
    model = tmp_path / "Sample.SemanticModel"
    shutil.copytree(EXAMPLE, model)
    queries = tmp_path / "queries"
    queries.mkdir()
    (queries / "Customers.sql").write_text(
        CONN + "SELECT CustomerID, Name AS CustomerName FROM dbo.Customers\n", encoding="utf-8")
    res = runner.invoke(app, ["lineage", str(model), "-q", "Customers", "--queries", str(queries), "--json"])
    assert res.exit_code == 0, res.output
    [customers] = json.loads(res.output)
    assert [c["column"] for c in customers["columns"]] == ["CustomerID", "CustomerName"]
    res = runner.invoke(app, ["lineage", str(model), "-q", "Customers", "--json"])
    assert [c["column"] for c in json.loads(res.output)[0]["columns"]] == ["CustomerID", "Name", "Tier"]


def test_single_sql_file_with_model(tmp_path):
    f = tmp_path / "Report.sql"
    f.write_text("SELECT c.Tier, COUNT(*) AS Customers FROM Customers c GROUP BY c.Tier\n", encoding="utf-8")
    res = runner.invoke(app, ["lineage", str(f), "--model", str(EXAMPLE)])
    assert res.exit_code == 0, res.output
    assert "Tier       ← dbo.Customers.Tier via Customers" in res.output
    # Without the model, pbt stops at the query.
    res = runner.invoke(app, ["lineage", str(f)])
    assert "Tier       ← Customers.Tier (query)" in res.output


# ------------------------------------------------------------------ step by step

def test_rename_and_type():
    r = trace_m(query(
        'Table.SelectColumns(prev, {"OrderID", "Amt"})',
        'Table.RenameColumns(prev, {{"Amt", "Amount"}})',
        'Table.TransformColumnTypes(prev, {{"Amount", type number}})',
    ))
    c = by_name(r)
    assert list(c) == ["OrderID", "Amount"]
    assert origins(c["Amount"]) == ["dbo.Orders.Amt"]
    assert steps(c["Amount"]) == [("Step2", "renamed from Amt"), ("Step3", "type DOUBLE")]
    assert c["Amount"].kind == "direct"
    assert c["OrderID"].touches == []
    assert r.status == "traced"


def test_computed_and_constant_columns():
    r = trace_m(query(
        'Table.SelectColumns(prev, {"Sales", "Discount"})',
        'Table.AddColumn(prev, "Net", each [Sales] - [Discount], type number)',
        'Table.AddColumn(prev, "Source", each "ERP")',
        'Table.AddColumn(prev, "Copy", each [Sales])',
    ))
    c = by_name(r)
    assert origins(c["Net"]) == ["dbo.Orders.Sales", "dbo.Orders.Discount"]
    assert steps(c["Net"]) == [("Step2", "CAST(Sales - Discount AS DOUBLE) AS Net")]
    assert c["Net"].kind == "derived"
    assert c["Source"].origins == [] and c["Source"].kind == "generated"
    assert c["Copy"].kind == "direct"
    assert steps(c["Copy"]) == [("Step4", "copy of Sales")]


def test_group_by():
    r = trace_m(query(
        'Table.Group(prev, {"Region"}, {{"Orders", each Table.RowCount(_), Int64.Type}, '
        '{"Customers", each List.Count(List.Distinct([CustomerID])), Int64.Type}})',
    ))
    c = by_name(r)
    assert origins(c["Region"]) == ["dbo.Orders.Region"] and c["Region"].kind == "direct"
    assert c["Orders"].origins == [] and c["Orders"].kind == "aggregated"
    assert origins(c["Customers"]) == ["dbo.Orders.CustomerID"]
    assert steps(c["Customers"]) == [("Step1", "COUNT(DISTINCT CustomerID) AS Customers")]


def test_select_star_lists_what_it_can():
    r = trace_sql("SELECT *, Amount * 2 AS Doubled FROM dbo.Orders WHERE `Year` = 2026")
    c = by_name(r)
    assert list(c) == ["Doubled", OTHER]
    assert origins(c[OTHER]) == ["dbo.Orders.*"]
    assert r.status == "partial"
    assert any("* stands for the rest" in n for n in r.notes)


def test_select_star_uses_the_models_column_list():
    r = trace_m(query('Table.AddColumn(prev, "Doubled", each [Amount] * 2)'),
                columns={"q": ["OrderID", "Amount", "Doubled"]})
    c = by_name(r)
    assert list(c) == ["OrderID", "Amount", "Doubled"]
    assert origins(c["OrderID"]) == ["dbo.Orders.OrderID"]
    assert r.status == "traced"


def test_quoted_names():
    r = trace_m(query('Table.SelectColumns(prev, {"Order Date"})'))
    assert origins(r.columns[0]) == ["dbo.Orders.`Order Date`"]


def test_join_with_prefixed_expand():
    customers = 'let\n    Source = Sql.Database("srv", "db"),\n    dbo_Customers = Source{[Schema="dbo",Item="Customers"]}[Data]\nin\n    dbo_Customers'
    r = trace_m(query(
        'Table.SelectColumns(prev, {"OrderID", "CustomerID"})',
        'Table.NestedJoin(prev, {"CustomerID"}, Customers, {"CustomerID"}, "Customers", JoinKind.LeftOuter)',
        'Table.ExpandTableColumn(prev, "Customers", {"Name"}, {"Customers.Name"})',
    ), others={"Customers": customers})
    c = by_name(r)
    assert list(c) == ["OrderID", "CustomerID", "Customers.Name"]
    assert origins(c["CustomerID"]) == ["dbo.Orders.CustomerID"]  # the left key
    assert origins(c["Customers.Name"]) == ["dbo.Customers.Name via Customers"]
    assert steps(c["Customers.Name"]) == [("Step3", "renamed from Name")]


def test_temporary_names_are_left_out():
    # pbt can't see dbo.Orders' columns, so the build adds these under temporary names.
    r = trace_sql("SELECT o.Region, c.Name, UPPER(o.City) AS City2, "
                  "ROW_NUMBER() OVER (ORDER BY o.Amount DESC) AS Rnk "
                  "FROM dbo.Orders o JOIN dbo.Customers c ON o.CustomerID = c.CustomerID")
    c = by_name(r)
    assert list(c) == ["Region", "Name", "City2", "Rnk"]
    assert origins(c["Name"]) == ["dbo.Customers.Name"]
    assert c["Name"].touches == []
    assert [w for _, w in steps(c["City2"])] == ["UPPER(City) AS City2"]
    assert c["Rnk"].kind == "generated"
    assert [w for _, w in steps(c["Rnk"])] == ["ROW_NUMBER() OVER (ORDER BY Amount DESC)"]
    assert "__pbt_" not in json.dumps(r.as_dict())


def test_unpivot_and_append():
    r = trace_sql("""WITH a AS (SELECT Region, Jan, Feb FROM dbo.Budget),
        u AS (SELECT * FROM a UNPIVOT (Amount FOR Month IN (Jan, Feb))),
        b AS (SELECT Region, Month, Amount FROM dbo.Budget2)
        SELECT * FROM u UNION ALL SELECT * FROM b""")
    c = by_name(r)
    assert origins(c["Month"]) == ["dbo.Budget.Jan", "dbo.Budget.Feb", "dbo.Budget2.Month"]
    assert steps(c["Month"])[0] == ("u", "names of the unpivoted columns (Jan, Feb)")
    assert steps(c["Amount"])[0] == ("u", "values of the unpivoted columns (Jan, Feb)")
    assert c["Amount"].kind == "derived"
    assert origins(c["Region"]) == ["dbo.Budget.Region", "dbo.Budget2.Region"]
    assert c["Region"].kind == "direct"


def test_append_skips_inputs_without_the_column():
    r = trace_sql("""WITH a AS (SELECT OrderID, Amount FROM dbo.Orders),
        b AS (SELECT OrderID FROM dbo.Returns)
        SELECT * FROM a UNION ALL BY NAME SELECT * FROM b""")
    c = by_name(r)
    assert origins(c["Amount"]) == ["dbo.Orders.Amount"]
    assert origins(c["OrderID"]) == ["dbo.Orders.OrderID", "dbo.Returns.OrderID"]


def test_fill_down_and_index():
    r = trace_m(query(
        'Table.SelectColumns(prev, {"LineNo", "Dept"})',
        'Table.Sort(prev, {{"LineNo", Order.Ascending}})',
        'Table.FillDown(prev, {"Dept"})',
    ))
    c = by_name(r)
    assert c["Dept"].kind == "derived"
    assert steps(c["Dept"]) == [("Step3", "filled down (in order of LineNo)")]
    assert c["LineNo"].kind == "direct"


def test_databricks_source():
    conn = ('Databricks.Catalogs("adb-1111111111111111.1.azuredatabricks.net", '
            '"/sql/1.0/warehouses/0000000000000000", [Catalog=null, Database=null, EnableAutomaticProxyDiscovery=null])')
    r = Tracer().query(sql_to_ir(f"-- pbt:connection {conn}\nSELECT region FROM main.sales.orders", "q"))
    assert origins(r.columns[0]) == ["main.sales.orders.region"]


# ------------------------------------------------------------------ raw M and references

def test_raw_m_source():
    text = '''let
    Source = Excel.Workbook(File.Contents("C:\\data\\targets.xlsx"), null, true),
    Targets_Sheet = Source{[Item="Targets",Kind="Sheet"]}[Data],
    #"Promoted Headers" = Table.PromoteHeaders(Targets_Sheet, [PromoteAllScalars=true]),
    #"Removed Other Columns" = Table.SelectColumns(#"Promoted Headers", {"Region", "Target"})
in
    #"Removed Other Columns"'''
    r = trace_m(text)
    c = by_name(r)
    assert origins(c["Region"]) == ['Region from Excel.Workbook (step "Promoted Headers")']
    assert r.columns[0].origins[0].as_dict()["connector"] == "Excel.Workbook"


def test_raw_m_tail_uses_the_models_column_list():
    r = trace_m(query(
        'Table.SelectColumns(prev, {"Region", "Amount"})',
        'Table.Pivot(prev, {"A", "B"}, "Region", "Amount")',
    ), columns={"q": ["Amount", "A"]})
    c = by_name(r)
    assert r.status == "partial"
    assert any('steps after "Step1" are raw M (Step2)' in n for n in r.notes)
    assert origins(c["Amount"]) == ["dbo.Orders.Amount"]
    assert c["Amount"].touches[-1].category == "raw"
    assert c["A"].kind == "unknown"
    assert c["A"].unknown == "made by the raw M steps"


def test_reference_into_query_with_raw_tail():
    base = query('Table.SelectColumns(prev, {"Region", "Amount"})', 'Table.Pivot(prev, {"A"}, "Region", "Amount")')
    r = trace_m('let\n    Source = Base,\n    S = Table.SelectColumns(Source, {"Amount"})\nin\n    S',
                others={"Base": base})
    [c] = r.columns
    assert origins(c) == ["dbo.Orders.Amount via Base"]
    assert c.touches[-1].category == "raw" and c.touches[-1].query == "Base"
    assert r.status == "partial"


def test_references_that_loop_stop():
    a = 'let\n    Source = B,\n    S = Table.SelectColumns(Source, {"X"})\nin\n    S'
    b = 'let\n    Source = A,\n    S = Table.SelectColumns(Source, {"X"})\nin\n    S'
    r = trace_m(a, others={"A": a, "B": b}, name="A")
    assert origins(r.columns[0]) == ["A.X (query) via B"]


def test_columns_in():
    e = ir.BinOp("+", ir.Col("a"), ir.Call("coalesce", (ir.Col("b"), ir.Col("a"), ir.Lit(0, "number"))))
    assert columns_in(e) == ["a", "b"]
