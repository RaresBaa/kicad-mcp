"""Symbol and footprint search over all libraries in the lib tables.

The stock libraries are ~400 MB, so the index is built with a fast regex scan (not
the full parser) and cached per library in ~/.cache/kicad-mcp, keyed by mtime.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from .. import paths

INDEX_VERSION = 1

# Top-level symbols: one tab (KiCad 8+) or two spaces (KiCad 6/7) of indentation;
# unit sub-symbols are indented deeper.
_TOP_SYMBOL = re.compile(r'^(?:\t| {2})\(symbol "((?:[^"\\]|\\.)*)"', re.M)
_PROP = re.compile(r'\(property "(Description|ki_keywords|Footprint|ki_description)" "((?:[^"\\]|\\.)*)"')
_EXTENDS = re.compile(r'\(extends "((?:[^"\\]|\\.)*)"\)')
_POWER = re.compile(r"\(power[\s)]")
_PIN = re.compile(r"\(pin \w+ \w+")
_DESCR = re.compile(r'\(descr "((?:[^"\\]|\\.)*)"')
_TAGS = re.compile(r'\(tags "((?:[^"\\]|\\.)*)"')
_PAD = re.compile(r'\(pad "([^"]*)"')


def _cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    d = Path(base) / "kicad-mcp" / "libindex"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _cache_file(kind: str, lib_path: str) -> Path:
    import hashlib
    h = hashlib.sha1(lib_path.encode()).hexdigest()[:16]
    return _cache_dir() / f"{kind}-{h}.json"


def _stamp(path: Path) -> float:
    try:
        st = path.stat()
        return st.st_mtime + st.st_size if path.is_file() else st.st_mtime
    except OSError:
        return -1


def _cached(kind: str, lib_path: Path, build) -> list[dict[str, Any]]:
    cache = _cache_file(kind, str(lib_path))
    stamp = _stamp(lib_path)
    try:
        data = json.loads(cache.read_text())
        if data.get("v") == INDEX_VERSION and data.get("stamp") == stamp:
            return data["items"]
    except (OSError, json.JSONDecodeError):
        pass
    items = build(lib_path)
    try:
        cache.write_text(json.dumps({"v": INDEX_VERSION, "stamp": stamp, "items": items}))
    except OSError:
        pass
    return items


def _unescape(s: str) -> str:
    return s.replace('\\"', '"').replace("\\\\", "\\")


def index_symbol_lib(path: Path) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    starts = list(_TOP_SYMBOL.finditer(text))
    items = []
    for i, m in enumerate(starts):
        block = text[m.end(): starts[i + 1].start() if i + 1 < len(starts) else len(text)]
        props = {k: _unescape(v) for k, v in _PROP.findall(block)}
        ext = _EXTENDS.search(block[:400])
        items.append({
            "name": _unescape(m.group(1)),
            "description": props.get("Description") or props.get("ki_description", ""),
            "keywords": props.get("ki_keywords", ""),
            "footprint": props.get("Footprint", ""),
            "pins": len(_PIN.findall(block)),
            **({"extends": _unescape(ext.group(1))} if ext else {}),
            **({"power": True} if _POWER.search(block[:600]) else {}),
        })
    return items


def index_fp_lib(path: Path) -> list[dict[str, Any]]:
    items = []
    try:
        files = sorted(path.glob("*.kicad_mod"))
    except OSError:
        return []
    for f in files:
        try:
            with f.open(encoding="utf-8", errors="replace") as fh:
                head = fh.read(4096)
        except OSError:
            continue
        d, t = _DESCR.search(head), _TAGS.search(head)
        items.append({"name": f.stem, "description": _unescape(d.group(1)) if d else "",
                      "tags": _unescape(t.group(1)) if t else ""})
    return items


def _score(query_words: list[str], name: str, lib: str, *texts: str) -> int:
    name_l, lib_l = name.lower(), lib.lower()
    hay = " ".join(texts).lower()
    score = 0
    for w in query_words:
        if w == name_l:
            score += 50
        elif w in name_l:
            score += 20
        elif w in lib_l:
            score += 8
        elif w in hay:
            score += 5
        else:
            return 0
    return score - len(name) // 8


def search_symbols(query: str, project_dir: Path | None, limit: int = 30) -> list[dict[str, Any]]:
    words = query.lower().split()
    if not words:
        return []
    hits = []
    for lib in paths.lib_tables("sym", project_dir):
        if lib.disabled or not lib.path.endswith(".kicad_sym"):
            continue
        for item in _cached("sym", Path(lib.path), index_symbol_lib):
            s = _score(words, item["name"], lib.name, item["description"], item["keywords"])
            if s > 0:
                hits.append((s, {"lib_id": f"{lib.name}:{item['name']}", **item}))
    hits.sort(key=lambda h: -h[0])
    return [h[1] for h in hits[:limit]]


def search_footprints(query: str, project_dir: Path | None, limit: int = 30) -> list[dict[str, Any]]:
    words = query.lower().split()
    if not words:
        return []
    hits = []
    for lib in paths.lib_tables("fp", project_dir):
        if lib.disabled or not Path(lib.path).is_dir():
            continue
        for item in _cached("fp", Path(lib.path), index_fp_lib):
            s = _score(words, item["name"], lib.name, item["description"], item["tags"])
            if s > 0:
                hits.append((s, {"lib_id": f"{lib.name}:{item['name']}", **item}))
    hits.sort(key=lambda h: -h[0])
    return [h[1] for h in hits[:limit]]
