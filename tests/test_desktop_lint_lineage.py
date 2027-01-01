"""The lint and lineage buttons (pbt desktop lint / lineage), and installing all four buttons."""

import json
from pathlib import Path

import pytest
from test_desktop import make_project, run

from pbt import cli, desktop

SALES = "Sample.SemanticModel/definition/tables/Sales.tmdl"


@pytest.fixture
def pbip(tmp_path, monkeypatch):
    elsewhere = tmp_path / "Desktop starts tools here"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    return make_project(tmp_path / "Work" / "Sales Project")


def open_in_desktop(monkeypatch, pbip, unsaved=False):
    monkeypatch.setattr(desktop, "find_open_file",
                        lambda server: desktop.OpenFile(path=pbip, unsaved=unsaved, how="Desktop Bridge", pid=900))


def buffer_sales(pbip: Path) -> None:
    """Someone adds a Table.Buffer in Desktop, which stops the rest of Sales folding."""
    tmdl = pbip.parent / SALES
    text = tmdl.read_text()
    old = 'Table.Sort(#"Changed Type",'
    assert old in text
    tmdl.write_text(text.replace(old, 'Table.Sort(Table.Buffer(#"Changed Type"),'))


# --------------------------------------------------------------------------- the button files


@pytest.mark.parametrize("button, command", [("lint", "desktop lint"), ("lineage", "desktop lineage")])
def test_tool_definition_for_lint_and_lineage(button, command):
    d = desktop.tool_definition("C:\\Python312\\python.exe", "pyspark", f"pbt {button}", button=button)
    assert d["arguments"] == f'-m pbt {command} --server "%server%" --database "%database%"'
    assert "--lang" not in d["arguments"]  # both read the model's M
    assert d["name"] == f"pbt {button}" and d["path"] == "C:\\Python312\\python.exe"
    assert d["iconData"].startswith("image/png;base64,")


def test_tool_definition_refuses_an_unknown_button():
    with pytest.raises(ValueError):
        desktop.tool_definition("python", button="deploy")


def test_parse_buttons():
    assert desktop.parse_buttons(None) == ["import", "build", "lint", "lineage"]
    assert desktop.parse_buttons(None, print_only=True) == ["import"]
    assert desktop.parse_buttons("all") == ["import", "build", "lint", "lineage"]
    assert desktop.parse_buttons("both") == ["import", "build"]
    assert desktop.parse_buttons("Lint, lineage,lint") == ["lint", "lineage"]
    assert desktop.parse_buttons("lineage", print_only=True) == ["lineage"]
    for bad, print_only in (("deploy", False), ("lint,", False), ("both", True), ("all", True)):
        with pytest.raises(ValueError):
            desktop.parse_buttons(bad, print_only)


def test_install_writes_all_four_buttons_by_default(tmp_path):
    folder = tmp_path / "External Tools"
    r = run("desktop", "install", "--dir", str(folder))
    assert r.exit_code == 0, r.output
    assert sorted(p.name for p in folder.iterdir()) == [
        "pbt-build.pbitool.json", "pbt-lineage.pbitool.json", "pbt-lint.pbitool.json", "pbt.pbitool.json"]
    lint = json.loads((folder / "pbt-lint.pbitool.json").read_text(encoding="utf-8"))
    lineage = json.loads((folder / "pbt-lineage.pbitool.json").read_text(encoding="utf-8"))
    assert lint["name"] == "pbt lint" and "desktop lint" in lint["arguments"]
    assert lineage["name"] == "pbt lineage" and "desktop lineage" in lineage["arguments"]
    assert "pbt, pbt build, pbt lint and pbt lineage are under External Tools" in r.output


def test_install_a_comma_list_and_print_one(tmp_path):
    folder = tmp_path / "External Tools"
    r = run("desktop", "install", "--dir", str(folder), "--button", "lint,lineage", "--name", "pbt PySpark")
    assert r.exit_code == 0, r.output
    assert sorted(p.name for p in folder.iterdir()) == ["pbt-lineage.pbitool.json", "pbt-lint.pbitool.json"]
    assert "pbt PySpark lint and pbt PySpark lineage are under External Tools" in r.output
    r = run("desktop", "install", "--print", "--button", "lineage")
    assert r.exit_code == 0, r.output
    assert "desktop lineage" in json.loads(r.output)["arguments"]
    assert run("desktop", "install", "--print", "--button", "lint,lineage").exit_code != 0


def test_install_without_rights_saves_all_four_and_says_how(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def deny(*a, **k):
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "mkdir", deny)
    r = run("desktop", "install", "--dir", str(tmp_path / "locked"))
    assert r.exit_code == 1
    for name in desktop.TOOL_FILES.values():
        assert (tmp_path / name).exists()
    assert r.output.count("copy \"") == 4


# --------------------------------------------------------------------------- pbt desktop lint


def test_lint_button_reports_folding_of_the_open_model(pbip, monkeypatch):
    open_in_desktop(monkeypatch, pbip)
    r = run("desktop", "lint", "--server", "localhost:51234", "--database", "abc")
    assert r.exit_code == 0, r.output
    assert f"Power BI Desktop has {pbip} open (Desktop Bridge)." in r.output
    assert "Query folding in Sample.SemanticModel:" in r.output
    assert "✔ Sales          folds" in r.output
    assert "Excel files don't fold" in r.output
    assert "2 fold, 0 stop folding, 1 read a source that never folds, 0 unclear." in r.output
    assert not list(pbip.parent.glob("*.json"))  # lint writes nothing


def test_lint_button_says_which_step_stops_folding(pbip, monkeypatch):
    buffer_sales(pbip)
    open_in_desktop(monkeypatch, pbip)
    r = run("desktop", "lint", "--server", "localhost:51234")
    assert r.exit_code == 1, r.output
    assert "! Sales          breaks" in r.output
    assert "Table.Buffer" in r.output
    assert "1 stop folding" in r.output


def test_lint_button_matches_pbt_lint(pbip):
    buffer_sales(pbip)
    button = run("desktop", "lint", "--project", str(pbip), "--no-pause")
    plain = run("lint", str(pbip.parent / "Sample.SemanticModel"))
    assert button.exit_code == plain.exit_code == 1
    assert button.output.endswith(plain.output)


def test_lint_button_with_unsaved_changes_asks_first(pbip, monkeypatch):
    open_in_desktop(monkeypatch, pbip, unsaved=True)
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    r = run("desktop", "lint", "--server", "localhost:1", input="n\n\n")
    assert r.exit_code == 0, r.output
    assert "won't be in this report" in r.output and "Nothing linted" in r.output
    assert "Query folding" not in r.output

    r = run("desktop", "lint", "--server", "localhost:1", input="y\n\n")
    assert r.exit_code == 0, r.output
    assert "Query folding in Sample.SemanticModel" in r.output
    assert "Press Enter to close" in r.output


def test_lint_button_with_unsaved_changes_and_no_console_warns_and_lints(pbip, monkeypatch):
    open_in_desktop(monkeypatch, pbip, unsaved=True)
    r = run("desktop", "lint", "--server", "localhost:1")
    assert r.exit_code == 0, r.output
    assert "unsaved changes" in r.output and "Query folding" in r.output


def test_lint_button_without_a_project(monkeypatch):
    monkeypatch.setattr(desktop, "find_open_file", lambda server: desktop.OpenFile(notes=["no bridge"]))
    r = run("desktop", "lint", "--server", "localhost:1")
    assert r.exit_code == 1
    assert "· no bridge" in r.output
    assert "no project to lint. Run pbt desktop lint --project <file.pbip>, or pbt lint <folder>" in r.output


def test_lint_button_asks_for_the_path_when_it_cant_tell(pbip, monkeypatch):
    monkeypatch.setattr(desktop, "find_open_file", lambda server: desktop.OpenFile())
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    r = run("desktop", "lint", "--server", "localhost:1", input=f'"{pbip}"\n\n')
    assert r.exit_code == 0, r.output
    assert "Query folding in Sample.SemanticModel" in r.output


def test_lint_button_on_a_pbix_explains_pbip(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop, "find_open_file", lambda server: desktop.OpenFile(path=tmp_path / "Sales.pbix"))
    r = run("desktop", "lint", "--server", "localhost:1", "--no-pause")
    assert r.exit_code == 1
    assert "Power BI project files (*.pbip)" in r.output


# --------------------------------------------------------------------------- pbt desktop lineage


def test_lineage_button_prints_and_saves_json_next_to_the_pbip(pbip, monkeypatch):
    open_in_desktop(monkeypatch, pbip)
    r = run("desktop", "lineage", "--server", "localhost:51234", "--database", "abc")
    assert r.exit_code == 0, r.output
    saved = pbip.parent / "Sample.lineage.json"
    assert "Where the columns of Sample.SemanticModel come from:" in r.output
    assert "Region  ← dbo.Orders.Region" in r.output
    assert f"2 traced, 1 partly traced, 0 not traced. Saved as JSON to {saved}" in r.output
    assert not Path("Sample.lineage.json").exists()  # not in the folder Desktop started the tool in
    data = json.loads(saved.read_text(encoding="utf-8"))
    assert [q["query"] for q in data] == ["Sales Targets", "Sales", "Customers"]
    sales = next(q for q in data if q["query"] == "Sales")
    assert sales["status"] == "traced"
    assert [c["column"] for c in sales["columns"]] == ["Region", "Tier", "Sales", "Orders"]


def test_lineage_button_json_is_what_pbt_lineage_json_prints(pbip):
    r = run("desktop", "lineage", "--project", str(pbip), "--no-pause")
    assert r.exit_code == 0, r.output
    plain = run("lineage", str(pbip.parent / "Sample.SemanticModel"), "--json")
    assert plain.exit_code == 0, plain.output
    assert (pbip.parent / "Sample.lineage.json").read_text(encoding="utf-8") == plain.output


def test_lineage_button_replaces_its_last_file(pbip):
    saved = pbip.parent / "Sample.lineage.json"
    saved.write_text("[]\n", encoding="utf-8")
    assert run("desktop", "lineage", "--project", str(pbip), "--no-pause").exit_code == 0
    assert len(json.loads(saved.read_text(encoding="utf-8"))) == 3


def test_lineage_button_out(pbip, tmp_path):
    out = tmp_path / "docs" / "lineage.json"
    out.parent.mkdir()
    r = run("desktop", "lineage", "--project", str(pbip), "--out", str(out), "--no-pause")
    assert r.exit_code == 0, r.output
    assert json.loads(out.read_text(encoding="utf-8"))
    assert not (pbip.parent / "Sample.lineage.json").exists()


def test_lineage_button_from_the_query_files(pbip):
    assert run("desktop", "run", "--project", str(pbip), "--no-pause").exit_code == 0
    sql = pbip.parent / "queries" / "Sales.sql"
    text = sql.read_text()
    assert "COUNT(*) AS Orders" in text
    sql.write_text(text.replace("COUNT(*) AS Orders", "COUNT(*) AS `Order Count`"))
    queries = pbip.parent / "queries"

    r = run("desktop", "lineage", "--project", str(pbip), "--queries", str(queries), "--no-pause")
    assert r.exit_code == 0, r.output
    assert f"Where the columns of the query files in {queries} come from:" in r.output
    data = json.loads((pbip.parent / "Sample.lineage.json").read_text(encoding="utf-8"))
    sales = next(q for q in data if q["query"] == "Sales")
    assert "Order Count" in [c["column"] for c in sales["columns"]]

    r = run("desktop", "lineage", "--project", str(pbip), "--no-pause")  # the model still has the old M
    sales = next(q for q in json.loads((pbip.parent / "Sample.lineage.json").read_text(encoding="utf-8"))
                 if q["query"] == "Sales")
    assert "Orders" in [c["column"] for c in sales["columns"]]


def test_lineage_button_with_a_missing_queries_folder(pbip):
    r = run("desktop", "lineage", "--project", str(pbip), "--queries", str(pbip.parent / "nope"), "--no-pause")
    assert r.exit_code == 1
    assert "isn't a folder of query files" in r.output
    assert not (pbip.parent / "Sample.lineage.json").exists()


def test_lineage_button_with_unsaved_changes_asks_first(pbip, monkeypatch):
    open_in_desktop(monkeypatch, pbip, unsaved=True)
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    r = run("desktop", "lineage", "--server", "localhost:1", input="n\n\n")
    assert r.exit_code == 0, r.output
    assert "won't be in the lineage" in r.output and "Nothing written" in r.output
    assert not (pbip.parent / "Sample.lineage.json").exists()

    r = run("desktop", "lineage", "--server", "localhost:1", input="y\n\n")
    assert r.exit_code == 0, r.output
    assert (pbip.parent / "Sample.lineage.json").exists()


def test_lineage_button_cant_save(pbip, tmp_path):
    folder = tmp_path / "a folder"
    folder.mkdir()
    r = run("desktop", "lineage", "--project", str(pbip), "--out", str(folder), "--no-pause")
    assert r.exit_code == 1
    assert "can't save the lineage to" in r.output


def test_lineage_button_without_a_project(monkeypatch):
    monkeypatch.setattr(desktop, "find_open_file", lambda server: desktop.OpenFile())
    r = run("desktop", "lineage", "--server", "localhost:1")
    assert r.exit_code == 1
    assert "no project to trace. Run pbt desktop lineage --project <file.pbip>, or pbt lineage <folder>" in r.output


def test_lineage_file_is_named_after_the_model(tmp_path):
    assert desktop.lineage_file(tmp_path / "Sales.SemanticModel") == tmp_path / "Sales.lineage.json"
    assert desktop.lineage_file(tmp_path / "Plain folder") == tmp_path / "Plain folder.lineage.json"


def test_lineage_button_for_a_project_folder(pbip):
    r = run("desktop", "lineage", "--project", str(pbip.parent), "--no-pause")
    assert r.exit_code == 0, r.output
    assert (pbip.parent / "Sample.lineage.json").exists()
