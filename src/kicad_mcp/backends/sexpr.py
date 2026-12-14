"""Lossless S-expression tree for KiCad files.

Each token keeps its leading whitespace, so parse -> str is byte-identical and
edits leave the rest of the file untouched. New nodes get KiCad's tab indentation.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Union

__all__ = [
    "Atom", "SList", "Document", "SexprError", "Sym",
    "parse", "parse_one", "build", "copy", "fmt_num", "quote",
]


class SexprError(ValueError):
    pass


_TOKEN = re.compile(
    r'(?P<ws>[ \t\r\n]+)'
    r'|(?P<open>\()'
    r'|(?P<close>\))'
    r'|(?P<str>"(?:[^"\\]|\\.)*")'
    r'|(?P<atom>[^\s()"]+)',
    re.S,
)

_UNESCAPE = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\"}


def _unquote(raw: str) -> str:
    body = raw[1:-1]
    if "\\" not in body:
        return body
    out, i = [], 0
    while i < len(body):
        c = body[i]
        if c == "\\" and i + 1 < len(body):
            out.append(_UNESCAPE.get(body[i + 1], body[i + 1]))
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def quote(text: str) -> str:
    """Quote a Python string the way KiCad writes it."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def fmt_num(value: float | int) -> str:
    """Format a number like KiCad: no exponent, at most 6 decimals, no trailing zeros."""
    if isinstance(value, bool):
        raise TypeError("use Sym('yes'/'no') for booleans")
    if isinstance(value, int):
        return str(value)
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


class Sym(str):
    """A bare (unquoted) symbol, e.g. Sym('yes') or Sym('smd')."""


class Atom:
    __slots__ = ("raw", "pre")

    def __init__(self, raw: str, pre: str = "") -> None:
        self.raw = raw
        self.pre = pre

    @property
    def is_string(self) -> bool:
        return self.raw.startswith('"')

    @property
    def value(self) -> str:
        return _unquote(self.raw) if self.is_string else self.raw

    def number(self) -> float:
        try:
            return float(self.raw)
        except ValueError:
            raise SexprError(f"not a number: {self.raw}") from None

    def set(self, value: object) -> None:
        """Replace the value, keeping the quoting style unless the type demands one."""
        if isinstance(value, Sym):
            self.raw = str(value)
        elif isinstance(value, str):
            self.raw = quote(value) if self.is_string or _needs_quotes(value) else value
        elif isinstance(value, (int, float)):
            self.raw = fmt_num(value)
        else:
            raise TypeError(f"unsupported atom value {value!r}")

    def to_str(self) -> str:
        return self.pre + self.raw

    def __repr__(self) -> str:
        return f"Atom({self.raw})"


def _needs_quotes(text: str) -> bool:
    return text == "" or re.search(r'[\s()"\\]', text) is not None


Node = Union[Atom, "SList"]


class SList:
    """A parenthesised list. ``pre`` is the whitespace before '(' and ``post`` the
    whitespace before ')'."""

    __slots__ = ("items", "pre", "post")

    def __init__(self, items: list[Node] | None = None, pre: str = "", post: str = "") -> None:
        self.items: list[Node] = items if items is not None else []
        self.pre = pre
        self.post = post

    # --- reading ---------------------------------------------------------------

    @property
    def head(self) -> str | None:
        if self.items and isinstance(self.items[0], Atom):
            return self.items[0].value
        return None

    def lists(self, name: str | None = None) -> Iterator[SList]:
        for item in self.items:
            if isinstance(item, SList) and (name is None or item.head == name):
                yield item

    def find(self, name: str) -> SList | None:
        return next(self.lists(name), None)

    def find_path(self, *names: str) -> SList | None:
        node: SList | None = self
        for name in names:
            node = node.find(name) if node else None
        return node

    def walk(self, name: str | None = None) -> Iterator[SList]:
        """Depth-first iteration over this list and all nested lists."""
        stack: list[SList] = [self]
        while stack:
            node = stack.pop()
            if name is None or node.head == name:
                yield node
            stack.extend(reversed([i for i in node.items if isinstance(i, SList)]))

    def atoms(self) -> list[Atom]:
        """The atoms after the head."""
        return [i for i in self.items[1:] if isinstance(i, Atom)]

    def values(self) -> list[str]:
        return [a.value for a in self.atoms()]

    def value(self, index: int = 0, default: str | None = None) -> str | None:
        atoms = self.atoms()
        return atoms[index].value if index < len(atoms) else default

    def get(self, name: str, default: str | None = None) -> str | None:
        """First value of the child list ``name``: get('uuid') for (uuid "...")."""
        child = self.find(name)
        return child.value(0, default) if child else default

    def get_num(self, name: str, default: float | None = None) -> float | None:
        v = self.get(name)
        return float(v) if v is not None else default

    def nums(self) -> list[float]:
        return [a.number() for a in self.atoms()]

    def has_flag(self, flag: str) -> bool:
        """True for a bare symbol (hide) or a (hide yes) child."""
        for item in self.items[1:]:
            if isinstance(item, Atom) and item.raw == flag:
                return True
            if isinstance(item, SList) and item.head == flag:
                return item.value(0, "yes") != "no"
        return False

    # --- editing ---------------------------------------------------------------

    def _is_multiline(self) -> bool:
        return any("\n" in i.pre for i in self.items[1:]) or "\n" in self.post

    def _child_indent(self) -> str:
        for item in reversed(self.items[1:]):
            if "\n" in item.pre:
                return item.pre[item.pre.rindex("\n") + 1:]
        if "\n" in self.post:
            return self.post[self.post.rindex("\n") + 1:] + "\t"
        return "\t"

    def _place(self, node: Node) -> None:
        if isinstance(node, SList) and self._is_multiline():
            indent = self._child_indent()
            node.pre = "\n" + indent
            _shift(node, indent)
        else:
            node.pre = " "

    def append(self, node: Node) -> Node:
        self._place(node)
        self.items.append(node)
        return node

    def insert(self, index: int, node: Node) -> Node:
        self._place(node)
        self.items.insert(index, node)
        return node

    def insert_after(self, ref: Node, node: Node) -> Node:
        return self.insert(self.items.index(ref) + 1, node)

    def remove(self, node: Node) -> None:
        self.items.remove(node)

    def set(self, name: str, *values: object) -> SList:
        """Set (name v1 v2 ...): update the atoms of an existing child, or append one."""
        child = self.find(name)
        if child is None:
            return self.append(build([Sym(name), *values]))  # type: ignore[return-value]
        atoms = child.atoms()
        for i, v in enumerate(values):
            if i < len(atoms):
                atoms[i].set(v)
            else:
                child.items.append(_atom(v, " "))
        for extra in atoms[len(values):]:
            child.items.remove(extra)
        return child

    def to_str(self) -> str:
        return self.pre + "(" + "".join(i.to_str() for i in self.items) + self.post + ")"

    def __str__(self) -> str:
        return self.to_str()

    def __repr__(self) -> str:
        text = self.to_str().strip()
        return f"SList({text[:60]}{'…' if len(text) > 60 else ''})"


def _shift(node: SList, indent: str) -> None:
    """Shift a freshly built node (formatted at depth 0) so it sits under ``indent``."""
    for item in node.items:
        if "\n" in item.pre:
            item.pre = "\n" + indent + item.pre[item.pre.rindex("\n") + 1:]
        if isinstance(item, SList):
            _shift(item, indent)
    if "\n" in node.post:
        node.post = "\n" + indent + node.post[node.post.rindex("\n") + 1:]


class Document:
    """A whole file: top-level nodes plus trailing whitespace."""

    __slots__ = ("nodes", "trailing")

    def __init__(self, nodes: list[Node], trailing: str) -> None:
        self.nodes = nodes
        self.trailing = trailing

    @property
    def root(self) -> SList:
        for n in self.nodes:
            if isinstance(n, SList):
                return n
        raise SexprError("document has no list")

    def to_str(self) -> str:
        return "".join(n.to_str() for n in self.nodes) + self.trailing

    def __str__(self) -> str:
        return self.to_str()


def parse(text: str) -> Document:
    stack: list[SList] = []
    top: list[Node] = []
    pre = ""
    pos = 0
    match = _TOKEN.match
    while pos < len(text):
        m = match(text, pos)
        if m is None:
            raise SexprError(f"unexpected character at offset {pos}: {text[pos:pos + 20]!r}")
        pos = m.end()
        kind = m.lastgroup
        tok = m.group()
        if kind == "ws":
            pre += tok
            continue
        if kind == "open":
            node = SList(pre=pre)
            (stack[-1].items if stack else top).append(node)
            stack.append(node)
        elif kind == "close":
            if not stack:
                if any(isinstance(n, SList) for n in top):
                    # Like KiCad: the file is the first complete root list. Stray text
                    # after it (seen in a shipped demo footprint) is kept verbatim.
                    return Document(top, pre + text[pos - 1:])
                raise SexprError(f"unbalanced ')' at offset {pos - 1}")
            stack.pop().post = pre
        else:
            atom = Atom(tok, pre)
            (stack[-1].items if stack else top).append(atom)
        pre = ""
    if stack:
        raise SexprError(f"unclosed '(' ({len(stack)} open at end of file)")
    return Document(top, pre)


def parse_one(text: str) -> SList:
    doc = parse(text)
    lists = [n for n in doc.nodes if isinstance(n, SList)]
    if len(lists) != 1:
        raise SexprError("expected exactly one list")
    node = lists[0]
    node.pre = ""
    return node


def copy(node: SList) -> SList:
    """A deep copy re-indented to depth 0, ready to append anywhere."""
    base = node.post[node.post.rindex("\n") + 1:] if "\n" in node.post else ""
    out = parse_one(node.to_str())

    def dedent(ws: str) -> str:
        if "\n" not in ws:
            return ws
        head, tail = ws[:ws.rindex("\n") + 1], ws[ws.rindex("\n") + 1:]
        return head + (tail[len(base):] if tail.startswith(base) else tail)

    stack = [out]
    while stack:
        n = stack.pop()
        n.post = dedent(n.post)
        for item in n.items:
            item.pre = dedent(item.pre)
            if isinstance(item, SList):
                stack.append(item)
    return out


def _atom(value: object, pre: str) -> Atom:
    a = Atom("", pre)
    if isinstance(value, Sym):
        a.raw = str(value)
    elif isinstance(value, str):
        a.raw = quote(value)
    elif isinstance(value, bool):
        a.raw = "yes" if value else "no"
    elif isinstance(value, (int, float)):
        a.raw = fmt_num(value)
    else:
        raise TypeError(f"unsupported atom value {value!r}")
    return a


def build(spec: list, _depth: int = 0) -> SList:
    """Build a node from nested Python lists, KiCad-formatted.

    The first element is the head (a str becomes a bare symbol). Strings after it are
    quoted, Sym values are bare, numbers use :func:`fmt_num`, bools become yes/no and
    nested lists become child lists. Lists with only atoms stay on one line; lists
    with child lists put each child on its own tab-indented line.

        build(["at", 10.5, 20, 0])            -> (at 10.5 20 0)
        build(["property", "Reference", "R1", ["at", 0, 0, 0]])
    """
    if not spec:
        raise ValueError("empty spec")
    node = SList()
    head = spec[0]
    node.items.append(_atom(Sym(head) if isinstance(head, str) else head, ""))
    multiline = any(isinstance(x, (list, SList)) for x in spec[1:])
    indent = "\t" * (_depth + 1)
    for x in spec[1:]:
        if isinstance(x, SList):
            child = x
            child.pre = "\n" + indent if multiline else " "
            if multiline:
                _shift(child, indent)
            node.items.append(child)
        elif isinstance(x, list):
            child = build(x, _depth + 1)
            child.pre = "\n" + indent if multiline else " "
            node.items.append(child)
        else:
            node.items.append(_atom(x, " "))
    if multiline:
        node.post = "\n" + "\t" * _depth
    return node
