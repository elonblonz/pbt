"""What columns the model's queries return.

``read_schema`` reads the ``column`` definitions Power BI keeps in TMDL: the
names and types each table had the last time it was refreshed or edited in
Desktop.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .tmdl import ColumnDef, find_definition, read_blocks, read_columns

# TMDL data types (in lower case) -> pbt's canonical types. Anything else (binary, variant) has no equivalent.
TMDL_TYPES = {
    "string": "text", "int64": "int", "double": "number", "decimal": "decimal",
    "datetime": "datetime", "boolean": "bool",
}


@dataclass(frozen=True)
class Column:
    name: str  # the name in Power Query; the model may show it under another name
    type: str | None  # one of ir.TYPES, or None when pbt has no type for it


@dataclass
class TableSchema:
    table: str
    columns: list[Column] = field(default_factory=list)

    @property
    def names(self) -> list[str]:
        return [c.name for c in self.columns]

    def type_of(self, name: str) -> str | None:
        return next((c.type for c in self.columns if c.name == name), None)


def _canonical_type(c: ColumnDef) -> str | None:
    data_type = (c.data_type or "").lower()
    if data_type == "datetime" and c.date_only:
        return "date"
    return TMDL_TYPES.get(data_type)


def read_schema(model: Path) -> dict[str, TableSchema]:
    """Table name -> the columns its Power Query returns, for every table loaded with M.

    Columns calculated in the model (DAX) are left out: Power Query never sees
    them. So are calculated tables and tables without any column definitions.
    """
    schema: dict[str, TableSchema] = {}
    for path in sorted(find_definition(model).glob("tables/*.tmdl")):
        table, columns = read_columns(path)
        if table is None or not any(b.kind == "partition" for b in read_blocks(path)):
            continue
        loaded = [Column(c.source_column, _canonical_type(c)) for c in columns if c.source_column]
        if loaded:
            schema[table] = TableSchema(table, loaded)
    return schema
