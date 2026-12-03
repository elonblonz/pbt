"""A hand-written recursive-descent parser for Power Query M.

It covers the expression language that Power Query's UI generates (let/in,
each, functions, records, lists, field/item access, operators, if/then/else,
types) and parses past the rest (try/otherwise, error, meta) as opaque nodes,
so any real query can be split into its applied steps.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from . import ast as m

KEYWORDS = {
    "and", "as", "each", "else", "error", "false", "if", "in", "is", "let",
    "meta", "not", "null", "or", "otherwise", "section", "shared", "then",
    "true", "try", "type",
}

_IDENT_START = re.compile(r"[A-Za-z_À-￿]")
_IDENT_PART = re.compile(r"[A-Za-z0-9_À-￿]")
_NUMBER = re.compile(r"0[xX][0-9A-Fa-f]+|(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")
_OPERATORS = ["=>", "<=", ">=", "<>", "??", "..", "...", "=", "<", ">", "+", "-",
              "*", "/", "&", ",", ";", "(", ")", "[", "]", "{", "}", "@", "!", "?"]
_OPERATORS.sort(key=len, reverse=True)


class MParseError(Exception):
    def __init__(self, message: str, pos: int, src: str):
        line = src.count("\n", 0, pos) + 1
        col = pos - (src.rfind("\n", 0, pos) + 1) + 1
        super().__init__(f"{message} (line {line}, col {col})")
        self.pos = pos


@dataclass
class Token:
    kind: str  # ident | qident | text | number | op | kw | eof
    value: str
    start: int
    end: int


class Parser:
    def __init__(self, src: str):
        self.src = src
        self.pos = 0
        self._peeked: Token | None = None
        self.last_end = 0

    # ------------------------------------------------------------------ lexing
    def _skip_ws(self, pos: int) -> int:
        src = self.src
        n = len(src)
        while pos < n:
            c = src[pos]
            if c.isspace():
                pos += 1
            elif src.startswith("//", pos):
                nl = src.find("\n", pos)
                pos = n if nl == -1 else nl + 1
            elif src.startswith("/*", pos):
                end = src.find("*/", pos + 2)
                if end == -1:
                    raise MParseError("unterminated comment", pos, src)
                pos = end + 2
            else:
                break
        return pos

    def _lex(self, pos: int) -> Token:
        src = self.src
        pos = self._skip_ws(pos)
        if pos >= len(src):
            return Token("eof", "", pos, pos)
        c = src[pos]
        if c == '"':
            value, end = self._read_text(pos)
            return Token("text", value, pos, end)
        if c == "#":
            if src.startswith('#"', pos):
                value, end = self._read_text(pos + 1)
                return Token("qident", value, pos, end)
            end = pos + 1
            while end < len(src) and _IDENT_PART.match(src[end]):
                end += 1
            if end > pos + 1:
                return Token("ident", src[pos:end], pos, end)
            raise MParseError("unexpected '#'", pos, src)
        if c.isdigit() or (c == "." and pos + 1 < len(src) and src[pos + 1].isdigit()):
            mt = _NUMBER.match(src, pos)
            if mt:
                return Token("number", mt.group(0), pos, mt.end())
        if _IDENT_START.match(c):
            end = pos + 1
            while end < len(src):
                ch = src[end]
                if _IDENT_PART.match(ch):
                    end += 1
                elif ch == "." and end + 1 < len(src) and _IDENT_START.match(src[end + 1]):
                    end += 1
                else:
                    break
            word = src[pos:end]
            kind = "kw" if word in KEYWORDS else "ident"
            return Token(kind, word, pos, end)
        for op in _OPERATORS:
            if src.startswith(op, pos):
                return Token("op", op, pos, pos + len(op))
        raise MParseError(f"unexpected character {c!r}", pos, src)

    def _read_text(self, pos: int) -> tuple[str, int]:
        """Read a "..." literal starting at pos; returns (value, end)."""
        src = self.src
        i = pos + 1
        out = []
        while True:
            j = src.find('"', i)
            if j == -1:
                raise MParseError("unterminated text literal", pos, src)
            out.append(src[i:j])
            if src.startswith('""', j):
                out.append('"')
                i = j + 2
            else:
                return "".join(out), j + 1

    def peek(self) -> Token:
        if self._peeked is None:
            self._peeked = self._lex(self.pos)
        return self._peeked

    def next(self) -> Token:
        tok = self.peek()
        self._peeked = None
        self.pos = tok.end
        self.last_end = tok.end
        return tok

    def at(self, kind: str, value: str | None = None) -> bool:
        tok = self.peek()
        return tok.kind == kind and (value is None or tok.value == value)

    def at_op(self, value: str) -> bool:
        return self.at("op", value)

    def at_kw(self, value: str) -> bool:
        return self.at("kw", value)

    def expect_op(self, value: str) -> Token:
        if not self.at_op(value):
            tok = self.peek()
            raise MParseError(f"expected '{value}' but found {tok.value or tok.kind!r}", tok.start, self.src)
        return self.next()

    def expect_kw(self, value: str) -> Token:
        if not self.at_kw(value):
            tok = self.peek()
            raise MParseError(f"expected '{value}' but found {tok.value or tok.kind!r}", tok.start, self.src)
        return self.next()

    def start(self) -> int:
        return self._skip_ws(self.pos)

    def finish(self, node: m.Node, start: int) -> m.Node:
        node.raw = self.src[start:self.last_end]
        return node

    def _read_generalized_identifier(self) -> str:
        """Field names inside [...] may contain spaces: [Order Date]."""
        pos = self._skip_ws(self.pos)
        if self.src.startswith('#"', pos):
            value, end = self._read_text(pos + 1)
            self.pos = self.last_end = end
            self._peeked = None
            return value
        if self.src.startswith('"', pos):
            # Not valid M but appears in hand-written queries; be lenient.
            value, end = self._read_text(pos)
            self.pos = self.last_end = end
            self._peeked = None
            return value
        end = pos
        while end < len(self.src) and self.src[end] not in "=],[":
            end += 1
        name = self.src[pos:end].strip()
        if not name:
            raise MParseError("expected a field name", pos, self.src)
        self.pos = self.last_end = pos + len(self.src[pos:end].rstrip())
        self._peeked = None
        return name

    # ----------------------------------------------------------------- grammar
    def parse_document(self) -> m.Node:
        node = self.parse_expression()
        if not self.at("eof"):
            tok = self.peek()
            raise MParseError(f"unexpected {tok.value!r} after the end of the expression", tok.start, self.src)
        return node

    def parse_expression(self) -> m.Node:
        start = self.start()
        if self.at_kw("let"):
            return self.parse_let()
        if self.at_kw("each"):
            self.next()
            body = self.parse_expression()
            return self.finish(m.Each(body), start)
        if self.at_kw("if"):
            self.next()
            cond = self.parse_expression()
            self.expect_kw("then")
            then = self.parse_expression()
            self.expect_kw("else")
            else_ = self.parse_expression()
            return self.finish(m.If(cond, then, else_), start)
        if self.at_kw("try"):
            self.next()
            self.parse_expression()
            if self.at_kw("otherwise"):
                self.next()
                self.parse_expression()
            return self.finish(m.Opaque("try"), start)
        if self.at_kw("error"):
            self.next()
            self.parse_expression()
            return self.finish(m.Opaque("error"), start)
        if self.at_op("("):
            func = self.try_parse_function()
            if func is not None:
                return func
        return self.parse_binary(0)

    def parse_let(self) -> m.Node:
        start = self.start()
        self.expect_kw("let")
        bindings: list[m.Binding] = []
        while True:
            bstart = self.start()
            tok = self.next()
            if tok.kind not in ("ident", "qident"):
                raise MParseError("expected a step name", tok.start, self.src)
            self.expect_op("=")
            expr = self.parse_expression()
            bindings.append(m.Binding(tok.value, expr, self.src[bstart:self.last_end]))
            if self.at_op(","):
                self.next()
                continue
            break
        self.expect_kw("in")
        body = self.parse_expression()
        return self.finish(m.Let(bindings, body), start)

    def try_parse_function(self) -> m.Node | None:
        save_pos, save_peek, save_last = self.pos, self._peeked, self.last_end
        start = self.start()
        try:
            self.expect_op("(")
            params: list[str] = []
            if not self.at_op(")"):
                while True:
                    if self.at("ident", "optional"):
                        self.next()
                    tok = self.next()
                    if tok.kind not in ("ident", "qident"):
                        raise MParseError("not a function", tok.start, self.src)
                    params.append(tok.value)
                    if self.at_kw("as"):
                        self.next()
                        self.parse_type()
                    if self.at_op(","):
                        self.next()
                        continue
                    break
            self.expect_op(")")
            if self.at_kw("as"):
                self.next()
                self.parse_type()
            self.expect_op("=>")
        except MParseError:
            self.pos, self._peeked, self.last_end = save_pos, save_peek, save_last
            return None
        body = self.parse_expression()
        return self.finish(m.Func(params, body), start)

    # Binary operators, lowest precedence first.
    _LEVELS: list[tuple[str, set[str]]] = [
        ("op", {"??"}),
        ("kw", {"or"}),
        ("kw", {"and"}),
        ("kw", {"is"}),
        ("kw", {"as"}),
        ("op", {"=", "<>"}),
        ("op", {"<", ">", "<=", ">="}),
        ("op", {"+", "-", "&"}),
        ("op", {"*", "/"}),
        ("kw", {"meta"}),
    ]

    def parse_binary(self, level: int) -> m.Node:
        if level == len(self._LEVELS):
            return self.parse_unary()
        start = self.start()
        left = self.parse_binary(level + 1)
        kind, ops = self._LEVELS[level]
        while True:
            tok = self.peek()
            if tok.kind == kind and tok.value in ops:
                self.next()
                if tok.value in ("is", "as"):
                    right = self.parse_type()
                else:
                    right = self.parse_binary(level + 1)
                left = self.finish(m.BinOp(tok.value, left, right), start)
            else:
                return left

    def parse_unary(self) -> m.Node:
        start = self.start()
        if self.at_op("-") or self.at_op("+") or self.at_kw("not"):
            op = self.next().value
            operand = self.parse_unary()
            return self.finish(m.Unary(op, operand), start)
        if self.at_kw("type"):
            self.next()
            return self.parse_type(start)
        return self.parse_postfix()

    def parse_type(self, start: int | None = None) -> m.Node:
        start = self.start() if start is None else start
        nullable = False
        if self.at("ident", "nullable"):
            self.next()
            nullable = True
        tok = self.peek()
        if tok.kind == "ident" and tok.value in ("table", "list", "record", "function") and self._peek_after_ident_is_bracket():
            self.next()
            self._skip_balanced()
            return self.finish(m.TypeExpr(tok.value, nullable), start)
        if tok.kind in ("ident", "kw"):
            self.next()
            return self.finish(m.TypeExpr(tok.value, nullable), start)
        if tok.kind == "op" and tok.value in ("[", "{", "("):
            self._skip_balanced()
            return self.finish(m.TypeExpr("complex", nullable), start)
        raise MParseError("expected a type", tok.start, self.src)

    def _peek_after_ident_is_bracket(self) -> bool:
        tok = self.peek()
        nxt = self._lex(tok.end)
        return nxt.kind == "op" and nxt.value in ("[", "{", "(")

    def _skip_balanced(self) -> None:
        open_tok = self.next()
        pairs = {"[": "]", "{": "}", "(": ")"}
        stack = [pairs[open_tok.value]]
        while stack:
            tok = self.next()
            if tok.kind == "eof":
                raise MParseError("unbalanced brackets", tok.start, self.src)
            if tok.kind == "op" and tok.value in pairs:
                stack.append(pairs[tok.value])
            elif tok.kind == "op" and tok.value == stack[-1]:
                stack.pop()

    def parse_postfix(self) -> m.Node:
        start = self.start()
        node = self.parse_primary()
        while True:
            if self.at_op("("):
                self.next()
                args: list[m.Node] = []
                if not self.at_op(")"):
                    while True:
                        args.append(self.parse_expression())
                        if self.at_op(","):
                            self.next()
                            continue
                        break
                self.expect_op(")")
                node = self.finish(m.Invoke(node, args), start)
            elif self.at_op("{"):
                self.next()
                key = self.parse_expression()
                self.expect_op("}")
                optional = False
                if self.at_op("?"):
                    self.next()
                    optional = True
                node = self.finish(m.ItemAccess(node, key, optional), start)
            elif self.at_op("["):
                node = self.parse_bracket(node, start)
            else:
                return node

    def parse_bracket(self, target: m.Node | None, start: int) -> m.Node:
        """Field access / projection after a target (or implicit, target None)."""
        self.expect_op("[")
        if self.at_op("["):
            names = []
            while True:
                self.expect_op("[")
                names.append(self._read_generalized_identifier())
                self.expect_op("]")
                if self.at_op(","):
                    self.next()
                    continue
                break
            self.expect_op("]")
            return self.finish(m.Projection(target, names), start)
        name = self._read_generalized_identifier()
        self.expect_op("]")
        optional = False
        if self.at_op("?"):
            self.next()
            optional = True
        return self.finish(m.FieldAccess(target, name, optional), start)

    def parse_primary(self) -> m.Node:
        start = self.start()
        tok = self.peek()
        if tok.kind == "number":
            self.next()
            text = tok.value
            value = int(text, 16) if text.lower().startswith("0x") else (
                float(text) if any(ch in text for ch in ".eE") else int(text))
            return self.finish(m.Literal(value, "number"), start)
        if tok.kind == "text":
            self.next()
            return self.finish(m.Literal(tok.value, "text"), start)
        if tok.kind == "kw" and tok.value in ("true", "false"):
            self.next()
            return self.finish(m.Literal(tok.value == "true", "bool"), start)
        if tok.kind == "kw" and tok.value == "null":
            self.next()
            return self.finish(m.Literal(None, "null"), start)
        if tok.kind in ("ident", "qident"):
            self.next()
            return self.finish(m.Ident(tok.value), start)
        if tok.kind == "op" and tok.value == "@":
            self.next()
            name = self.next()
            return self.finish(m.Ident(name.value), start)
        if tok.kind == "op" and tok.value == "(":
            self.next()
            inner = self.parse_expression()
            self.expect_op(")")
            return inner
        if tok.kind == "op" and tok.value == "{":
            self.next()
            items: list[m.Node] = []
            if not self.at_op("}"):
                while True:
                    istart = self.start()
                    item = self.parse_expression()
                    if self.at_op(".."):
                        self.next()
                        hi = self.parse_expression()
                        item = self.finish(m.BinOp("..", item, hi), istart)
                    items.append(item)
                    if self.at_op(","):
                        self.next()
                        continue
                    break
            self.expect_op("}")
            return self.finish(m.ListExpr(items), start)
        if tok.kind == "op" and tok.value == "[":
            return self.parse_record_or_field(start)
        if tok.kind == "op" and tok.value == "...":
            self.next()
            return self.finish(m.Opaque("not-implemented"), start)
        raise MParseError(f"unexpected {tok.value or tok.kind!r}", tok.start, self.src)

    def parse_record_or_field(self, start: int) -> m.Node:
        # Decide between a record literal [a = 1] and implicit field access [a].
        save_pos, save_peek, save_last = self.pos, self._peeked, self.last_end
        self.expect_op("[")
        if self.at_op("]"):
            self.next()
            return self.finish(m.RecordExpr([]), start)
        if self.at_op("["):
            self.pos, self._peeked, self.last_end = save_pos, save_peek, save_last
            return self.parse_bracket(None, start)
        self._read_generalized_identifier()
        is_record = self.at_op("=")
        self.pos, self._peeked, self.last_end = save_pos, save_peek, save_last
        if not is_record:
            return self.parse_bracket(None, start)
        self.expect_op("[")
        fields: list[tuple[str, m.Node]] = []
        while True:
            name = self._read_generalized_identifier()
            self.expect_op("=")
            fields.append((name, self.parse_expression()))
            if self.at_op(","):
                self.next()
                continue
            break
        self.expect_op("]")
        return self.finish(m.RecordExpr(fields), start)


def parse(src: str) -> m.Node:
    """Parse a complete M expression (usually a ``let ... in ...`` query)."""
    return Parser(src).parse_document()
