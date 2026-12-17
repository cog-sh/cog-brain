"""Start a transport only when explicitly serving; CLI/API remain MCP-free."""
import sys


def _serve():
    try:
        from cog_brain.server import main as run
    except ImportError as error:
        # server.py's guard message names the fix; show that line instead of a traceback.
        print(error, file=sys.stderr)
        sys.exit(1)
    run()


def main():
    args = sys.argv[1:]
    if "--simple-http" in args:  # the plain JSON API is not MCP: no extra needed
        from cog_brain.cli import serve_simple_http
        serve_simple_http()
    elif not args or args[0] == "--http":
        _serve()
    else:
        from cog_brain.cli import main as run
        run()


if __name__ == "__main__":
    main()
