"""Lightweight reader for Joern `export.dot` files.

Experimental replacement for the DOT-loading step used by CodeGraphene.
Supports the subset of DOT emitted by the tested Joern export path and
fails explicitly on unsupported syntax.
"""


from __future__ import annotations

import re


class DotParseError(ValueError):
    pass


_WS = re.compile(r"\s*")
_QSTR = re.compile(r'"(?:[^"\\]|\\.)*"', re.S)
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_HEADER = re.compile(r'\s*digraph\s*(?:"(?:[^"\\]|\\.)*"\s*)?\{', re.S)


class RawDotGraph:
    def __init__(self) -> None:
        self._nodes: dict[str, dict] = {}
        # u -> v -> [attrs, ...]  (insertion ordered, mirrors nx adjacency)
        self._adj: dict[str, dict[str, list[dict]]] = {}

    def nodes(self, data: bool = False):
        return list(self._nodes.items()) if data else list(self._nodes)

    def edges(self, data: bool = False):
        out = []
        for u in self._nodes:
            for v, lst in self._adj.get(u, {}).items():
                for a in lst:
                    out.append((u, v, a) if data else (u, v))
        return out

    def number_of_nodes(self) -> int:
        return len(self._nodes)

    def number_of_edges(self) -> int:
        return sum(len(edge_attrs) for d in self._adj.values() for edge_attrs in d.values())


def _loc(text: str, pos: int) -> str:
    return f"line {text.count(chr(10), 0, pos) + 1}: {text[pos:pos + 60]!r}"


def _ws(text: str, pos: int) -> int:
    return _WS.match(text, pos).end()


def _qstr(text: str, pos: int, what: str) -> tuple[str, int]:
    m = _QSTR.match(text, pos)
    if not m:
        raise DotParseError(f"expected quoted {what} at {_loc(text, pos)}")
    return m.group(0), m.end()


def _node_id(token: str) -> str:
    """Remove exactly the validated outer quote pair; never unescape IDs."""
    return token[1:-1]


def _store_attribute(attrs: dict, key: str, value: str) -> None:
    """S1 pilot policy: reject duplicate keys within one attribute list."""
    if key in attrs:
        raise DotParseError(f"duplicate attribute key: {key!r}")
    attrs[key] = value


def _attr_list(text: str, pos: int) -> tuple[dict, int]:
    attrs: dict = {}
    pos += 1  # '['
    while True:
        pos = _ws(text, pos)
        if pos >= len(text):
            raise DotParseError("unterminated attribute list")
        if text[pos] == "]":
            return attrs, pos + 1
        m = _IDENT.match(text, pos)
        if not m:
            raise DotParseError(f"bad attribute key at {_loc(text, pos)}")
        key = m.group(0)
        pos = _ws(text, m.end())
        if not text.startswith("=", pos):
            raise DotParseError(f"attribute without value at {_loc(text, pos)}")
        pos = _ws(text, pos + 1)
        value, pos = _qstr(text, pos, f"value of {key}")
        _store_attribute(attrs, key, value)
        pos = _ws(text, pos)
        if pos < len(text) and text[pos] in ",;":
            pos += 1


def _reject_literal_cr(data: bytes | str) -> None:
    """S3 isolated candidate policy only; run before normalization/projection."""
    if (b"\r" if isinstance(data, bytes) else "\r") in data:
        raise DotParseError("S3_LITERAL_CR_POLICY_EXCLUDED")


def scan_dot_text(text: str) -> RawDotGraph:
    _reject_literal_cr(text)
    g = RawDotGraph()
    declared: dict[str, dict] = {}
    edges: list[tuple[str, str, dict]] = []
    m = _HEADER.match(text)
    if not m:
        raise DotParseError("missing `digraph {` header")
    pos = m.end()
    while True:
        pos = _ws(text, pos)
        if pos >= len(text):
            raise DotParseError("unterminated graph body")
        if text[pos] == "}":
            if text[pos + 1:].strip():
                raise DotParseError(f"content after graph at {_loc(text, pos + 1)}")
            break
        tok, pos = _qstr(text, pos, "node id")
        src = _node_id(tok)
        pos = _ws(text, pos)
        if text.startswith("->", pos):
            tok, pos = _qstr(text, _ws(text, pos + 2), "edge target")
            dst = _node_id(tok)
            pos = _ws(text, pos)
            if text.startswith("->", pos):
                raise DotParseError(f"edge chains unsupported at {_loc(text, pos)}")
            attrs: dict = {}
            if text.startswith("[", pos):
                attrs, pos = _attr_list(text, pos)
            edges.append((src, dst, attrs))
        else:
            attrs = {}
            if text.startswith("[", pos):
                attrs, pos = _attr_list(text, pos)
            declared.setdefault(src, {}).update(attrs)
        pos = _ws(text, pos)
        if text.startswith(";", pos):
            pos += 1
    g._nodes = declared
    for u, v, a in edges:
        for n in (u, v):
            if n not in g._nodes:
                g._nodes[n] = {}
        g._adj.setdefault(u, {}).setdefault(v, []).append(a)
    return g


def scan_dot_file(path: str) -> RawDotGraph:
    with open(path, "rb") as fh:
        data = fh.read()
    _reject_literal_cr(data)
    return scan_dot_text(data.decode("utf-8", errors="strict"))
