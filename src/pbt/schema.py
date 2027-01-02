"""What columns the model's queries return.

``read_schema`` reads the ``column`` definitions Power BI keeps in TMDL: the
names and types each table had the last time it was refreshed or edited in
Desktop. ``ModelColumns`` combines them with what each query itself says.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from . import ir
from .columns import query_columns
from .m.to_ir import m_to_ir, read_parameter
from .sql.to_ir import sql_to_ir
from .tmdl import ColumnDef, find_definition, model_blocks, query_name, read_blocks, read_columns, safe_filename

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


class ModelColumns:
    """Looks up the columns a query in the model returns, by query name.

    Call it with a name; it returns None for a query it can't work out. ``parameters``
    holds the model's parameters, with their types and values. The
    query's own steps come first (from its .sql file in ``queries`` when there
    is one, otherwise from its M), so an edit counts before the next refresh.
    The TMDL columns fill in what the steps don't show, such as ``SELECT *``
    from a database table.
    """

    def __init__(self, model: Path, queries: Path | None = None):
        blocks = model_blocks(model)
        self.m = {query_name(b, blocks): b.text for b in blocks}
        # The model's parameters, which expressions may read (RangeStart, StartDate...).
        self.parameters: dict[str, ir.Parameter] = {
            n: read_parameter(n, b.text) for b in blocks if b.is_parameter for n in [query_name(b, blocks)]}
        self.schema = read_schema(model)
        # A .sql file counts before a .py file of the same name, as in pbt build (which refuses to build both).
        self.sql = {p.stem: p for p in sorted(queries.glob("*.py"))} if queries else {}
        self.sql.update({p.stem: p for p in queries.glob("*.sql")} if queries else {})
        self.known: dict[str, list[str] | None] = {}

    def __call__(self, name: str) -> list[str] | None:
        if name not in self.m:
            return None
        if name not in self.known:
            self.known[name] = None  # a query that (wrongly) refers back to itself
            table = self.schema.get(name)
            self.known[name] = query_columns(self.plan(name), self, table.names if table else None)
        return self.known[name]

    def plan(self, name: str) -> ir.Query:
        """The plan of query ``name``: from its .sql file when there is one, otherwise from its M."""
        path = self.sql.get(safe_filename(name))
        if path is not None:
            try:
                if path.suffix == ".py":
                    from .pyspark.to_ir import pyspark_to_ir  # it imports the SQL frontend, which imports this

                    return pyspark_to_ir(path.read_text(encoding="utf-8"), name, self)
                return sql_to_ir(path.read_text(encoding="utf-8"), name, self)
            except (ir.Unsupported, ValueError):
                pass  # pbt build reports it and leaves the M as it was
        return m_to_ir(self.m[name], name, self)
