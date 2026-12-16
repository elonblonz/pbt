"""Find and rewrite the Power Query M inside TMDL files.

Handles M partitions (``partition X = m`` / ``source =``) in table files and
shared queries in ``expressions.tmdl``, in both the indented and the ```fenced```
multi-line forms. Only the M text is touched; every other line is left as is.

Also reads (never writes) each table's ``column`` definitions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

_TABLE = re.compile(r"^table\s+(?P<name>.+?)\s*$")
_PARTITION = re.compile(r"^(?P<indent>\s*)partition\s+(?P<name>.+?)\s*=\s*m\s*$")
_SOURCE = re.compile(r"^(?P<indent>\s*)source\s*=\s*(?P<rest>.*)$")
_EXPRESSION = re.compile(r"^(?P<indent>\s*)expression\s+(?P<name>.+?)\s*=\s*(?P<rest>.*)$")
_PROPERTY_END = re.compile(r"^\s*\S")
_COLUMN = re.compile(r"^\s+column\s+(?P<name>'(?:[^']|'')*'|[^\s=]+)\s*(?P<dax>=.*)?$")
_PROPERTY = re.compile(r"^\s+(?P<key>\w+)\s*:\s*(?P<value>.*?)\s*$")
_DATE_ONLY = re.compile(r"^\s+annotation\s+UnderlyingDateTimeDataType\s*=\s*Date\s*$")


def unquote(name: str) -> str:
    name = name.strip()
    if len(name) >= 2 and name[0] == name[-1] == "'":
        return name[1:-1].replace("''", "'")
    return name


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip())


@dataclass
class MBlock:
    path: Path
    kind: str  # "partition" | "expression"
    table: str | None
    name: str
    header: int  # line index of the `source =` / `expression X =` line
    start: int  # first content line (inclusive)
    end: int  # last content line (exclusive)
    indent: str  # whitespace prefix for content lines
    fenced: bool
    inline: bool
    text: str

    @property
    def is_parameter(self) -> bool:
        return self.kind == "expression" and "IsParameterQuery" in self.text


def _content(lines: list[str], h: int, rest: str) -> tuple[int, int, str, bool, bool, str]:
    head_indent = lines[h][: _indent_of(lines[h])]
    if rest.strip() == "```":
        end = h + 1
        while end < len(lines) and lines[end].strip() != "```":
            end += 1
        body = lines[h + 1:end]
        indent = min((l[: _indent_of(l)] for l in body if l.strip()), key=len, default=head_indent + "\t")
        text = "\n".join(l[len(indent):] if l.startswith(indent) else l.lstrip() for l in body)
        return h + 1, end, indent, True, False, text
    if rest.strip():
        return h, h + 1, head_indent + "\t\t", False, True, rest.strip()
    i = h + 1
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i >= len(lines) or _indent_of(lines[i]) <= len(head_indent):
        return h + 1, h + 1, head_indent + "\t\t", False, False, ""
    ci = _indent_of(lines[i])
    indent = lines[i][:ci]
    end = i
    while end < len(lines) and (not lines[end].strip() or _indent_of(lines[end]) >= ci):
        end += 1
    while end > i and not lines[end - 1].strip():
        end -= 1
    text = "\n".join(l[ci:] if l.strip() else "" for l in lines[i:end])
    return i, end, indent, False, False, text


def read_blocks(path: Path) -> list[MBlock]:
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    blocks: list[MBlock] = []
    table = None
    i = 0
    while i < len(lines):
        line = lines[i]
        mt = _TABLE.match(line)
        if mt:
            table = unquote(mt.group("name"))
        mp = _PARTITION.match(line)
        if mp:
            pindent = len(mp.group("indent"))
            j = i + 1
            while j < len(lines) and (not lines[j].strip() or _indent_of(lines[j]) > pindent):
                ms = _SOURCE.match(lines[j])
                if ms:
                    start, end, indent, fenced, inline, text = _content(lines, j, ms.group("rest"))
                    blocks.append(MBlock(path, "partition", table, unquote(mp.group("name")), j, start, end,
                                         indent, fenced, inline, text))
                    break
                j += 1
        me = _EXPRESSION.match(line)
        if me and len(me.group("indent")) == 0:
            start, end, indent, fenced, inline, text = _content(lines, i, me.group("rest"))
            blocks.append(MBlock(path, "expression", None, unquote(me.group("name")), i, start, end,
                                 indent, fenced, inline, text))
        i += 1
    return blocks


@dataclass
class ColumnDef:
    """One ``column`` of a table, as the TMDL file declares it."""

    name: str  # the name in the model
    data_type: str | None = None  # string | int64 | double | decimal | dateTime | boolean | ...
    source_column: str | None = None  # the query's name for it; None for calculated columns
    date_only: bool = False  # a dateTime column that Power Query loaded as a date


def _unquote_value(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] == '"':
        return value[1:-1].replace('""', '"')
    return value


def read_columns(path: Path) -> tuple[str | None, list[ColumnDef]]:
    """The table a TMDL file defines and its columns, in file order."""
    table = None
    columns: list[ColumnDef] = []
    child_indent = None  # indentation of the table's direct children
    current: ColumnDef | None = None
    fenced = False
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if line.rstrip().endswith("```"):  # opens or closes a fenced expression
            fenced = not fenced
            continue
        if fenced or not line.strip():
            continue
        mt = _TABLE.match(line)
        if mt:
            table, child_indent, current = unquote(mt.group("name")), None, None
            continue
        if table is None:
            continue
        indent = _indent_of(line)
        if child_indent is None:
            child_indent = indent
        if indent <= child_indent:
            mc = _COLUMN.match(line)
            current = ColumnDef(unquote(mc.group("name"))) if mc else None
            if mc and not mc.group("dax"):  # `column X = <DAX>` is calculated in the model
                columns.append(current)
        elif current is not None:
            mp = _PROPERTY.match(line)
            key = mp.group("key").lower() if mp else None  # TMDL keywords aren't case-sensitive
            if key == "datatype":
                current.data_type = mp.group("value")
            elif key == "sourcecolumn":
                current.source_column = _unquote_value(mp.group("value"))
            elif _DATE_ONLY.match(line):
                current.date_only = True
    return table, columns


def write_block(block: MBlock, new_text: str) -> None:
    """Replace one block's M in its file (re-reading the file first)."""
    path = block.path
    raw = path.read_text(encoding="utf-8-sig")
    newline = "\r\n" if "\r\n" in raw else "\n"
    lines = raw.splitlines()
    current = next((b for b in read_blocks(path) if b.kind == block.kind and b.name == block.name
                    and b.table == block.table), None)
    if current is None:
        raise KeyError(f"{block.kind} {block.name} not found in {path}")
    body = [current.indent + l if l.strip() else "" for l in new_text.splitlines()]
    if current.inline:
        header = lines[current.header]
        eq = header.index("=")
        lines[current.header] = header[: eq + 1]
        lines[current.header + 1:current.header + 1] = body
    else:
        lines[current.start:current.end] = body
    path.write_text(newline.join(lines) + newline, encoding="utf-8")


def find_definition(model: Path) -> Path:
    """Accept a .SemanticModel folder, its definition folder, or a PBIP project root."""
    model = Path(model)
    if (model / "definition").is_dir():
        return model / "definition"
    if model.name == "definition" and model.is_dir():
        return model
    candidates = sorted(model.glob("*.SemanticModel/definition"))
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        raise FileNotFoundError(f"several semantic models under {model}; pass one *.SemanticModel folder")
    raise FileNotFoundError(f"no TMDL definition folder found under {model}")


def model_blocks(model: Path) -> list[MBlock]:
    definition = find_definition(model)
    files = sorted(definition.glob("tables/*.tmdl"))
    if (definition / "expressions.tmdl").exists():
        files.append(definition / "expressions.tmdl")
    blocks: list[MBlock] = []
    for f in files:
        blocks.extend(read_blocks(f))
    return blocks


def query_name(block: MBlock, all_blocks: list[MBlock]) -> str:
    """The name pbt uses for a block: the table name, or table.partition when a table has several."""
    if block.kind == "expression":
        return block.name
    same_table = [b for b in all_blocks if b.kind == "partition" and b.table == block.table]
    return block.table if len(same_table) == 1 else f"{block.table}.{block.name}"


def safe_filename(name: str) -> str:
    """The name of a query's file in queries/, without its extension."""
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip() or "query"
