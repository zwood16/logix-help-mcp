"""Adapter for Oxygen WebHelp output (Logix Designer v37+)."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path

from ..extract import parse_html
from .base import RawPage, TocNode, parallel_map_pages

CONTENT_DIRS = ("help", "publications", "common-content")
NAVLINKS_DIR = Path("oxygen-webhelp") / "app" / "nav-links" / "json"
_TAG = re.compile(r"<[^>]+>")


def is_oxygen_root(root: Path) -> bool:
    """Tell whether a help root is in the Oxygen WebHelp format.

    Args:
        root: Help root folder.

    Returns:
        True if the folder has an `oxygen-webhelp` directory.
    """
    return (root / "oxygen-webhelp").is_dir()


def _strip_html(s: str) -> str:
    """Remove tags and collapse whitespace."""
    return re.sub(r"\s+", " ", _TAG.sub("", s or "")).strip()


def _load_js_object(path: Path) -> dict:
    """Parse `define({...});` or `oxy_webhelp_navlinks = {...};` files.

    Args:
        path: JavaScript file to read.

    Returns:
        The JSON object between the first `{` and the last `}`.

    Raises:
        ValueError: If the file contains no JSON object.
    """
    text = path.read_text(encoding="utf-8", errors="replace")
    i = text.find("{")
    j = text.rfind("}")
    if i < 0 or j < i:
        raise ValueError(f"no JSON object in {path}")
    return json.loads(text[i : j + 1])


def _parse_one(root: str, rel: str) -> RawPage | None:
    """Read and parse one Oxygen page; on failure return a placeholder page.

    Args:
        root: Help root folder.
        rel: Help-root-relative path of the page.

    Returns:
        The parsed page, or a `[parse error]` placeholder page if parsing raised.
    """
    try:
        with open(os.path.join(root, rel), "rb") as f:
            html = f.read().decode("utf-8", errors="replace")
        return parse_html(html, rel)
    except Exception as e:  # keep the build going; report via empty page
        return RawPage(
            path=rel, title=f"[parse error] {rel}", markdown=f"parse error: {e}"
        )


class OxygenSource:
    """`HelpSource` for Oxygen WebHelp output (Logix Designer v37+).

    Attributes:
        root: Help root folder.
        version: Version label of the help.
        workers: Number of parser processes.
        progress: Optional callback called with (done, total) while parsing.
    """

    def __init__(
        self,
        root: Path,
        version: str,
        workers: int | None = None,
        progress: Callable[[int, int], None] | None = None,
    ) -> None:
        """Create a source for one Oxygen help folder.

        Args:
            root: Help root folder.
            version: Version label of the help.
            workers: Number of parser processes. Defaults to the CPU count,
                capped at 8.
            progress: Optional callback called with (done, total) while parsing.
        """
        self.root = Path(root)
        self.version = version
        self.workers = workers if workers is not None else min(8, os.cpu_count() or 1)
        self.progress = progress
        self._files: list[str] | None = None
        self._max_mtime = 0

    # ---------- scan / fingerprint ----------
    def _scan(self) -> None:
        """List the `.html` files under the content dirs (once); record newest mtime."""
        if self._files is not None:
            return
        files: list[str] = []
        mx = 0

        def walk(d: str, rel: str) -> None:
            nonlocal mx
            with os.scandir(d) as it:
                for e in it:
                    if e.is_dir(follow_symlinks=False):
                        walk(e.path, f"{rel}/{e.name}")
                    elif e.name.endswith(".html"):
                        files.append(f"{rel}/{e.name}")
                        mx = max(mx, e.stat().st_mtime_ns)

        for d in CONTENT_DIRS:
            p = self.root / d
            if p.is_dir():
                walk(str(p), d)
        files.sort()
        self._files, self._max_mtime = files, mx

    def fingerprint(self) -> str:
        """Return a string that changes when the help content changes.

        Combines the HTML file count, the newest HTML mtime, the size and mtime
        of `context-help-map.xml`, `rs5000.csv` and `index.xml`, and the count
        and newest mtime of the nav-links JSON files.

        Returns:
            The source fingerprint used for cache invalidation.
        """
        self._scan()
        parts = [f"oxygen:{len(self._files)}:{self._max_mtime}"]
        for name in ("context-help-map.xml", "rs5000.csv", "index.xml"):
            try:
                stt = os.stat(self.root / name)
                parts.append(f"{stt.st_size}.{stt.st_mtime_ns}")
            except OSError:
                parts.append("missing")
        n, mx = 0, 0
        try:
            with os.scandir(self.root / NAVLINKS_DIR) as it:
                for e in it:
                    if e.is_file():
                        n += 1
                        mx = max(mx, e.stat().st_mtime_ns)
        except OSError:
            pass
        parts.append(f"nav{n}.{mx}")
        return ":".join(parts)

    def content_signature(self) -> tuple:
        """Return a cheap identity of the help content, to spot identical versions.

        Returns:
            A tuple of the format name, HTML file count, the sizes of
            `context-help-map.xml`, `rs5000.csv` and `index.xml` (-1 when
            missing) and the SHA-1 of `rs5000.csv` (empty string when missing).
        """
        self._scan()
        sizes = []
        for name in ("context-help-map.xml", "rs5000.csv", "index.xml"):
            try:
                sizes.append((self.root / name).stat().st_size)
            except OSError:
                sizes.append(-1)
        try:
            digest = hashlib.sha1((self.root / "rs5000.csv").read_bytes()).hexdigest()
        except OSError:
            digest = ""
        return ("oxygen", len(self._files), tuple(sizes), digest)

    def page_count(self) -> int:
        """Count the HTML page files.

        Returns:
            The number of `.html` files under the content directories.
        """
        self._scan()
        return len(self._files)

    # ---------- pages ----------
    def iter_pages(self) -> Iterator[RawPage]:
        """Parse every page.

        Yields:
            One `RawPage` per HTML file, in sorted file order.
        """
        self._scan()
        fn = partial(_parse_one, str(self.root))
        yield from parallel_map_pages(fn, self._files, self.workers, self.progress)

    # ---------- TOC ----------
    def toc(self) -> list[TocNode]:
        """Load the table of contents from the nav-links JSON files.

        Returns:
            A flat list of `TocNode`, parents before their children; empty if
            `nav-links.js` is missing. Nodes with a duplicate or missing ID are
            skipped.
        """
        d = self.root / NAVLINKS_DIR
        root_file = d / "nav-links.js"
        if not root_file.exists():
            return []
        nodes: list[TocNode] = []
        seen: set[str] = set()

        def children_of(topic: dict) -> list[dict] | None:
            inline = topic.get("topics")
            if inline:
                return inline
            # menu.hasChildren is unreliable (false for some nodes that do have a
            # child file), so always look for <tocID>.js
            f = d / f"{topic.get('tocID')}.js"
            if topic.get("tocID") and f.exists():
                try:
                    data = _load_js_object(f)
                except ValueError, OSError:
                    return None
                for v in data.values():
                    if isinstance(v, dict) and "topics" in v:
                        return v["topics"]
            return None

        def add(topics: list[dict], parent: str | None) -> None:
            for i, t in enumerate(topics):
                nid = t.get("tocID") or t.get("attributes", {}).get("data-id") or ""
                if not nid or nid in seen:
                    continue
                seen.add(nid)
                href = (t.get("href") or "").replace("\\", "/")
                href = href.split("#", 1)[0]
                nodes.append(
                    TocNode(nid, parent, _strip_html(t.get("title", "")), href, i)
                )
                kids = children_of(t)
                if kids:
                    add(kids, nid)

        root = _load_js_object(root_file)
        add(root.get("topics", []), None)
        return nodes

    def toc_title(self) -> str:
        """Read the title of the TOC root.

        Returns:
            The title from `nav-links.js`, or an empty string if it cannot be read.
        """
        try:
            return _strip_html(
                _load_js_object(self.root / NAVLINKS_DIR / "nav-links.js").get(
                    "title", ""
                )
            )
        except OSError, ValueError:
            return ""

    # ---------- help ids ----------
    def help_ids(self) -> list[tuple[str, str]]:
        """Load context-help IDs from `context-help-map.xml` and `rs5000.csv`.

        Returns:
            (help_id, path) pairs, XML entries first; a malformed XML file
            yields the entries read before the error.
        """
        out: list[tuple[str, str]] = []
        f = self.root / "context-help-map.xml"
        if f.exists():
            try:
                for _, el in ET.iterparse(f):
                    if el.tag == "appContext":
                        hid = (el.get("helpID") or "").strip()
                        p = (
                            (el.get("path") or "")
                            .replace("\\", "/")
                            .split("#", 1)[0]
                            .strip()
                        )
                        if hid and p:
                            out.append((hid, p))
                        el.clear()
            except ET.ParseError:
                pass
        f = self.root / "rs5000.csv"
        if f.exists():
            with open(f, newline="", encoding="utf-8", errors="replace") as fh:
                for row in csv.reader(fh):
                    if len(row) >= 2 and row[0].strip() and row[1].strip():
                        out.append(
                            (
                                row[0].strip(),
                                row[1].strip().replace("\\", "/").split("#", 1)[0],
                            )
                        )
        return out

    def csv_toc_paths(self) -> dict[str, list[str]]:
        """Derive fallback breadcrumbs from the third column of `rs5000.csv`.

        The page itself and a leading `contents-ditamap` segment are dropped
        and the remaining segments are title-cased.

        Returns:
            Mapping of path to a fallback breadcrumb (list of titles,
            ancestors only).
        """
        out: dict[str, list[str]] = {}
        f = self.root / "rs5000.csv"
        if not f.exists():
            return out
        with open(f, newline="", encoding="utf-8", errors="replace") as fh:
            for row in csv.reader(fh):
                if len(row) >= 3 and row[1].strip() and row[2].strip():
                    segs = [
                        s for s in row[2].strip().replace("\\", "/").split("/") if s
                    ]
                    segs = segs[:-1]  # drop the page itself
                    if segs and segs[0] == "contents-ditamap":
                        segs = segs[1:]
                    out[row[1].strip().split("#", 1)[0]] = [
                        s.replace("-", " ").replace("_", " ").strip().title()
                        for s in segs
                    ]
        return out

    # ---------- keyword index ----------
    def keywords(self) -> dict[str, list[str]]:
        """Load the keyword index from `index.xml`.

        Nested terms are joined with spaces.

        Returns:
            Mapping of path to its unique keyword terms; empty if the file is
            missing or malformed.
        """
        out: dict[str, list[str]] = {}
        f = self.root / "index.xml"
        if not f.exists():
            return out
        try:
            tree = ET.parse(f)
        except ET.ParseError:
            return out

        def local(tag: str) -> str:
            return tag.rsplit("}", 1)[-1]

        def walk(el: ET.Element, names: list[str]) -> None:
            for ch in el:
                t = local(ch.tag)
                if t == "term":
                    walk(ch, names + [ch.get("name") or ""])
                elif t == "target" and ch.text and names:
                    p = ch.text.strip().replace("\\", "/").split("#", 1)[0]
                    term = " ".join(n for n in names if n)
                    lst = out.setdefault(p, [])
                    if term not in lst:
                        lst.append(term)

        walk(tree.getroot(), [])
        return out
