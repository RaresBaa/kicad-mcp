"""Reference designs: download a KiCad project archive (or a GitHub repository) into
~/.cache/kicad-mcp/refs/<hash>/ so the read tools and screenshot can open it."""

from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import tarfile
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

from .. import errors
from .datasheet import download

MAX_ARCHIVE = 300 * 1024 * 1024
MAX_UNPACKED = 1024 * 1024 * 1024
MAX_FILES = 20_000
KICAD_SUFFIXES = (".kicad_pro", ".pro")


def refs_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    d = Path(base) / "kicad-mcp" / "refs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def archive_url(url: str) -> tuple[str, str]:
    """(download URL, sub-folder to keep) for a repository or archive URL.
    GitHub repo/tree URLs become codeload zips; others are used as given."""
    m = re.match(r"https?://github\.com/([^/]+)/([^/#?]+?)(?:\.git)?"
                 r"(?:/tree/([^/]+)(?:/(.*))?)?/?$", url)
    if m:
        owner, repo, ref, sub = m.groups()
        return f"https://codeload.github.com/{owner}/{repo}/zip/{ref or 'HEAD'}", sub or ""
    m = re.match(r"https?://gitlab\.com/(.+?)/-/tree/([^/]+)(?:/(.*))?/?$", url)
    if m:
        path, ref, sub = m.groups()
        name = path.rsplit("/", 1)[-1]
        return f"https://gitlab.com/{path}/-/archive/{ref}/{name}-{ref}.zip", sub or ""
    return url, ""


def _safe(name: str) -> PurePosixPath | None:
    p = PurePosixPath(name.replace("\\", "/"))
    if p.is_absolute() or ".." in p.parts or not p.parts:
        return None
    return p


def extract(data: bytes, dest: Path) -> int:
    """Unpack zip/tar bytes into dest, refusing absolute paths, '..', links and bombs."""
    total = count = 0

    def write(name: str, size: int, read) -> None:
        nonlocal total, count
        rel = _safe(name)
        if rel is None:
            return
        total += size
        count += 1
        if total > MAX_UNPACKED or count > MAX_FILES:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "archive too large to unpack")
        out = dest.joinpath(*rel.parts)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(read())

    if data[:4] == b"PK\x03\x04":
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for info in z.infolist():
                is_link = (info.external_attr >> 16) & 0o170000 == 0o120000
                if not info.is_dir() and not is_link:
                    write(info.filename, info.file_size, lambda i=info: z.read(i))
    else:
        try:
            tf = tarfile.open(fileobj=io.BytesIO(data), mode="r:*")
        except tarfile.TarError:
            raise errors.KicadError(errors.PARSE_FAILED, "not a zip or tar archive",
                                    hint="pass a .zip/.tar.gz or a GitHub repository URL") from None
        with tf:
            for m in tf.getmembers():
                if m.isfile():
                    write(m.name, m.size, lambda m=m: tf.extractfile(m).read())
    return count


def _strip_single_root(dest: Path) -> Path:
    """GitHub zips wrap everything in repo-<ref>/: return that folder."""
    entries = [p for p in dest.iterdir()]
    return entries[0] if len(entries) == 1 and entries[0].is_dir() else dest


def fetch(url: str, offline: bool) -> dict[str, Any]:
    dl_url, sub = archive_url(url)
    key = hashlib.sha256(url.encode()).hexdigest()[:16]
    dest = refs_dir() / key
    if not (dest / ".complete").exists():
        data, _ = download(dl_url, offline, MAX_ARCHIVE)
        if dest.exists():
            shutil.rmtree(dest)
        dest.mkdir(parents=True)
        try:
            extract(data, dest / "src")
        except Exception:
            shutil.rmtree(dest, ignore_errors=True)
            raise
        (dest / ".complete").write_text(url)
    root = _strip_single_root(dest / "src")
    if sub:
        root = root / sub
        if not root.is_dir():
            raise errors.KicadError(errors.NOT_FOUND, f"{sub} is not in the archive")
    return describe(root, url)


def describe(root: Path, url: str) -> dict[str, Any]:
    projects, loose, pdfs = [], [], []
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        if p.suffix == ".kicad_pro" or (p.suffix == ".pro" and p.with_suffix(".sch").exists()):
            projects.append({"project": str(p),
                             "schematic": p.with_suffix(".kicad_sch").exists()
                             or p.with_suffix(".sch").exists(),
                             "board": p.with_suffix(".kicad_pcb").exists(),
                             "kicad5": p.suffix == ".pro"})
        elif p.suffix in (".kicad_sch", ".kicad_pcb") and not p.with_suffix(".kicad_pro").exists():
            loose.append(str(p))
        elif p.suffix.lower() == ".pdf":
            pdfs.append(str(p))
    out: dict[str, Any] = {"source": url, "root": str(root), "projects": projects,
                           "pdfs": pdfs[:30]}
    if loose:
        out["loose_files"] = loose[:30]
    if not projects and not loose:
        out["warning"] = "no KiCad project found in the archive"
    if any(p["kicad5"] for p in projects):
        out["note"] = "KiCad 5 projects (.pro/.sch): kicad-cli reads them; the file readers " \
                      "expect KiCad 6+ files"
    return out
