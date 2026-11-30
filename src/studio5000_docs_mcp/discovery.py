"""Find Logix Designer help folders and their versions."""

from __future__ import annotations

import glob
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from .config import Config, normalize_version
from .sources.legacy import is_legacy_root
from .sources.oxygen import is_oxygen_root

_VER = re.compile(r"^v(\d+)$", re.I)

MIN_VERSION = 31  # older help (v30 and below) is .chm only or out of scope


@dataclass
class VersionInfo:
    """One discovered help version.

    Attributes:
        version: Version label, e.g. "v37".
        root: The rs5000 folder.
        format: "oxygen", "legacy" or "unknown".
        cached: True if the help folder is unreachable and the version is served
            from the cached index.
    """

    version: str
    root: Path
    format: str
    cached: bool = False

    @property
    def number(self) -> int:
        """Major version number parsed from `version`, or -1 if it has none."""
        m = _VER.match(self.version)
        return int(m.group(1)) if m else -1


def _format_of(root: Path) -> str:
    """Classify a help root as "oxygen", "legacy" or "unknown"."""
    if is_oxygen_root(root):
        return "oxygen"
    if is_legacy_root(root):
        return "legacy"
    return "unknown"


def _version_from_path(p: Path) -> str | None:
    """Return the lowercased 'v<N>' path component closest to the end, if any."""
    for part in reversed(p.parts):
        if _VER.match(part):
            return part.lower()
    return None


def _windows_probe_bases() -> list[Path]:
    """Return default Studio 5000 install folders to probe on Windows.

    Covers the Program Files (x86) and Program Files locations, deduplicated.
    """
    # Default Studio 5000 install location (confirmed on Windows 11, v30-v37 under
    # Program Files (x86)). Both help trees live under this folder.
    # Set S5K_HELP_ROOT for non-default installs.
    # Some MCP clients strip environment variables, so fall back to the defaults.
    bases: list[Path] = []
    seen: set[str] = set()
    for env, default in (
        ("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        ("ProgramFiles", r"C:\Program Files"),
    ):
        base = os.environ.get(env) or default
        key = base.lower()
        if key not in seen:
            seen.add(key)
            bases.append(Path(base) / "Rockwell Software" / "Studio 5000")
    return bases


def _scan_enu(enu: Path) -> list[VersionInfo]:
    """Scan a `Logix Designer/ENU` folder for `v*/Bin/Help/ENU/rs5000`."""
    found: list[VersionInfo] = []
    pattern = os.path.join(glob.escape(str(enu)), "v*", "Bin", "Help", "ENU", "rs5000")
    for d in glob.glob(pattern):
        p = Path(d)
        ver = _version_from_path(p)
        if ver and p.is_dir():
            found.append(VersionInfo(ver, p, _format_of(p)))
    return found


def _scan_help_enu(enu: Path) -> list[VersionInfo]:
    """Scan a `Help/ENU` folder for `v*/rs5000` (v31, v32)."""
    found: list[VersionInfo] = []
    pattern = os.path.join(glob.escape(str(enu)), "v*", "rs5000")
    for d in glob.glob(pattern):
        p = Path(d)
        ver = _version_from_path(p)
        if ver and p.is_dir():
            found.append(VersionInfo(ver, p, _format_of(p)))
    return found


def _scan_studio5000(base: Path) -> list[VersionInfo]:
    """Scan a Studio 5000 install folder; Logix Designer tree wins on duplicates."""
    by_ver: dict[str, VersionInfo] = {}
    for info in _scan_help_enu(base / "Help" / "ENU"):
        by_ver[info.version] = info
    for info in _scan_enu(base / "Logix Designer" / "ENU"):
        by_ver[info.version] = info
    return [v for v in by_ver.values() if v.number >= MIN_VERSION]


def _studio5000_base(root: Path) -> Path | None:
    """Return the Studio 5000 install folder that `root` is or sits in, else None."""
    if (root / "Logix Designer").is_dir() or (root / "Help").is_dir():
        return root
    if root.name.lower() == "enu" and root.parent.name.lower() == "logix designer":
        return root.parent.parent
    if root.name.lower() == "logix designer":
        return root.parent
    return None


def discover(cfg: Config) -> dict[str, VersionInfo]:
    """Find help versions from the configured root, or the Windows defaults.

    Args:
        cfg: Configuration; `help_root` and `version` are used.

    Returns:
        Mapping of version label to `VersionInfo`, sorted by version number. Empty
        when nothing is found.
    """
    found: list[VersionInfo] = []
    if cfg.help_root:
        root = cfg.help_root
        if root.is_dir():
            if is_oxygen_root(root) or root.name.lower() == "rs5000":
                ver = _version_from_path(root) or cfg.version or "v?"
                found.append(VersionInfo(ver, root, _format_of(root)))
            else:
                base = _studio5000_base(root)
                if base:
                    found.extend(_scan_studio5000(base))
                else:
                    for cand in (root, root / "ENU", root / "Logix Designer" / "ENU"):
                        found.extend(
                            v for v in _scan_enu(cand) if v.number >= MIN_VERSION
                        )
                        if found:
                            break
    elif os.name == "nt":
        for base in _windows_probe_bases():
            found.extend(_scan_studio5000(base))
    return {v.version: v for v in sorted(found, key=lambda v: v.number)}


def default_version(
    versions: dict[str, VersionInfo], requested: str | None
) -> str | None:
    """Pick the default version.

    Prints a notice to stderr if a requested version is not found.

    Args:
        versions: Discovered versions.
        requested: Requested version (any form `normalize_version` accepts), or None.

    Returns:
        The requested version if found, else the newest oxygen or legacy one, else
        None.
    """
    requested = normalize_version(requested)
    if requested and requested in versions:
        return requested
    if requested:
        print(
            f"studio5000-docs-mcp: requested version {requested!r} not found; "
            "using the newest available version.",
            file=sys.stderr,
        )
    ok = [v for v in versions.values() if v.format in ("oxygen", "legacy")]
    return max(ok, key=lambda v: v.number).version if ok else None
