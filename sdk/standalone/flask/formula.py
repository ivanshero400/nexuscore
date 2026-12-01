"""Bounded expression-v1 interpreter for standalone exports. See internal/formula."""

from __future__ import annotations

import operator
import re
from collections.abc import Callable
from typing import NamedTuple


_MIN_I64 = -(1 << 63)
_MAX_I64 = (1 << 63) - 1
_MAX_SOURCE_BYTES = 1024
_MAX_DEPTH = 16
_MAX_NODES = 128
_MAX_ARITY = 8

_INVALID = "function_invalid_expression"
_LIMIT = "function_limit"
_DENIED = "function_capability_denied"
_ARITHMETIC = "function_arithmetic"
_PRECONDITION = "function_precondition"


class FormulaError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


# The final alternative consumes one unsupported character. Tokenize the entire
# source before parsing so skipped branches receive the same validation.
_TOKEN = re.compile(r"[ \t\r\n]+|[0-9]+|[a-zA-Z_][a-zA-Z_0-9]*|[<>=!]=|.", re.DOTALL)
_FUNCTIONS = {"min": 2, "max": 2, "choose": 3, "require": 2}
_COMPARISONS = {"==", "!=", "<", "<=", ">", ">="}
_SYMBOLS = _COMPARISONS | {"+", "-", "*", "/", "%", "(", ")", ","}


def _tokenize(source: str, arity: int) -> list[str]:
    arguments = {f"arg{i}" for i in range(arity)}
    tokens = []
    for match in _TOKEN.finditer(source):
        token = match.group()
        first = token[0]
        if first in " \t\r\n":
            continue
        if not ("0" <= first <= "9" or token in arguments or
                token in _FUNCTIONS or token in _SYMBOLS):
            if ord(first) < 0x20 or ord(first) >= 0x7f:
                raise FormulaError(_INVALID)
            raise FormulaError(_DENIED)
        tokens.append(token)
    tokens.append("")  # End of input.
    return tokens


class _Node(NamedTuple):
    op: str
    value: int
    children: tuple[_Node, ...]
    depth: int


class _Parser:
    def __init__(self, tokens: list[str]):
        self.tokens = tokens
        self.pos = 0
        self.nodes = 0

    def peek(self) -> str:
        return self.tokens[self.pos]

    def expect(self, token: str) -> None:
        if self.peek() != token:
            raise FormulaError(_INVALID)
        self.pos += 1

    def node(self, op: str, *children: _Node, value: int = 0) -> _Node:
        self.nodes += 1
        depth = 1 + max((child.depth for child in children), default=0)
        if depth > _MAX_DEPTH or self.nodes > _MAX_NODES:
            raise FormulaError(_LIMIT)
        return _Node(op, value, children, depth)

    def expression(self, nesting: int) -> _Node:
        left = self.sum(nesting)
        op = self.peek()
        if op in _COMPARISONS:
            self.pos += 1
            return self.node(op, left, self.sum(nesting))
        return left

    def sum(self, nesting: int) -> _Node:
        left = self.product(nesting)
        while (op := self.peek()) in ("+", "-"):
            self.pos += 1
            left = self.node(op, left, self.product(nesting))
        return left

    def product(self, nesting: int) -> _Node:
        left = self.unary(nesting)
        while (op := self.peek()) in ("*", "/", "%"):
            self.pos += 1
            left = self.node(op, left, self.unary(nesting))
        return left

    def unary(self, nesting: int) -> _Node:
        if nesting > _MAX_DEPTH:
            raise FormulaError(_LIMIT)
        token = self.peek()
        self.pos += 1
        if token == "-":
            # A bare magnitude of 2**63 is valid only with its negative sign.
            if self.peek().lstrip("0") == "9223372036854775808":
                self.pos += 1
                return self.node("literal", value=_MIN_I64)
            return self.node("neg", self.unary(nesting + 1))
        if token.isdigit():
            digits = token.lstrip("0") or "0"
            if len(digits) > 19 or int(digits) > _MAX_I64:
                raise FormulaError(_INVALID)
            return self.node("literal", value=int(digits))
        if token.startswith("arg"):
            if self.peek() == "(":
                raise FormulaError(_DENIED)
            return self.node("arg", value=int(token[3]))
        if token == "(":
            child = self.expression(nesting + 1)
            self.expect(")")
            return self.node("group", child)
        if token in _FUNCTIONS:
            self.expect("(")
            children = [self.expression(nesting + 1)]
            for _ in range(1, _FUNCTIONS[token]):
                self.expect(",")
                children.append(self.expression(nesting + 1))
            self.expect(")")
            return self.node(token, *children)
        raise FormulaError(_INVALID)


_BINARY = {
    "+": operator.add, "-": operator.sub, "*": operator.mul, "min": min, "max": max,
    "==": operator.eq, "!=": operator.ne, "<": operator.lt, "<=": operator.le,
    ">": operator.gt, ">=": operator.ge,
}


def _checked(value: int) -> int:
    if not _MIN_I64 <= value <= _MAX_I64:
        raise FormulaError(_ARITHMETIC)
    return value


def _evaluate(node: _Node, args: list[int]) -> int:
    op = node.op
    if op == "literal":
        return node.value
    if op == "arg":
        return args[node.value]
    left = _evaluate(node.children[0], args)
    if op == "group":
        return left
    if op == "neg":
        return _checked(-left)
    if op == "choose":
        return _evaluate(node.children[1] if left else node.children[2], args)
    if op == "require" and not left:
        raise FormulaError(_PRECONDITION)
    right = _evaluate(node.children[1], args)
    if op == "require":
        return right
    if op in ("/", "%"):
        if right == 0:
            raise FormulaError(_ARITHMETIC)
        # Go truncates signed division towards zero. Its remainder has the
        # dividend's sign, including MinInt64 % -1 == 0.
        quotient = abs(left) // abs(right)
        if (left < 0) != (right < 0):
            quotient = -quotient
        if op == "/":
            return _checked(quotient)
        return left - quotient * right
    return _checked(int(_BINARY[op](left, right)))


def compile_formula(source: str, arity: int) -> Callable[[list[int]], int]:
    """Compile a pure, signed-int64 program. All branches must be valid."""
    if type(source) is not str or type(arity) is not int:
        raise FormulaError(_INVALID)
    if (not 0 <= arity <= _MAX_ARITY or len(source) > _MAX_SOURCE_BYTES or
            len(source.encode("utf-8", errors="surrogatepass")) > _MAX_SOURCE_BYTES):
        raise FormulaError(_LIMIT)
    parser = _Parser(_tokenize(source, arity))
    root = parser.expression(1)
    parser.expect("")

    def run(args: list[int]) -> int:
        if type(args) is not list or len(args) != arity:
            raise FormulaError(_INVALID)
        if any(type(n) is not int or not _MIN_I64 <= n <= _MAX_I64 for n in args):
            raise FormulaError(_INVALID)
        return _evaluate(root, args)

    return run
