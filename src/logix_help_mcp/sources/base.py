"""Source adapter interface.

A `HelpSource` turns one help format on disk into neutral records that the
indexer stores. Formats are added by implementing the same protocol (the Oxygen
and legacy adapters are the existing implementations).
"""

from __future__ import annotations

import multiprocessing
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol


@dataclass
class RawPage:
    """One parsed help page, as handed from a source to the indexer.

    Attributes:
        path: Help-root-relative posix path (canonical).
        title: Page title.
        description: Page description.
        identifier: `DC.identifier`, e.g. `ait_455128`.
        toc_id: `wh-toc-id`.
        relation: Help-root-relative path of the parent page (`DC.relation`).
        markdown: Page body as Markdown. Links are emitted as
            `[text](page:<path>)` placeholders.
        links: Resolved target paths of the page's links.
        crumb_trail: Legacy format only. Ancestors as (title, resolved path),
            root first.
        section: Optional section override (legacy). An empty string means the
            section is derived from the path.
    """

    path: str
    title: str = ""
    description: str = ""
    identifier: str = ""
    toc_id: str = ""
    relation: str = ""
    markdown: str = ""
    links: list[str] = field(default_factory=list)
    crumb_trail: list[tuple[str, str]] = field(default_factory=list)
    section: str = ""


def parallel_map_pages(
    fn: Callable[[str], RawPage | None],
    files: list[str],
    workers: int,
    progress: Callable[[int, int], None] | None = None,
) -> Iterator[RawPage]:
    """Apply `fn` to each file, in order, using a spawn process pool when worthwhile.

    The pool is used only when `workers` > 1 and there are more than 200 files.
    Falls back to serial if the pool cannot start.

    Args:
        fn: Parser called with one help-root-relative path. Must be picklable.
            Returning `None` skips the file.
        files: Help-root-relative paths to process.
        workers: Number of pool processes.
        progress: Optional callback called with (done, total) every 100 files.

    Yields:
        The non-`None` pages returned by `fn`, in input order.

    Raises:
        OSError: If the pool fails after it has already produced pages.
        ImportError: If the pool fails after it has already produced pages.
        PermissionError: If the pool fails after it has already produced pages.
    """
    total = len(files)
    done = 0
    if workers > 1 and total > 200:
        try:
            ctx = multiprocessing.get_context("spawn")
            with ctx.Pool(workers) as pool:
                for page in pool.imap(fn, files, chunksize=32):
                    done += 1
                    if progress and done % 100 == 0:
                        progress(done, total)
                    if page is not None:
                        yield page
            return
        except (OSError, ImportError, PermissionError):
            if done:
                raise
    for rel in files:
        page = fn(rel)
        done += 1
        if progress and done % 100 == 0:
            progress(done, total)
        if page is not None:
            yield page


@dataclass
class TocNode:
    """One entry of a help table of contents.

    Attributes:
        node_id: Identifier of the node, unique within one TOC.
        parent_id: `node_id` of the parent, or `None` for a top-level node
            (a child of the virtual root).
        title: Display title.
        href: Help-root-relative path, or an empty string.
        ord: Position among its siblings.
    """

    node_id: str
    parent_id: str | None
    title: str
    href: str
    ord: int


class HelpSource(Protocol):
    """Interface the indexer uses to read one help install.

    Attributes:
        version: Version label of the help, e.g. `v37`.
        root: Help root (the `rs5000` folder).
    """

    version: str
    root: Path

    def fingerprint(self) -> str:
        """Return a cheap string that changes when the help content changes.

        Returns:
            The source fingerprint used for cache invalidation.
        """

    def content_signature(self) -> tuple:
        """Return a cheap identity of the help content.

        Used by `list_versions` to flag versions with identical help. Sources whose
        help content is byte-identical must return equal values, and values from
        different formats must not collide (include the format name).

        Returns:
            A hashable tuple identifying the help content.
        """

    def iter_pages(self) -> Iterator[RawPage]:
        """Parse every page of the help.

        Yields:
            One `RawPage` per page.
        """

    def page_count(self) -> int:
        """Count the pages that `iter_pages` will produce.

        Returns:
            The number of page files.
        """

    def toc(self) -> list[TocNode]:
        """Load the table of contents.

        Returns:
            A flat list of `TocNode`, parents before their children.
        """

    def help_ids(self) -> list[tuple[str, str]]:
        """Load the context-help IDs.

        Returns:
            (help_id, path) pairs.
        """

    def keywords(self) -> dict[str, list[str]]:
        """Load the keyword index.

        Returns:
            Mapping of path to its list of keyword-index terms.
        """

    def csv_toc_paths(self) -> dict[str, list[str]]:
        """Load the fallback breadcrumbs derived from the help-ID CSV.

        Returns:
            Mapping of path to a fallback breadcrumb (list of titles,
            ancestors only).
        """
