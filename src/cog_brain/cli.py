"""Operator CLI for cog-brain.

The MCP server (``cog-brain``) is what agents call; this is for humans at a
shell: inspect index health, diagnose, pick a backend, reindex, trace a
retrieval query, check for near-duplicates, promote daily captures and run the
retrieval eval. Nothing here mutates the vault except `normalize --apply` and `promote --apply`.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from cog_brain import chunking, config, errors
from cog_brain.backends import available, get_backend


def _status(args) -> int:
    print(json.dumps(get_backend(args.backend).status(), ensure_ascii=False, indent=1))
    return 0


def _doctor(args) -> int:
    ok = True

    def check(name: str, cond: bool, detail: str = "") -> None:
        nonlocal ok
        ok = ok and cond
        print(("  ok   " if cond else "  FAIL ") + name + (f" — {detail}" if detail else ""))

    v = config.VAULT
    check("vault exists", v.is_dir(), str(v))
    check("vault readable", os.access(v, os.R_OK), str(v))
    try:
        config.STATE_DIR.mkdir(parents=True, exist_ok=True)
        check("state dir writable", os.access(config.STATE_DIR, os.W_OK), str(config.STATE_DIR))
    except OSError as e:
        check("state dir writable", False, str(e))

    b = get_backend(args.backend)
    h = b.health()
    check(f"backend '{b.name}'", "error" not in h, json.dumps(h, ensure_ascii=False))
    print("\nbackends available:", ", ".join(available()))
    return 0 if ok else 1


def _backends(args) -> int:
    for n in available():
        print(("* " if n == config.BACKEND else "  ") + n)
    print(f"\nactive: {config.BACKEND}  (override: COG_BRAIN_BACKEND or --backend)")
    return 0


def _reindex(args) -> int:
    from cog_brain import indexer
    if args.backend:
        config.BACKEND = args.backend
    try:
        print(indexer.run(full=args.full))
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


def _inspect_chunks(args) -> int:
    p = (config.VAULT / args.note).resolve()
    if not p.is_relative_to(config.VAULT) or not p.exists():
        print(f"not found: {args.note}", file=sys.stderr)
        return 1
    rel = p.relative_to(config.VAULT).as_posix()
    chunks = chunking.chunks_for(p, rel)
    print(json.dumps({"file_path": rel, "chunk_count": len(chunks), "chunks": [
        {"idx": c["idx"], "heading_path": c["heading_path"], "chars": len(c["text"]),
         "links": c["links"]} for c in chunks]}, ensure_ascii=False, indent=1))
    return 0


def _inspect_query(args) -> int:
    hits = get_backend(args.backend).search(args.query, args.k, tag=args.tag, folder=args.folder)
    for h in hits:
        hp = h.payload.get("heading_path") or ""
        print(f"{h.score:>9.4f}  {h.payload.get('file_path')}" + (f"  [{hp}]" if hp else ""))
    if not hits:
        print("(no hits)")
    return 0


def _mcp_config(args) -> int:
    from cog_brain import harnesses as H
    env = dict(kv.split("=", 1) for kv in args.env)
    spec = H.build_spec(source=args.source, env=env)
    names = [args.harness] if args.harness else sorted(H.HARNESSES)
    for n in names:
        h = H.resolve(n)
        print(f"# {h.doc}")
        print(H.render(h, spec))
    return 0


def _install(args) -> int:
    if args.mode == "code":
        from cog_brain.integration import install_code
        print(json.dumps({"installed": install_code(args.harness, scope=args.scope, keep_mcp=args.keep_mcp,
                                                   opencode_version=args.opencode_version),
                          "note": "Restart the client; review Codex hooks using /hooks if requested."},
                         ensure_ascii=False, indent=1))
        return 0
    from cog_brain import harnesses as H
    env = dict(kv.split("=", 1) for kv in args.env)
    spec = H.build_spec(source=args.source, env=env)
    h = H.resolve(args.harness)
    path = H.target_path(h, args.scope)
    key = H.merge(path, h, spec)
    print(f"wrote {key} -> {path}")
    return 0


def _health(args) -> int:
    from cog_brain import graph
    h = graph.health()
    if args.json:
        print(json.dumps(h, ensure_ascii=False, indent=1))
        return 0
    v = h["verdicts"]
    print(f"pages={h['pages']}  links={h['links']}  avg_degree={h['avg_degree']} ({v['degree']})")
    print(f"orphans={h['orphan_count']} ({h['orphan_rate']:.1%}, {v['orphans']})")
    print(f"main_component={h['main_component_share']:.1%} ({v['connectivity']}), "
          f"disconnected={h['disconnected_pages']}")
    print(f"stale(>{h['thresholds']['stale_days']}d)={h['stale_count']} ({h['stale_rate']:.1%})")
    return 0


def _lint(args) -> int:
    from cog_brain import graph
    r = graph.lint()
    if args.json:
        print(json.dumps(r, ensure_ascii=False, indent=1))
        return 0
    c = r["counts"]
    print(f"pages={r['pages']}  broken={c['broken']}  orphans={c['orphans']}  "
          f"stubs={c['stubs']}  missing_frontmatter={c['missing_frontmatter']}")
    for b in r["broken_links"][:10]:
        print(f"  broken  {b['file_path']}  ->  [[{b['link']}]]")
    for m in r["missing_frontmatter"][:10]:
        print(f"  schema  {m['file_path']}  missing {m['missing']}")
    for o in r["orphans"][:10]:
        print(f"  orphan  {o}")
    for s in r["stubs"][:10]:
        print(f"  stub    {s}")
    return 0


def _normalize(args) -> int:
    from cog_brain import operations
    print(operations.normalize_notes(apply=args.apply))
    return 0


def _graph(args) -> int:
    from cog_brain import graph
    text = graph.export_graphml() if args.export == "graphml" else graph.export_csv()
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"wrote {args.export} -> {args.out}")
    else:
        print(text, end="")
    return 0


def _ingest(args) -> int:
    from cog_brain import ingest
    out = Path(args.to) if args.to else (config.VAULT / "raw")
    print(json.dumps(ingest.import_chats(args.src, out, args.min_words),
                     ensure_ascii=False, indent=1))
    return 0


def _config(args) -> int:
    from cog_brain import config
    print(json.dumps(config.describe(), ensure_ascii=False, indent=1))
    return 0


def _call(args) -> int:
    from cog_brain import Brain
    brain = Brain()
    try:
        fields = json.load(sys.stdin)
        if not isinstance(fields, dict):
            raise ValueError("arguments must be a JSON object")
        result = getattr(brain, args.operation)(**fields)
        print(json.dumps(result, ensure_ascii=False, default=str))
        return 0
    except Exception as error:
        failure = {"error": str(error)}
        if brain.last_error_code():
            failure["code"] = brain.last_error_code()
        print(json.dumps(failure, ensure_ascii=False))
        return 1


def _context(args) -> int:
    from cog_brain import Brain
    result = Brain().context(cwd=args.cwd, query=args.query, project=args.project,
                             budget=args.budget, lexical=args.lexical, max_tokens=args.max_tokens)
    print(json.dumps(result, ensure_ascii=False))
    return 0


def _hook(args) -> int:
    from cog_brain.integration import run_hook
    run_hook(args.harness, max_tokens=args.max_tokens)
    return 0


def serve_simple_http() -> None:
    """Plain JSON API for nvim/curl (`cog-brain --simple-http`): POST /search {"query":..., "k":8}."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from cog_brain import operations

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length", 0))
            req = json.loads(self.rfile.read(n) or b"{}")
            if self.path.rstrip("/") == "/status":
                res = operations.vault_status()
            else:
                res = operations.semantic_search(req.get("query", ""), req.get("k", 8), req.get("tag"),
                                                 req.get("folder"), req.get("chunks_per_note", 1))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(res.encode())
        def log_message(self, *a): pass
    print("simple http on 127.0.0.1:8766")
    HTTPServer(("127.0.0.1", 8766), H).serve_forever()


def _print(text: str) -> int:
    """Print an operation's JSON, or its error text with a non-zero exit."""
    print(text)
    return 1 if errors.is_error(text) else 0


def _promote(args) -> int:
    from cog_brain.api import call_operation
    return _print(call_operation("promote_daily", day=args.day, apply=args.apply))


def _find_similar(args) -> int:
    from cog_brain.api import call_operation
    return _print(call_operation("find_similar", args.text, k=args.k))


def _eval(args, forwarded: list[str]) -> int:
    repo = Path(__file__).resolve().parents[2]
    harness = repo / "tests" / "eval_recall.py"
    if not harness.is_file():
        print("error: eval harness not found")
        return 1
    # A fresh interpreter: config is frozen at import, so --vault/--backend would be
    # silently ignored by a process that already imported cog_brain.config.
    env = dict(os.environ, COG_BRAIN_BACKEND=args.backend) if args.backend else None
    return subprocess.run([sys.executable, str(harness), *forwarded], cwd=repo, env=env).returncode


def _setup(args) -> int:
    from cog_brain.bootstrap import setup
    try:
        result = setup(backend=args.setup_backend, vault=args.vault,
                       dry_run=args.dry_run, no_index=args.no_index)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if isinstance(result.get("index"), dict) and not result["index"]["ok"] else 0
    except Exception as error:
        print(json.dumps({"error": str(error), "hint": "Default SQLite setup needs no Docker or Ollama."},
                         ensure_ascii=False), file=sys.stderr)
        return 1


def main() -> None:
    try:  # let `cog-brain ... | head` terminate without a traceback
        import signal
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    except (ImportError, AttributeError, ValueError):
        pass
    ap = argparse.ArgumentParser(prog="cog-brain", description="cog-brain operator CLI")
    from cog_brain import __version__
    ap.add_argument("--version", action="version", version=__version__)
    ap.add_argument("--backend", default=None, help="override COG_BRAIN_BACKEND")
    sub = ap.add_subparsers(dest="cmd", required=True)

    call = sub.add_parser("call", help="call local API with JSON arguments on stdin (no MCP)")
    call.add_argument("operation", choices=["search", "read", "context", "create", "update", "capture", "project", "handoff",
                                          "list_notes", "outline", "find_related", "backlinks", "normalize",
                                          "find_similar", "promote_daily"])
    context = sub.add_parser("context", help="bounded project context for a task")
    context.add_argument("--cwd", default=str(Path.cwd()))
    context.add_argument("--query", default="")
    context.add_argument("--project")
    context.add_argument("--budget", type=int, default=6000, help="maximum serialized characters")
    context.add_argument("--lexical", action="store_true", help="local retrieval without network services")
    context.add_argument("--max-tokens", type=int,
                         help="also bound the packet in estimated tokens; notes that do not fit are listed under 'dropped'")
    hook = sub.add_parser("hook", help="read a lifecycle event JSON on stdin and emit context")
    hook.add_argument("--harness", choices=["codex", "omp", "pi", "claude-code", "gemini-cli", "cursor", "opencode"], required=True)
    hook.add_argument("--max-tokens", type=int, help="also bound the packet in estimated tokens")

    pr = sub.add_parser("promote", help="move one day's raw captures into durable notes (dry-run unless --apply)")
    pr.add_argument("--day", help="capture day to promote, YYYY-MM-DD (default: yesterday)")
    pr.add_argument("--apply", action="store_true", help="write the notes and refresh the index")

    fs = sub.add_parser("find-similar", help="notes close to a text; check before writing a duplicate")
    fs.add_argument("text")
    fs.add_argument("--k", type=int, default=5, help="how many candidates to return")

    ev = sub.add_parser("eval", help="run the retrieval eval harness (tests/eval_recall.py)")
    ev.add_argument("args", nargs=argparse.REMAINDER, metavar="HARNESS_ARGS",
                    help="passed to the harness, e.g. --vault PATH --backend sqlite")

    setup = sub.add_parser("setup", help="configure the vault and bootstrap optional Qdrant/Ollama services")
    setup.add_argument("--backend", dest="setup_backend", choices=["sqlite", "markdown", "qdrant"], default="sqlite")
    setup.add_argument("--vault", help="existing Markdown vault")
    setup.add_argument("--dry-run", action="store_true", help="show a plan without writing or starting services")
    setup.add_argument("--no-index", action="store_true", help="prepare services/configuration without indexing notes")

    sub.add_parser("status", help="index health (notes on disk vs indexed, staleness)")
    sub.add_parser("config", help="show resolved settings and where each comes from")
    sub.add_parser("doctor", help="diagnose vault, state dir, and the active backend")
    sub.add_parser("backends", help="list memory backends and show the active one")
    sub.add_parser("reindex", help="rebuild the index").add_argument("--full", action="store_true")
    hp = sub.add_parser("health", help="vault health: 4 metrics with thresholds")
    hp.add_argument("--json", action="store_true")

    lp = sub.add_parser("lint", help="broken links, orphans, stubs, missing frontmatter")
    lp.add_argument("--json", action="store_true")

    nz = sub.add_parser("normalize", help="backfill frontmatter into plain notes (dry-run unless --apply)")
    nz.add_argument("--apply", action="store_true", help="write changes and refresh the index")

    gp = sub.add_parser("graph", help="export the wiki-link graph")
    gp.add_argument("--export", choices=["csv", "graphml"], default="csv")
    gp.add_argument("--out")

    ing = sub.add_parser("ingest", help="import external material into the vault")
    isub = ing.add_subparsers(dest="kind", required=True)
    ic = isub.add_parser("chats", help="Claude/ChatGPT export -> one note per conversation")
    ic.add_argument("src")
    ic.add_argument("--to", help="output dir (default <vault>/raw)")
    ic.add_argument("--min-words", type=int, default=150)

    insp = sub.add_parser("inspect", help="retrieval inspection")
    isub = insp.add_subparsers(dest="what", required=True)
    ic = isub.add_parser("chunks", help="show how one note is chunked")
    ic.add_argument("note")
    iq = isub.add_parser("query", help="trace a query: which notes and scores")
    iq.add_argument("query")
    iq.add_argument("-k", type=int, default=10)
    iq.add_argument("--tag")
    iq.add_argument("--folder")

    mc = sub.add_parser("mcp-config", help="print paste-ready MCP config for a harness")
    mc.add_argument("--harness", help="harness name (default: all)")
    mc.add_argument("--source", help="uvx --from source (default: the cog-brain repo)")
    mc.add_argument("--env", action="append", default=[], help="K=V, repeatable")

    ins = sub.add_parser("install", help="write the MCP entry into a harness config")
    ins.add_argument("--harness", required=True)
    ins.add_argument("--scope", choices=["global", "project"], default="global")
    ins.add_argument("--mode", choices=["mcp", "code"], default="mcp")
    ins.add_argument("--keep-mcp", action="store_true", help="keep existing MCP entry enabled in code mode")
    ins.add_argument("--opencode-version", type=int, choices=[1, 2], default=2, help="OpenCode plugin API version (code mode)")
    ins.add_argument("--source")
    ins.add_argument("--env", action="append", default=[], help="K=V, repeatable")

    # `eval` hands its flags to the harness, which decides what they mean; every other
    # command still rejects arguments it does not know.
    a, extra = ap.parse_known_args()
    if extra and a.cmd != "eval":
        ap.error(f"unrecognized arguments: {' '.join(extra)}")
    if a.backend:
        config.BACKEND = a.backend
    if a.cmd == "inspect":
        rc = {"chunks": _inspect_chunks, "query": _inspect_query}[a.what](a)
    elif a.cmd == "ingest":
        rc = _ingest(a)
    elif a.cmd == "eval":
        rc = _eval(a, extra + a.args)
    else:
        rc = {"status": _status, "doctor": _doctor, "backends": _backends,
              "config": _config, "reindex": _reindex, "health": _health, "lint": _lint,
              "graph": _graph, "mcp-config": _mcp_config, "install": _install, "normalize": _normalize,
              "promote": _promote, "find-similar": _find_similar,
              "call": _call, "context": _context, "hook": _hook, "setup": _setup}[a.cmd](a)
    sys.exit(rc)


if __name__ == "__main__":
    main()
