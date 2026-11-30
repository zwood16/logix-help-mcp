"""MCP server (mcp SDK MCPServer): tool definitions and CLI entry point."""

from __future__ import annotations

import asyncio
import functools
import json
import re
import sys
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .config import Config, load_config, normalize_version
from .index import MNEMONIC_RENAMES_V36, Index, IndexManager, IndexNotReady

if TYPE_CHECKING:
    import sqlite3

INSTRUCTIONS = (
    "Studio 5000 Logix Designer help (Rockwell), one searchable index per"
    " installed version (v31+).\n"
    "\n"
    "CRITICAL: search_help snippets are NOT documentation content. Never answer"
    " from snippets alone; always call get_page (or get_instruction) to read the"
    " actual page before answering.\n"
    "\n"
    "RESEARCH WORKFLOW\n"
    "1. search_help - find pages by keyword. Returns page_id, title, kind,"
    " breadcrumb and a short snippet only.\n"
    "2. get_page - read the full Markdown (tables preserved; long pages are"
    " paginated with offset/max_chars). Pick results using the breadcrumb: many"
    " titles are duplicated (e.g. several 'Options command' or 'Get System Value"
    " (GSV) and Set System Value (SSV)' pages), and the breadcrumb tells you"
    " which product area each belongs to.\n"
    "3. REPEAT with synonyms or different identifiers (complex questions usually"
    " need 2-5 page reads). Follow [text](page:<page_id>) links in page Markdown"
    " with get_page.\n"
    "4. When the user names an instruction mnemonic (TON, MAOC, GSV, SSV, ...),"
    " prefer get_instruction. It also resolves the names Logix Designer v36"
    " renamed (e.g. MOV/MOVE, LEQ/LE, SQR/SQRT) in either direction.\n"
    "5. get_page_by_help_id resolves numeric or named context-help IDs."
    " browse_toc and get_breadcrumb explore structure.\n"
    "6. Image paths in page Markdown (![alt](path)) are help-root-relative. Use"
    " get_image to view a graphic; ladder/FBD diagrams often show operand labels"
    " and pin names.\n"
    "\n"
    "VERSIONS\n"
    "- Help content differs between Logix Designer versions (instructions,"
    " attributes, supported controllers). The default is the newest installed"
    " version; list_versions shows all of them.\n"
    "- If the project's version is known (e.g. an L5X SoftwareRevision of 33.01),"
    " pass version='33.01' (or 'v33') on every call. Otherwise use the default and"
    " tell the user which version the answer comes from.\n"
    "- Page ids from a non-default version carry a prefix (v33:14742.htm). Pass"
    " them back unchanged. Don't mix pages from different versions in one answer"
    " without saying so.\n"
    "- The first call for a non-default version can take several seconds while"
    " its index builds.\n"
    "\n"
    "TIPS\n"
    "- Identifiers work well: '.DN', 'TON', '1756-IF16', 'Axis_CIP_Drive', fault"
    " 'type 4 code 34'.\n"
    "- Use kind (instruction, fault, module, dialog, command, concept) or section"
    " filters to narrow results.\n"
    "- get_help_statistics shows index build progress if results are empty or a"
    " tool says the index is still building.\n"
)

mcp = MCPServer("studio5000-docs", instructions=INSTRUCTIONS)

_manager: IndexManager | None = None


def set_manager(m: IndexManager) -> None:
    """Set the module-level `IndexManager` that all tools read from.

    Args:
        m: The manager to use.
    """
    global _manager
    _manager = m


_REF_RE = re.compile(r"^(v\d+(?:\.\d+)?):(.+)$", re.I)
_QLINK_RE = re.compile(r"\]\(page:(?!v\d+(?:\.\d+)?:)([^)]+)\)", re.I)


def _split_ref(ref: str | None, version: str | None) -> tuple[str | None, str | None]:
    """Split a version-qualified id ('v33:14742.htm') into (version, id).

    Args:
        ref: Possibly version-prefixed id or path.
        version: Explicit version argument from the caller.

    Returns:
        (version, id). Without a prefix this is `(version, ref)` unchanged.

    Raises:
        ToolError: If the prefix conflicts with an explicit `version`.
    """
    m = _REF_RE.match((ref or "").strip())
    if not m:
        return version, ref
    pv = normalize_version(m.group(1))
    nv = normalize_version(version)
    if nv and nv != pv:
        raise ToolError(
            f"page_id {ref!r} is from {pv}, but version={version!r} was passed. "
            f"Omit version, or use a page_id from {nv}."
        )
    return pv, m.group(2)


def _is_default(idx: Index) -> bool:
    """Return True if `idx` is the default version (or no manager is set)."""
    return _manager is None or idx.version == _manager.default


def _not_default(idx: Index) -> str:
    """Return " (not the default vNN)" for a non-default version, else ""."""
    if _is_default(idx) or not _manager or not _manager.default:
        return ""
    return f" (not the default {_manager.default})"


def _qid(idx: Index, id_: str | None) -> str | None:
    """Prefix an id with its version unless it is the default version's."""
    if not id_ or _is_default(idx) or _REF_RE.match(id_):
        return id_
    return f"{idx.version}:{id_}"


def _qmd(idx: Index, md: str) -> str:
    """Version-qualify [text](page:<id>) links in Markdown."""
    if _is_default(idx):
        return md
    return _QLINK_RE.sub(lambda m: f"](page:{idx.version}:{m.group(1)})", md)


def _index(version: str | None) -> Index:
    """Return the `Index` for `version` (None for the default).

    Raises:
        RuntimeError: If the server has no manager yet.
    """
    if _manager is None:
        raise RuntimeError("server not initialised")
    return _manager.get(version)


def _guard[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    """Convert expected errors in a tool into `ToolError`.

    ValueError, IndexNotReady, RuntimeError and KeyError are re-raised as
    `ToolError` with the first exception arg as the message; `ToolError` passes
    through. `functools.wraps` keeps the signature and docstring the MCP SDK
    introspects.

    Args:
        fn: The sync tool function to wrap.

    Returns:
        The wrapped function with the same signature.
    """

    @functools.wraps(fn)
    def wrapper(*a: P.args, **kw: P.kwargs) -> R:
        try:
            return fn(*a, **kw)
        except ToolError:
            raise
        except (ValueError, IndexNotReady, RuntimeError, KeyError) as e:
            raise ToolError(str(e.args[0] if e.args else e)) from e

    return wrapper


def _crumb(row: sqlite3.Row) -> str:
    """Return the page row's breadcrumb, or "(top level)" if empty."""
    return row["breadcrumb"] or "(top level)"


def _page_text(
    idx: Index, row: sqlite3.Row, offset: int, max_chars: int, with_links: bool = True
) -> str:
    """Format a page row as a header block plus a slice of its Markdown.

    Args:
        idx: Index the row came from (used for version qualification).
        row: Page row.
        offset: Start offset into the stored Markdown; clamped to >= 0.
        max_chars: Slice length; clamped to 500-100000.
        with_links: Append the outgoing-links list when `offset` is 0.

    Returns:
        Header, Markdown slice, optional outgoing links and a truncation or
        end-of-page hint.
    """
    md: str = row["markdown"]
    offset = max(0, int(offset))
    max_chars = max(500, min(int(max_chars), 100000))
    raw = md[offset : offset + max_chars]
    end = offset + len(raw)  # offsets index the stored (unqualified) Markdown
    chunk = _qmd(idx, raw)
    head = [
        f"page_id: {_qid(idx, row['id'])}",
        f"title: {row['title']}",
        f"path: {row['path']}",
        f"kind: {row['kind']}   section: {row['section']}",
        f"breadcrumb: {_crumb(row)}",
        f"version: {row['version']}{_not_default(idx)}   chars: {row['chars']}",
        "",
    ]
    out = "\n".join(head) + chunk
    if offset == 0 and with_links:
        ids = json.loads(row["links"] or "[]")
        if ids:
            titles = idx.titles_for(ids[:100])
            lines = [
                f"- {titles[i][0]}  (page_id: {_qid(idx, i)})"
                for i in ids[:100]
                if i in titles
            ]
            if lines:
                more = f"\n(+{len(ids) - 100} more)" if len(ids) > 100 else ""
                out += "\n\n---\nOutgoing links:\n" + "\n".join(lines) + more
    if end < len(md):
        out += (
            f"\n\n[Truncated: showing chars {offset}-{end} of {len(md)}. "
            f"Call get_page again with offset={end} to continue.]"
        )
    elif offset > 0:
        out += f"\n\n[End of page: chars {offset}-{end} of {len(md)}.]"
    return out


# ------------------------------------------------------------------ tools


@_guard
def search_help(
    query: str,
    version: str | None = None,
    section: str | None = None,
    kind: Literal["instruction", "fault", "module", "dialog", "command", "concept"]
    | None = None,
    limit: int = 10,
) -> str:
    """Search the Logix Designer help.

    Returns page_id, title, kind, breadcrumb and a short snippet per hit.

    Snippets are NOT page content: call get_page with a page_id to read the page.
    IDs returned from a non-default version carry a 'v33:' prefix and can be
    passed back as-is.

    Args:
        query: Search text: keywords, a mnemonic or an identifier.
        version: e.g. 'v33' or a project revision like '33.01'; omit for the
            default (newest).
        section: Restrict to a section, e.g. 'clinset' (instruction set), 'rs5000'
            (IDE), 'modules' (I/O modules), 'common-content'.
        kind: Restrict to one of instruction | fault | module | dialog | command |
            concept.
        limit: Maximum number of hits.

    Returns:
        A numbered list of hits, or a "No results" message.
    """
    idx = _index(version)
    if kind and kind not in (
        "instruction",
        "fault",
        "module",
        "dialog",
        "command",
        "concept",
    ):
        raise ToolError(
            "kind must be one of instruction, fault, module, dialog, command, concept."
        )
    res = idx.search(query, kind=kind, section=section, limit=limit)
    if not res:
        return (
            f"No results for {query!r} in {idx.version}. "
            "Try synonyms, a mnemonic, or fewer terms."
        )
    lines = [
        f"{len(res)} result(s) for {query!r} in {idx.version}{_not_default(idx)}. "
        "Snippets are not content; call get_page.",
        "",
    ]
    for i, r in enumerate(res, 1):
        mn = f" [{r['mnemonic']}]" if r["mnemonic"] else ""
        dup = f"  (+{r['duplicates']} identical copies)" if r.get("duplicates") else ""
        lines.append(f"{i}. {r['title']}{mn}  ({r['kind']}){dup}")
        lines.append(f"   page_id: {_qid(idx, r['id'])}")
        lines.append(f"   breadcrumb: {r['breadcrumb'] or '(top level)'}")
        snip = " ".join((r["snippet"] or "").split())
        if snip:
            lines.append(f"   snippet: {snip}")
    return "\n".join(lines)


@_guard
def get_page(
    page_id: str, version: str | None = None, offset: int = 0, max_chars: int = 20000
) -> str:
    """Get a page as Markdown plus its outgoing links.

    page_id may be a page_id (e.g. ait_455128) or a help-root-relative path.

    Long pages are paginated: pass the offset from the 'Call get_page again with
    offset=N' hint to continue. IDs returned from a non-default version carry
    a 'v33:' prefix and can be passed back as-is.

    Args:
        page_id: A page_id (e.g. ait_455128) or help-root-relative path.
        version: e.g. 'v33' or a project revision like '33.01'; omit for the
            default (newest).
        offset: Character offset into the page Markdown to start from.
        max_chars: Maximum characters to return; clamped to 500-100000.

    Returns:
        Page header, Markdown, outgoing links (at offset 0) and a truncation hint.
    """
    version, ref = _split_ref(page_id, version)
    idx = _index(version)
    row = idx.resolve_page(ref)
    if row is None:
        raise ToolError(
            f"No page {page_id!r} in {idx.version}. Use search_help to find page_ids."
        )
    return _page_text(idx, row, offset, max_chars)


@_guard
def get_instruction(
    mnemonic: str, version: str | None = None, offset: int = 0, max_chars: int = 20000
) -> str:
    """Look up an instruction page directly by mnemonic, e.g. TON, MAOC, GSV, SSV.

    Prefers the instruction-set (clinset) section. Names that Logix Designer v36
    renamed (e.g. MOV/MOVE, LEQ/LE) are resolved in either direction.
    Long pages are paginated: pass the offset from the 'Call get_page again with
    offset=N' hint to continue. IDs returned from a non-default version carry
    a 'v33:' prefix and can be passed back as-is.

    Args:
        mnemonic: Instruction mnemonic, e.g. TON.
        version: e.g. 'v33' or a project revision like '33.01'; omit for the
            default (newest).
        offset: Character offset into the page Markdown to start from.
        max_chars: Maximum characters to return; clamped to 500-100000.

    Returns:
        The instruction page text (plus other pages sharing the mnemonic), or the
        closest instruction pages if there is no exact match.
    """
    idx = _index(version)
    rows = idx.instruction(mnemonic)
    note = ""
    if not rows:
        key = mnemonic.strip().upper()
        inverse = {new: old for old, new in MNEMONIC_RENAMES_V36.items()}
        if key in MNEMONIC_RENAMES_V36:
            alias = MNEMONIC_RENAMES_V36[key]
            how = f"{key} was renamed {alias} in Logix Designer v36"
        elif key in inverse:
            alias = inverse[key]
            how = f"{key} was named {alias} before Logix Designer v36"
        else:
            alias = ""
        rows = idx.instruction(alias) if alias else []
        if rows:
            note = f"Note: {how}; showing {alias} from {idx.version}.\n\n"
    if not rows:
        res = idx.search(mnemonic, kind="instruction", limit=5)
        if not res:
            return (
                f"No instruction with mnemonic {mnemonic!r} in {idx.version}. "
                "Try search_help."
            )
        lines = [f"No exact mnemonic {mnemonic!r}. Closest instruction pages:"]
        lines += [
            f"- {r['title']}  (page_id: {_qid(idx, r['id'])})  {r['breadcrumb']}"
            for r in res
        ]
        return "\n".join(lines)
    best = rows[0]
    out = note + _page_text(idx, best, offset, max_chars)
    if len(rows) > 1 and int(offset) <= 0:
        out += "\n\n---\nOther pages with this mnemonic:\n" + "\n".join(
            f"- {r['title']}  (page_id: {_qid(idx, r['id'])})  {r['breadcrumb']}"
            for r in rows[1:11]
        )
    return out


_IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".svg"}
_IMAGE_MAX_BYTES = 5 * 1024 * 1024


@_guard
def get_image(path: str, version: str | None = None) -> Image | str:
    """Get a graphic from the help folder, e.g. a ladder or FBD diagram.

    path is the help-root-relative path exactly as it appears in page Markdown
    ![alt](path), optionally version-qualified ('v33:graphics/x.png').
    Allowed: png, jpg, gif, bmp, svg (svg is returned as text); max 5 MB.
    Images are read from the help folder, which must be reachable.

    Args:
        path: Help-root-relative image path, optionally version-qualified.
        version: e.g. 'v33' or a project revision like '33.01'; omit for the
            default (newest).

    Returns:
        The image, or the SVG source as text.
    """
    version, ref = _split_ref(path, version)
    idx = _index(version)
    ref = (ref or "").strip().replace("\\", "/")
    if not ref or ref.startswith("/") or re.match(r"^[A-Za-z]:", ref):
        raise ToolError(f"Image path {path!r} must be relative to the help root.")
    if Path(ref).suffix.lower() not in _IMAGE_TYPES:
        raise ToolError(
            f"Unsupported image type {Path(ref).suffix!r}; allowed: "
            + ", ".join(sorted(_IMAGE_TYPES))
        )
    assert _manager is not None
    root = _manager.versions[idx.version].root
    try:
        root = Path(root).resolve()
        reachable = root.is_dir()
    except OSError:
        reachable = False
    if not reachable:
        raise ToolError("Images are read from the help folder, which is not reachable.")
    try:
        target = (root / ref).resolve()
        if not target.is_relative_to(root):
            raise ToolError(f"Image path {path!r} is outside the help folder.")
        if not target.is_file():
            # case-insensitive match within the same directory
            low = target.name.lower()
            hits = (
                [c for c in target.parent.iterdir() if c.name.lower() == low]
                if target.parent.is_dir()
                else []
            )
            hits = [c for c in hits if c.is_file()]
            if not hits:
                raise ToolError(f"No image {path!r} in {idx.version}.")
            target = hits[0].resolve()
            if not target.is_relative_to(root):
                raise ToolError(f"Image path {path!r} is outside the help folder.")
        size = target.stat().st_size
        if size > _IMAGE_MAX_BYTES:
            raise ToolError(
                f"Image {path!r} is {size} bytes; the limit is {_IMAGE_MAX_BYTES}."
            )
        if target.suffix.lower() == ".svg":
            return target.read_text(encoding="utf-8", errors="replace")
        return Image(data=target.read_bytes(), format=_image_format(target))
    except OSError as e:
        raise ToolError(f"Could not read image {path!r}: {e.strerror or e}") from e


def _image_format(p: Path) -> str:
    """Return the image format name for `p` from its extension ('jpg' -> 'jpeg')."""
    ext = p.suffix.lower().lstrip(".")
    return "jpeg" if ext == "jpg" else ext


@_guard
def get_page_by_help_id(help_id: str, version: str | None = None) -> str:
    """Look up the page for an F1 / context help ID.

    The ID is numeric like 131173, or named like about_the_status_bar.
    IDs returned from a non-default version carry a 'v33:' prefix and can be
    passed back as-is.

    Args:
        help_id: Numeric or named context-help ID.
        version: e.g. 'v33' or a project revision like '33.01'; omit for the
            default (newest).

    Returns:
        The first matching page's text, plus links to other pages with the same
        help ID, or a "No page" message.
    """
    idx = _index(version)
    rows = idx.by_help_id(help_id)
    if not rows:
        return f"No page for help id {help_id!r} in {idx.version}."
    out = _page_text(idx, rows[0], 0, 20000)
    if len(rows) > 1:
        out += "\n\n---\nOther pages with this help id:\n" + "\n".join(
            f"- {r['title']}  (page_id: {_qid(idx, r['id'])})" for r in rows[1:]
        )
    return out


@_guard
def browse_toc(node_id: str | None = None, version: str | None = None) -> str:
    """List table-of-contents children.

    Omit node_id for the top level; node_id may be a TOC node id or a page_id.
    IDs returned from a non-default version carry a 'v33:' prefix and can be
    passed back as-is.

    Args:
        node_id: TOC node id or page_id; omit for the top level.
        version: e.g. 'v33' or a project revision like '33.01'; omit for the
            default (newest).

    Returns:
        One line per child with its node_id, page_id and child count, or
        "No children.".
    """
    version, ref = _split_ref(node_id, version)
    idx = _index(version)
    try:
        kids = idx.toc_children(ref)
    except KeyError:
        raise ToolError(
            f"{node_id!r} is not a TOC node or a page in the TOC."
        ) from None
    if not kids:
        return "No children."
    lines = [
        f"{len(kids)} item(s) in {idx.version} TOC{_not_default(idx)}"
        + (f" under {node_id}" if node_id else "")
        + ":"
    ]
    for k in kids:
        pg = f"  page_id: {_qid(idx, k['page_id'])}" if k["page_id"] else ""
        ch = f"  [{k['children']} children]" if k["children"] else ""
        lines.append(f"- {k['title']}  node_id: {_qid(idx, k['node_id'])}{pg}{ch}")
    return "\n".join(lines)


@_guard
def get_breadcrumb(page_id: str, version: str | None = None) -> str:
    """Get a page's ancestors in the help hierarchy (root first).

    Includes page_ids where the ancestor is a page.
    IDs returned from a non-default version carry a 'v33:' prefix and can be
    passed back as-is.

    Args:
        page_id: A page_id or help-root-relative path.
        version: e.g. 'v33' or a project revision like '33.01'; omit for the
            default (newest).

    Returns:
        The page title followed by an indented ancestor list.
    """
    version, ref = _split_ref(page_id, version)
    idx = _index(version)
    row = idx.resolve_page(ref)
    if row is None:
        raise ToolError(
            f"No page {page_id!r} in {idx.version}. Use search_help to find page_ids."
        )
    crumbs = json.loads(row["crumbs"] or "[]")
    lines = [f"{row['title']}  (page_id: {_qid(idx, row['id'])})"]
    if not crumbs:
        lines.append("(no ancestors recorded; top-level or unlisted page)")
    for depth, (title, pid) in enumerate(crumbs):
        lines.append(
            f"{'  ' * depth}> {title}"
            + (f"  (page_id: {_qid(idx, pid)})" if pid else "")
        )
    return "\n".join(lines)


@_guard
def list_versions() -> str:
    """List discovered help versions, their format, and index state.

    Returns:
        One line per version with format, index state, duplicate-content note and
        help root, or a message explaining how to configure the help root.
    """
    m = _manager
    if m is not None:
        m.refresh()
    if m is None or not m.versions:
        return (
            "No Studio 5000 help folders found. Set S5K_HELP_ROOT to the "
            "'Studio 5000' install folder, the 'Logix Designer/ENU' folder, "
            "or an 'rs5000' help folder."
        )
    lines = []
    first_with: dict[tuple, str] = {}
    for v, info in m.versions.items():
        st = m.state(v)
        flag = " (default)" if v == m.default else ""
        if st.phase == "pending":
            index = "not loaded (opened from cache or built on first use)"
        else:
            pages = f", {st.stats.get('pages')} pages" if st.phase == "ready" else ""
            index = f"{st.phase}{pages}"
        same = ""
        if info.format in ("oxygen", "legacy"):
            sig = m.content_signature(v)
            if sig is not None:
                if sig in first_with:
                    same = f", same help content as {first_with[sig]}"
                else:
                    first_with[sig] = v
        cached = ", cached (help folder unreachable)" if info.cached else ""
        lines.append(
            f"- {v}{flag}: format={info.format}, index={index}{same}{cached}, "
            f"root={info.root}"
        )
    return "\n".join(lines)


@_guard
def get_help_statistics(version: str | None = None) -> str:
    """Index statistics and build state (does not wait for a running build).

    IDs returned from a non-default version carry a 'v33:' prefix and can be
    passed back as-is.

    Args:
        version: e.g. 'v33' or a project revision like '33.01'; omit for the
            default (newest).

    Returns:
        Build state and, once the index is loaded, page, TOC, kind and section
        counts.
    """
    m = _manager
    if m is not None:
        m.refresh()
    if m is None or not m.versions:
        return list_versions()
    v = normalize_version(version) if version else m.default
    if v not in m.versions:
        raise ToolError(
            f"Unknown version {version!r}. Available: {', '.join(m.versions)}"
        )
    st = m.state(v)
    lines = [
        f"version: {v}",
        f"build state: {st.phase}" + (f" ({st.done}/{st.total})" if st.total else ""),
    ]
    if st.error:
        lines.append(f"error: {st.error}")
    loaded = m.loaded(v)
    if loaded is not None:
        s = loaded.stats()
        lines += [
            f"pages: {s['pages']}  (with breadcrumb: {s['with_breadcrumb']})",
            "breadcrumb sources: "
            + ", ".join(
                f"{k}={n}"
                for k, n in s["build_stats"].get("breadcrumb_methods", {}).items()
            ),
            f"toc nodes: {s['toc_nodes']}  help ids: {s['help_ids']}  "
            f"mnemonics: {s['mnemonics']}",
            "kinds: " + ", ".join(f"{k}={n}" for k, n in sorted(s["kinds"].items())),
            "sections: "
            + ", ".join(f"{k}={n}" for k, n in list(s["sections"].items())[:12]),
            f"help root: {s['root']}",
            f"built: "
            f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(s['built_at']))}  "
            f"(last build {s['build_stats'].get('build_seconds')} s)",
        ]
    return "\n".join(lines)


TOOLS = [
    search_help,
    get_page,
    get_instruction,
    get_image,
    get_page_by_help_id,
    browse_toc,
    get_breadcrumb,
    list_versions,
    get_help_statistics,
]


def _async_tool[**P, R](
    fn: Callable[P, R],
) -> Callable[P, Coroutine[Any, Any, R]]:
    """Register a sync tool as async so an index build never blocks the event loop.

    Args:
        fn: The sync tool function.

    Returns:
        An async wrapper that runs `fn` in a worker thread with the same signature.
    """

    @functools.wraps(fn)
    async def wrapper(*a: P.args, **kw: P.kwargs) -> R:
        return await asyncio.to_thread(fn, *a, **kw)

    return wrapper


for _fn in TOOLS:
    mcp.tool()(_async_tool(_fn))


# ------------------------------------------------------------------ CLI


def _build_only(m: IndexManager) -> int:
    """Build the default version, print timing and statistics.

    Args:
        m: The index manager.

    Returns:
        Process exit code: 2 if no help folder was found, else 0.
    """
    if not m.default:
        print(
            "No help folder found. Set S5K_HELP_ROOT or pass --root.",
            file=sys.stderr,
        )
        return 2
    t0 = time.time()
    m.build(m.default)
    dt = time.time() - t0
    st = m.state(m.default)
    print(
        f"version: {m.default}  rebuilt: {st.rebuilt}  elapsed: {dt:.2f} s  "
        f"db: {m.db_path(m.default)}"
    )
    print(get_help_statistics(m.default))
    return 0


def _build_all(m: IndexManager) -> int:
    """Build every discovered version; one summary line each. Exit 1 on any failure.

    Args:
        m: The index manager.

    Returns:
        Process exit code: 2 if no help folder was found, 1 if any build failed,
        else 0.
    """
    if not m.versions:
        print(
            "No help folder found. Set S5K_HELP_ROOT or pass --root.",
            file=sys.stderr,
        )
        return 2
    failed = 0
    for v, info in m.versions.items():
        t0 = time.time()
        try:
            m.build(v)
        except Exception as e:
            failed += 1
            print(f"{v}  {info.format}  ERROR: {type(e).__name__}: {e}")
            continue
        st = m.state(v)
        print(
            f"{v}  {info.format}  {st.stats.get('pages')}  "
            f"{'yes' if st.rebuilt else 'no'}  {time.time() - t0:.2f}  "
            f"{m.db_path(v)}"
        )
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> None:
    """Run the CLI: build the index and exit, or serve MCP on the chosen transport.

    Args:
        argv: Argument list to parse; None uses `sys.argv`.
    """
    cfg: Config = load_config(argv)
    m = IndexManager(cfg)
    set_manager(m)
    if cfg.build_only:
        raise SystemExit(_build_all(m) if cfg.build_all else _build_only(m))
    if not m.versions:
        print(
            "studio5000-docs-mcp: no help folders found (set S5K_HELP_ROOT); "
            "tools will report this.",
            file=sys.stderr,
        )
    m.start_background()
    mcp.run(transport=cfg.transport)


if __name__ == "__main__":
    main()
