"""Partly converted queries: the M kept after the SQL must still find every step it refers to."""

from pathlib import Path

import pytest

from pbt import ir
from pbt.emit import m as emit_m
from pbt.emit import sql as emit_sql
from pbt.m import ast as m
from pbt.m.connection import one_line
from pbt.m.parser import parse
from pbt.m.to_ir import m_to_ir
from pbt.sql.to_ir import sql_to_ir

FIXTURES = Path(__file__).parent / "fixtures"
SOURCE = '''let
    Source = Sql.Database("srv", "db"),
    Orders = Source{[Schema="dbo",Item="Orders"]}[Data],
    Customers = Source{[Schema="dbo",Item="Customers"]}[Data],
    F = Table.SelectRows(Orders, each [y] = 2026),
'''


def rebuild(src: str) -> tuple[str, str]:
    sql = emit_sql.emit(m_to_ir(src, "q"))
    return sql, emit_m.emit(sql_to_ir(sql))


def idents(node) -> set[str]:
    if isinstance(node, m.Ident):
        return {node.name}
    if isinstance(node, (list, tuple)):
        return set().union(*map(idents, node)) if node else set()
    if isinstance(node, (m.Node, m.Binding)):
        return set().union(*map(idents, vars(node).values()))
    return set()


def lost_names(before: str, after: str) -> set[str]:
    """Steps of the original query that the rebuilt M refers to before (or without) defining them."""
    original = {b.name for b in parse(before).bindings}
    tree = parse(after)
    defined, lost = set(), set()
    for b in tree.bindings:
        lost |= (idents(b.expr) & original) - defined
        assert b.name not in defined, f"{b.name} is defined twice"
        defined.add(b.name)
    return lost | ((idents(tree.body) & original) - defined)


def broken_at_every_step():
    """Each fixture, stopped at each step by one pbt can't translate that uses every step before it."""
    for path in sorted(FIXTURES.glob("*.m")):
        bindings = parse(path.read_text()).bindings
        for i in range(1, len(bindings) + 1):
            names = [emit_m.m_ident(b.name) for b in bindings[:i]]
            stop = f'Stop = Table.FillDown({names[-1]}, {{"x"}}, {", ".join(names)})'
            yield pytest.param(emit_m.m_let([b.raw for b in bindings[:i]] + [stop], "Stop"),
                               id=f"{path.stem}-{i}")


@pytest.mark.parametrize("src", list(broken_at_every_step()))
def test_raw_m_can_still_see_every_earlier_step(src):
    sql1, m2 = rebuild(src)
    assert lost_names(src, m2) == set(), m2
    sql3, m4 = rebuild(m2)
    assert lost_names(m2, m4) == set()
    assert rebuild(m4)[1] == m4  # converting again changes nothing


@pytest.mark.parametrize("rest", [
    # A merge with a table only the raw M reads (no expand, so pbt can't translate it).
    '    J = Table.NestedJoin(F, {"a"}, Customers, {"a"}, "c", JoinKind.LeftOuter)\nin\n    J',
    # A renamed source step used again later.
    '    G = Table.FillDown(F, {"a"}),\n    J = Table.NestedJoin(G, {"a"}, Orders, {"a"}, "c", JoinKind.LeftOuter)\nin\n    J',
    # Navigation from the connection after the conversion stopped.
    '    G = Table.FillDown(F, {"a"}),\n    T = Source{[Schema="dbo",Item="T"]}[Data],\n    J = Table.Combine({G, T})\nin\n    J',
    # A name that only appears as the result.
    '    G = Table.FillDown(F, {"a"})\nin\n    {G, Customers}',
])
def test_source_steps_used_by_raw_m_keep_their_names(rest):
    src = SOURCE + rest
    sql1, m2 = rebuild(src)
    assert lost_names(src, m2) == set(), m2
    assert rebuild(m2)[0] == sql1
    for line in SOURCE.splitlines()[1:2] + [l for l in SOURCE.splitlines() if l.strip().startswith("Customers") and "Customers" in rest]:
        assert line.strip().rstrip(",") in m2


def test_dropped_buffer_step_is_still_defined_for_raw_m():
    src = SOURCE + '    B = Table.Buffer(F),\n    G = Table.FillDown(B, {"a"})\nin\n    G'
    sql1, m2 = rebuild(src)
    assert "-- pbt:step B = step F" in sql1
    assert "B = F" in m2 and "G = Table.FillDown(B," in m2


def test_preview_shows_the_step_the_raw_m_continues_from():
    # Not `Staging`, which the untranslated merge mentions last.
    src = SOURCE + '    J = Table.NestedJoin(F, {"a"}, Staging, {"a"}, "c", JoinKind.LeftOuter)\nin\n    J'
    sql, _ = rebuild(src)
    assert "pbt:raw-m after F" in sql
    assert [l.strip() for l in sql.splitlines() if l.strip().startswith("FROM")][-1] == "FROM F"


def test_fully_converted_queries_have_no_step_lines():
    for fixture in ("sales.m", "databricks.m", "lakehouse.m", "warehouse.m"):
        assert "pbt:step" not in emit_sql.emit(m_to_ir((FIXTURES / fixture).read_text()))


def test_deleting_a_step_the_raw_m_needs_is_explained():
    src = SOURCE + '    B = Table.Buffer(F),\n    G = Table.FillDown(B, {"a"})\nin\n    G'
    sql1, _ = rebuild(src)
    start, end = sql1.index("WITH"), sql1.index("/* pbt:raw-m")
    with pytest.raises(ir.Unsupported, match="the SQL no longer has that step"):
        sql_to_ir(sql1[:start] + "SELECT a FROM dbo.Orders\n" + sql1[end:].replace("after F", "after Other"))


def test_second_lakehouse_mid_query_is_kept_as_m():
    src = '''let
    Source = Lakehouse.Contents([]),
    W = Source{[workspaceId = "w"]}[Data],
    A = W{[lakehouseId = "a"]}[Data],
    t = A{[Id = "t", ItemKind = "Table"]}[Data],
    F = Table.SelectRows(t, each [y] = 2026),
    B = W{[lakehouseId = "b"]}[Data],
    u = B{[Id = "u", ItemKind = "Table"]}[Data],
    J = Table.Combine({F, u})
in
    J'''
    sql1, m2 = rebuild(src)
    assert lost_names(src, m2) == set(), m2
    assert 'B = W{[lakehouseId = "b"]}[Data]' in m2
    assert rebuild(m2)[0] == sql1


# ------------------------------------------------- navigation that can't be a plain table name
@pytest.mark.parametrize("nav", ['{[Schema="dbo",Item="T"]}?[Data]?', '{[Item="T"]}[Data]'])
def test_navigation_without_a_sql_equivalent_stays_raw(nav):
    src = f'''let
    Source = Sql.Database("srv", "db"),
    T = Source{nav},
    F = Table.SelectRows(T, each [y] = 2026)
in
    F'''
    assert rebuild(src)[1] == src


# --------------------------------------------------------------------- one-line comments
def test_connection_over_several_lines():
    src = '''let
    Source = Sql.Database(
        "srv", // production
        "db",
        [CommandTimeout = #duration(0, 1, 0, 0)]
    ),
    dbo_Orders = Source{[Schema="dbo",Item="Orders"]}[Data]
in
    dbo_Orders'''
    sql1, m2 = rebuild(src)
    assert '-- pbt:connection Sql.Database("srv", "db", [CommandTimeout = #duration(0, 1, 0, 0)])\n' in sql1
    assert rebuild(m2)[0] == sql1


def test_one_line_keeps_text_values_intact():
    assert one_line('f("a // b",\n  "c\nd")') == 'f("a // b", "c#(lf)d")'
    assert one_line('[Query = "x"]') == '[Query = "x"]'


def test_flag_reasons_stay_on_one_line():
    src = SOURCE + '    G = Table.AddColumn(F, "x", each Fn(\n        [a],\n        [b])[c])\nin\n    G'
    sql1, m2 = rebuild(src)
    assert lost_names(src, m2) == set()
    flag = next(l for l in sql1.splitlines() if l.startswith("-- pbt:flag"))
    assert "Fn( [a], [b])[c]" in flag
