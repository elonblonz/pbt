"""Project-level commands: import queries out of a model, build them back, check for drift."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import ir
from .columns import ColumnLookup
from .emit import m as emit_m
from .emit import pyspark as emit_pyspark
from .emit import sql as emit_sql
from .lineage import QueryLineage, Tracer
from .lint import Linter, QueryLint
from .m.to_ir import m_to_ir
from .pyspark.to_ir import pyspark_to_ir
from .schema import ModelColumns
from .sql.to_ir import sql_to_ir
from .tmdl import MBlock, model_blocks, query_name, safe_filename, write_block

# sha256 is the hash of the .sql file, m the hash of the M below the line (absent in models built before pbt recorded it).
GENERATED = re.compile(r"^// pbt:generated from (?P<file>.+?) sha256:(?P<hash>[0-9a-f]{12})"
                       r"(?: m:(?P<m>[0-9a-f]{12}))?\s*$")


def source_hash(text: str) -> str:
    return hashlib.sha256(text.replace("\r\n", "\n").encode()).hexdigest()[:12]


def strip_generated_header(m_text: str) -> str:
    lines = m_text.splitlines()
    if lines and GENERATED.match(lines[0]):
        return "\n".join(lines[1:])
    return m_text


@dataclass
class Result:
    name: str
    status: str  # full | partial | failed | skipped | written | ok | stale | edited | error
    detail: list[str] = field(default_factory=list)


def convert_m(text: str, name: str, lang: str = "sql", lookup: ColumnLookup | None = None) -> tuple[str, ir.Query]:
    q = m_to_ir(strip_generated_header(text), name, lookup)
    out = emit_sql.emit(q) if lang == "sql" else emit_pyspark.emit(q)
    return out, q


def compile_sql(text: str, name: str | None = None, lookup: ColumnLookup | None = None) -> tuple[str, ir.Query]:
    q = sql_to_ir(text, name, lookup)
    return emit_m.emit(q), q


def compile_pyspark(text: str, name: str | None = None, lookup: ColumnLookup | None = None) -> tuple[str, ir.Query]:
    q = pyspark_to_ir(text, name, lookup)
    try:
        return emit_m.emit(q), q
    except ValueError as exc:  # its hints name the SQL view's comment lines
        raise ValueError(str(exc).replace("-- pbt:", "# pbt:")) from exc


def compile_query(path: Path, text: str, name: str | None = None,
                  lookup: ColumnLookup | None = None) -> tuple[str, ir.Query]:
    """Compile a .sql or .py query file to M."""
    if path.suffix.lower() == ".py":
        return compile_pyspark(text, name, lookup)
    return compile_sql(text, name, lookup)


IMPORT_STATE = ".pbt-imported.json"
UPDATED = "updated: the query in the model changed since pbt last wrote or built this file"


def import_model(model: Path, out_dir: Path, lang: str = "sql", force: bool = False,
                 update: bool = False) -> list[Result]:
    """Write each query of the model as a .sql (or PySpark .py) file.

    An existing file is left alone unless ``force``. With ``update``, it is replaced only when that can't
    lose work: the file is as pbt last wrote it (``.pbt-imported.json`` in the folder keeps a hash of each
    file pbt writes), or it is what pbt last built into the model and the M was changed since (in Desktop).
    Files that already match the model are reported as unchanged.
    """
    blocks = model_blocks(model)
    out_dir.mkdir(parents=True, exist_ok=True)
    ext = ".sql" if lang == "sql" else ".py"
    lookup = ModelColumns(model)
    written = _read_import_state(out_dir)
    before = dict(written)
    results = []
    for b in blocks:
        name = query_name(b, blocks)
        if b.is_parameter or not b.text.strip():
            results.append(Result(name, "skipped", ["parameter or empty expression"]))
            continue
        code, q = convert_m(b.text, name, lang, lookup)
        target = out_dir / (safe_filename(name) + ext)
        note = []
        if target.exists() and not force:
            if not update:
                results.append(Result(name, "skipped", [f"{target} already exists (use --force to overwrite)"]))
                continue
            keep, note = _keep_existing(name, b, target, code, written.get(target.name))
            if keep is not None:
                if keep.status == "ok" and keep.detail == ["unchanged"]:
                    written[target.name] = source_hash(code)
                results.append(keep)
                continue
        target.write_text(code, encoding="utf-8")
        written[target.name] = source_hash(code)
        results.append(Result(name, q.status,
                              note + [str(f) for f in q.flags] + [f"warning: {w}" for w in q.warnings]))
    if written != before:
        (out_dir / IMPORT_STATE).write_text(json.dumps(dict(sorted(written.items())), indent=2) + "\n",
                                            encoding="utf-8")
    return results


def _read_import_state(out_dir: Path) -> dict[str, str]:
    try:
        data = json.loads((out_dir / IMPORT_STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(data, dict) \
        else {}


def _keep_existing(name: str, block: MBlock, target: Path, code: str,
                   last_written: str | None) -> tuple[Result | None, list[str]]:
    """For ``import --update``: why an existing query file stays as it is (or None to replace it, with a note)."""
    text = target.read_text(encoding="utf-8")
    if _normalise(text) == _normalise(code):
        return Result(name, "ok", ["unchanged"]), []
    file_hash = source_hash(text)
    if last_written == file_hash:
        return None, [UPDATED]
    first = block.text.splitlines()[0] if block.text else ""
    mt = GENERATED.match(first)
    if mt is None or Path(mt.group("file")).suffix.lower() != target.suffix.lower():
        return Result(name, "skipped", [f"{target} was edited, and pbt can't tell whether the model's query "
                                        "changed too. To keep the file: pbt build. To take the model's query "
                                        "instead: pbt import --force"]), []
    m_changed = mt.group("m") != _m_hash(strip_generated_header(block.text))
    if file_hash != mt.group("hash"):
        if mt.group("m") and m_changed:
            return Result(name, "skipped", [f"both {target} and the model's query changed since the last pbt "
                                            "build; pbt left the file alone. pbt build would overwrite the "
                                            "model's change, pbt import --force the file's"]), []
        return Result(name, "skipped", [f"{target} has edits that aren't built yet (pbt build puts them "
                                        "in the model)"]), []
    if not mt.group("m"):
        return Result(name, "skipped", [f"{target} was built by an older pbt, so pbt can't tell whether the M "
                                        "changed since; use pbt import --force to replace it"]), []
    if not m_changed:
        return Result(name, "ok", ["unchanged since the last build"]), []
    return None, [UPDATED]


def query_files(queries: Path) -> list[Path]:
    """The query files ``pbt build`` reads: SQL, and PySpark that pbt can read back."""
    return sorted([*queries.glob("*.sql"), *queries.glob("*.py")], key=lambda p: (p.stem, p.suffix != ".sql"))


def _blocks_by_file(blocks: list[MBlock]) -> dict[str, MBlock]:
    return {safe_filename(query_name(b, blocks)): b for b in blocks}


def expected_m(sql_path: Path, rel: str, name: str, lookup: ColumnLookup) -> tuple[str, ir.Query]:
    text = sql_path.read_text(encoding="utf-8")
    m_text, q = compile_query(sql_path, text, name, lookup)
    return f"// pbt:generated from {rel} sha256:{source_hash(text)} m:{_m_hash(m_text)}\n{m_text}", q


def build_model(model: Path, queries: Path, dry_run: bool = False) -> list[Result]:
    """Compile each query file and write its M into the model.

    With ``dry_run`` nothing is written: a query that would be written is reported as ``build``, or as
    ``overwrites`` when its M in the model was changed (in Desktop, say) since pbt last built or imported it,
    so building would replace that change.
    """
    blocks = model_blocks(model)
    by_file = _blocks_by_file(blocks)
    lookup = ModelColumns(model, queries)
    imported = _read_import_state(queries) if dry_run else {}
    import_lookup: list[ModelColumns] = []  # what pbt import converts with, made only when needed
    results = []
    for path in query_files(queries):
        block = by_file.get(path.stem)
        if block is None:
            results.append(Result(path.stem, "error", [f"no table or expression named {path.stem!r} in the model"]))
            continue
        if path.suffix == ".py" and path.with_suffix(".sql").exists():
            results.append(Result(query_name(block, blocks), "error",
                                  [f"both {path.with_suffix('.sql').name} and {path.name} are here; keep one"]))
            continue
        name = query_name(block, blocks)
        try:
            new, q = expected_m(path, _rel(path), name, lookup)
        except (ir.Unsupported, ValueError) as exc:
            results.append(Result(name, "error", [getattr(exc, "reason", str(exc))]))
            continue
        if _normalise(block.text) == _normalise(new):
            results.append(Result(name, "ok", ["unchanged"]))
            continue
        warnings = [f"warning: {w}" for w in q.warnings]
        if dry_run:
            if not import_lookup:
                import_lookup.append(ModelColumns(model))
            why = _changed_outside_pbt(block, name, path, imported.get(path.name), import_lookup[0])
            results.append(Result(name, "overwrites", [why] + warnings) if why else Result(name, "build", warnings))
            continue
        write_block(block, new)
        results.append(Result(name, "written", warnings))
    return results


def _changed_outside_pbt(block: MBlock, name: str, path: Path, last_imported: str | None,
                         lookup: ColumnLookup) -> str | None:
    """Why building ``path`` would replace a change made to the model's query, or None if pbt can't see one."""
    first = block.text.splitlines()[0] if block.text else ""
    mt = GENERATED.match(first)
    if mt:
        if mt.group("m") and mt.group("m") != _m_hash(strip_generated_header(block.text)):
            return ("the model's query was changed since the last pbt build (in Desktop?); building replaces "
                    f"that change with {path.name}")
        return None
    if last_imported is None:
        return None  # never imported by this folder's pbt: nothing to compare with
    try:
        code, _ = convert_m(block.text, name, "pyspark" if path.suffix == ".py" else "sql", lookup)
    except (ir.Unsupported, ValueError):
        return None
    if source_hash(code) != last_imported:
        return ("the model's query was changed since pbt imported it (in Desktop?); building replaces that change "
                f"with {path.name}")
    return None


def check_model(model: Path, queries: Path) -> list[Result]:
    blocks = model_blocks(model)
    lookup = ModelColumns(model, queries)
    results = []
    for b in blocks:
        first = b.text.splitlines()[0] if b.text else ""
        mt = GENERATED.match(first)
        if not mt:
            continue
        name = query_name(b, blocks)
        ext = ".py" if mt.group("file").lower().endswith(".py") else ".sql"
        src = queries / (safe_filename(name) + ext)
        if not src.exists():
            results.append(Result(name, "error", [f"generated from {mt.group('file')}, which no longer exists"]))
            continue
        text = src.read_text(encoding="utf-8")
        if source_hash(text) != mt.group("hash"):
            results.append(Result(name, "stale", [f"{src.name} changed since the last build; run pbt build"]))
            continue
        try:
            expected, _ = expected_m(src, mt.group("file"), name, lookup)
        except (ir.Unsupported, ValueError) as exc:
            results.append(Result(name, "error", [getattr(exc, "reason", str(exc))]))
            continue
        body = strip_generated_header(b.text)
        if _normalise(strip_generated_header(expected)) == _normalise(body):
            results.append(Result(name, "ok"))
        elif mt.group("m") == _m_hash(body):
            results.append(Result(name, "stale", ["pbt would now write different M: the columns of a joined query "
                                                  "changed, or pbt was updated; run pbt build"]))
        else:
            why = ("the generated M was edited by hand" if mt.group("m")
                   else "the M was edited by hand, or built by an older pbt (then run pbt build)")
            results.append(Result(name, "edited", [f"{why}; move any hand edit into {src.name} or re-import"]))
    return results


def _normalise(text: str) -> str:
    return "\n".join(line.rstrip() for line in text.strip().splitlines())


def _m_hash(m_text: str) -> str:
    return source_hash(_normalise(m_text))


def _rel(path: Path) -> str:
    try:
        return path.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _model_texts(model: Path) -> dict[str, str]:
    blocks = model_blocks(model)
    return {query_name(b, blocks): b.text for b in blocks}


def lint_path(target: Path, model: Path | None = None) -> list[QueryLint]:
    """Lint every query of a model folder, or one .m/.pq/.sql file (with the model's queries for references)."""
    if target.is_dir():
        return [r for r in Linter(_model_texts(target)).lint_all()]
    texts = _model_texts(model) if model else {}
    name = target.stem
    text = target.read_text(encoding="utf-8")
    if target.suffix.lower() in (".sql", ".py"):
        text, _ = compile_query(target, text, name, ModelColumns(model) if model else None)
    texts[name] = text
    return [Linter(texts).lint(name)]


def _tracer(model: Path | None, queries: Path | None = None) -> tuple[Tracer, ModelColumns | None, list[str]]:
    """A lineage tracer that follows references into the model's queries, and the names of those queries."""
    if model is None:
        return Tracer(), None, []
    columns = ModelColumns(model, queries)
    blocks = model_blocks(model)
    params = {query_name(b, blocks) for b in blocks if b.is_parameter or not b.text.strip()}
    names = [query_name(b, blocks) for b in blocks if query_name(b, blocks) not in params]

    def plan(name: str) -> ir.Query | None:
        return columns.plan(name) if name in columns.m and name not in params else None

    def last_refresh(name: str) -> list[str] | None:
        table = columns.schema.get(name)
        return table.names if table else None

    return Tracer(plan, columns, last_refresh), columns, names


def lineage_path(target: Path, model: Path | None = None, queries: Path | None = None,
                 only: list[str] | None = None) -> list[QueryLineage]:
    """Column lineage for every query of a model folder, or for one .m/.pq/.sql file.

    With ``queries``, a query's .sql file there counts instead of its M (as in
    ``pbt build``). ``only`` limits a model to the named queries.
    """
    if target.is_dir():
        tracer, columns, names = _tracer(target, queries)
        if only:
            missing = [n for n in only if n not in names]
            if missing:
                raise ValueError(f"no query named {', '.join(repr(n) for n in missing)} in {target}")
            names = [n for n in names if n in only]
        return [tracer.query(columns.plan(n)) for n in names]
    tracer, columns, _ = _tracer(model)
    text = target.read_text(encoding="utf-8")
    if target.suffix.lower() == ".sql":
        q = sql_to_ir(text, target.stem, columns)
    elif target.suffix.lower() == ".py":
        q = pyspark_to_ir(text, target.stem, columns)
    else:
        q = m_to_ir(strip_generated_header(text), target.stem, columns)
    return [tracer.query(q)]
