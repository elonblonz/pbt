"""Work out which table each column belongs to, for a SELECT that joins several.

SQL lets you write ``Tier`` when only one of the joined tables has a Tier. A
Power Query merge has to expand that column from the right table by name, so
``qualify`` writes the alias in front (``c.Tier``) before the SELECT is compiled.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlglot import exp

from ..columns import Columns
from ..ir import Unsupported


@dataclass
class JoinedTable:
    alias: str
    columns: Columns  # what pbt knows about its columns
    join: exp.Join | None = None  # None for the table in FROM
    returned: bool = True  # False after an anti join: only its own ON can use it
    mentioned: set[str] = field(default_factory=set)  # columns the query itself says it has (alias.column)

    def has(self, name: str) -> bool:
        return name in self.columns.names or name in self.mentioned

    def may_have(self, name: str) -> bool:
        return self.has(name) or not (self.columns.complete or name in self.columns.gone)


def own_columns(node: exp.Expression) -> list[exp.Column]:
    """The columns a SELECT or expression names itself: not those in a subquery, an EXCEPT list or ``alias.*``."""
    inside = lambda n: n is not node and isinstance(n, (exp.Query, exp.Star))  # noqa: E731
    return [n for n in node.walk(prune=inside) if isinstance(n, exp.Column) and not isinstance(n.this, exp.Star)]


def conjuncts(node: exp.Expression) -> list[exp.Expression]:
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.And):
        return conjuncts(node.this) + conjuncts(node.expression)
    return [node]


def qualify(sel: exp.Select, tables: list[JoinedTable]) -> list[str]:
    """Add the table alias to columns written without one, in place. Returns warnings.

    Columns of the FROM table may stay as they are: that's where the compiler
    looks for a column without an alias. Raises Unsupported when a name could
    mean two columns, or none.
    """
    return _Resolver(sel, tables).run()


class _Resolver:
    def __init__(self, sel: exp.Select, tables: list[JoinedTable]):
        self.sel, self.tables = sel, tables
        self.equal: dict[tuple[str, str], tuple[str, str]] = {}  # join key -> the key to its left it equals
        self.either_side: set[str] = set()  # keys of RIGHT and FULL joins: null on one side where nothing matched
        self.guessed: list[str] = []

    @property
    def items(self) -> list[tuple[str, exp.Expression]]:
        return [(p.alias_or_name, p.this if isinstance(p, exp.Alias) else p) for p in self.sel.expressions]

    def run(self) -> list[str]:
        self.check_aliases()
        for i, t in enumerate(self.tables[1:], start=1):
            self.join_keys(t, self.tables[:i])
        visible = [t for t in self.tables if t.returned]
        for clause in ("expressions", "where", "qualify", "group", "having", "order"):
            found = self.sel.args.get(clause)
            for n, root in enumerate(found if isinstance(found, list) else [found] if found is not None else []):
                for col in own_columns(root):
                    if not col.table and not (clause in ("having", "order") and self.output_name(col, clause)):
                        self.resolve(col, visible, clause, before=n if clause == "expressions" else None)
        return self.warnings()

    def check_aliases(self) -> None:
        aliases = [t.alias for t in self.tables]
        for a in aliases:
            if aliases.count(a) > 1:
                raise Unsupported(f"FROM and JOIN use the name {a} twice; give each table its own alias")
        for col in own_columns(self.sel):
            if not col.table:
                continue
            if col.table not in aliases:  # SQL ignores the case of an alias
                same = [a for a in aliases if a.lower() == col.table.lower()]
                if len(same) != 1:
                    raise Unsupported(f"{col.table}.{col.name}: there is no {col.table} in FROM or JOIN "
                                      f"(only {', '.join(aliases)})")
                _set_table(col, same[0])
            self.table(col.table).mentioned.add(col.name)

    def table(self, alias: str) -> JoinedTable:
        return next(t for t in self.tables if t.alias == alias)

    # ------------------------------------------------------------ join keys
    def join_keys(self, right: JoinedTable, left: list[JoinedTable]) -> None:
        left = [t for t in left if t.returned]
        side = (right.join.side or "").upper()
        same_value = side in ("", "LEFT") and right.returned
        using = right.join.args.get("using")
        if using:
            if side in ("RIGHT", "FULL"):
                k, first = using[0].name, self.tables[0].alias
                raise Unsupported(f"{side} JOIN ... USING ({k}) returns one {k} column filled from either side, but a "
                                  f"Power Query merge keeps the two apart; write ON {first}.{k} = {right.alias}.{k} "
                                  f"and select COALESCE({first}.{k}, {right.alias}.{k}) AS {k}")
            conds = []
            for u in using:
                key = exp.column(u.name)
                self.resolve(key, left, "using")
                owner = key.table or self.tables[0].alias
                right.mentioned.add(u.name)
                self.table(owner).mentioned.add(u.name)
                if same_value:
                    self.equal[(right.alias, u.name)] = (owner, u.name)
                conds.append((owner, u.name))
            if same_value and any(owner != self.tables[0].alias for owner, _ in conds):
                # The key comes from an earlier join, so name that one.
                right.join.set("using", None)
                right.join.set("on", exp.and_(*(
                    exp.EQ(this=exp.column(_id(k), table=_id(owner)), expression=exp.column(_id(k), table=_id(right.alias)))
                    for owner, k in conds), copy=False))
            return
        on = right.join.args.get("on")
        if on is None:
            return
        for cond in conjuncts(on):
            if not (isinstance(cond, exp.EQ) and isinstance(cond.this, exp.Column)
                    and isinstance(cond.expression, exp.Column)):
                continue  # compile_join refuses it
            a, b = cond.this, cond.expression
            if not a.table and not b.table:
                self.split_sides(cond, right, left)
            for one, other in ((a, b), (b, a)):
                if not one.table:
                    # A condition compares a column on the left with one on the right.
                    if other.table and other.table != right.alias:
                        _set_table(one, right.alias)
                    else:
                        self.resolve(one, left, "on")
                        _set_table(one, one.table or self.tables[0].alias)
                    self.table(one.table).mentioned.add(one.name)
            if b.table != right.alias:
                a, b = b, a
            if b.table == right.alias != a.table:
                if same_value:
                    self.equal[(b.table, b.name)] = (a.table, a.name)
                elif a.name == b.name:
                    self.either_side.add(a.name)

    def split_sides(self, cond: exp.EQ, right: JoinedTable, left: list[JoinedTable]) -> None:
        """``ON CustomerID = CustID``: find the side that belongs to the joined table."""
        a, b = cond.this, cond.expression
        sides = []
        for col in (a, b):
            on_right, on_left = right.has(col.name), any(t.has(col.name) for t in left)
            sides.append("right" if on_right and not on_left else "left" if on_left and not on_right else None)
        if a.name == b.name or set(sides) not in ({"left", "right"}, {"left", None}, {"right", None}):
            raise Unsupported(f"join condition {cond.sql(dialect='databricks')}: pbt can't tell which column is "
                              f"{right.alias}'s; write {left[0].alias}.{a.name} = {right.alias}.{b.name}, "
                              "or the other way round")
        _set_table(a if sides[0] == "right" or sides[1] == "left" else b, right.alias)

    # ------------------------------------------------------- everything else
    def output_name(self, col: exp.Column, clause: str) -> bool:
        """ORDER BY and HAVING can use the SELECT list's own names. True when ``col`` is one."""
        if clause == "having" and isinstance(col.find_ancestor(exp.AggFunc, exp.Select), exp.AggFunc):
            return False
        node = next((node for name, node in self.items if name == col.name), None)
        if isinstance(node, exp.Column) and node.name == col.name:
            if node.table:
                _set_table(col, node.table)
            return True
        return node is not None

    def resolve(self, col: exp.Column, tables: list[JoinedTable], clause: str, before: int | None = None) -> None:
        name, first = col.name, self.tables[0]
        owners = [t for t in tables if t.has(name)]
        for other in owners[1:]:  # fine when it's the key they are joined on: take the left one
            if not self.same_key(other.alias, owners[0].alias, name):
                a, b = owners[0].alias, other.alias
                both = f", or COALESCE({a}.{name}, {b}.{name}) AS {name} for whichever has a value" \
                    if name in self.either_side else ""
                raise Unsupported(f"{name} is in both {a} and {b}; write {a}.{name} or {b}.{name}{both}")
        if owners:
            self.assign(col, owners[0])
            return

        possible = [t for t in tables if t.may_have(name)]
        alias = self.select_alias(name, before) if clause in ("expressions", "group") else None
        if alias is not None:  # SELECT c.Tier AS T, UPPER(T): use what T stands for
            if col.parent is self.sel:
                raise Unsupported(f"the SELECT list returns two columns called {name}; rename or leave out one")
            joined = isinstance(alias, exp.Column) and alias.table not in ("", first.alias)
            if clause == "expressions" and first in possible and not joined:
                text = alias.sql(dialect="databricks")
                raise Unsupported(f"{name}: pbt can't tell whether this is {first.alias}.{name} or {text} AS {name} "
                                  f"from the SELECT list; write {first.alias}.{name} or repeat {text}")
            col.replace(alias.copy() if isinstance(alias, exp.Column) else exp.Paren(this=alias.copy()))
            return
        if len(possible) == 1:
            self.assign(col, possible[0])
            possible[0].mentioned.add(name)
        elif first in possible:
            self.guessed.append(name)
            first.mentioned.add(name)
        elif possible:
            names = " and ".join(t.alias for t in possible)
            raise Unsupported(f"{name}: pbt can't see the columns of {names}, so it can't tell which one {name} "
                              f"comes from; write {possible[0].alias}.{name} or {possible[1].alias}.{name}")
        else:
            close = [f"{t.alias}.{c}" for t in tables for c in t.columns.names if c.lower() == name.lower()]
            hint = f"Power Query is case-sensitive, so write {close[0]}" if close else \
                f"if it's a new column, write which table it's in, e.g. {tables[-1].alias}.{name}"
            raise Unsupported(f"there is no column {name} in {' or '.join(t.alias for t in tables)}; {hint}")

    def assign(self, col: exp.Column, table: JoinedTable) -> None:
        if table is not self.tables[0]:
            _set_table(col, table.alias)

    def same_key(self, alias: str, left: str, name: str) -> bool:
        """True when alias.name is joined on left.name, directly or through other joins."""
        key = (alias, name)
        while key in self.equal and key != (left, name):
            key = self.equal[key]
        return key == (left, name)

    def select_alias(self, name: str, before: int | None) -> exp.Expression | None:
        """What an AS name in the SELECT list stands for (only the items above number ``before``)."""
        return next((node for n, node in self.items[:before]
                     if n == name and not (isinstance(node, exp.Column) and node.name == name)), None)

    def warnings(self) -> list[str]:
        if not self.guessed:
            return []
        first = self.tables[0].alias
        others = [t.alias for t in self.tables[1:] if t.returned and not t.columns.complete]
        return [f"pbt can't see the columns of {first} or {', '.join(others)}, so it reads {', '.join(self.guessed)} "
                f"from {first}. The refresh fails if that's wrong; write the alias in front, e.g. "
                f"{others[0]}.{self.guessed[0]}"]


def lateral_aliases(sel: exp.Select, table: JoinedTable) -> list[str]:
    """Without a join: replace a name the SELECT list gave further up with what it stands for, in place.

    ``SELECT OrderID AS ID, ID * 2 AS Twice`` means ``OrderID * 2``. As in Spark, a column of the
    table itself wins over the alias. When pbt can't see the table's columns and nothing else in
    the query shows whether it has one, it reads the table's column, as before, and returns a warning.
    """
    warnings: dict[str, str] = {}
    items = [(p.alias_or_name, p.this if isinstance(p, exp.Alias) else p) for p in sel.expressions]
    known = set(table.columns.names)
    for star in sel.find_all(exp.Star):  # * EXCEPT (b): the table has a b
        known.update(c.name for c in star.args.get("except") or star.args.get("except_") or [])
    for clause in ("where", "qualify"):  # these read the table's own columns
        found = sel.args.get(clause)
        known.update(c.name for c in (own_columns(found) if found is not None else []))
    known.update(c.name for c in own_columns(sel) if c.table)
    group = sel.args.get("group")
    roots = list(enumerate(sel.expressions)) + [(len(items), g) for g in (group.expressions if group else [])]
    for i, root in roots:
        for col in own_columns(root):
            if col.table or col.parent is sel or isinstance(col.find_ancestor(exp.AggFunc, exp.Select), exp.AggFunc):
                continue
            k = next((k for k, (n, node) in enumerate(items[:i])
                      if n == col.name and not (isinstance(node, exp.Column) and node.name == col.name)), None)
            if k is None:
                continue
            read_by_then = any(c.name == col.name and not c.table for _, p in roots[:k + 1] for c in own_columns(p))
            if col.name in known or read_by_then:
                continue  # the table's own column
            node = items[k][1]
            if not (table.columns.complete or col.name in table.columns.gone):
                text = node.sql(dialect="databricks")
                warnings.setdefault(col.name, (
                    f"pbt can't see the columns of {table.alias}, so it reads {col.name} from {table.alias}, as SQL does "
                    f"when the table has one. If you meant {text} AS {col.name} from the SELECT list, repeat {text}; "
                    f"write {table.alias}.{col.name} to keep this reading without the warning"))
                continue
            col.replace(node.copy() if isinstance(node, exp.Column) else exp.Paren(this=node.copy()))
    return list(warnings.values())


def _id(name: str) -> exp.Identifier:
    return exp.to_identifier(name)


def _set_table(col: exp.Column, alias: str) -> None:
    col.set("table", _id(alias) if alias else None)
