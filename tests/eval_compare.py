"""Comparative recall/latency benchmark: one frozen vault and golden set, one subprocess
per backend (cog_brain.config freezes at import, so backends cannot share a process).

    uv run python tests/eval_compare.py                         # installed config, frozen golden set
    uv run python tests/eval_compare.py --vault /tmp/v --queries /tmp/v/queries.json \
        --state-dir /tmp/cmp --repo /some/repo --collection cog_brain_eval_scratch

Backends: `sqlite-lexical` (BM25 only), `sqlite-hybrid` (BM25 + sqlite-vec; the dense leg
embeds with the real local fastembed model — the offline self-check opts into a
deterministic fake embedder by setting `COG_BRAIN_EVAL_FAKE_EMBEDDER=1`), `markdown-lexical`
(no index), and `qdrant` — only with `--collection`, only
when the configured Qdrant and Ollama endpoints answer within 2 s (the driver never starts
docker), and never under the configured collection name. `qdrant`'s scratch collection is
deleted again afterwards. The vault is read-only throughout; sqlite indexes are built by
`python -m cog_brain.indexer --full` subprocesses into `--state-dir` (default: a fresh
tempdir).

Metrics per backend: recall@1/5/20 and MRR per kind and overall, cold/warm p50/p95 query
latency, index build time, project-scoped vs unscoped recall@5 (`Brain.search` with the
expected note's `project` frontmatter value or first tag as the project identity), and —
with `--repo` — the lifecycle context-injection cost for `hook_context` (lexical, as
shipped) and `Brain().context(lexical=False)`: cold (fresh process) and warm wall time,
packet chars and estimated tokens.

The console gets one comparison table; `--out` (default: a tempdir file) gets one JSON with
numbers only — no paths, no note names, no query texts.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
BACKENDS = ("sqlite-lexical", "sqlite-hybrid", "markdown-lexical", "qdrant")
PROBE_TIMEOUT = 2.0  # seconds; an endpoint that does not answer in 2 s counts as down
PROMPT = "summarize the project state and the latest verified decisions"

# The spec module is stdlib-only at import (cog_brain is imported lazily inside main),
# so the driver may reuse its golden-set validation without freezing a backend.
_spec = importlib.util.spec_from_file_location("eval_recall", REPO / "tests" / "eval_recall.py")
eval_recall = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(eval_recall)


class BenchError(Exception):
    """One backend's run failed; the others still benchmark."""


def _fake_opt_in(env: dict) -> bool:
    """Only the offline self-check sets this; everyone else benchmarks the real model."""
    return str(env.get("COG_BRAIN_EVAL_FAKE_EMBEDDER", "")).lower() in ("1", "true", "yes")


FAKE_EMBEDDER = '''\
"""Deterministic offline stand-in for the fastembed model (benchmark only)."""
import hashlib
import math


class FakeModel:
    DIM = 64

    def embed(self, texts, batch_size=16):
        return [self._one(t) for t in texts]

    @staticmethod
    def _one(text):
        vector = [0.0] * FakeModel.DIM
        for token in text.split():
            digest = int.from_bytes(hashlib.sha1(token.lower().encode()).digest()[:8], "big")
            vector[digest % FakeModel.DIM] += 1.0
            vector[(digest >> 8) % FakeModel.DIM] += 0.5
        norm = math.sqrt(sum(x * x for x in vector)) or 1.0
        return [x / norm for x in vector]


def install():
    from cog_brain.backends.sqlite import _Embedder
    _Embedder._model = FakeModel()
'''

# Runs a cog_brain script as __main__ with the fake embedder in place: the sqlite-hybrid
# leg must never download an embedding model, in the indexer and the harness alike.
BRIDGE = '''\
"""Install the fake embedder, then run one script as __main__ (benchmark harness only)."""
import os
import runpy
import sys

src, script, *rest = sys.argv[1:]
sys.path.insert(0, src)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fake_embedder
fake_embedder.install()
sys.argv = [script, *rest]
try:
    runpy.run_path(script, run_name="__main__")
except SystemExit as exit_code:
    sys.exit(exit_code.code or 0)
'''

# Measures what the query leg alone cannot show: project-scoped vs unscoped recall and the
# lifecycle context-injection cost. Prints nothing; the result goes to a JSON file, so stray
# library stdout cannot corrupt it.
RUNNER = '''\
"""Benchmark runner: lifecycle cost, then project-scoped vs unscoped recall."""
import json
import os
import sys
import time

src, payload_path, out_path = sys.argv[1:4]
sys.path.insert(0, src)
if os.environ.get("COG_BRAIN_EVAL_FAKE_EMBEDDER", "").lower() in ("true", "1", "yes"):
    import fake_embedder
    fake_embedder.install()
from cog_brain import Brain, chunking, config
from cog_brain.api import estimate_tokens
from cog_brain.backends.markdown import MarkdownBackend
from cog_brain.integration import hook_context

with open(payload_path, encoding="utf-8") as handle:
    data = json.load(handle)
result = {"lifecycle": None, "scoped": None}


def median(samples):
    ordered = sorted(samples)
    return ordered[len(ordered) // 2]


if data.get("repo"):
    brain = Brain()
    started = time.perf_counter()
    packet = brain.context(cwd=data["repo"], query=data["prompt"], budget=6000, lexical=False)
    ctx_cold = (time.perf_counter() - started) * 1000
    ctx_chars = len(json.dumps(packet, ensure_ascii=False))
    ctx_warm = []
    for _ in range(3):
        started = time.perf_counter()
        packet = brain.context(cwd=data["repo"], query=data["prompt"], budget=6000, lexical=False)
        ctx_warm.append((time.perf_counter() - started) * 1000)
    ctx_text = json.dumps(packet, ensure_ascii=False)
    MarkdownBackend().reset()  # the hook leg must pay the cold vault scan itself
    started = time.perf_counter()
    text = hook_context({"cwd": data["repo"], "prompt": data["prompt"], "session_id": "compare-cold",
                         "hook_event_name": "UserPromptSubmit"}, harness="codex")
    hook_cold = (time.perf_counter() - started) * 1000
    hook_warm = []
    for n in range(3):
        started = time.perf_counter()
        text = hook_context({"cwd": data["repo"], "prompt": data["prompt"],
                             "session_id": f"compare-warm-{n}",
                             "hook_event_name": "UserPromptSubmit"}, harness="codex")
        hook_warm.append((time.perf_counter() - started) * 1000)
    result["lifecycle"] = {
        "hook": {"cold_ms": round(hook_cold, 1), "warm_p50_ms": round(median(hook_warm), 1),
                 "packet_chars": len(text), "estimated_tokens": estimate_tokens(text)},
        "context_dense": {"cold_ms": round(ctx_cold, 1), "warm_p50_ms": round(median(ctx_warm), 1),
                          "packet_chars": ctx_chars, "estimated_tokens": estimate_tokens(ctx_text)},
    }


def identity(rel):
    """The project identity an expected note carries: `project` frontmatter or first tag."""
    try:
        fm, _title, tags, _aliases, _body = chunking.parse_note(config.VAULT / rel)
    except Exception:
        return None
    project = str(fm.get("project") or "").strip()
    return project or (str(tags[0]).strip() if tags else None)


rows = []
for item in data["items"]:
    project = identity(item["expect"][0])
    if not project:
        rows.append(None)
        continue
    ranks = {}
    for leg, kwargs in (("unscoped", {}), ("scoped", {"project": project})):
        hits = Brain().search(item["query"], limit=5, **kwargs)["hits"]
        ranks[leg] = next((i for i, hit in enumerate(hits, 1)
                           if hit.get("file_path") in item["expect"]), None)
    rows.append(ranks)
scored = [row for row in rows if row is not None]
if scored:
    result["scoped"] = {"n": len(scored), "not_scoped": len(rows) - len(scored),
                        "scoped_recall@5": round(sum(row["scoped"] is not None for row in scored) / len(scored), 4),
                        "unscoped_recall@5": round(sum(row["unscoped"] is not None for row in scored) / len(scored), 4)}
with open(out_path, "w", encoding="utf-8") as handle:
    json.dump(result, handle, ensure_ascii=False)
'''


def _probe_config(env: dict) -> dict:
    """vault/qdrant/ollama/collection as a fresh subprocess resolves them."""
    code = ("import json, sys; sys.path.insert(0, sys.argv[1]); "
            "from cog_brain import config; "
            "print(json.dumps({'vault': str(config.VAULT), 'qdrant': config.QDRANT_URL, "
            "'ollama': config.OLLAMA, 'collection': config.COLLECTION}))")
    run = subprocess.run([sys.executable, "-c", code, str(SRC)], env=env,
                         capture_output=True, text=True, timeout=120)
    if run.returncode != 0:
        raise BenchError(f"cannot resolve the installed config: {run.stderr.strip()[-300:]}")
    return json.loads(run.stdout)


def _reachable(url: str) -> bool:
    """True when the endpoint answers at all (any HTTP status counts, 405 included)."""
    try:
        with urllib.request.urlopen(url, timeout=PROBE_TIMEOUT):
            return True
    except urllib.error.HTTPError:
        return True
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _env(base: dict, *, backend: str, state: Path, collection: str | None = None,
         sqlite_vec: bool | None = None) -> dict:
    env = dict(base)
    env["COG_BRAIN_BACKEND"] = backend
    env["COG_BRAIN_STATE_DIR"] = str(state)
    env["COG_BRAIN_SQLITE_DB"] = str(state / "sqlite.db")
    env["PYTHONPATH"] = os.pathsep.join([str(SRC), env.get("PYTHONPATH", "")]).rstrip(os.pathsep)
    if collection:
        env["COG_BRAIN_COLLECTION"] = collection
    if sqlite_vec is not None:
        env["COG_BRAIN_SQLITE_VEC"] = str(sqlite_vec).lower()
    return env


def _run(cmd: list[str], env: dict, timeout: int, what: str,
         ok_codes: tuple[int, ...] = (0,)) -> float:
    """Run one subprocess, return its wall time in seconds; other exits are fatal.

    The recall eval exits 1 when recall is below the proposed floor — a result, not a
    failure: the benchmark reads the written report either way."""
    started = time.perf_counter()
    try:
        run = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout, cwd=REPO)
    except subprocess.TimeoutExpired as error:
        raise BenchError(f"{what} timed out after {timeout}s") from error
    if run.returncode not in ok_codes:
        raise BenchError(f"{what} failed ({run.returncode}): {run.stderr.strip()[-300:]}")
    return time.perf_counter() - started


def _backend_name(label: str) -> str:
    return "sqlite" if label.startswith("sqlite") else \
        ("markdown" if label.startswith("markdown") else "qdrant")


def _build_index(label: str, env: dict, helpers: Path) -> float:
    """Wall seconds of the `indexer --full` subprocess; markdown has nothing to build."""
    if label not in ("sqlite-lexical", "sqlite-hybrid", "qdrant"):
        return 0.0
    if label == "sqlite-hybrid" and _fake_opt_in(env):  # the fake embedder must be in place before indexing
        cmd = [sys.executable, str(helpers / "bridge.py"), str(SRC),
               str(SRC / "cog_brain" / "indexer.py"), "--full"]
    else:
        cmd = [sys.executable, "-m", "cog_brain.indexer", "--full"]
    return _run(cmd, env, timeout=1800, what=f"{label} index build")


def _bench(label: str, args, base: dict, helpers: Path) -> dict:
    """One backend end to end; every step in its own subprocess."""
    fake = _fake_opt_in(base)
    bdir = args.state_dir / label
    bdir.mkdir(parents=True, exist_ok=True)
    for name, text in ((("fake_embedder.py", FAKE_EMBEDDER), ("bridge.py", BRIDGE)) if fake
                       else (("bridge.py", BRIDGE),)) + (("runner.py", RUNNER),):
        (helpers / name).write_text(text, encoding="utf-8")
    queries_copy = bdir / "queries.json"
    queries_copy.write_bytes(args.queries.read_bytes())
    env = _env(base, backend=_backend_name(label), state=bdir / "state",
               sqlite_vec={"sqlite-lexical": False, "sqlite-hybrid": True}.get(label),
               collection=args.collection if label == "qdrant" else None)
    metrics: dict = {"index_build_seconds": round(_build_index(label, env, helpers), 3)}

    recall_cmd = ([sys.executable, str(helpers / "bridge.py"), str(SRC),
                   str(REPO / "tests" / "eval_recall.py"), "--queries", str(queries_copy)]
                  if label == "sqlite-hybrid" and fake else
                  [sys.executable, str(REPO / "tests" / "eval_recall.py"), "--queries", str(queries_copy)])
    try:
        _run(recall_cmd, env, timeout=1800, what=f"{label} recall eval", ok_codes=(0, 1))
        report = json.loads((bdir / "last_run.json").read_text(encoding="utf-8"))
    except (BenchError, OSError, ValueError) as error:
        raise BenchError(f"recall eval failed: {error}") from None
    metrics["recall"] = report["recall"]
    metrics["latency"] = report["latency"]
    metrics["notes_indexed"] = report["index"].get("notes_indexed")

    if args.repo:
        payload = bdir / "payload.json"
        payload.write_text(json.dumps({"repo": str(args.repo), "prompt": PROMPT,
                                       "items": [{"query": i["query"], "expect": i["expect"],
                                                  "kind": i["kind"]} for i in args.items]}),
                           encoding="utf-8")
        runner_out = bdir / "runner.json"
        try:
            _run([sys.executable, str(helpers / "runner.py"), str(SRC), str(payload), str(runner_out)],
                 env, timeout=900, what=f"{label} lifecycle/scoped runner")
            extra = json.loads(runner_out.read_text(encoding="utf-8"))
        except (BenchError, OSError, ValueError) as error:
            raise BenchError(f"lifecycle/scoped runner failed: {error}") from None
        metrics.update(extra)
    return metrics


def _cleanup_collection(env: dict) -> None:
    code = ("import sys; sys.path.insert(0, sys.argv[1]); "
            "from cog_brain.backends import get_backend; get_backend().reset()")
    subprocess.run([sys.executable, "-c", code, str(SRC)], env=env, capture_output=True,
                   text=True, timeout=120)


def _fmt(value, spec: str) -> str:
    if value is None:
        return "-"
    return format(value, spec) if spec else str(value)


def _row(label: str, metrics: dict) -> list[tuple]:
    """One table row of (value, format-spec) cells; skipped backends render as dashes."""
    if metrics.get("skipped"):
        return [(label, None)] + [("-", None)] * 13
    recall = metrics["recall"]["overall"]
    latency = metrics["latency"]
    scoped = metrics.get("scoped")
    hook = (metrics.get("lifecycle") or {}).get("hook")
    ctx = (metrics.get("lifecycle") or {}).get("context_dense")
    return [(label, None), (recall["recall@1"], ".3f"), (recall["recall@5"], ".3f"),
            (recall["recall@20"], ".3f"), (recall["mrr"], ".3f"),
            (latency["cold_ms"], ".1f"), (latency["warm_p50_ms"], ".1f"),
            (latency["warm_p95_ms"], ".1f"), (metrics["index_build_seconds"], ".3f"),
            (scoped and scoped["scoped_recall@5"], ".3f"),
            (scoped and scoped["unscoped_recall@5"], ".3f"),
            (hook and hook["cold_ms"], ".0f"), (ctx and ctx["cold_ms"], ".0f"),
            (hook and hook["estimated_tokens"], "d")]


def _footnotes(results: dict) -> None:
    for label, metrics in results.items():
        if metrics.get("skipped"):
            print(f"  {label}: skipped — {metrics['reason']}")
        elif metrics.get("scoped") and metrics["scoped"]["not_scoped"]:
            print(f"  {label}: {metrics['scoped']['not_scoped']} of "
                  f"{metrics['scoped']['n'] + metrics['scoped']['not_scoped']} golden items have no "
                  f"project identity and are not scoped")


def _print_table(results: dict) -> None:
    cols = [("backend", None), ("r@1", ".3f"), ("r@5", ".3f"), ("r@20", ".3f"), ("mrr", ".3f"),
            ("cold_ms", ".1f"), ("p50_ms", ".1f"), ("p95_ms", ".1f"), ("build_s", ".3f"),
            ("scope@5", ".3f"), ("plain@5", ".3f"), ("hook_ms c/p50", ".0f"),
            ("ctx_ms c/p50", ".0f"), ("pkt_tok", "d")]
    rows = [(label, _row(label, metrics)) for label, metrics in results.items()]
    widths = [max(len(col[0]), *(len(_fmt(row[1][i][0], row[1][i][1])) for row in rows))
              for i, col in enumerate(cols)]
    print("  ".join(col[0].rjust(w) for col, w in zip(cols, widths)))
    for _label, row in rows:
        print("  ".join(_fmt(value, spec).rjust(w) for (value, spec), w in zip(row, widths)))
    _footnotes(results)


def _qdrant_skip(args, probe: dict) -> str | None:
    """Why qdrant cannot be benchmarked, or None when it can."""
    if not args.collection:
        return "requires --collection (a scratch collection); the configured one is refused"
    if args.collection == probe["collection"]:
        return "refused: that is the configured collection name"
    if not _reachable(probe["qdrant"]):
        return f"Qdrant endpoint did not answer within {PROBE_TIMEOUT:.0f}s"
    if not _reachable(probe["ollama"]):
        return f"Ollama embedding endpoint did not answer within {PROBE_TIMEOUT:.0f}s"
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--vault", help="vault root (default: the installed config)")
    parser.add_argument("--queries", type=Path, default=eval_recall.GOLDEN_SET,
                        help="frozen golden set (default: ~/.config/cog-brain/eval/queries.json; private, never tracked)")
    parser.add_argument("--state-dir", type=Path,
                        help="index root for the benchmarked backends (default: a fresh tempdir)")
    parser.add_argument("--out", type=Path,
                        help="aggregated JSON file (default: <tempdir>/compare.json)")
    parser.add_argument("--repo", help="repository for the lifecycle context-injection cost")
    parser.add_argument("--collection", help="scratch Qdrant collection; required to benchmark qdrant")
    args = parser.parse_args(argv)
    args.state_dir = (args.state_dir or Path(tempfile.mkdtemp(prefix="eval-compare-"))).resolve()
    args.state_dir.mkdir(parents=True, exist_ok=True)
    args.out = args.out or args.state_dir / "compare.json"

    base = dict(os.environ)
    if args.repo:
        repo = Path(args.repo).expanduser().resolve()
        if not repo.is_dir():
            print(f"error: --repo {args.repo} is not a directory", file=sys.stderr)
            return 2
        args.repo = repo
    try:
        probe = _probe_config(base)
        vault = Path(args.vault).expanduser().resolve() if args.vault else Path(probe["vault"])
        if not vault.is_dir():
            print(f"error: vault {vault} does not exist", file=sys.stderr)
            return 2
        base["COG_BRAIN_VAULT"] = str(vault)
        args.items = eval_recall._load(args.queries)
    except (BenchError, eval_recall.EvalError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    missing = sorted({rel for item in args.items for rel in item["expect"]
                      if not (vault / rel).is_file()})
    if missing:
        print(f"error: {len(missing)} expected notes are not in the vault {vault}: "
              + "; ".join(missing[:5]), file=sys.stderr)
        return 2

    helpers = Path(tempfile.mkdtemp(prefix="eval-compare-helpers-"))
    results: dict = {}
    for label in BACKENDS:
        try:
            if label == "qdrant":
                skip = _qdrant_skip(args, probe)
                if skip:
                    results[label] = {"skipped": True, "reason": skip}
                    continue
            results[label] = _bench(label, args, base, helpers)
        except BenchError as error:
            results[label] = {"skipped": True, "reason": str(error)}

    # The qdrant scratch collection is deleted again, whatever happened to its benchmark.
    if args.collection and not results["qdrant"].get("skipped"):
        _cleanup_collection(_env(base, backend="qdrant",
                                 state=args.state_dir / "qdrant" / "state", collection=args.collection))

    aggregate = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "n_queries": len(args.items),
        "queries_sha256": hashlib.sha256(args.queries.read_bytes()).hexdigest(),
        "backends": {label: metrics for label, metrics in results.items()
                     if not metrics.get("skipped")},
        "skipped": {label: metrics["reason"] for label, metrics in results.items()
                    if metrics.get("skipped")},
    }
    args.out.write_text(json.dumps(aggregate, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"cog-brain eval compare: vault={vault.name} queries={eval_recall._repo_rel(args.queries)} "
          f"({len(args.items)} items), state root {args.state_dir}")
    _print_table(results)
    print(f"aggregated numbers written to {args.out}")
    return 0 if any(not metrics.get("skipped") for metrics in results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
