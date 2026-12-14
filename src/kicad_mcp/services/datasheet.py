"""Datasheets: resolve a Datasheet field, fetch or extract the PDF, cache it, index
its sections, return page text or page images, and open it in the user's viewer.

PDFs are cached in ~/.cache/kicad-mcp/datasheets as <id>.pdf, with <id>.json (meta)
and <id>.txt (page texts separated by form feeds). The id is a hash of the content.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.parse
import urllib.request
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from .. import errors, paths
from ..backends import sexpr

MAX_DOWNLOAD = 100 * 1024 * 1024
# Many manufacturer sites refuse non-browser user agents.
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0"
NO_DATASHEET = {"", "~", "undefined", "none", "n/a", "na", "-", "tbd"}


def cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    d = Path(base) / "kicad-mcp" / "datasheets"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _tool(name: str) -> str:
    exe = shutil.which(name)
    if not exe:
        raise errors.KicadError(errors.CLI_MISSING, f"{name} not found",
                                hint="install poppler-utils (the Nix package adds it to PATH)")
    return exe


# --- what a Datasheet field points at ----------------------------------------------

def classify(value: str | None, base_dir: Path | None = None) -> tuple[str, str]:
    """('none'|'embed'|'url'|'file', target) for a Datasheet field value."""
    v = (value or "").strip()
    if v.lower() in NO_DATASHEET:
        return "none", ""
    if v.startswith("kicad-embed://"):
        return "embed", urllib.parse.unquote(v[len("kicad-embed://"):])
    if re.match(r"(?i)https?://", v):
        return "url", v
    if v.startswith("file://"):
        return "file", urllib.parse.unquote(v[7:])
    if v.startswith("\\\\"):
        raise errors.KicadError(errors.NOT_FOUND, f"datasheet is on a Windows share: {v}",
                                hint="find the PDF online and pass url")
    if re.match(r"(?i)^(www\.)?[a-z0-9-]+(\.[a-z0-9-]+)+/", v):
        return "url", "https://" + v
    p = Path(paths.expand(v, paths.path_vars(base_dir))).expanduser()
    if not p.is_absolute() and base_dir is not None:
        p = base_dir / p
    return "file", str(p)


# --- embedded files (KiCad 10 stores them base64 + zstd inside the design) -----------

def embedded_files(node: sexpr.SList) -> dict[str, sexpr.SList]:
    out: dict[str, sexpr.SList] = {}
    for n in node.walk():
        if isinstance(n, sexpr.SList) and n.head == "embedded_files":
            for f in n.lists("file"):
                out.setdefault(f.get("name") or "", f)
    return out


def decode_embedded(file_node: sexpr.SList) -> bytes:
    import zstandard
    data = file_node.find("data")
    if data is None:
        raise errors.KicadError(errors.PARSE_FAILED, "embedded file has no data")
    b64 = "".join(a.raw for a in data.atoms()).replace("|", "")
    raw = base64.b64decode(b64)
    if raw[:4] == b"\x28\xb5\x2f\xfd":
        raw = zstandard.ZstdDecompressor().decompress(raw, max_output_size=MAX_DOWNLOAD * 4)
    return raw


def embedded_datasheets(node: sexpr.SList) -> list[str]:
    return [name for name, f in embedded_files(node).items()
            if f.get("type") == "datasheet" or name.lower().endswith(".pdf")]


# --- fetching ----------------------------------------------------------------------

class _Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for k, v in attrs:
            if k in ("href", "src", "data") and v:
                self.links.append(v)


def pdf_links(html: str, base_url: str) -> list[str]:
    parser = _Links()
    try:
        parser.feed(html)
    except Exception:  # malformed HTML: keep what was found
        pass
    seen: list[str] = []
    for link in parser.links:
        if ".pdf" in link.lower() or "datasheet" in link.lower():
            full = urllib.parse.urljoin(base_url, link)
            if full.startswith("http") and full not in seen:
                seen.append(full)
    return seen[:15]


def download(url: str, offline: bool, limit: int = MAX_DOWNLOAD) -> tuple[bytes, str]:
    """(content, final url)."""
    if offline:
        raise errors.KicadError(errors.INVALID_ARGUMENT, "downloads are disabled (offline)",
                                hint="unset KICAD_MCP_OFFLINE, or download the PDF and pass path")
    if not re.match(r"(?i)https?://", url):
        raise errors.KicadError(errors.INVALID_ARGUMENT, f"only http(s) URLs: {url}")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = resp.read(limit + 1)
            final = resp.geturl()
    except Exception as e:
        raise errors.KicadError(errors.NOT_FOUND, f"download failed: {e}", url=url,
                                hint="some sites block scripts: download it in a browser "
                                     "and pass path") from None
    if len(data) > limit:
        raise errors.KicadError(errors.INVALID_ARGUMENT, f"larger than {limit >> 20} MB", url=url)
    return data, final


# --- the cache ---------------------------------------------------------------------

@dataclass
class Doc:
    id: str
    pdf: Path
    source: str
    pages: int
    title: str | None
    sections: dict[str, list[int]]

    def summary(self) -> dict[str, Any]:
        return {"doc": self.id, "pdf": str(self.pdf), "source": self.source,
                "pages": self.pages, "title": self.title, "sections": self.sections}

    def page_texts(self) -> list[str]:
        return self.pdf.with_suffix(".txt").read_text(encoding="utf-8").split("\f")


def _url_index() -> Path:
    return cache_dir() / "urls.json"


def _remember_url(url: str, doc_id: str) -> None:
    idx = _url_index()
    try:
        data = json.loads(idx.read_text())
    except (OSError, ValueError):
        data = {}
    data[url] = doc_id
    idx.write_text(json.dumps(data, indent=0))


def cached_url(url: str) -> Doc | None:
    try:
        doc_id = json.loads(_url_index().read_text()).get(url)
    except (OSError, ValueError):
        return None
    try:
        return load(doc_id) if doc_id else None
    except errors.KicadError:
        return None


def load(doc_id: str) -> Doc:
    if not re.fullmatch(r"[0-9a-f]{16}", doc_id or ""):
        raise errors.KicadError(errors.INVALID_ARGUMENT, f"not a datasheet id: {doc_id!r}",
                                hint="use the doc id ds_get returned")
    meta = cache_dir() / f"{doc_id}.json"
    if not meta.exists():
        raise errors.KicadError(errors.NOT_FOUND, f"datasheet {doc_id} is not cached",
                                hint="call ds_get again")
    m = json.loads(meta.read_text())
    return Doc(doc_id, cache_dir() / f"{doc_id}.pdf", m["source"], m["pages"], m.get("title"),
               m.get("sections", {}))


def store(data: bytes, source: str) -> Doc:
    """Cache PDF bytes (extracting text and sections once) and return the Doc."""
    if not data.lstrip()[:5].startswith(b"%PDF"):
        head = data[:400_000].decode("utf-8", "replace")
        if "<html" in head.lower() or "<!doctype" in head.lower():
            raise errors.KicadError(
                errors.NOT_FOUND, "the link is a web page, not a PDF", url=source,
                hint="pick the PDF from pdf_links and call ds_get with it",
                pdf_links=pdf_links(head, source))
        raise errors.KicadError(errors.PARSE_FAILED, "not a PDF", source=source)
    doc_id = hashlib.sha256(data).hexdigest()[:16]
    pdf = cache_dir() / f"{doc_id}.pdf"
    if (cache_dir() / f"{doc_id}.json").exists():
        return load(doc_id)
    pdf.write_bytes(data)
    info = pdf_info(pdf)
    texts = extract_text(pdf)
    pdf.with_suffix(".txt").write_text("\f".join(texts), encoding="utf-8")
    meta = {"source": source, "pages": info.get("pages") or len(texts),
            "title": info.get("title"), "sections": index_sections(texts)}
    pdf.with_suffix(".json").write_text(json.dumps(meta, indent=1))
    return load(doc_id)


def pdf_info(pdf: Path, page: int | None = None) -> dict[str, Any]:
    args = [_tool("pdfinfo")]
    if page:
        args += ["-f", str(page), "-l", str(page)]
    proc = subprocess.run([*args, str(pdf)], capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise errors.KicadError(errors.PARSE_FAILED, "pdfinfo could not read the PDF",
                                output=proc.stderr[-300:])
    out: dict[str, Any] = {}
    for line in proc.stdout.splitlines():
        key, _, val = line.partition(":")
        val = val.strip()
        if key == "Pages":
            out["pages"] = int(val)
        elif key == "Title" and val:
            out["title"] = val
        elif re.fullmatch(r"Page(\s+\d+)?\s+size", key) and (
                size := re.match(r"([\d.]+) x ([\d.]+) pts", val)):
            out["size_pt"] = (float(size.group(1)), float(size.group(2)))
    return out


def extract_text(pdf: Path) -> list[str]:
    proc = subprocess.run([_tool("pdftotext"), "-layout", "-enc", "UTF-8", str(pdf), "-"],
                          capture_output=True, timeout=300)
    if proc.returncode != 0:
        raise errors.KicadError(errors.PARSE_FAILED, "pdftotext failed",
                                output=proc.stderr.decode(errors="replace")[-300:])
    pages = proc.stdout.decode("utf-8", "replace").split("\f")
    if pages and not pages[-1].strip():
        pages.pop()
    return pages


# --- sections ----------------------------------------------------------------------

SECTIONS = {
    "pinout": r"pin ?(configuration|description|assignment|functions?|out|list)|pinout"
              r"|terminal (functions|configuration)|(i/o|input/output) signals",
    "block_diagram": r"(simplified |functional )?block diagram",
    "absolute_maximum": r"absolute maximum",
    "recommended_operating": r"recommended operating",
    "electrical_characteristics": r"electrical (characteristics|specifications?)|specifications",
    "typical_performance": r"typical (performance|characteristics|operating (characteristics"
                           r"|conditions))",
    "description": r"theory of operation|(detailed|functional) description|feature description",
    "typical_application": r"typical application|application (circuit|information|schematic"
                           r"|examples?)|applications?$|reference design|typical (circuit"
                           r"|connection)|simplified schematic",
    "layout": r"((pcb|board) )?layout( guidelines?| examples?| recommendations?"
              r"| considerations?)?$",
    "package": r"package (information|outline|dimensions?|drawing)|mechanical (data|drawings?"
               r"|dimensions?|information)|outline dimensions|.*dimensions of (the )?package",
    "land_pattern": r"land pattern|recommended (footprint|pad|land|solder|stencil)|solder (pad"
                    r"|resist|mask)|stencil|pcb footprint|metal and component placement",
    "ordering": r"ordering information|order(ing)? codes?|device information"
                r"|product identification",
    "thermal": r"thermal (information|characteristics|resistance|considerations)",
    "register_map": r"register (map|summary|descriptions?)",
}
_PREFIX = re.compile(r"^(?:\d+(?:\.\d+)*\.?\s+|(?:figure|fig\.|table)\s*[\d.-]+\s*[.:-]?\s*)?",
                     re.I)
_LEADER = re.compile(r"\.{4,}|(?:\. ){4,}")


def index_sections(pages: list[str]) -> dict[str, list[int]]:
    """Pages (1-based) whose heading-like lines name a common datasheet section.
    Table-of-contents pages (many dot leaders) are skipped."""
    found: dict[str, list[int]] = {}
    patterns = {k: re.compile(v, re.I) for k, v in SECTIONS.items()}
    for n, text in enumerate(pages, 1):
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if sum(1 for ln in lines if _LEADER.search(ln)) >= 6:
            continue
        for ln in lines:
            if len(ln) > 90 or _LEADER.search(ln):
                continue
            # Drop numbering first (it may be followed by a wide gap), then keep the
            # first column: layout text puts columns side by side.
            rest = re.split(r"\s{3,}", _PREFIX.sub("", ln, count=1))[0]
            for key, pat in patterns.items():
                if pat.match(rest) and n not in found.setdefault(key, []):
                    found[key].append(n)
    return {k: v[:20] for k, v in found.items() if v}


def search(pages: list[str], query: str, max_pages: int = 15) -> list[dict[str, Any]]:
    q = query.lower().strip()
    words = [w for w in re.split(r"\s+", q) if w]
    hits = []
    for n, text in enumerate(pages, 1):
        low = text.lower()
        count = low.count(q)
        anchor = q
        if not count:
            if not words or not all(w in low for w in words):
                continue
            anchor = words[0]
        snippets, start = [], 0
        while len(snippets) < 3 and (i := low.find(anchor, start)) >= 0:
            a, b = max(0, i - 160), min(len(text), i + len(anchor) + 240)
            snippets.append(re.sub(r"[ \t]{2,}", "  ", text[a:b]).strip())
            start = i + len(anchor)
        hits.append({"page": n, "matches": count or 1, "snippets": snippets})
    hits.sort(key=lambda h: -h["matches"])
    return hits[:max_pages]


# --- page images -------------------------------------------------------------------

def render_page(pdf: Path, page: int, region: list[float] | None = None,
                dpi: int | None = None) -> tuple[bytes, dict[str, Any]]:
    """PNG of one page; region = [x0, y0, x1, y1] as fractions of the page (0–1)."""
    info = pdf_info(pdf, page)
    w_pt, h_pt = info.get("size_pt", (612.0, 792.0))
    fx0, fy0, fx1, fy1 = region or (0.0, 0.0, 1.0, 1.0)
    if not (0 <= fx0 < fx1 <= 1 and 0 <= fy0 < fy1 <= 1):
        raise errors.KicadError(errors.INVALID_ARGUMENT, "region is [x0, y0, x1, y1] in 0–1",
                                hint="e.g. [0, 0.5, 1, 1] for the bottom half")
    if dpi is None:  # about 1300 px across the requested part, for legible small print
        dpi = round(1300 / ((fx1 - fx0) * w_pt / 72))
    dpi = max(40, min(dpi, 600))
    scale = dpi / 72
    args = [_tool("pdftoppm"), "-f", str(page), "-l", str(page), "-r", str(dpi), "-png",
            "-singlefile"]
    if region:
        args += ["-x", str(round(fx0 * w_pt * scale)), "-y", str(round(fy0 * h_pt * scale)),
                 "-W", str(round((fx1 - fx0) * w_pt * scale)),
                 "-H", str(round((fy1 - fy0) * h_pt * scale))]
    with tempfile.TemporaryDirectory(prefix="kicad-mcp-ds-") as tmp:
        root = Path(tmp) / "page"
        proc = subprocess.run([*args, str(pdf), str(root)], capture_output=True, timeout=120)
        png = root.with_suffix(".png")
        if proc.returncode != 0 or not png.exists():
            raise errors.KicadError(errors.CLI_FAILED, "pdftoppm failed",
                                    output=proc.stderr.decode(errors="replace")[-300:])
        data = png.read_bytes()
    return data, {"page": page, "dpi": dpi, "region": [fx0, fy0, fx1, fy1],
                  "page_size_mm": [round(w_pt / 72 * 25.4, 1), round(h_pt / 72 * 25.4, 1)]}


# --- showing things to the user -----------------------------------------------------

VIEWERS = {  # name: (page args, find args)
    "okular": (lambda p: ["-p", str(p)], lambda f: ["--find", f]),
    "evince": (lambda p: ["-i", str(p)], lambda f: [f"--find={f}"]),
    "zathura": (lambda p: ["-P", str(p)], lambda f: ["-f", f]),
    "sioyek": (lambda p: ["--page", str(p)], lambda f: []),
}


def open_for_user(path: Path, page: int | None = None, find: str | None = None) -> dict[str, Any]:
    """Open a file in the user's desktop app (PDFs at a page). Returns what was run."""
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        raise errors.KicadError(errors.INVALID_ARGUMENT, "no graphical session to show it in",
                                hint=f"tell the user the file: {path}")
    if not path.exists():
        raise errors.KicadError(errors.NOT_FOUND, f"{path} does not exist")
    cmd: list[str] | None = None
    page_used = False
    if path.suffix.lower() == ".pdf":
        names = [os.environ["KICAD_MCP_PDF_VIEWER"]] if os.environ.get("KICAD_MCP_PDF_VIEWER") \
            else list(VIEWERS)
        for name in names:
            exe = shutil.which(name)
            if exe:
                page_args, find_args = VIEWERS.get(Path(name).name, (lambda p: [], lambda f: []))
                extra = [*(page_args(page) if page else []), *(find_args(find) if find else [])]
                page_used = bool(page) and bool(page_args(page))
                cmd = [exe, *extra, str(path)]
                break
    if cmd is None:
        opener = shutil.which("xdg-open") or shutil.which("open")
        if not opener:
            raise errors.KicadError(errors.CLI_MISSING, "no viewer or xdg-open found")
        cmd = [opener, str(path)]
    subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    out: dict[str, Any] = {"opened": str(path), "with": Path(cmd[0]).name}
    if page:
        out["page"] = page if page_used else None
        if not page_used:
            out["note"] = f"this viewer was not told the page: ask the user to go to page {page}"
    return out
