"""MCP server that indexes the Studio 5000 Logix Designer help for search."""


def main() -> None:
    """Run the MCP server command-line entry point.

    Imports `server` lazily so importing the package stays cheap.
    """
    from .server import main as _m

    _m()


__all__ = ["main"]
