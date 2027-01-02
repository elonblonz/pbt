"""Power BI Desktop's External Tools buttons: find the model open in Desktop, then import its queries,
build them back into it and ask Desktop to reload it from disk (``file.reload/v1``), report the steps that
stop query folding, or trace where its columns come from.

Desktop starts an external tool with ``%server%`` (``localhost:<port>`` of the model's local Analysis
Services instance) and ``%database%``, never with the file it has open. pbt finds the file, in order:

1. the Desktop Bridge (``application.state.get/v1`` over the named pipe ``pbi-desktop-bridge-<pid>``),
   which also says whether Desktop has unsaved changes;
2. the command line of the Desktop process, which names the file when it was opened by double-click;
3. asking, in the tool's console window (see ``cli.py``).

The Desktop process is the parent of the ``msmdsrv.exe`` that listens on ``%server%``'s port.
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Callable

TOOL_FILE = "pbt.pbitool.json"
BUILD_TOOL_FILE = "pbt-build.pbitool.json"
LINT_TOOL_FILE = "pbt-lint.pbitool.json"
LINEAGE_TOOL_FILE = "pbt-lineage.pbitool.json"
BUTTONS = ("import", "build", "lint", "lineage")
TOOL_FILES = {"import": TOOL_FILE, "build": BUILD_TOOL_FILE, "lint": LINT_TOOL_FILE,
              "lineage": LINEAGE_TOOL_FILE}
LINEAGE_SUFFIX = ".lineage.json"
TOOLS_SUBDIR = Path("Microsoft Shared") / "Power BI Desktop" / "External Tools"
PIPE_DIR = "\\\\.\\pipe\\"
PIPE_PREFIX = "pbi-desktop-bridge-"
PROJECT_HINT = ("pbt works on Power BI projects: in Desktop, use File > Save as and pick "
                "Power BI project files (*.pbip)")

# 32x32 PNG: two arrows on a dark teal square.
ICON_PNG = (
    "iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAYAAABzenr0AAAEfElEQVR42s2XW4hVZRTHf+vbe5+z55wzZ862GbtBqeUNKSKS"
    "LhQS3SwIeokwzOgi+lYPRRCZvQhRSDUYDlJeInpRekidkEoQevDBsKxBzawsiBjNcUbnzDl7f/tbPczB1HNNR2rB9/Lty/df"
    "//Vf/8UngAAKED395Eowz6LpLUDA1EaCeN+C2ziy5ZOB2p4IIMXnHo+MzXxsfO9hnEPTlMsR4nlgDM6mnzs/Xjr24dYRYfVq"
    "U/rl8KCXyz3kxssWMIiYy4JA1QHO5HN+Wi7vOjVz7iNedN3VK0wm84JWKgkiASLC5QoRQcRonCQmk5kTnhj+0yCyEucU8C45"
    "QcCIdJKDh3OKyEoDLNA0lUulXQHfGMrVKom1eMa0YsJomgqwwAD+VDCbWEtvscg7zzxPPgwZr1Twvbak+i2z9ozpeAWeRzVJ"
    "WPHgYna99gZXliJGy2WCNiD85oJVRstlVLVjBnzP5/jYKDfPmMneN9/mibVvseeH75keRSTWdg5AVQl8nwfmzcc3Xq3C0gIA"
    "2DSlmMuTy2ZxqlzZU2LHq6/z8kebGNi5nVKpByOmLiGJli3RRtlc0V3kYP/7hEHmonThVDG1bugf3M6abVuJbYIR4dwDm2pA"
    "ahq42DAi2Jqj3jlnHpnAx6nWzLdNCUSEJE356sB35MOQBt/VwVVVAs9j4ezZeGJwqviex8bdX7J8/ToKYYjvee1LcG5fT1Sr"
    "aN0udXqYLFtCb7GHoXfX0dtdBODFTR/Qv3M7UaGA1MrScRcIUAjDydQVRLT2E6nToyDYNCCXyRLlC5yemGDpe2vZ8c0+pnV3"
    "o6oND6edCTlVUEUEnIOyNRQCh3ONS5YNAvYd/YmXtmzk64ND9PWUzuqgaaLNSvCPmBTrhHLisWrh7+wbLjD4W0QpY0lVzgOb"
    "r7XgX6dPE+XzJB2M9ZYy90WJU4N1hoF7j7Jq0c+ITILyLliBESpxhTipMi3fRers2WdyMU4YGOVU1aevK2Hb4kPccc0Yrpzh"
    "TGKIY59RwOoFYqwNVE3Ozy3nO3xRtFMARmB4PMPd146x+f4fuaE0wUTVJwwct08/AwiFIMVpJ+MZDpzIcbIaNARR74RA7ISn"
    "5hxnzV3HiLKWSuzhG62NLwXRzmd04HjsswXsPFavm8YMTHYdt/aNE+Vi4oqPOfdA0Ul2tdNZDYI2fd2vH0SQ9ZTlu29k/4k8"
    "/YuOIirE1hB4jv3DBU5W/Rqd0mYeQOC7pvS3mIbQl4tZP3QVh091sXXxIaLQkjrhlb3X88Wv08hlkzoRNjIzVQh9Je+7SRPr"
    "tAusCr1hwp4/itzz6U1svu8It80YIWuUTMZSCFJSNR0JQVWalqDlH6wToqzlyGjIozvmM3i4jy7fYZ3gVHBKB0taykWiZUuS"
    "dpbsiTJhDYGBnqxl5KwGLjmsAYbE87R2aWgYqQqhr4jo1Byu6sTzFBgyqA5gjABpO0VLzZ6nIPMUYwTVATMya+4Gl8S7TD4X"
    "oGpbMaH/ov2bXs1UrcnnApfEu0Zmzd3wP7ic/sfX878BEtkzI426b9IAAAAASUVORK5CYII="
)


class DesktopError(Exception):
    """Something the person pressing the button has to fix; the message says what."""


# --------------------------------------------------------------------------- the .pbitool.json


def tool_definition(python: str, lang: str = "sql", name: str = "pbt", button: str = "import") -> dict:
    """The External Tools file. It runs ``python -m pbt``, so it works from a virtual environment too.

    ``button`` is ``import`` (``pbt desktop run``), ``build`` (``pbt desktop build``, which reads .sql and
    PySpark files alike, so ``lang`` doesn't apply), ``lint`` (``pbt desktop lint``) or ``lineage``
    (``pbt desktop lineage``); those two read the model's M, so ``lang`` doesn't apply to them either.
    """
    if button not in BUTTONS:
        raise ValueError(f"unknown button {button!r}")
    if button == "build":
        args = '-m pbt desktop build --server "%server%" --database "%database%"'
        description = ("Build the query files in queries/ into this model, then reload it in Desktop (pbt). "
                       "Save the model first.")
    elif button == "lint":
        args = '-m pbt desktop lint --server "%server%" --database "%database%"'
        description = "Show the steps in this model's Power Query that stop query folding (pbt). Save the model first."
    elif button == "lineage":
        args = '-m pbt desktop lineage --server "%server%" --database "%database%"'
        description = ("Show where each column of this model's queries comes from, and save it as "
                       f"<model>{LINEAGE_SUFFIX} next to the .pbip (pbt). Save the model first.")
    else:
        args = '-m pbt desktop run --server "%server%" --database "%database%"'
        if lang != "sql":
            args += f" --lang {lang}"
        what = "PySpark" if lang == "pyspark" else "Spark SQL"
        description = f"Import this model's Power Query as {what} files (pbt). Save the model first."
    return {
        "version": "1.0.0",
        "name": name,
        "description": description,
        "path": python,
        "arguments": args,
        "iconData": "image/png;base64," + ICON_PNG,
    }


def parse_buttons(value: str | None, print_only: bool = False) -> list[str]:
    """``--button``: one of BUTTONS, a comma list of them, ``both`` (import and build) or ``all``.

    Default: every button, or ``import`` with ``--print`` (which shows one file).
    """
    if not value:
        return ["import"] if print_only else list(BUTTONS)
    chosen: list[str] = []
    for part in value.split(","):
        part = part.strip().lower()
        names = {"all": list(BUTTONS), "both": ["import", "build"]}.get(part, [part])
        for name in names:
            if name not in BUTTONS:
                raise ValueError(f"unknown button {part!r}: use {', '.join(BUTTONS)}, both or all")
            if name not in chosen:
                chosen.append(name)
    if print_only and len(chosen) != 1:
        raise ValueError("--print shows one file: use --button " + " or --button ".join(BUTTONS))
    return chosen


def lineage_file(model: Path) -> Path:
    """Where the lineage button saves the JSON: ``Sales.lineage.json`` next to ``Sales.pbip``."""
    stem = model.name[:-len(".SemanticModel")] if model.name.endswith(".SemanticModel") else model.name
    return model.parent / f"{stem}{LINEAGE_SUFFIX}"


def default_tools_dir(env: dict | None = None) -> Path | None:
    """Where Desktop looks for .pbitool.json files (Common Files (x86) on 64-bit Windows)."""
    env = os.environ if env is None else env
    base = env.get("CommonProgramFiles(x86)") or env.get("CommonProgramFiles")
    return Path(base) / TOOLS_SUBDIR if base else None


# --------------------------------------------------------------------------- the open file -> its model


def parse_port(server: str | None) -> int | None:
    """``localhost:51234`` -> 51234."""
    m = re.search(r":(\d+)\s*$", server or "")
    return int(m.group(1)) if m else None


def file_from_cmdline(cmdline: str | None) -> Path | None:
    """The .pbip/.pbix a Desktop process was started with, if any."""
    if not cmdline:
        return None
    for m in re.finditer(r'"([^"]+)"|(\S+)', cmdline):
        token = m.group(1) or m.group(2)
        if re.search(r"\.(pbip|pbix|pbit)$", token, re.IGNORECASE):
            return Path(token)
    return None


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise DesktopError(f"can't read {path}: {exc}") from exc


def model_for_file(path: Path) -> Path:
    """The *.SemanticModel folder behind the file Desktop has open (a .pbip, or a project folder)."""
    path = Path(path)
    if path.is_dir():
        if (path / "definition").is_dir():
            return path
        models = sorted(p for p in path.glob("*.SemanticModel") if (p / "definition").is_dir())
        if len(models) == 1:
            return models[0]
        if models:
            raise DesktopError(f"several semantic models in {path}; run pbt import on the one you want")
        raise DesktopError(f"no *.SemanticModel folder with a TMDL definition in {path}")
    suffix = path.suffix.lower()
    if suffix in (".pbix", ".pbit"):
        raise DesktopError(f"{path.name} is a {suffix} file. {PROJECT_HINT}.")
    if suffix != ".pbip":
        raise DesktopError(f"{path} isn't a .pbip file or a project folder")
    if not path.exists():
        raise DesktopError(f"{path} doesn't exist (moved since Desktop opened it?)")
    root = path.parent
    project = _read_json(path)
    for artifact in project.get("artifacts") or []:
        report = (artifact or {}).get("report") or {}
        if not report.get("path"):
            continue
        pbir = root / report["path"] / "definition.pbir"
        if not pbir.exists():
            continue
        ref = _read_json(pbir).get("datasetReference") or {}
        by_path = (ref.get("byPath") or {}).get("path")
        if by_path:
            model = (pbir.parent / by_path).resolve()
            if (model / "definition").is_dir():
                return model
            if model.is_dir():
                raise DesktopError(f"{model.name} has no definition folder: the model is saved as model.bim, "
                                   "not TMDL. In Desktop, turn on Options > Preview features > "
                                   "Store semantic model using TMDL format, then save again")
            raise DesktopError(f"the report points to {model}, which doesn't exist")
        if ref.get("byConnection"):
            raise DesktopError("this report is connected to a published semantic model, so its Power Query "
                               "isn't in this project. Open the semantic model's own project instead")
    same_name = root / f"{path.stem}.SemanticModel"
    if (same_name / "definition").is_dir():
        return same_name
    return model_for_file(root)


# --------------------------------------------------------------------------- Desktop Bridge (JSON-RPC 2.0)


def write_message(stream: BinaryIO, payload: dict) -> None:
    body = json.dumps(payload).encode("utf-8")
    stream.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
    flush = getattr(stream, "flush", None)
    if flush:
        flush()


def _read_exactly(stream: BinaryIO, n: int) -> bytes:
    data = b""
    while len(data) < n:
        chunk = stream.read(n - len(data))
        if not chunk:
            raise DesktopError("Desktop closed the connection")
        data += chunk
    return data


def read_message(stream: BinaryIO) -> dict:
    """One ``Content-Length: N`` framed message."""
    header = b""
    while not header.endswith(b"\r\n\r\n"):
        header += _read_exactly(stream, 1)
        if len(header) > 4096:
            raise DesktopError("unexpected reply from Desktop")
    m = re.search(rb"content-length:\s*(\d+)", header, re.IGNORECASE)
    if not m:
        raise DesktopError("unexpected reply from Desktop (no Content-Length)")
    try:
        return json.loads(_read_exactly(stream, int(m.group(1))).decode("utf-8"))
    except ValueError as exc:
        raise DesktopError("unexpected reply from Desktop (not JSON)") from exc


def rpc(stream: BinaryIO, method: str, params: dict | None = None, request_id: int = 1) -> dict:
    request = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        request["params"] = params
    write_message(stream, request)
    while True:
        reply = read_message(stream)
        if reply.get("id") == request_id:
            break  # anything else is a notification
    if "error" in reply:
        err = reply["error"] or {}
        raise DesktopError(f"Desktop answered {method} with an error: {err.get('message', err)}")
    return reply.get("result") or {}


def _with_timeout(fn: Callable[[], dict], seconds: float) -> dict:
    """Reading a pipe can't time out on its own; a stuck Desktop mustn't hang the button."""
    box: dict = {}

    def run() -> None:
        try:
            box["value"] = fn()
        except Exception as exc:  # noqa: BLE001 - reported to the caller
            box["error"] = exc

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(seconds)
    if t.is_alive():
        raise DesktopError("Desktop didn't answer in time")
    if "error" in box:
        raise box["error"]
    return box["value"]


def bridge_call(pid: int, method: str, params: dict | None = None, timeout: float = 5.0) -> dict:
    """One Desktop Bridge request to one Desktop window (Windows only)."""

    def ask() -> dict:
        with open(f"{PIPE_DIR}{PIPE_PREFIX}{pid}", "r+b", buffering=0) as pipe:
            return rpc(pipe, method, params)

    return _with_timeout(ask, timeout)


def bridge_state(pid: int, timeout: float = 5.0) -> dict:
    """``currentFilePath`` and ``hasUnsavedChanges`` of one Desktop window (Windows only)."""
    return bridge_call(pid, "application.state.get/v1", timeout=timeout)


RELOAD = "file.reload/v1"
RELOAD_TIMEOUT = 300.0  # re-applying a model definition can take a while on a big model


def bridge_methods(pid: int, call: Callable[..., dict] | None = None) -> set[str] | None:
    """The methods this Desktop's bridge offers (``bridge.manifest``), or None if it won't say."""
    try:
        manifest = (call or bridge_call)(pid, "bridge.manifest")
    except (OSError, DesktopError):
        return None
    methods = manifest.get("methods")
    if not isinstance(methods, list):
        return None
    return {m["name"] for m in methods if isinstance(m, dict) and isinstance(m.get("name"), str)}


def reload_from_disk(pid: int, call: Callable[..., dict] | None = None, timeout: float = RELOAD_TIMEOUT) -> None:
    """Ask Desktop to reload the open project from disk, model definition included."""
    result = (call or bridge_call)(pid, RELOAD, {"reloadModelDefinition": True}, timeout=timeout)
    if result.get("success") is not True:
        raise DesktopError(f"Desktop answered {RELOAD} without success: {json.dumps(result)}")


def bridge_pids(names: list[str] | None = None) -> list[int]:
    """Desktop windows with a bridge pipe open."""
    if names is None:
        try:
            names = os.listdir(PIPE_DIR)
        except OSError:
            return []
    return sorted(int(n[len(PIPE_PREFIX):]) for n in names
                  if n.startswith(PIPE_PREFIX) and n[len(PIPE_PREFIX):].isdigit())


# --------------------------------------------------------------------------- which Desktop owns the port


@dataclass
class Proc:
    pid: int
    parent: int
    name: str
    cmdline: str = ""


def _workspace_port(cmdline: str, read: Callable[[Path], bytes]) -> int | None:
    """msmdsrv is started with ``-s "<workspace>\\Data"``; Desktop writes the port to msmdsrv.port.txt there."""
    m = re.search(r'-s\s+"([^"]+)"', cmdline or "")
    if not m:
        return None
    try:
        raw = read(Path(m.group(1)) / "msmdsrv.port.txt")
    except OSError:
        return None
    text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") or b"\x00" in raw else raw.decode()
    text = text.strip().lstrip("\ufeff")
    return int(text) if text.isdigit() else None


def desktop_for_port(port: int | None, listeners: list[int], procs: list[Proc],
                     read: Callable[[Path], bytes] = lambda p: p.read_bytes()) -> Proc | None:
    """The PBIDesktop.exe whose Analysis Services instance listens on ``port``."""
    by_pid = {p.pid: p for p in procs}
    servers = [p for p in procs if p.name.lower() == "msmdsrv.exe"]
    owner = [p for p in servers if p.pid in listeners]
    if not owner and port is not None:  # no port table: use the workspace's port file
        owner = [p for p in servers if _workspace_port(p.cmdline, read) == port]
    for server in owner:
        parent = by_pid.get(server.parent)
        if parent and parent.name.lower() == "pbidesktop.exe":
            return parent
    desktops = [p for p in procs if p.name.lower() == "pbidesktop.exe"]
    if port is None and len(desktops) == 1:
        return desktops[0]
    return None


_PS_SCRIPT = r"""
$ErrorActionPreference = 'SilentlyContinue'
$l = @(Get-NetTCPConnection -State Listen -LocalPort {port} | ForEach-Object {{ [int]$_.OwningProcess }})
$p = @(Get-CimInstance Win32_Process -Filter "Name='msmdsrv.exe' OR Name='PBIDesktop.exe'" |
       ForEach-Object {{ @{{ pid = [int]$_.ProcessId; parent = [int]$_.ParentProcessId; name = $_.Name;
                            cmd = [string]$_.CommandLine }} }})
ConvertTo-Json -Compress -Depth 3 -InputObject @{{ listen = $l; procs = $p }}
"""


def _as_list(value) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def parse_process_json(text: str) -> tuple[list[int], list[Proc]]:
    data = json.loads(text or "{}") or {}
    listeners = [int(x) for x in _as_list(data.get("listen"))]
    procs = [Proc(int(p["pid"]), int(p.get("parent") or 0), str(p.get("name") or ""), str(p.get("cmd") or ""))
             for p in _as_list(data.get("procs")) if isinstance(p, dict) and "pid" in p]
    return listeners, procs


def windows_processes(port: int | None) -> tuple[list[int], list[Proc]]:
    script = _PS_SCRIPT.format(port=port if port is not None else 0)
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")  # no quoting to get wrong
    out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                         capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return parse_process_json(out.stdout.strip())


# --------------------------------------------------------------------------- putting it together


@dataclass
class OpenFile:
    path: Path | None = None
    unsaved: bool | None = None  # None: pbt couldn't ask
    how: str = ""
    choices: list[Path] = field(default_factory=list)  # several Desktop windows, none known to be ours
    notes: list[str] = field(default_factory=list)
    pid: int | None = None  # the Desktop window whose bridge answered, to ask it again (reload)
    windows: list[tuple[int, bool | None]] = field(default_factory=list)  # (pid, unsaved) of each choice

    def pick(self, path: Path) -> None:
        """The person chose one of ``choices``: take that window's process and unsaved state."""
        self.path = path
        if path in self.choices and len(self.windows) == len(self.choices):
            self.pid, self.unsaved = self.windows[self.choices.index(path)]


def find_open_file(server: str | None, *, is_windows: bool | None = None,
                   processes: Callable[[int | None], tuple[list[int], list[Proc]]] = windows_processes,
                   pipes: Callable[[], list[int]] = bridge_pids,
                   state: Callable[[int], dict] = bridge_state) -> OpenFile:
    """Which file the Desktop window that pressed the button has open."""
    is_windows = sys.platform == "win32" if is_windows is None else is_windows
    found = OpenFile()
    if not is_windows:
        found.notes.append("not running on Windows, so there is no Power BI Desktop to ask")
        return found
    port = parse_port(server)
    desktop = None
    try:
        desktop = desktop_for_port(port, *processes(port))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        found.notes.append(f"couldn't list processes: {exc}")
    open_pipes = pipes()
    if desktop is not None and desktop.pid in open_pipes:
        candidates = [desktop.pid]
    elif desktop is None:
        candidates = open_pipes
    else:
        candidates = []
        found.notes.append("this Desktop window has no Desktop Bridge pipe (older Desktop, or turned off in "
                           "Options > Security > Desktop Bridge)")
    answers: list[tuple[Path, bool | None, int]] = []
    for pid in candidates:
        try:
            st = state(pid)
        except (OSError, DesktopError) as exc:
            found.notes.append(f"Desktop Bridge (process {pid}): {exc}")
            continue
        if st.get("currentFilePath"):
            unsaved = st.get("hasUnsavedChanges")
            answers.append((Path(st["currentFilePath"]), unsaved if isinstance(unsaved, bool) else None, pid))
        elif len(candidates) == 1:
            found.notes.append("Desktop says no file is open: save the model as a Power BI project (.pbip) first")
    if len(answers) == 1:
        found.path, found.unsaved, found.pid = answers[0]
        found.how = "Desktop Bridge"
        return found
    if len(answers) > 1:
        found.choices = [a[0] for a in answers]
        found.windows = [(a[2], a[1]) for a in answers]
        found.notes.append("several Desktop windows are open and pbt couldn't tell which one pressed the button")
        return found
    if desktop is not None:
        path = file_from_cmdline(desktop.cmdline)
        if path is not None:
            found.path, found.how = path, "Desktop's command line"
            return found
    return found
