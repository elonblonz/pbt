"""The build button (pbt desktop build): pbt build on the open project, then Desktop reloads it from disk."""

import json
from pathlib import Path

import pytest
from test_desktop import make_project, run

from pbt import cli, desktop
from pbt.desktop import DesktopError
from pbt.project import build_model

SALES = "Sample.SemanticModel/definition/tables/Sales.tmdl"


@pytest.fixture
def pbip(tmp_path, monkeypatch):
    elsewhere = tmp_path / "Desktop starts tools here"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    return make_project(tmp_path / "Work" / "Sales Project")


def imported(pbip: Path) -> Path:
    """Press the import button, then edit Sales.sql as someone would."""
    assert run("desktop", "run", "--project", str(pbip), "--no-pause").exit_code == 0
    sql = pbip.parent / "queries" / "Sales.sql"
    sql.write_text(sql.read_text().replace("`Year` = 2026", "`Year` >= 2025"))
    return sql


def edit_m_in_desktop(pbip: Path, old: str, new: str) -> None:
    tmdl = pbip.parent / SALES
    text = tmdl.read_text()
    assert old in text
    tmdl.write_text(text.replace(old, new))


class FakeBridge:
    """Answers bridge_call like one Desktop window would, and records what was asked."""

    def __init__(self, unsaved_after=False, methods=("application.state.get/v1", "bridge.manifest",
                                                     "file.reload/v1"), reload=None, manifest=None):
        self.calls = []
        self.unsaved_after = unsaved_after
        self.methods = methods
        self.reload = {"success": True} if reload is None else reload
        self.manifest = manifest

    def __call__(self, pid, method, params=None, timeout=5.0):
        self.calls.append((pid, method, params))
        if method == "application.state.get/v1":
            return {"currentFilePath": "C:\\Work\\Sales Project\\Sample.pbip", "hasUnsavedChanges": self.unsaved_after}
        if method == "bridge.manifest":
            if isinstance(self.manifest, Exception):
                raise self.manifest
            return {"methods": [{"name": m} for m in self.methods]}
        if method == "file.reload/v1":
            if isinstance(self.reload, Exception):
                raise self.reload
            return self.reload
        raise DesktopError(f"unexpected {method}")

    def reloads(self):
        return [c for c in self.calls if c[1] == "file.reload/v1"]


@pytest.fixture
def bridge(pbip, monkeypatch):
    """Desktop has ``pbip`` open, saved, with its bridge on process 900."""
    fake = FakeBridge()
    monkeypatch.setattr(desktop, "bridge_call", fake)
    monkeypatch.setattr(desktop, "find_open_file",
                        lambda server: desktop.OpenFile(path=pbip, unsaved=False, how="Desktop Bridge", pid=900))
    return fake


def press(*extra, input=None):
    return run("desktop", "build", "--server", "localhost:51234", "--database", "abc", *extra, input=input)


# --------------------------------------------------------------------------- build_model(dry_run=True)


def test_dry_run_writes_nothing_and_says_what_would_change(pbip):
    imported(pbip)
    model, queries = pbip.parent / "Sample.SemanticModel", pbip.parent / "queries"
    before = (pbip.parent / SALES).read_text()
    preview = {r.name: r.status for r in build_model(model, queries, dry_run=True)}
    assert preview["Sales"] == "build"
    assert (pbip.parent / SALES).read_text() == before
    build_model(model, queries)
    assert {r.status for r in build_model(model, queries, dry_run=True)} == {"ok"}


def test_dry_run_flags_a_built_query_changed_in_desktop(pbip):
    imported(pbip)
    model, queries = pbip.parent / "Sample.SemanticModel", pbip.parent / "queries"
    build_model(model, queries)
    edit_m_in_desktop(pbip, "[Region] <> null", "[Region] <> \"Test\"")
    sales = next(r for r in build_model(model, queries, dry_run=True) if r.name == "Sales")
    assert sales.status == "overwrites"
    assert "changed since the last pbt build" in sales.detail[0]


def test_dry_run_flags_a_query_changed_in_desktop_since_import(pbip):
    imported(pbip)
    model, queries = pbip.parent / "Sample.SemanticModel", pbip.parent / "queries"
    edit_m_in_desktop(pbip, "[Region] <> null", "[Region] <> \"Test\"")
    sales = next(r for r in build_model(model, queries, dry_run=True) if r.name == "Sales")
    assert sales.status == "overwrites"
    assert "since pbt imported it" in sales.detail[0]


def test_dry_run_without_import_record_cant_tell_and_just_builds(pbip):
    imported(pbip)
    (pbip.parent / "queries" / ".pbt-imported.json").unlink()
    edit_m_in_desktop(pbip, "[Region] <> null", "[Region] <> \"Test\"")
    preview = build_model(pbip.parent / "Sample.SemanticModel", pbip.parent / "queries", dry_run=True)
    assert next(r for r in preview if r.name == "Sales").status == "build"


# --------------------------------------------------------------------------- pbt desktop build


def test_build_button_builds_and_reloads(pbip, bridge):
    imported(pbip)
    r = press()
    assert r.exit_code == 0, r.output
    tmdl = (pbip.parent / SALES).read_text()
    assert "[Year] >= 2025" in tmdl
    # Same header as pbt build run in the project folder, wherever Desktop started the tool.
    assert "// pbt:generated from queries/Sales.sql " in tmdl
    assert "Desktop reloaded the model" in r.output
    assert bridge.reloads() == [(900, "file.reload/v1", {"reloadModelDefinition": True})]
    # Asked again just before reloading, in case something changed during the build.
    assert [c[1] for c in bridge.calls] == ["application.state.get/v1", "bridge.manifest", "file.reload/v1"]
    assert run("check", str(pbip.parent / "Sample.SemanticModel"),
               "--queries", str(pbip.parent / "queries")).exit_code == 0


def test_build_button_shows_what_it_will_do_and_asks(pbip, bridge, monkeypatch):
    imported(pbip)
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    before = (pbip.parent / SALES).read_text()
    r = press(input="n\n\n")
    assert r.exit_code == 0, r.output
    assert "Sales" in r.output and "build" in r.output and "and reload Desktop?" in r.output
    assert "Nothing written" in r.output
    assert (pbip.parent / SALES).read_text() == before
    assert bridge.reloads() == []
    r = press(input="\n\n")  # Enter: yes, then Enter to close
    assert r.exit_code == 0, r.output
    assert "[Year] >= 2025" in (pbip.parent / SALES).read_text()
    assert len(bridge.reloads()) == 1


def test_build_button_refuses_unsaved_changes(pbip, bridge, monkeypatch):
    imported(pbip)
    monkeypatch.setattr(desktop, "find_open_file",
                        lambda server: desktop.OpenFile(path=pbip, unsaved=True, how="Desktop Bridge", pid=900))
    before = (pbip.parent / SALES).read_text()
    r = press("--no-pause", "--force")
    assert r.exit_code == 1
    assert "unsaved changes" in r.output and "Ctrl+S" in r.output
    assert (pbip.parent / SALES).read_text() == before
    assert bridge.calls == []


def test_build_button_nothing_to_build(pbip, bridge):
    imported(pbip)
    assert press().exit_code == 0
    bridge.calls.clear()
    r = press()
    assert r.exit_code == 0, r.output
    assert "Nothing to build" in r.output
    assert bridge.calls == []


def test_build_button_asks_before_replacing_a_change_made_in_desktop(pbip, bridge, monkeypatch):
    imported(pbip)
    assert press().exit_code == 0
    edit_m_in_desktop(pbip, "[Region] <> null", "[Region] <> \"Test\"")
    # No console to ask in: refused.
    r = press()
    assert r.exit_code == 1
    assert "changed in the model since pbt last wrote or read it" in r.output and "--force" in r.output
    assert "<> \"Test\"" in (pbip.parent / SALES).read_text()
    # Asked, and the answer is no.
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    r = press(input="n\n\n")
    assert "Replace it?" in r.output and "Nothing written" in r.output
    assert "<> \"Test\"" in (pbip.parent / SALES).read_text()
    # --force builds without asking.
    monkeypatch.setattr(cli, "_interactive", lambda: False)
    r = press("--force")
    assert r.exit_code == 0, r.output
    assert "<> \"Test\"" not in (pbip.parent / SALES).read_text()


def test_build_button_without_bridge_needs_a_yes_and_says_to_reopen(pbip, monkeypatch):
    imported(pbip)
    monkeypatch.setattr(desktop, "find_open_file",
                        lambda server: desktop.OpenFile(path=pbip, how="Desktop's command line"))
    before = (pbip.parent / SALES).read_text()
    r = press()
    assert r.exit_code == 1
    assert "--no-reload" in r.output
    assert (pbip.parent / SALES).read_text() == before
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    r = press(input="y\ny\n\n")
    assert r.exit_code == 0, r.output
    assert "[Year] >= 2025" in (pbip.parent / SALES).read_text()
    assert "close Desktop without saving, then open" in r.output


def test_build_with_project_and_no_reload_from_a_terminal(pbip):
    imported(pbip)
    r = run("desktop", "build", "--project", str(pbip), "--no-reload", "--no-pause")
    assert r.exit_code == 0, r.output
    assert "[Year] >= 2025" in (pbip.parent / SALES).read_text()
    assert "reload" not in r.output.lower()


def test_build_button_does_not_reload_over_changes_made_during_the_build(pbip, bridge):
    imported(pbip)
    bridge.unsaved_after = True
    r = press()
    assert r.exit_code == 1
    assert "unsaved changes made during the build" in r.output
    assert "[Year] >= 2025" in (pbip.parent / SALES).read_text()
    assert bridge.reloads() == []


def test_build_button_on_a_desktop_without_reload(pbip, bridge):
    imported(pbip)
    bridge.methods = ("application.state.get/v1", "bridge.manifest")
    r = press()
    assert r.exit_code == 1
    assert "can't reload a project from disk" in r.output and "without saving" in r.output
    assert bridge.reloads() == []


def test_build_button_tries_reload_when_the_manifest_wont_say(pbip, bridge):
    imported(pbip)
    bridge.manifest = DesktopError("Desktop answered bridge.manifest with an error: Method not found")
    r = press()
    assert r.exit_code == 0, r.output
    assert len(bridge.reloads()) == 1


@pytest.mark.parametrize("answer", [{"success": False}, DesktopError("Another operation is in progress")])
def test_build_button_reload_fails(pbip, bridge, answer):
    imported(pbip)
    bridge.reload = answer
    r = press()
    assert r.exit_code == 1
    assert "reload failed" in r.output and "The build is on disk" in r.output
    assert "[Year] >= 2025" in (pbip.parent / SALES).read_text()


def test_build_button_before_import(pbip, bridge):
    r = press()
    assert r.exit_code == 1
    assert "no query files" in r.output and "import" in r.output


def test_build_button_reports_queries_that_cant_be_built(pbip, bridge):
    imported(pbip)
    (pbip.parent / "queries" / "Nowhere.sql").write_text("SELECT 1 AS x")
    r = press()
    assert r.exit_code == 1
    assert "no table or expression named 'Nowhere'" in r.output
    assert "[Year] >= 2025" in (pbip.parent / SALES).read_text()
    assert len(bridge.reloads()) == 1


def test_picking_a_window_takes_its_process_and_unsaved_state(pbip, monkeypatch):
    other = pbip.with_name("Other.pbip")
    found = desktop.OpenFile(choices=[other, pbip], windows=[(900, False), (901, True)])
    monkeypatch.setattr(desktop, "find_open_file", lambda server: found)
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    imported(pbip)
    r = press(input="2\n\n")
    assert r.exit_code == 1
    assert "unsaved changes" in r.output
    found.path = None
    # The import button warns too now.
    r = run("desktop", "run", "--server", "localhost:1", input="2\nn\n\n")
    assert "unsaved changes" in r.output and "Nothing written" in r.output


# --------------------------------------------------------------------------- bridge helpers


def test_bridge_methods_and_reload():
    assert desktop.bridge_methods(1, FakeBridge()) == {"application.state.get/v1", "bridge.manifest",
                                                      "file.reload/v1"}
    assert desktop.bridge_methods(1, lambda pid, m: {"methods": "?"}) is None
    assert desktop.bridge_methods(1, FakeBridge(manifest=OSError("pipe gone"))) is None
    fake = FakeBridge()
    desktop.reload_from_disk(7, fake)
    assert fake.calls == [(7, "file.reload/v1", {"reloadModelDefinition": True})]
    with pytest.raises(DesktopError, match="without success"):
        desktop.reload_from_disk(7, FakeBridge(reload={}))


def test_bridge_call_passes_params_through_the_pipe(monkeypatch):
    from test_desktop import Duplex
    pipe = Duplex([{"jsonrpc": "2.0", "id": 1, "result": {"success": True}}])

    class Opened:
        def __enter__(self):
            return pipe

        def __exit__(self, *a):
            return False

    seen = []
    monkeypatch.setattr("builtins.open", lambda path, *a, **k: seen.append(path) or Opened())
    assert desktop.bridge_call(42, "file.reload/v1", {"reloadModelDefinition": True}) == {"success": True}
    assert seen == ["\\\\.\\pipe\\pbi-desktop-bridge-42"]
    body = json.loads(pipe.sent.split(b"\r\n\r\n", 1)[1])
    assert body["params"] == {"reloadModelDefinition": True}


# --------------------------------------------------------------------------- pbt desktop install


def test_build_tool_definition():
    d = desktop.tool_definition("C:\\Python312\\python.exe", "pyspark", "pbt build", button="build")
    assert d["arguments"] == '-m pbt desktop build --server "%server%" --database "%database%"'
    assert d["name"] == "pbt build" and "reload" in d["description"]


def test_install_writes_both_buttons(tmp_path):
    folder = tmp_path / "External Tools"
    r = run("desktop", "install", "--dir", str(folder), "--name", "pbt SQL", "--button", "both")
    assert r.exit_code == 0, r.output
    assert sorted(p.name for p in folder.iterdir()) == ["pbt-build.pbitool.json", "pbt.pbitool.json"]
    imp = json.loads((folder / "pbt.pbitool.json").read_text(encoding="utf-8"))
    build = json.loads((folder / "pbt-build.pbitool.json").read_text(encoding="utf-8"))
    assert imp["name"] == "pbt SQL" and "desktop run" in imp["arguments"]
    assert build["name"] == "pbt SQL build" and "desktop build" in build["arguments"]
    assert "pbt SQL and pbt SQL build are under External Tools" in r.output


def test_install_one_button(tmp_path):
    folder = tmp_path / "External Tools"
    r = run("desktop", "install", "--dir", str(folder), "--button", "build")
    assert r.exit_code == 0, r.output
    assert [p.name for p in folder.iterdir()] == ["pbt-build.pbitool.json"]
    r = run("desktop", "install", "--print", "--button", "build")
    assert "desktop build" in json.loads(r.output)["arguments"]
    assert run("desktop", "install", "--print", "--button", "both").exit_code != 0
    assert run("desktop", "install", "--button", "lint,nonsense").exit_code != 0
    assert run("desktop", "install", "--button", "nonsense").exit_code != 0


def test_install_without_rights_saves_both_and_says_how(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def deny(*a, **k):
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "mkdir", deny)
    r = run("desktop", "install", "--dir", str(tmp_path / "locked"), "--button", "both")
    assert r.exit_code == 1
    assert (tmp_path / "pbt.pbitool.json").exists() and (tmp_path / "pbt-build.pbitool.json").exists()
    assert r.output.count("copy \"") == 2
