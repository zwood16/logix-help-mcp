"""Configuration from environment variables and CLI flags."""

from __future__ import annotations

import argparse
import os
import re
from dataclasses import dataclass
from pathlib import Path

from platformdirs import user_cache_dir

APP_NAME = "studio5000-docs-mcp"


@dataclass
class Config:
    """Runtime configuration for the server.

    Attributes:
        help_root: Help root from S5K_HELP_ROOT or --root.
        version: Default version from S5K_VERSION or --version (e.g. "v37" or "37").
        db_dir: Index database directory from S5K_DB_DIR.
        force_rebuild: Rebuild the index even if the cache is fresh.
        transport: MCP transport, "stdio" or "streamable-http".
        build_only: Build the index, print statistics, then exit.
        build_all: With build_only (--all), build every discovered version.
    """

    help_root: Path | None = None
    version: str | None = None
    db_dir: Path | None = None
    force_rebuild: bool = False
    transport: str = "stdio"
    build_only: bool = False
    build_all: bool = False

    def resolved_db_dir(self) -> Path:
        """Return the index database directory.

        Returns:
            `db_dir` if set, else the platformdirs user cache directory for the app.
        """
        return self.db_dir if self.db_dir else Path(user_cache_dir(APP_NAME))


_VERSION_RE = re.compile(r"^v?(\d+)(?:\.\d+)*$")


def normalize_version(v: str | None) -> str | None:
    """Normalize a version string to its major version.

    'v37', '37', '37.00' and 'v33.01' become 'v37', 'v37', 'v37' and 'v33' (major
    only).

    Args:
        v: Version string, or None.

    Returns:
        The normalized 'v<major>' string, or None if `v` is empty. Anything that is
        not a version is returned stripped and lowercased so lookups fail as unknown.
    """
    if not v:
        return None
    v = v.strip().lower()
    if not v:
        return None
    m = _VERSION_RE.match(v)
    return f"v{int(m.group(1))}" if m else v


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line argument parser.

    Returns:
        The parser with --root, --version, --force-rebuild, --transport,
        --build-only and --all.
    """
    p = argparse.ArgumentParser(
        prog=APP_NAME,
        description=(
            "MCP server for searching the Studio 5000 Logix Designer help "
            "(Oxygen WebHelp v37; legacy v31+ detected)."
        ),
    )
    p.add_argument(
        "--root",
        help=(
            "Help root: the 'Studio 5000' install folder, the "
            "'Logix Designer/ENU' folder, or one rs5000 folder (env S5K_HELP_ROOT)"
        ),
    )
    p.add_argument("--version", help="Default help version, e.g. v37 (env S5K_VERSION)")
    p.add_argument(
        "--force-rebuild",
        action="store_true",
        help="Rebuild the index even if the cache is fresh",
    )
    p.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    p.add_argument(
        "--build-only",
        action="store_true",
        help="Build the index, print statistics and timing, then exit",
    )
    p.add_argument(
        "--all",
        action="store_true",
        help="With --build-only: build every discovered version, one line each",
    )
    return p


def load_config(argv: list[str] | None = None) -> Config:
    """Parse CLI flags and environment variables into a `Config`.

    Flags win over environment variables for the help root and version.
    S5K_DB_DIR is environment-only.

    Args:
        argv: Argument list to parse; None uses `sys.argv`.

    Returns:
        The resulting configuration.
    """
    parser = build_parser()
    a = parser.parse_args(argv)
    if a.all and not a.build_only:
        parser.error("--all requires --build-only")
    root = a.root or os.environ.get("S5K_HELP_ROOT")
    db_dir = os.environ.get("S5K_DB_DIR")
    return Config(
        help_root=Path(root).expanduser() if root else None,
        version=normalize_version(a.version or os.environ.get("S5K_VERSION")),
        db_dir=Path(db_dir).expanduser() if db_dir else None,
        force_rebuild=a.force_rebuild,
        transport=a.transport,
        build_only=a.build_only,
        build_all=a.all,
    )
