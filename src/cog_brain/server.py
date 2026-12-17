"""MCP compatibility adapter; application operations also power the Python API."""
import sys
import inspect
import json
from functools import wraps

# One line, on purpose: it is printed verbatim by `__main__.py` and raised by
# `import cog_brain.server` when the optional mcp extra is missing.
_HINT = ('cog-brain MCP serving needs the optional "mcp" extra; fix with '
         'uv tool install "cog-brain[mcp]" or '
         'uvx --from "cog-brain[mcp] @ git+https://github.com/cog-sh/cog-brain" cog-brain')
try:
    from mcp.server.fastmcp import FastMCP
    from mcp.types import CallToolResult, TextContent
except ImportError as e:
    if __name__ == "__main__":  # `python -m cog_brain.server` prints the hint, not a traceback
        print(_HINT, file=sys.stderr)
        raise SystemExit(1) from None
    raise ImportError(_HINT) from e
from cog_brain.operations import *  # preserve existing direct-import consumers
from cog_brain import errors, operations

mcp = FastMCP("cog-brain")


def _adapter(fn):
    @wraps(fn)
    def call(*args, **kwargs):
        try:
            text = fn(*args, **kwargs)
            error = errors.is_error(text)
            try:
                value = json.loads(text)
            except ValueError:
                value = {"text": text}
            if not isinstance(value, dict):
                value = {"hits": value}
            return CallToolResult(content=[TextContent(type="text", text=text)],
                                  structuredContent=value, isError=error)
        except Exception as error:
            return CallToolResult(content=[TextContent(type="text", text=f"error: {error}")], isError=True)
    call.__signature__ = inspect.signature(fn).replace(return_annotation=CallToolResult)
    return call


for _name in ("vault_status", "list_notes", "outline", "read_note", "semantic_search",
              "find_related", "backlinks", "broken_links", "graph_overview",
              "write_note", "update_note", "index_now"):
    mcp.add_tool(_adapter(getattr(operations, _name)), structured_output=False)


def _brain(method: str, *args, **kwargs) -> str:
    """A Brain method as JSON text; a failure keeps the `error:` / `not found:` convention."""
    from cog_brain import Brain
    try:
        return json.dumps(getattr(Brain(), method)(*args, **kwargs), ensure_ascii=False, default=str)
    except ValueError as error:
        return str(error) if errors.is_error(str(error)) else f"error: {error}"


def capture(content: str, source: str = "", event_id: str | None = None) -> str:
    """Append raw material to today's daily; repeated event IDs are idempotent."""
    return _brain("capture", content, source=source, event_id=event_id)


def handoff(file_path: str, state: str, next_step: str, verification: str = "",
            blockers: str = "", auto_index: bool = True) -> str:
    """Replace the Current state, Next step, Verification and Blockers sections of a project card."""
    return _brain("handoff", file_path, state=state, next_step=next_step, verification=verification,
                  blockers=blockers, auto_index=auto_index)


def project(file_path: str, title: str, cwd: str, content: str, description: str,
            tags: list[str] | None = None, auto_index: bool = True) -> str:
    """Create a project card bound to the repository at `cwd`; no guessed note paths."""
    return _brain("project", file_path, title, cwd=cwd, content=content, description=description,
                  tags=tags, auto_index=auto_index)


def context(project: str | None = None, query: str = "", cwd: str | None = None, budget: int = 2000,
            lexical: bool = False, max_tokens: int | None = None) -> str:
    """Bounded packet for a task: the project card plus ranked notes that fit the budget."""
    return _brain("context", project=project, query=query, cwd=cwd, budget=budget, lexical=lexical,
                  max_tokens=max_tokens)


def find_similar(text: str, k: int = 5) -> str:
    """Notes close in meaning to a free text; check one before writing a possible duplicate."""
    return _brain("find_similar", text, k=k)


for _tool in (capture, handoff, project, context, find_similar):
    mcp.add_tool(_adapter(_tool), structured_output=False)


def main() -> None:
    # `cog-brain <op>` runs the operator CLI; a bare `cog-brain` (what MCP clients
    # spawn) serves the MCP stdio server.
    ops = {"status", "config", "doctor", "backends", "reindex", "health", "lint", "graph",
           "inspect", "ingest", "mcp-config", "install", "call", "context", "hook", "setup", "normalize",
           "promote", "find-similar", "eval"}
    if any(tok in ops for tok in sys.argv[1:]):
        from cog_brain import cli
        cli.main()
        return
    if "--simple-http" in sys.argv:
        from cog_brain.cli import serve_simple_http
        serve_simple_http()
    elif "--http" in sys.argv:
        mcp.settings.host = "127.0.0.1"
        mcp.settings.port = 8765
        mcp.run(transport="sse")
    else:
        mcp.run()


if __name__ == "__main__":
    main()
