"""pbt command line."""

from __future__ import annotations

import sys
from pathlib import Path

import typer

from . import __version__, ir
from .lint import QueryLint
from .lineage import format_lineage
from .project import build_model, check_model, compile_query, convert_m, import_model, lineage_path, lint_path
from .schema import ModelColumns

app = typer.Typer(help="pbt: edit Power Query as Spark SQL or PySpark, and compile it back to M.",
                  no_args_is_help=True, add_completion=False)

ICONS = {"full": "✔", "ok": "✔", "written": "✎", "partial": "◐", "failed": "✘", "error": "✘",
         "stale": "!", "edited": "!", "skipped": "·", "folds": "✔", "breaks": "!", "no-fold": "·",
         "unknown": "?", "traced": "✔"}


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
                                                     "unpivoting the other columns of another query)."),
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
) -> None:
    """Convert every Power Query in a model into editable SQL (or PySpark) files."""
    results = import_model(model, out, lang, force)
    _report(results)
    counts = {s: sum(r.status == s for r in results) for s in ("full", "partial", "failed")}
    typer.echo(f"\n{counts['full']} converted, {counts['partial']} partly converted (rest kept as M), "
               f"{counts['failed']} not converted. Files in {out}/")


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
        import json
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
        import json
        typer.echo(json.dumps([r.as_dict() for r in results], indent=2, ensure_ascii=False))
    else:
        for line in format_lineage(results, ICONS):
            typer.echo(line)


@app.command()
def version() -> None:
    """Print the pbt version."""
    typer.echo(__version__)


def main() -> None:  # pragma: no cover
    sys.exit(app())
