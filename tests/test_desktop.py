"""The External Tools button (pbt desktop run / install) and pbt import --update."""

import base64
import io
import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from pbt import cli, desktop
from pbt.cli import app
from pbt.desktop import DesktopError, Proc

EXAMPLE = Path(__file__).parent.parent / "examples" / "Sample.SemanticModel"
runner = CliRunner()


def run(*args, input=None):
    return runner.invoke(app, list(args), input=input)


def make_project(root: Path, name: str = "Sample", by_connection: bool = False) -> Path:
    """A PBIP project like Desktop saves it: X.pbip, X.Report/definition.pbir, X.SemanticModel/."""
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(EXAMPLE, root / f"{name}.SemanticModel")
    (root / f"{name}.pbip").write_text(json.dumps({
        "version": "1.0", "artifacts": [{"report": {"path": f"{name}.Report"}}],
        "settings": {"enableAutoRecovery": True}}), encoding="utf-8")
    (root / f"{name}.Report").mkdir()
    ref = ({"byConnection": {"connectionString": "Data Source=powerbi://example/Workspace"}} if by_connection
           else {"byPath": {"path": f"../{name}.SemanticModel"}})
    # Desktop writes a BOM in some files; pbt must not mind.
    (root / f"{name}.Report" / "definition.pbir").write_text(
        "\ufeff" + json.dumps({"version": "4.0", "datasetReference": ref}), encoding="utf-8")
    return root / f"{name}.pbip"


@pytest.fixture
def pbip(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return make_project(tmp_path / "Work" / "Sales Project")


# --------------------------------------------------------------------------- the open file -> its model


def test_model_for_pbip_follows_the_report_reference(pbip):
    assert desktop.model_for_file(pbip) == (pbip.parent / "Sample.SemanticModel").resolve()


def test_model_for_project_folder_and_model_folder(pbip):
    assert desktop.model_for_file(pbip.parent) == pbip.parent / "Sample.SemanticModel"
    assert desktop.model_for_file(pbip.parent / "Sample.SemanticModel") == pbip.parent / "Sample.SemanticModel"


def test_model_for_pbip_whose_report_has_another_name(tmp_path):
    pbip = make_project(tmp_path / "p", "Model")
    renamed = pbip.with_name("Report v2.pbip")
    pbip.rename(renamed)
    assert desktop.model_for_file(renamed).name == "Model.SemanticModel"


def test_model_for_pbip_without_report_falls_back_to_same_name(tmp_path):
    pbip = make_project(tmp_path / "p")
    pbip.write_text(json.dumps({"version": "1.0", "artifacts": []}), encoding="utf-8")
    assert desktop.model_for_file(pbip).name == "Sample.SemanticModel"


def test_pbix_is_refused_with_how_to_save_as_pbip(tmp_path):
    with pytest.raises(DesktopError, match=r"\.pbix file\. pbt works on Power BI projects.*\.pbip"):
        desktop.model_for_file(tmp_path / "Sales.pbix")


def test_thin_report_is_refused(tmp_path):
    pbip = make_project(tmp_path / "p", by_connection=True)
    with pytest.raises(DesktopError, match="published semantic model"):
        desktop.model_for_file(pbip)


def test_model_bim_without_tmdl_is_refused_with_the_setting(tmp_path):
    pbip = make_project(tmp_path / "p")
    shutil.rmtree(pbip.parent / "Sample.SemanticModel" / "definition")
    with pytest.raises(DesktopError, match="Store semantic model using TMDL format"):
        desktop.model_for_file(pbip)


def test_missing_pbip(tmp_path):
    with pytest.raises(DesktopError, match="doesn't exist"):
        desktop.model_for_file(tmp_path / "Gone.pbip")


# --------------------------------------------------------------------------- small parsers


def test_parse_port():
    assert desktop.parse_port("localhost:51234") == 51234
    assert desktop.parse_port("localhost") is None
    assert desktop.parse_port(None) is None


def test_file_from_cmdline():
    exe = '"C:\\Program Files\\Microsoft Power BI Desktop\\bin\\PBIDesktop.exe"'
    assert desktop.file_from_cmdline(f'{exe} "C:\\Work\\Sales Project\\Sample.pbip"') == \
        Path("C:\\Work\\Sales Project\\Sample.pbip")
    assert desktop.file_from_cmdline(f"{exe} C:\\Work\\Sales.PBIX") == Path("C:\\Work\\Sales.PBIX")
    assert desktop.file_from_cmdline(exe) is None
    assert desktop.file_from_cmdline(None) is None


def test_bridge_pids_from_pipe_names():
    names = ["InitShutdown", "pbi-desktop-bridge-4242", "pbi-desktop-bridge-17", "pbi-desktop-bridge-x"]
    assert desktop.bridge_pids(names) == [17, 4242]


def test_process_json_from_powershell():
    # ConvertTo-Json writes a one-item array as the item itself.
    listeners, procs = desktop.parse_process_json(
        '{"listen":5120,"procs":{"pid":5120,"parent":900,"name":"msmdsrv.exe","cmd":null}}')
    assert listeners == [5120]
    assert procs == [Proc(5120, 900, "msmdsrv.exe", "")]
    assert desktop.parse_process_json('{"listen":null,"procs":null}') == ([], [])


# --------------------------------------------------------------------------- which Desktop owns the port

PROCS = [
    Proc(900, 1, "PBIDesktop.exe", '"PBIDesktop.exe" "C:\\Work\\A.pbip"'),
    Proc(5120, 900, "msmdsrv.exe", 'msmdsrv.exe -c -n "x" -s "C:\\WS\\AnalysisServicesWorkspace_a\\Data"'),
    Proc(901, 1, "PBIDesktop.exe", '"PBIDesktop.exe"'),
    Proc(6000, 901, "msmdsrv.exe", 'msmdsrv.exe -c -n "y" -s "C:\\WS\\AnalysisServicesWorkspace_b\\Data"'),
]


def test_desktop_for_port_by_listening_process():
    assert desktop.desktop_for_port(51234, [6000], PROCS).pid == 901
    assert desktop.desktop_for_port(51234, [5120], PROCS).pid == 900
    assert desktop.desktop_for_port(51234, [1234], PROCS) is None


def test_desktop_for_port_from_workspace_port_file():
    files = {Path("C:\\WS\\AnalysisServicesWorkspace_a\\Data") / "msmdsrv.port.txt": "51234".encode("utf-16"),
             Path("C:\\WS\\AnalysisServicesWorkspace_b\\Data") / "msmdsrv.port.txt": b"60000"}

    def read(p):
        if p not in files:
            raise FileNotFoundError(p)
        return files[p]

    assert desktop.desktop_for_port(51234, [], PROCS, read).pid == 900
    assert desktop.desktop_for_port(60000, [], PROCS, read).pid == 901
    assert desktop.desktop_for_port(1, [], PROCS, read) is None


# --------------------------------------------------------------------------- Desktop Bridge framing


class Duplex(io.RawIOBase):
    """A pipe: reads come from ``replies``, writes are kept."""

    def __init__(self, replies: list[dict]):
        data = b""
        for r in replies:
            body = json.dumps(r).encode()
            data += b"Content-Length: %d\r\n\r\n" % len(body) + body
        self.incoming = io.BytesIO(data)
        self.sent = b""

    def readable(self):
        return True

    def writable(self):
        return True

    def read(self, n=-1):
        return self.incoming.read(n)

    def write(self, b):
        self.sent += bytes(b)
        return len(b)


def test_rpc_frames_request_and_skips_notifications():
    pipe = Duplex([{"jsonrpc": "2.0", "method": "progress", "params": {}},
                   {"jsonrpc": "2.0", "id": 1,
                    "result": {"currentFilePath": "C:\\Work\\A.pbip", "hasUnsavedChanges": False}}])
    result = desktop.rpc(pipe, "application.state.get/v1")
    assert result["currentFilePath"] == "C:\\Work\\A.pbip"
    header, body = pipe.sent.split(b"\r\n\r\n", 1)
    assert header == b"Content-Length: %d" % len(body)
    assert json.loads(body) == {"jsonrpc": "2.0", "id": 1, "method": "application.state.get/v1"}


def test_rpc_error_and_bad_replies():
    with pytest.raises(DesktopError, match="Another operation is in progress"):
        desktop.rpc(Duplex([{"jsonrpc": "2.0", "id": 1,
                             "error": {"code": -32000, "message": "Another operation is in progress"}}]), "m")
    with pytest.raises(DesktopError, match="closed the connection"):
        desktop.rpc(Duplex([]), "m")


def test_slow_desktop_times_out():
    import threading
    gate = threading.Event()
    with pytest.raises(DesktopError, match="didn't answer in time"):
        desktop._with_timeout(lambda: gate.wait(5) or {}, 0.05)
    gate.set()


# --------------------------------------------------------------------------- find_open_file


def finder(listeners, pipes, states, procs=PROCS):
    def state(pid):
        if isinstance(states[pid], Exception):
            raise states[pid]
        return states[pid]
    return dict(is_windows=True, processes=lambda port: (listeners, procs), pipes=lambda: pipes, state=state)


def test_find_open_file_asks_the_bridge_of_the_right_window():
    found = desktop.find_open_file("localhost:51234", **finder(
        [6000], [900, 901], {900: {"currentFilePath": "C:\\A.pbip"},
                             901: {"currentFilePath": "C:\\B.pbip", "hasUnsavedChanges": True}}))
    assert (found.path, found.unsaved, found.how) == (Path("C:\\B.pbip"), True, "Desktop Bridge")


def test_find_open_file_falls_back_to_the_command_line():
    found = desktop.find_open_file("localhost:51234", **finder(
        [5120], [900], {900: DesktopError("Desktop didn't answer in time")}))
    assert (found.path, found.unsaved, found.how) == (Path("C:\\Work\\A.pbip"), None, "Desktop's command line")
    assert any("didn't answer" in n for n in found.notes)


def test_find_open_file_without_bridge_pipe_uses_command_line():
    found = desktop.find_open_file("localhost:51234", **finder([5120], [], {}))
    assert found.path == Path("C:\\Work\\A.pbip")
    assert any("Desktop Bridge" in n for n in found.notes)


def test_find_open_file_unknown_window_with_several_bridges_gives_choices():
    found = desktop.find_open_file("localhost:51234", **finder(
        [], [900, 901], {900: {"currentFilePath": "C:\\A.pbip"}, 901: {"currentFilePath": "C:\\B.pbip"}}))
    assert found.path is None
    assert found.choices == [Path("C:\\A.pbip"), Path("C:\\B.pbip")]


def test_find_open_file_unknown_window_with_one_bridge():
    found = desktop.find_open_file("localhost:51234", **finder([], [901], {901: {"currentFilePath": "C:\\B.pbip"}}))
    assert found.path == Path("C:\\B.pbip")


def test_find_open_file_new_unsaved_file():
    found = desktop.find_open_file("localhost:51234", **finder([6000], [901], {901: {"currentFilePath": None}}))
    assert found.path is None
    assert any("no file is open" in n for n in found.notes)


def test_find_open_file_off_windows():
    found = desktop.find_open_file("localhost:1", is_windows=False)
    assert found.path is None and "not running on Windows" in found.notes[0]


# --------------------------------------------------------------------------- pbt desktop run


def test_run_with_project_writes_queries_next_to_the_pbip(pbip):
    r = run("desktop", "run", "--project", str(pbip), "--no-pause")
    assert r.exit_code == 0, r.output
    queries = pbip.parent / "queries"
    assert (queries / "Sales.sql").exists()
    assert "2 converted, 1 partly converted" in r.output
    assert not (Path.cwd() / "queries").exists()


def test_run_finds_the_open_file(pbip, monkeypatch):
    monkeypatch.setattr(desktop, "find_open_file",
                        lambda server: desktop.OpenFile(path=pbip, unsaved=False, how="Desktop Bridge"))
    r = run("desktop", "run", "--server", "localhost:51234", "--database", "abc", "--no-pause")
    assert r.exit_code == 0, r.output
    assert f"has {pbip} open (Desktop Bridge)" in r.output
    assert (pbip.parent / "queries" / "Sales.sql").exists()


def test_run_pyspark_and_out(pbip, tmp_path):
    r = run("desktop", "run", "--project", str(pbip), "--lang", "pyspark", "--out", str(tmp_path / "py"),
            "--no-pause")
    assert r.exit_code == 0, r.output
    assert (tmp_path / "py" / "Sales.py").exists()


def test_run_unsaved_changes_asks_first(pbip, monkeypatch):
    monkeypatch.setattr(desktop, "find_open_file", lambda server: desktop.OpenFile(path=pbip, unsaved=True))
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    r = run("desktop", "run", "--server", "localhost:1", input="n\n\n")
    assert r.exit_code == 0, r.output
    assert "unsaved changes" in r.output and "Nothing written" in r.output
    assert not (pbip.parent / "queries").exists()

    r = run("desktop", "run", "--server", "localhost:1", input="y\n\n")
    assert r.exit_code == 0, r.output
    assert (pbip.parent / "queries" / "Sales.sql").exists()
    assert "Press Enter to close" in r.output


def test_run_unsaved_changes_without_console_warns_and_imports(pbip, monkeypatch):
    monkeypatch.setattr(desktop, "find_open_file", lambda server: desktop.OpenFile(path=pbip, unsaved=True))
    r = run("desktop", "run", "--server", "localhost:1")
    assert r.exit_code == 0, r.output
    assert "unsaved changes" in r.output
    assert (pbip.parent / "queries" / "Sales.sql").exists()


def test_run_asks_for_the_path_when_it_cant_tell(pbip, monkeypatch):
    monkeypatch.setattr(desktop, "find_open_file", lambda server: desktop.OpenFile(notes=["no bridge"]))
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    r = run("desktop", "run", "--server", "localhost:1", input=f'"{pbip}"\n\n')
    assert r.exit_code == 0, r.output
    assert "· no bridge" in r.output
    assert (pbip.parent / "queries" / "Sales.sql").exists()


def test_run_lets_you_pick_a_window(tmp_path, monkeypatch):
    a = make_project(tmp_path / "A")
    b = make_project(tmp_path / "B")
    monkeypatch.setattr(desktop, "find_open_file", lambda server: desktop.OpenFile(choices=[a, b]))
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    r = run("desktop", "run", input="2\n\n")
    assert r.exit_code == 0, r.output
    assert (b.parent / "queries" / "Sales.sql").exists()
    assert not (a.parent / "queries").exists()


def test_run_without_a_project_and_no_console_fails_plainly(monkeypatch):
    monkeypatch.setattr(desktop, "find_open_file", lambda server: desktop.OpenFile())
    r = run("desktop", "run", "--server", "localhost:1")
    assert r.exit_code == 1
    assert "no project to import" in r.output


def test_run_pbix_explains_pbip(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop, "find_open_file", lambda server: desktop.OpenFile(path=tmp_path / "Sales.pbix"))
    r = run("desktop", "run", "--server", "localhost:1", "--no-pause")
    assert r.exit_code == 1
    assert "Power BI project files (*.pbip)" in r.output


def test_pressing_the_button_twice_keeps_edits_and_reports_unchanged(pbip):
    assert run("desktop", "run", "--project", str(pbip), "--no-pause").exit_code == 0
    sql = pbip.parent / "queries" / "Sales.sql"
    r = run("desktop", "run", "--project", str(pbip), "--no-pause")
    assert r.exit_code == 0, r.output
    assert "3 unchanged" in r.output
    sql.write_text(sql.read_text().replace("`Year` = 2026", "`Year` >= 2025"))
    r = run("desktop", "run", "--project", str(pbip), "--no-pause")
    assert "was edited, and pbt can't tell whether the model's query changed too" in r.output
    assert ">= 2025" in sql.read_text()


def test_pressing_the_button_after_a_change_in_desktop_updates_the_file(pbip):
    assert run("desktop", "run", "--project", str(pbip), "--no-pause").exit_code == 0
    tmdl = pbip.parent / "Sample.SemanticModel/definition/tables/Sales.tmdl"
    tmdl.write_text(tmdl.read_text().replace("each [Year] = 2026", "each [Year] = 2027"))
    r = run("desktop", "run", "--project", str(pbip), "--no-pause")
    assert r.exit_code == 0, r.output
    assert "updated: the query in the model changed" in r.output
    assert "`Year` = 2027" in (pbip.parent / "queries" / "Sales.sql").read_text()
    # pbt keeps a hash of what it wrote, nothing else.
    state = json.loads((pbip.parent / "queries" / ".pbt-imported.json").read_text())
    assert set(state) == {"Sales.sql", "Sales Targets.sql", "Customers.sql"}


# --------------------------------------------------------------------------- pbt import --update


@pytest.fixture
def project(tmp_path, monkeypatch):
    shutil.copytree(EXAMPLE, tmp_path / "Sample.SemanticModel")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _edit_sales_m_in_desktop(project: Path, old: str, new: str) -> None:
    tmdl = project / "Sample.SemanticModel/definition/tables/Sales.tmdl"
    text = tmdl.read_text()
    assert old in text
    tmdl.write_text(text.replace(old, new))


def test_update_takes_desktop_edits_of_built_queries(project):
    assert run("import", "Sample.SemanticModel").exit_code == 0
    sql = project / "queries" / "Sales.sql"
    sql.write_text(sql.read_text().replace("`Year` = 2026", "`Year` >= 2025"))
    assert run("build", "Sample.SemanticModel").exit_code == 0

    # Built and untouched: nothing to do.
    r = run("import", "Sample.SemanticModel", "--update")
    assert r.exit_code == 0, r.output
    assert "unchanged" in r.output and ">= 2025" in sql.read_text()

    # The M is changed in Desktop after the build: the file takes the change.
    _edit_sales_m_in_desktop(project, "each [Year] >= 2025", "each [Year] >= 2024")
    r = run("import", "Sample.SemanticModel", "--update")
    assert r.exit_code == 0, r.output
    assert "updated: the query in the model changed" in r.output
    assert ">= 2024" in sql.read_text()

    # Without --update, an existing file is still never touched.
    _edit_sales_m_in_desktop(project, "each [Year] >= 2024", "each [Year] >= 2023")
    r = run("import", "Sample.SemanticModel")
    assert "already exists" in r.output and ">= 2024" in sql.read_text()


def test_update_keeps_file_edits_not_built_yet(project):
    assert run("import", "Sample.SemanticModel").exit_code == 0
    assert run("build", "Sample.SemanticModel").exit_code == 0
    sql = project / "queries" / "Sales.sql"
    sql.write_text(sql.read_text().replace("`Year` = 2026", "`Year` >= 2025"))
    r = run("import", "Sample.SemanticModel", "--update")
    assert "edits that aren't built yet" in r.output
    assert ">= 2025" in sql.read_text()


def test_update_keeps_file_when_both_changed(project):
    assert run("import", "Sample.SemanticModel").exit_code == 0
    assert run("build", "Sample.SemanticModel").exit_code == 0
    sql = project / "queries" / "Sales.sql"
    sql.write_text(sql.read_text().replace("`Year` = 2026", "`Year` >= 2025"))
    _edit_sales_m_in_desktop(project, "each [Year] = 2026", "each [Year] = 2027")
    r = run("import", "Sample.SemanticModel", "--update")
    assert "both queries/Sales.sql and the model's query changed" in r.output
    assert ">= 2025" in sql.read_text()


def test_update_keeps_file_built_by_an_older_pbt(project):
    assert run("import", "Sample.SemanticModel").exit_code == 0
    sql = project / "queries" / "Sales.sql"
    sql.write_text(sql.read_text().replace("`Year` = 2026", "`Year` = 2026 AND `Year` > 2000"))
    assert run("build", "Sample.SemanticModel").exit_code == 0
    tmdl = project / "Sample.SemanticModel/definition/tables/Sales.tmdl"
    text = tmdl.read_text()
    import re
    tmdl.write_text(re.sub(r" m:[0-9a-f]{12}", "", text))
    _edit_sales_m_in_desktop(project, "[Year] = 2026", "[Year] = 2027")
    r = run("import", "Sample.SemanticModel", "--update")
    assert "older pbt" in r.output
    assert "= 2026" in sql.read_text()


def test_update_ignores_a_build_from_the_other_language(project):
    assert run("import", "Sample.SemanticModel").exit_code == 0
    assert run("build", "Sample.SemanticModel").exit_code == 0  # built from .sql
    assert run("import", "Sample.SemanticModel", "--lang", "pyspark", "--out", "py").exit_code == 0
    py = project / "py" / "Sales.py"
    py.write_text(py.read_text() + "\n# a note\n")
    _edit_sales_m_in_desktop(project, "each [Year] = 2026", "each [Year] = 2027")
    r = run("import", "Sample.SemanticModel", "--lang", "pyspark", "--out", "py", "--update")
    assert "can't tell whether the model's query changed too" in r.output
    assert "# a note" in py.read_text()


def test_import_rejects_unknown_lang(project):
    r = run("import", "Sample.SemanticModel", "--lang", "scala")
    assert r.exit_code != 0


# --------------------------------------------------------------------------- pbt desktop install


def test_tool_definition():
    d = desktop.tool_definition("C:\\Python312\\python.exe")
    assert d["path"] == "C:\\Python312\\python.exe"
    assert d["arguments"] == '-m pbt desktop run --server "%server%" --database "%database%"'
    assert set(d) == {"version", "name", "description", "path", "arguments", "iconData"}
    assert d["iconData"].startswith("image/png;base64,")  # no "data:" prefix, as Desktop wants
    png = base64.b64decode(d["iconData"].split(",", 1)[1])
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert "--lang pyspark" in desktop.tool_definition("python", "pyspark")["arguments"]


def test_default_tools_dir():
    assert desktop.default_tools_dir({"CommonProgramFiles(x86)": "C:\\CF86", "CommonProgramFiles": "C:\\CF"}) == \
        Path("C:\\CF86") / "Microsoft Shared" / "Power BI Desktop" / "External Tools"
    assert desktop.default_tools_dir({"CommonProgramFiles": "C:\\CF"}).parts[0] == "C:\\CF"
    assert desktop.default_tools_dir({}) is None


def test_install_writes_the_tool_file(tmp_path):
    r = run("desktop", "install", "--dir", str(tmp_path / "External Tools"), "--name", "pbt SQL")
    assert r.exit_code == 0, r.output
    d = json.loads((tmp_path / "External Tools" / "pbt.pbitool.json").read_text(encoding="utf-8"))
    assert d["name"] == "pbt SQL" and "%server%" in d["arguments"]
    assert "Restart Power BI Desktop" in r.output


def test_install_print(tmp_path):
    r = run("desktop", "install", "--print", "--lang", "pyspark")
    assert r.exit_code == 0
    assert "--lang pyspark" in json.loads(r.output)["arguments"]


def test_install_without_rights_saves_a_copy_and_says_how(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    locked = tmp_path / "locked"

    def deny(*a, **k):
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "mkdir", deny)
    r = run("desktop", "install", "--dir", str(locked))
    assert r.exit_code == 1
    assert "administrator" in r.output and "copy" in r.output
    assert (tmp_path / "pbt.pbitool.json").exists()


def test_windows_processes_runs_an_encoded_powershell_script(monkeypatch):
    import subprocess
    seen = {}

    def fake_run(args, **kwargs):
        seen["args"] = args
        return subprocess.CompletedProcess(args, 0, stdout='{"listen":[6000],"procs":[]}\n', stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert desktop.windows_processes(51234) == ([6000], [])
    assert seen["args"][:4] == ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand"]
    script = base64.b64decode(seen["args"][4]).decode("utf-16-le")
    assert "-LocalPort 51234" in script and "msmdsrv.exe" in script
