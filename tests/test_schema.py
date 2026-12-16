"""Column names and types read from TMDL."""

from pathlib import Path

import pytest

from pbt.schema import Column, read_schema
from pbt.tmdl import read_columns

EXAMPLE = Path(__file__).parent.parent / "examples" / "Sample.SemanticModel"

PRODUCTS = """\
/// Everything we sell
table Products
\tlineageTag: 1

\tmeasure 'Product Count' = COUNTROWS(Products)
\t\tformatString: 0

\tmeasure Fenced = ```
\t\t\tVAR x = 1
\tcolumn NotAColumn
\t\t\tRETURN x
\t\t\t```

\tcolumn ProductID
\t\tdataType: int64
\t\tisKey
\t\tsummarizeBy: none
\t\tsourceColumn: ProductID

\tcolumn 'Launch = Date'
\t\tdataType: dateTime
\t\tformatString: Long Date
\t\tsourceColumn: Launch Date

\t\tannotation SummarizationSetBy = Automatic

\t\tannotation UnderlyingDateTimeDataType = Date

\tcolumn 'Last ''Seen'''
\t\tdataType: dateTime
\t\tsourceColumn: " Last Seen "

\tcolumn Price
\t\tdataType: decimal
\t\tsourceColumn: Price

\tcolumn Weight
\t\tdatatype: Double
\t\tsourceColumn: Weight

\tcolumn Active
\t\tdataType: boolean
\t\tsourceColumn: Active

\tcolumn Photo
\t\tdataType: binary
\t\tsourceColumn: Photo

\tcolumn Margin = [Price] * 0.4
\t\tdataType: double

\tcolumn Band =
\t\t\tIF([Price] > 10, "High", "Low")
\t\tsummarizeBy: none

\thierarchy Sizes
\t\tlevel Size
\t\t\tcolumn: Weight

\tpartition Products = m
\t\tmode: import
\t\tsource =
\t\t\t\tlet
\t\t\t\t    Source = Sql.Database("srv", "db"),
\t\t\t\t    dbo_Products = Source{[Schema="dbo",Item="Products"]}[Data]
\t\t\t\tin
\t\t\t\t    dbo_Products
"""

CALENDAR = """\
table Calendar
\tcolumn Date
\t\tisNameInferred
\t\tsourceColumn: [Date]

\tpartition Calendar = calculated
\t\tmode: import
\t\tsource = CALENDARAUTO()
"""


@pytest.fixture
def model(tmp_path):
    tables = tmp_path / "M.SemanticModel" / "definition" / "tables"
    tables.mkdir(parents=True)
    (tables / "Products.tmdl").write_text(PRODUCTS)
    (tables / "Calendar.tmdl").write_text(CALENDAR)
    return tmp_path / "M.SemanticModel"


def test_names_types_and_order(model):
    assert read_schema(model)["Products"].columns == [
        Column("ProductID", "int"),
        Column("Launch Date", "date"),  # the Power Query name, not the model's
        Column(" Last Seen ", "datetime"),
        Column("Price", "decimal"),
        Column("Weight", "number"),
        Column("Active", "bool"),
        Column("Photo", None),
    ]


def test_calculated_columns_and_tables_are_left_out(model):
    schema = read_schema(model)
    assert "Calendar" not in schema
    assert not {"Margin", "Band", "NotAColumn"} & set(schema["Products"].names)


def test_model_names_are_unquoted(model):
    _, columns = read_columns(model / "definition" / "tables" / "Products.tmdl")
    assert [c.name for c in columns][:3] == ["ProductID", "Launch = Date", "Last 'Seen'"]


def test_type_of(model):
    products = read_schema(model)["Products"]
    assert products.type_of("Price") == "decimal"
    assert products.type_of("Nope") is None


def test_windows_line_endings_and_bom(model):
    path = model / "definition" / "tables" / "Products.tmdl"
    before = read_schema(model)["Products"]
    path.write_bytes(b"\xef\xbb\xbf" + PRODUCTS.replace("\n", "\r\n").encode())
    assert read_schema(model)["Products"] == before


def test_sample_model():
    schema = read_schema(EXAMPLE)
    assert schema["Sales"].columns == [Column("Region", "text")]
    assert "Sales Targets" not in schema  # no column definitions in the file
