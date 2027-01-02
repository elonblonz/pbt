"""pbt command line."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Callable

import typer

from . import __version__, desktop, ir
from .lint import QueryLint
from .lineage import format_lineage
from .project import (build_model, check_model, compile_query, convert_m, import_model, lineage_path, lint_path,
                      query_files)
from .schema import ModelColumns

app = typer.Typer(help="pbt: edit Power Query as Spark SQL or PySpark, and compile it back to M.",
                  no_args_is_help=True, add_completion=False)

ICONS = {"full": "✔", "ok": "✔", "written": "✎", "partial": "◐", "failed": "✘", "error": "✘",
         "stale": "!", "edited": "!", "skipped": "·", "folds": "✔", "breaks": "!", "no-fold": "·",
         "unknown": "?", "traced": "✔", "build": "✎", "overwrites": "!"}


def _report(results) -> None:
    width = max((len(r.name) for r in results), default=0)
    for r in results:
        typer.echo(f"{ICONS.get(r.status, '?')} {r.name.ljust(width)}  {r.status}")
        for d in r.detail:
            typer.echo(f"    {d}")


@app.command()
def convert(
    file: Path = typer.Argument(..., help="A .m/.pq file (M -> SQL/PySpark), or a .sql or .py (PySpark) file (-> M)."),
    to: str = typer.Option(None, "--to", help="sql | pyspark | m (default: sql for M input, m for SQL input)."),
    name: str = typer.Option(None, "--name", help="Query name (default: the file name)."),
    model: Path = typer.Option(None, "--model", help="A *.SemanticModel folder to look up other queries' columns in "
                                                     "(for SELECT * across a join, or "
                                                     "unpivoting the other columns of another query), "
                                                     "and its parameters' types and values."),
) -> None:
    """Convert one query file and print the result."""
    text = file.read_text(encoding="utf-8")
    qname = name or file.stem
    if file.suffix.lower() in (".sql", ".py"):
        if to not in (None, "m"):
            raise typer.BadParameter(f"{'SQL' if file.suffix.lower() == '.sql' else 'PySpark'} input can only be "
                                     "converted to M")
        try:
            m_text, q = compile_query(file, text, qname, ModelColumns(model) if model else None)
            typer.echo(m_text)
            for w in q.warnings:
                typer.echo(f"! {w}", err=True)
        except (ir.Unsupported, ValueError) as exc:
            typer.echo(f"✘ can't convert: {getattr(exc, 'reason', exc)}", err=True)
            raise typer.Exit(1)
        return
    lang = to or "sql"
    if lang not in ("sql", "pyspark"):
        raise typer.BadParameter("M input can be converted to sql or pyspark")
    out, q = convert_m(text, qname, lang, ModelColumns(model) if model else None)
    typer.echo(out, nl=False)
    for f in q.flags:
        typer.echo(f"◐ {f}", err=True)


@app.command("import")
def import_(
    model: Path = typer.Argument(..., help="A *.SemanticModel folder (or the PBIP project folder)."),
    out: Path = typer.Option(Path("queries"), "--out", help="Where to write the query files."),
    lang: str = typer.Option("sql", "--lang", help="sql | pyspark"),
    force: bool = typer.Option(False, "--force", help="Overwrite existing query files."),
    update: bool = typer.Option(False, "--update", help="Replace an existing file only when the M was changed "
                                                        "since pbt last built it and the file wasn't."),
) -> None:
    """Convert every Power Query in a model into editable SQL (or PySpark) files."""
    if lang not in ("sql", "pyspark"):
        raise typer.BadParameter("--lang must be sql or pyspark")
    results = import_model(model, out, lang, force, update)
    _report(results)
    _import_summary(results, out)


def _import_summary(results, out: Path) -> None:
    counts = {s: sum(r.status == s for r in results) for s in ("full", "partial", "failed", "ok")}
    line = (f"\n{counts['full']} converted, {counts['partial']} partly converted (rest kept as M), "
            f"{counts['failed']} not converted")
    if counts["ok"]:
        line += f", {counts['ok']} unchanged"
    typer.echo(f"{line}. Files in {out}/")


@app.command()
def build(
    model: Path = typer.Argument(..., help="A *.SemanticModel folder (or the PBIP project folder)."),
    queries: Path = typer.Option(Path("queries"), "--queries", help="Folder of .sql (or PySpark .py) query files."),
) -> None:
    """Compile query files to M and write them into the model's TMDL."""
    results = build_model(model, queries)
    _report(results)
    if any(r.status == "error" for r in results):
        raise typer.Exit(1)


@app.command()
def check(
    model: Path = typer.Argument(..., help="A *.SemanticModel folder (or the PBIP project folder)."),
    queries: Path = typer.Option(Path("queries"), "--queries", help="Folder of .sql query files."),
) -> None:
    """Fail if generated M is out of date or was edited by hand (for CI)."""
    results = check_model(model, queries)
    _report(results)
    if not results:
        typer.echo("no pbt-generated queries in this model")
    if any(r.status in ("stale", "edited", "error") for r in results):
        raise typer.Exit(1)


@app.command()
def lint(
    target: Path = typer.Argument(..., help="A *.SemanticModel folder (or the PBIP project folder), "
                                            "or one .m/.pq, .sql or .py (PySpark) file."),
    model: Path = typer.Option(None, "--model", help="For a single file: the model its other queries are in."),
    as_json: bool = typer.Option(False, "--json", help="Print the findings as JSON."),
) -> None:
    """Find the steps that stop query folding, with the reason (exit 1 if any)."""
    try:
        results = lint_path(target, model)
    except (ir.Unsupported, ValueError, FileNotFoundError) as exc:
        typer.echo(f"✘ can't lint: {getattr(exc, 'reason', exc)}", err=True)
        raise typer.Exit(2)
    if as_json:
        typer.echo(json.dumps([r.as_dict() for r in results], indent=2, ensure_ascii=False))
    else:
        _lint_report(results)
    if any(r.warnings for r in results):
        raise typer.Exit(1)


def _lint_report(results: list[QueryLint]) -> None:
    width = max((len(r.name) for r in results), default=0)
    for r in results:
        typer.echo(f"{ICONS.get(r.status, '?')} {r.name.ljust(width)}  {r.status}")
        for f in r.findings:
            typer.echo(f"    {'also: ' if f.level == 'also' else ''}{f}")
    counts = {s: sum(r.status == s for r in results) for s in ("folds", "breaks", "no-fold", "unknown")}
    typer.echo(f"\n{counts['folds']} fold, {counts['breaks']} stop folding, "
               f"{counts['no-fold']} read a source that never folds, {counts['unknown']} unclear.")


@app.command()
def lineage(
    target: Path = typer.Argument(..., help="A *.SemanticModel folder (or the PBIP project folder), "
                                            "or one .m/.pq, .sql or .py (PySpark) file."),
    query: list[str] = typer.Option(None, "--query", "-q", help="Only this query (repeat for more)."),
    model: Path = typer.Option(None, "--model", help="For a single file: the model its other queries are in."),
    queries: Path = typer.Option(None, "--queries", help="Use the .sql files in this folder instead of the "
                                                         "model's M, as pbt build would."),
    as_json: bool = typer.Option(False, "--json", help="Print the lineage as JSON."),
) -> None:
    """Show where each output column comes from: source table and column, and the steps that change it."""
    try:
        results = lineage_path(target, model, queries, query or None)
    except (ir.Unsupported, ValueError, FileNotFoundError) as exc:
        typer.echo(f"✘ can't trace: {getattr(exc, 'reason', exc)}", err=True)
        raise typer.Exit(2)
    if as_json:
        typer.echo(json.dumps([r.as_dict() for r in results], indent=2, ensure_ascii=False))
    else:
        for line in format_lineage(results, ICONS):
            typer.echo(line)


desktop_app = typer.Typer(help="Power BI Desktop's External Tools buttons.", no_args_is_help=True)
app.add_typer(desktop_app, name="desktop")


def _interactive() -> bool:
    """A console someone can type into (Desktop starts the button in a console window)."""
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def _ask_for_project(found: desktop.OpenFile) -> Path | None:
    if found.choices:
        typer.echo("Several Power BI Desktop windows are open:")
        for i, path in enumerate(found.choices, 1):
            typer.echo(f"  {i}. {path}")
        answer = typer.prompt("Which one? (number)", default="", show_default=False).strip()
        if answer.isdigit() and 1 <= int(answer) <= len(found.choices):
            return found.choices[int(answer) - 1]
        return None
    typer.echo("pbt couldn't tell which file Power BI Desktop has open.")
    answer = typer.prompt("Path of the .pbip file or project folder (you can drag it here)",
                          default="", show_default=False)
    answer = answer.strip().strip('"').strip("'")
    return Path(answer) if answer else None


@desktop_app.command("run")
def desktop_run(
    server: str = typer.Option(None, "--server", help="Desktop's %server% (localhost:port)."),
    database: str = typer.Option(None, "--database", help="Desktop's %database% (not needed by pbt)."),
    project: Path = typer.Option(None, "--project", help="The .pbip file or project folder; skips asking Desktop."),
    out: Path = typer.Option(None, "--out", help="Where to write the query files (default: a queries folder "
                                                 "next to the .pbip)."),
    lang: str = typer.Option("sql", "--lang", help="sql | pyspark"),
    force: bool = typer.Option(False, "--force", help="Overwrite existing query files, even unbuilt edits."),
    pause: bool = typer.Option(True, "--pause/--no-pause", help="Wait for Enter before closing the window."),
) -> None:
    """What the External Tools button runs: import the queries of the model open in Desktop."""
    _button(lambda: _desktop_import(server, project, out, lang, force), pause)


def _open_project(server: str | None, project: Path | None, what: str) -> desktop.OpenFile:
    """The project the button is for: given with --project, or the file Desktop has open."""
    if project is not None:
        return desktop.OpenFile(path=project, how="--project")
    found = desktop.find_open_file(server)
    for note in found.notes:
        typer.echo(f"· {note}")
    if found.path is not None:
        typer.echo(f"Power BI Desktop has {found.path} open ({found.how}).")
    elif _interactive():
        chosen = _ask_for_project(found)
        if chosen is not None:
            found.pick(chosen)
    if found.path is None:
        raise desktop.DesktopError(f"no project to {what}. Run {_NO_PROJECT_HINTS[what]}")
    return found


_NO_PROJECT_HINTS = {
    "import": "pbt desktop run --project <file.pbip>, or pbt import <folder>",
    "build": "pbt desktop build --project <file.pbip> --no-reload, or pbt build <folder>",
    "lint": "pbt desktop lint --project <file.pbip>, or pbt lint <folder>",
    "trace": "pbt desktop lineage --project <file.pbip>, or pbt lineage <folder>",
}


def _saved_version_ok(found: desktop.OpenFile, verb: str, missing_from: str, stopped: str) -> bool:
    """Desktop has unsaved changes: say pbt reads the saved files, and in a console ask whether to go on."""
    if not found.unsaved:
        return True
    typer.echo(f"! Desktop has unsaved changes. pbt reads the saved files, so those changes won't be in "
               f"{missing_from}.")
    if _interactive() and not typer.confirm(f"{verb} the saved version anyway?", default=False):
        typer.echo(f"{stopped} Save in Desktop (Ctrl+S), then press the button again.")
        return False
    return True


def _button(fn: Callable[[], int], pause: bool) -> None:
    """Run what a button does: errors as one ✘ line, and keep the console open until Enter."""
    code = 0
    try:
        code = fn()
    except desktop.DesktopError as exc:
        typer.echo(f"✘ {exc}", err=True)
        code = 1
    finally:
        if pause and _interactive():
            typer.prompt("\nPress Enter to close", default="", show_default=False, prompt_suffix="")
    if code:
        raise typer.Exit(code)


def _desktop_import(server: str | None, project: Path | None, out: Path | None, lang: str, force: bool) -> int:
    if lang not in ("sql", "pyspark"):
        raise desktop.DesktopError("--lang must be sql or pyspark")
    found = _open_project(server, project, "import")
    model = desktop.model_for_file(found.path)
    if not _saved_version_ok(found, "Import", "the queries it writes", "Nothing written."):
        return 0
    out = out or model.parent / "queries"
    typer.echo(f"Importing {model.name} into {out}\n")
    try:
        results = import_model(model, out, lang, force, update=not force)
    except FileNotFoundError as exc:
        raise desktop.DesktopError(str(exc)) from exc
    _report(results)
    _import_summary(results, out)
    return 0


@desktop_app.command("build")
def desktop_build(
    server: str = typer.Option(None, "--server", help="Desktop's %server% (localhost:port)."),
    database: str = typer.Option(None, "--database", help="Desktop's %database% (not needed by pbt)."),
    project: Path = typer.Option(None, "--project", help="The .pbip file or project folder; skips asking Desktop "
                                                         "(and so can't reload it: use --no-reload)."),
    queries: Path = typer.Option(None, "--queries", help="Folder of query files (default: the queries folder "
                                                         "next to the .pbip)."),
    force: bool = typer.Option(False, "--force", help="Build even over queries changed in Desktop since pbt "
                                                      "last built or imported them, without asking."),
    reload: bool = typer.Option(True, "--reload/--no-reload", help="Ask Desktop to reload the model afterwards."),
    pause: bool = typer.Option(True, "--pause/--no-pause", help="Wait for Enter before closing the window."),
) -> None:
    """What the build button runs: pbt build on the model open in Desktop, then reload it from disk."""
    _button(lambda: _desktop_build(server, project, queries, force, reload), pause)


class _cwd:
    """Run in another folder, so the generated header names queries/X.sql as pbt build run there would."""

    def __init__(self, folder: Path):
        self.folder, self.before = folder, None

    def __enter__(self):
        self.before = Path.cwd()
        os.chdir(self.folder)

    def __exit__(self, *exc):
        os.chdir(self.before)


REOPEN = "close Desktop without saving, then open {path} again"


def _desktop_build(server: str | None, project: Path | None, queries: Path | None, force: bool,
                   reload: bool) -> int:
    found = _open_project(server, project, "build")
    model = desktop.model_for_file(found.path)
    if found.unsaved:
        raise desktop.DesktopError("Desktop has unsaved changes. Reloading would drop them, and saving them after "
                                   "the build would overwrite it. Save in Desktop (Ctrl+S), then press the button "
                                   "again.")
    queries = (queries or model.parent / "queries").resolve()
    if not queries.is_dir() or not query_files(queries):
        raise desktop.DesktopError(f"no query files in {queries}. Press the pbt (import) button first, edit the "
                                   "files, then build")
    model = model.resolve()
    can_reload = reload and found.pid is not None
    if reload and not can_reload:
        why = ("with --project pbt doesn't ask Desktop" if found.how == "--project"
               else "pbt can't reach this Desktop window through the Desktop Bridge")
        typer.echo(f"! {why}, so it can't check for unsaved changes or reload the model. After the build, "
                   f"{REOPEN.format(path=found.path)}.")
        if not _interactive():
            raise desktop.DesktopError("not building without a way to check for unsaved changes. Use --no-reload "
                                       "to build anyway")
        if not typer.confirm("Is everything saved in Desktop? Build anyway?", default=False):
            typer.echo("Nothing written.")
            return 0

    with _cwd(model.parent):
        preview = build_model(model, queries, dry_run=True)
        typer.echo(f"Building {queries} into {model.name}:\n")
        _report(preview)
        todo = [r for r in preview if r.status in ("build", "overwrites")]
        errors = [r for r in preview if r.status == "error"]
        overwrites = [r for r in todo if r.status == "overwrites"]
        if not todo:
            typer.echo("\nNothing to build: the model already has what the query files say.")
            return 1 if errors else 0
        if errors:
            typer.echo(f"\n{len(errors)} quer{'y' if len(errors) == 1 else 'ies'} can't be built and stay as they "
                       "are in the model.")
        if overwrites and not force:
            typer.echo(f"\n! {len(overwrites)} of these {'was' if len(overwrites) == 1 else 'were'} changed in the "
                       "model since pbt last wrote or read it. Building replaces that change. To keep it instead, "
                       "press the pbt (import) button first.")
            if not _interactive():
                raise desktop.DesktopError("not replacing changes made in the model without asking. Use --force "
                                           "to build anyway")
            if not typer.confirm(f"Replace {'it' if len(overwrites) == 1 else 'them'}?", default=False):
                typer.echo("Nothing written.")
                return 0
        elif _interactive() and not typer.confirm(
                f"\nBuild {len(todo)} quer{'y' if len(todo) == 1 else 'ies'}"
                f"{' and reload Desktop' if can_reload else ''}?", default=True):
            typer.echo("Nothing written.")
            return 0
        results = build_model(model, queries)
    written = [r.name for r in results if r.status == "written"]
    typer.echo(f"\n✎ built {len(written)} quer{'y' if len(written) == 1 else 'ies'} into {model.name}: "
               f"{', '.join(written)}")
    code = 1 if errors else 0
    if not reload:
        return code
    if not can_reload:
        typer.echo(f"To see the build, {REOPEN.format(path=found.path)}.")
        return code
    return _reload(found) or code


def _reload(found: desktop.OpenFile) -> int:
    """Ask the Desktop window to reload the project; 1 (with what to do instead) if it can't."""
    reopen = REOPEN.format(path=found.path)
    try:
        state = desktop.bridge_state(found.pid)
    except (OSError, desktop.DesktopError) as exc:
        typer.echo(f"✘ couldn't ask Desktop again ({exc}). The build is on disk: {reopen}.", err=True)
        return 1
    if state.get("hasUnsavedChanges") is True:
        typer.echo("✘ Desktop has unsaved changes made during the build, so pbt didn't reload it. The build is on "
                   f"disk: {reopen}; or save those changes in Desktop, which overwrites the build, and press the "
                   "button again.", err=True)
        return 1
    methods = desktop.bridge_methods(found.pid)
    if methods is not None and desktop.RELOAD not in methods:
        typer.echo(f"✘ this version of Desktop can't reload a project from disk. The build is on disk: {reopen}.",
                   err=True)
        return 1
    typer.echo("Asking Desktop to reload the model from disk...")
    try:
        desktop.reload_from_disk(found.pid)
    except (OSError, desktop.DesktopError) as exc:
        typer.echo(f"✘ reload failed: {exc}. The build is on disk: {reopen}.", err=True)
        return 1
    typer.echo("✔ Desktop reloaded the model. Refresh to see the data the new queries return.")
    return 0


@desktop_app.command("lint")
def desktop_lint(
    server: str = typer.Option(None, "--server", help="Desktop's %server% (localhost:port)."),
    database: str = typer.Option(None, "--database", help="Desktop's %database% (not needed by pbt)."),
    project: Path = typer.Option(None, "--project", help="The .pbip file or project folder; skips asking Desktop."),
    pause: bool = typer.Option(True, "--pause/--no-pause", help="Wait for Enter before closing the window."),
) -> None:
    """What the lint button runs: pbt lint on the model open in Desktop (exit 1 if a step stops folding)."""
    _button(lambda: _desktop_lint(server, project), pause)


def _desktop_lint(server: str | None, project: Path | None) -> int:
    found = _open_project(server, project, "lint")
    model = desktop.model_for_file(found.path)
    if not _saved_version_ok(found, "Lint", "this report", "Nothing linted."):
        return 0
    try:
        results = lint_path(model)
    except (ir.Unsupported, ValueError, FileNotFoundError) as exc:
        raise desktop.DesktopError(f"can't lint {model.name}: {getattr(exc, 'reason', exc)}") from exc
    typer.echo(f"Query folding in {model.name}:\n")
    _lint_report(results)
    return 1 if any(r.warnings for r in results) else 0


@desktop_app.command("lineage")
def desktop_lineage(
    server: str = typer.Option(None, "--server", help="Desktop's %server% (localhost:port)."),
    database: str = typer.Option(None, "--database", help="Desktop's %database% (not needed by pbt)."),
    project: Path = typer.Option(None, "--project", help="The .pbip file or project folder; skips asking Desktop."),
    queries: Path = typer.Option(None, "--queries", help="Trace the query files in this folder instead of the "
                                                         "model's M, as pbt build would write them."),
    out: Path = typer.Option(None, "--out", help="Where to save the JSON (default: <model>.lineage.json next to "
                                                 "the .pbip)."),
    pause: bool = typer.Option(True, "--pause/--no-pause", help="Wait for Enter before closing the window."),
) -> None:
    """What the lineage button runs: pbt lineage on the model open in Desktop, also saved as JSON."""
    _button(lambda: _desktop_lineage(server, project, queries, out), pause)


def _desktop_lineage(server: str | None, project: Path | None, queries: Path | None, out: Path | None) -> int:
    found = _open_project(server, project, "trace")
    model = desktop.model_for_file(found.path)
    if queries is not None and not queries.is_dir():
        raise desktop.DesktopError(f"{queries} isn't a folder of query files")
    if not _saved_version_ok(found, "Trace", "the lineage", "Nothing written."):
        return 0
    try:
        results = lineage_path(model, queries=queries)
    except (ir.Unsupported, ValueError, FileNotFoundError) as exc:
        raise desktop.DesktopError(f"can't trace {model.name}: {getattr(exc, 'reason', exc)}") from exc
    source = f"the query files in {queries}" if queries is not None else model.name
    typer.echo(f"Where the columns of {source} come from:\n")
    for line in format_lineage(results, ICONS):
        typer.echo(line)
    out = out or desktop.lineage_file(model)
    try:
        out.write_text(json.dumps([r.as_dict() for r in results], indent=2, ensure_ascii=False) + "\n",
                       encoding="utf-8")
    except OSError as exc:
        raise desktop.DesktopError(f"can't save the lineage to {out}: {exc}") from exc
    counts = {s: sum(r.status == s for r in results) for s in ("traced", "partial", "unknown")}
    typer.echo(f"\n{counts['traced']} traced, {counts['partial']} partly traced, {counts['unknown']} not traced. "
               f"Saved as JSON to {out}")
    return 0


@desktop_app.command("install")
def desktop_install(
    folder: Path = typer.Option(None, "--dir", help="Where to write the .pbitool.json files (default: Desktop's "
                                                    "External Tools folder)."),
    lang: str = typer.Option("sql", "--lang", help="sql | pyspark: what the import button writes."),
    name: str = typer.Option("pbt", "--name", help="The import button's caption in Desktop (the others get the "
                                                   "same, plus ' build', ' lint' or ' lineage')."),
    button: str = typer.Option(None, "--button", help="import | build | lint | lineage, a comma list of them, "
                                                      "both (import and build) or all (default: all; with "
                                                      "--print, import)."),
    print_only: bool = typer.Option(False, "--print", help="Print one button's file instead of writing it."),
) -> None:
    """Add pbt buttons to Power BI Desktop's External Tools ribbon: import, build + reload, lint, lineage."""
    if lang not in ("sql", "pyspark"):
        raise typer.BadParameter("--lang must be sql or pyspark")
    try:
        buttons = desktop.parse_buttons(button, print_only)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    files = []
    for b in buttons:
        caption = name if b == "import" else f"{name} {b}"
        files.append((desktop.TOOL_FILES[b], caption, desktop.tool_definition(sys.executable, lang, caption, b)))
    texts = [(f, caption, json.dumps(d, indent=2) + "\n") for f, caption, d in files]
    if print_only:
        typer.echo(texts[0][2], nl=False)
        return
    folder = folder or desktop.default_tools_dir()
    if folder is None:
        typer.echo("✘ no Common Files folder here (not Windows?). Use --dir or --print.", err=True)
        raise typer.Exit(1)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        for file, _, text in texts:
            (folder / file).write_text(text, encoding="utf-8")
    except PermissionError:
        commands = []
        for file, _, text in texts:
            local = Path(file)
            local.write_text(text, encoding="utf-8")
            commands.append(f"    copy \"{local.resolve()}\" \"{folder}\"")
        saved = _and([str(Path(f).resolve()) for f, _, _ in texts])
        typer.echo(f"✘ writing to {folder} needs administrator rights. pbt saved {saved} instead; "
                   "from an administrator prompt, run:\n" + "\n".join(commands), err=True)
        raise typer.Exit(1)
    for file, _, _ in texts:
        typer.echo(f"✔ wrote {folder / file}")
    captions = _and([caption for _, caption, _ in texts])
    typer.echo(f"Restart Power BI Desktop: {captions} {'is' if len(texts) == 1 else 'are'} under External Tools.")


def _and(items: list[str]) -> str:
    """a, b and c"""
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


@app.command()
def version() -> None:
    """Print the pbt version."""
    typer.echo(__version__)


def main() -> None:  # pragma: no cover
    sys.exit(app())
