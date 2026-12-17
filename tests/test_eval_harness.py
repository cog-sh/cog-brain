"""Offline self-check of the eval harness on a synthetic tempdir vault: MRR arithmetic,
latency fields, redaction of the written artifacts, project-scoped vs unscoped recall on a
constructed case, and a clean qdrant skip on a closed port. Never touches the real vault,
the real state dir or the real config."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

TD = Path(tempfile.mkdtemp(prefix="eval-harness-"))
VAULT = TD / "vault"
VAULT.mkdir()
REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
QUERIES = TD / "queries.json"
REPO_DIR = TD / "repo"
REPO_DIR.mkdir()

for key in [k for k in os.environ if k.startswith("COG_BRAIN_")]:
    os.environ.pop(key)  # a stray installed setting must not leak into this check
os.environ["COG_BRAIN_VAULT"] = str(VAULT)
os.environ["COG_BRAIN_STATE_DIR"] = str(TD / "state")
os.environ["COG_BRAIN_SQLITE_DB"] = str(TD / "state" / "sqlite.db")
os.environ["COG_BRAIN_CONFIG"] = str(TD / "none.toml")
os.environ["COG_BRAIN_BACKEND"] = "markdown"
os.environ["COG_BRAIN_QDRANT_URL"] = "http://127.0.0.1:1"  # closed port
os.environ["COG_BRAIN_OLLAMA"] = "http://127.0.0.1:1/api/embed"
sys.path.insert(0, str(SRC))

from cog_brain import frontmatter  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("  ok  " if cond else " FAIL ") + name + (f" — {detail}" if detail else ""))
    if not cond:
        fails.append(name)


def note(rel, fields, body):
    path = VAULT / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(frontmatter.render(fields, body), encoding="utf-8")


# ---------------------------------------------------------------- synthetic vault + golden set
note("hub.md", {"title": "Hub"}, "Index note [[demo-card]] [[zorg]]")
note("demo-card.md", {"title": "Demo project", "type": "project", "project": "demo"},
     "Project demo card. [[zorg]]")
note("repo-card.md", {"title": "Repo demo", "type": "project", "project": "repodemo",
                      "repo": str(REPO_DIR)},
     "Card bound to the benchmark repository.")
note("zorg.md", {"title": "Zorg", "project": "demo"},
     "Zorgflurb deployment checklist: freeze the zorgflurb, then ship.")
# Six decoys that hold every content term of both scoped golden queries while zorg.md misses
# one term each — unscoped top-5 holds only decoys, the project-scoped search holds zorg.md.
for i in range(1, 7):
    note(f"decoy-{i:02d}.md", {"title": f"Zorgflurb decoy {i}"},
         f"Zorgflurb {i}: zorgflurb tuning checklist, zorgflurb rollout and rollback notes.")
for i in range(1, 6):
    note(f"filler-{i}.md", {"title": f"Filler number {i}", "aliases": f"заметка номер {i}"},
         f"Unrelated body number {i} about kayaks, orchards and compilers. " * 4)

ITEMS = [
    {"query": "zorgflurb tuning checklist", "expect": ["zorg.md"], "kind": "lexical"},
    {"query": "filler number 3", "expect": ["filler-3.md"], "kind": "title"},
    {"query": "filler number 4", "expect": ["filler-4.md"], "kind": "title"},
    {"query": "kayaks orchards compilers", "expect": ["filler-1.md"], "kind": "lexical"},
    {"query": "unrelated body about compilers", "expect": ["filler-2.md"], "kind": "lexical"},
    {"query": "компиляторы и орхидеи", "expect": ["filler-5.md"], "kind": "semantic"},
    {"query": "заметки номер пять", "expect": ["filler-5.md"], "kind": "morphology"},
    {"query": "orchard compiler notes", "expect": ["filler-1.md"], "kind": "semantic"},
    {"query": "zorgflurb rollout", "expect": ["zorg.md"], "kind": "lexical"},
    {"query": "filler number 1", "expect": ["filler-1.md"], "kind": "title"},
]
QUERIES.write_text(json.dumps(ITEMS, ensure_ascii=False, indent=1), encoding="utf-8")

# ------------------------------------------------------------------------ MRR arithmetic
_spec = importlib.util.spec_from_file_location("eval_recall", REPO / "tests" / "eval_recall.py")
eval_recall = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(eval_recall)

print("== MRR on a known ranking ==")
records = [{"query": "a", "kind": "title", "rank": 1},
           {"query": "b", "kind": "title", "rank": 3},
           {"query": "c", "kind": "lexical", "rank": None},
           {"query": "d", "kind": "lexical", "rank": 2}]
table = eval_recall._recall(records)
check("title mrr = (1 + 1/3)/2", table["title"]["mrr"] == 0.6667, str(table["title"]))
check("lexical mrr counts a miss as 0", table["lexical"]["mrr"] == 0.25, str(table["lexical"]))
check("overall mrr = (1 + 1/3 + 0 + 1/2)/4", table["overall"]["mrr"] == 0.4583, str(table["overall"]))
check("recall columns survive beside mrr",
      table["title"]["recall@1"] == 0.5 and table["title"]["recall@5"] == 1.0, str(table["title"]))

# ------------------------------------------------- eval_recall run: latency + redaction
print("== eval_recall run: latency and redaction ==")
run = subprocess.run([sys.executable, str(REPO / "tests" / "eval_recall.py"),
                      "--vault", str(VAULT), "--backend", "markdown",
                      "--state-dir", str(TD / "state"), "--queries", str(QUERIES)],
                     capture_output=True, text=True, timeout=300, env=dict(os.environ),
                     cwd=str(REPO))
check("eval_recall exits 0 or 1 (never 2)", run.returncode in (0, 1),
      f"rc={run.returncode}, stderr={run.stderr.strip()[-200:]}")
check("console shows a latency line", "latency: cold" in run.stdout and "warm p50" in run.stdout)
check("console shows the mrr column", "mrr" in run.stdout)
last_run = json.loads((TD / "last_run.json").read_text(encoding="utf-8"))
latency = last_run["latency"]
check("cold latency present and > 0", latency["cold_ms"] > 0, str(latency))
check("warm p50 present and > 0", latency["warm_p50_ms"] > 0, str(latency))
check("warm p95 present and > 0", latency["warm_p95_ms"] > 0, str(latency))
check("mrr in every recall row",
      all("mrr" in row for row in last_run["recall"].values()))
check("items carry only query/kind/rank",
      all(set(item) == {"query", "kind", "rank"} for item in last_run["items"]))
run_text = (TD / "last_run.json").read_text(encoding="utf-8")
check("no tempdir path in last_run.json", str(TD) not in run_text)
check("no home directory in last_run.json", str(Path.home()) not in run_text)
check("vault field is the basename", last_run["vault"] == VAULT.name, last_run["vault"])
check("queries field has no absolute path",
      not os.path.isabs(last_run["queries"]) and last_run["queries"] == "queries.json",
      last_run["queries"])

# ------------------------------------------------------- eval_compare run: 3 backends, skip
_spec_cmp = importlib.util.spec_from_file_location("eval_compare", REPO / "tests" / "eval_compare.py")
eval_compare = importlib.util.module_from_spec(_spec_cmp)
_spec_cmp.loader.exec_module(eval_compare)
gate = getattr(eval_compare, "_fake_opt_in", None)
check("the hybrid leg embeds with the real model unless this check opts into the fake",
      callable(gate) and not gate({}) and gate({"COG_BRAIN_EVAL_FAKE_EMBEDDER": "1"}),
      "no _fake_opt_in gate in eval_compare" if gate is None else str(gate({})))

print("== eval_compare run: backends, scoped recall, qdrant skip ==")
cmp_out = TD / "cmp.json"
run = subprocess.run([sys.executable, str(REPO / "tests" / "eval_compare.py"),
                      "--vault", str(VAULT), "--queries", str(QUERIES),
                      "--state-dir", str(TD / "cmp"), "--out", str(cmp_out),
                      "--repo", str(REPO_DIR), "--collection", "eval_harness_scratch"],
                     capture_output=True, text=True, timeout=900,
                     env=dict(os.environ, COG_BRAIN_EVAL_FAKE_EMBEDDER="1"), cwd=str(REPO))
check("eval_compare exits 0", run.returncode == 0,
      f"rc={run.returncode}, stderr={run.stderr.strip()[-300:]}")
check("console prints one comparison table",
      "backend" in run.stdout and "sqlite-lexical" in run.stdout and "markdown-lexical" in run.stdout)
aggregate = json.loads(cmp_out.read_text(encoding="utf-8"))
backends = aggregate["backends"]
check("three backends ran", sorted(backends) == ["markdown-lexical", "sqlite-hybrid", "sqlite-lexical"],
      str(sorted(backends)))
check("qdrant skipped cleanly on the closed port",
      "qdrant" in aggregate["skipped"] and "Qdrant endpoint" in aggregate["skipped"]["qdrant"]
      and "qdrant" not in backends, str(aggregate.get("skipped", {}).get("qdrant")))
for label in ("sqlite-lexical", "sqlite-hybrid", "markdown-lexical"):
    row = backends[label]
    check(f"{label}: recall table with mrr",
          row["recall"]["overall"]["recall@5"] is not None and "mrr" in row["recall"]["overall"])
    check(f"{label}: latency fields > 0",
          all(row["latency"][k] > 0 for k in ("cold_ms", "warm_p50_ms", "warm_p95_ms")),
          str(row["latency"]))
check("sqlite index build time > 0", backends["sqlite-lexical"]["index_build_seconds"] > 0)
check("markdown needs no index build", backends["markdown-lexical"]["index_build_seconds"] == 0.0)
scoped = backends["sqlite-lexical"]["scoped"]
check("scoped recall beats unscoped on the constructed case",
      scoped["scoped_recall@5"] == 1.0 and scoped["unscoped_recall@5"] == 0.0, str(scoped))
check("unscoped-able items are counted", scoped["n"] >= 1, str(scoped))
lifecycle = backends["sqlite-lexical"]["lifecycle"]
check("lifecycle block has both legs", "hook" in lifecycle and "context_dense" in lifecycle)
check("hook cold and warm > 0", lifecycle["hook"]["cold_ms"] > 0
      and lifecycle["hook"]["warm_p50_ms"] > 0, str(lifecycle["hook"]))
check("dense-context cold and warm > 0", lifecycle["context_dense"]["cold_ms"] > 0
      and lifecycle["context_dense"]["warm_p50_ms"] > 0, str(lifecycle["context_dense"]))
check("packet chars and tokens > 0", lifecycle["hook"]["packet_chars"] > 0
      and lifecycle["hook"]["estimated_tokens"] > 0, str(lifecycle["hook"]))
cmp_text = cmp_out.read_text(encoding="utf-8")
check("no tempdir path in the aggregated JSON", str(TD) not in cmp_text)
check("no home directory in the aggregated JSON", str(Path.home()) not in cmp_text)
check("no note names, queries or top lists in the aggregated JSON",
      all(key not in cmp_text for key in ('"expect"', '"top"', '"query"', '"items"')))

print(f"\n{len(fails)} failure(s); artifacts in {TD}")
sys.exit(1 if fails else 0)
