"""Project-level commands: import queries out of a model, build them back, check for drift."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import ir
from .emit import m as emit_m
from .emit import pyspark as emit_pyspark
from .emit import sql as emit_sql
from .m.to_ir import m_to_ir
from .sql.to_ir import sql_to_ir
from .tmdl import MBlock, model_blocks, query_name, write_block

GENERATED = re.compile(r"^// pbt:generated from (?P<file>.+?) sha256:(?P<hash>[0-9a-f]{12})\s*$")


def safe_filename(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip() or "query"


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


def convert_m(text: str, name: str, lang: str = "sql") -> tuple[str, ir.Query]:
    q = m_to_ir(strip_generated_header(text), name)
    out = emit_sql.emit(q) if lang == "sql" else emit_pyspark.emit(q)
    return out, q


def compile_sql(text: str, name: str | None = None) -> str:
    return emit_m.emit(sql_to_ir(text, name))


def import_model(model: Path, out_dir: Path, lang: str = "sql", force: bool = False) -> list[Result]:
    blocks = model_blocks(model)
    out_dir.mkdir(parents=True, exist_ok=True)
    ext = ".sql" if lang == "sql" else ".py"
    results = []
    for b in blocks:
        name = query_name(b, blocks)
        if b.is_parameter or not b.text.strip():
            results.append(Result(name, "skipped", ["parameter or empty expression"]))
            continue
        code, q = convert_m(b.text, name, lang)
        target = out_dir / (safe_filename(name) + ext)
        if target.exists() and not force:
            results.append(Result(name, "skipped", [f"{target} already exists (use --force to overwrite)"]))
            continue
        target.write_text(code, encoding="utf-8")
        results.append(Result(name, q.status, [str(f) for f in q.flags] + [f"warning: {w}" for w in q.warnings]))
    return results


def _blocks_by_file(blocks: list[MBlock]) -> dict[str, MBlock]:
    return {safe_filename(query_name(b, blocks)): b for b in blocks}


def expected_m(sql_path: Path, rel: str, name: str) -> str:
    text = sql_path.read_text(encoding="utf-8")
    m_text = compile_sql(text, name)
    return f"// pbt:generated from {rel} sha256:{source_hash(text)}\n{m_text}"


def build_model(model: Path, queries: Path) -> list[Result]:
    blocks = model_blocks(model)
    by_file = _blocks_by_file(blocks)
    results = []
    for path in sorted(queries.glob("*.sql")):
        block = by_file.get(path.stem)
        if block is None:
            results.append(Result(path.stem, "error", [f"no table or expression named {path.stem!r} in the model"]))
            continue
        name = query_name(block, blocks)
        try:
            new = expected_m(path, _rel(path), name)
        except (ir.Unsupported, ValueError) as exc:
            results.append(Result(name, "error", [getattr(exc, "reason", str(exc))]))
            continue
        if _normalise(block.text) == _normalise(new):
            results.append(Result(name, "ok", ["unchanged"]))
            continue
        write_block(block, new)
        results.append(Result(name, "written"))
    return results


def check_model(model: Path, queries: Path) -> list[Result]:
    blocks = model_blocks(model)
    results = []
    for b in blocks:
        first = b.text.splitlines()[0] if b.text else ""
        mt = GENERATED.match(first)
        if not mt:
            continue
        name = query_name(b, blocks)
        src = queries / (safe_filename(name) + ".sql")
        if not src.exists():
            results.append(Result(name, "error", [f"generated from {mt.group('file')}, which no longer exists"]))
            continue
        text = src.read_text(encoding="utf-8")
        if source_hash(text) != mt.group("hash"):
            results.append(Result(name, "stale", [f"{src.name} changed since the last build; run pbt build"]))
            continue
        try:
            expected = expected_m(src, mt.group("file"), name)
        except (ir.Unsupported, ValueError) as exc:
            results.append(Result(name, "error", [getattr(exc, "reason", str(exc))]))
            continue
        if _normalise(expected) != _normalise(b.text):
            results.append(Result(name, "edited", ["the generated M was edited by hand; move the change into "
                                                   f"{src.name} or re-import"]))
        else:
            results.append(Result(name, "ok"))
    return results


def _normalise(text: str) -> str:
    return "\n".join(line.rstrip() for line in text.strip().splitlines())


def _rel(path: Path) -> str:
    try:
        return path.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return path.as_posix()
