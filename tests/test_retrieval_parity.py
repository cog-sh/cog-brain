"""Retrieval parity on a synthetic vault: Brain.search and operations.semantic_search must be
one ranking pipeline — same hit order and the same `why` evidence — and the CLI and the MCP
adapter must surface the same ranking. A project-scoped search must not starve behind other
projects' stronger notes. Offline: tempdir vault, sqlite backend with the dense layer off."""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

TD = Path(tempfile.mkdtemp())
VAULT = TD / "vault"
VAULT.mkdir()
(TD / "state").mkdir()
os.environ["COG_BRAIN_VAULT"] = str(VAULT)
os.environ["COG_BRAIN_BACKEND"] = "sqlite"
os.environ["COG_BRAIN_STATE_DIR"] = str(TD / "state")
os.environ["COG_BRAIN_SQLITE_DB"] = str(TD / "state" / "sqlite.db")
os.environ["COG_BRAIN_CONFIG"] = str(TD / "none.toml")
os.environ["COG_BRAIN_SQLITE_VEC"] = "false"
os.environ.pop("COG_BRAIN_RERANKER", None)
SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from cog_brain import Brain, config, frontmatter, operations, server  # noqa: E402
from cog_brain.backends.markdown import MarkdownBackend  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("  ok  " if cond else " FAIL ") + name + (f" — {detail}" if detail else ""))
    if not cond:
        fails.append(name)


def note(rel, body, **fields):
    path = VAULT / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(frontmatter.render(fields, body), encoding="utf-8")
    return path


def brain_hits(q, k, **kw):
    return Brain().search(q, limit=k, max_chars=100_000, **kw)["hits"]


def semantic_hits(q, k, **kw):
    return json.loads(operations.semantic_search(q, k=k, **kw))


def cli(operation, fields, **env_over):
    env = dict(os.environ, PYTHONPATH=str(SRC))
    env.update({key: str(value) for key, value in env_over.items()})
    return subprocess.run([sys.executable, "-m", "cog_brain.cli", "call", operation],
                          input=json.dumps(fields), text=True, capture_output=True, timeout=120, env=env)


def mcp_call(name, arguments):
    """(text, is error) of one tool call through the FastMCP registry, without stdio."""
    result = asyncio.run(server.mcp.call_tool(name, arguments))
    blocks = result.content if hasattr(result, "content") else result
    return blocks[0].text, bool(getattr(result, "isError", False))


WHY = {"matched_terms", "lexical_rank", "dense_rank", "fused_score", "via"}
QUERY = "сигнал фильтр частота"  # dedicated terms: no other note in this vault carries them
QUERIES = ("решение по мониторингу", "метрики", "зетов", QUERY, "deploy canary")

# A long two-section note stays in several chunks; the ties are equal-BM25 by construction.
LONG_BODY = ("# Долгая заметка\n\n## Раздел первый\n\n"
             + "Решение по мониторингу и метрики собраны в таблицу. " * 120
             + "\n\n## Раздел второй\n\n"
             + "Метрики и решение по мониторингу проверены дежурным. " * 120)
note("long.md", LONG_BODY, title="Долгая заметка")
note("monitoring.md", "Решение по мониторингу: метрики собирает VictoriaMetrics.\n", title="Мониторинг")
for letter in "abc":
    note(f"tie-{letter}.md", "Проверка зетов.\n", title=f"Заметка {letter}")
note("body-hits.md", "Решение о мониторинге. Решение и мониторинг. Решение, мониторинг.\n", title="Заметки")
note("title-hit.md", "Кратко.\n", title="Решение по мониторингу")
# Project starvation: 60 notes of other projects match every query term, the three P notes one each.
for i in range(60):
    note(f"other-{i:02d}.md", f"Сигнал и фильтр: частота дискретизации, выпуск {i}.\n",
         title=f"Другая {i}", project=f"other-{i // 10}")
for rel, term in (("p1.md", "сигнал"), ("p2.md", "фильтр"), ("p3.md", "частота")):
    note(rel, f"Запись про {term}, ровная длина строки заметки.\n", title=f"Заметка P {rel}", project="P")
note("p-card.md", "Карта проекта: прочие задачи без терминов запроса.\n",
     title="Проект P", type="project", project="P")
note("q-card.md", "Совсем другой проект и тоже без терминов запроса.\n",
     title="Проект Q", type="project", project="Q")

summary = operations.run_indexer(full=True)
check("indexer ran", not summary.startswith("error:"), summary)

# ------------------------------------------------------------------- ranking parity

print("== ranking parity, reranker off ==")
for q in QUERIES:
    for k in (1, 3, 5, 8):
        hits, sem = brain_hits(q, k), semantic_hits(q, k)
        check(f"order parity: {q!r} k={k}",
              [h["file_path"] for h in hits] == [h["file_path"] for h in sem],
              f"{[h['file_path'] for h in hits]} vs {[h['file_path'] for h in sem]}")
        mismatch = [(a["file_path"], sorted(a.get("why") or {}), sorted(b.get("why") or {}))
                    for a, b in zip(hits, sem) if a.get("why") != b.get("why")]
        check(f"why parity: {q!r} k={k}", not mismatch, str(mismatch[:1]))

sample = brain_hits("решение по мониторингу", 5)
check("every unscoped hit carries non-empty why",
      bool(sample) and all(WHY <= set(h.get("why", {})) and h["why"].get("via") for h in sample),
      str([(h["file_path"], sorted(h.get("why") or {})) for h in sample]))

# ------------------------------------------------------------------- MCP parity

print("== MCP parity ==")
text, is_error = mcp_call("semantic_search", {"query": "решение по мониторингу", "k": 5})
check("mcp semantic_search matches the Python order",
      not is_error and [h["file_path"] for h in json.loads(text)]
      == [h["file_path"] for h in semantic_hits("решение по мониторингу", 5)], text[:200])
text, is_error = mcp_call("semantic_search", {"query": QUERY, "k": 5})
check("mcp semantic_search matches Brain.search order",
      not is_error and [h["file_path"] for h in json.loads(text)] == [h["file_path"] for h in brain_hits(QUERY, 5)],
      text[:200])
text, is_error = mcp_call("context", {"project": "P", "query": QUERY, "budget": 8000})
packet = json.loads(text)
scoped = brain_hits(QUERY, 5, project="P")
check("mcp context notes match the scoped Brain.search order and carry why",
      not is_error and [n["file_path"] for n in packet["notes"]] == [h["file_path"] for h in scoped]
      and bool(packet["notes"]) and all("why" in n for n in packet["notes"]), text[:300])

# ------------------------------------------------------------------- CLI parity

print("== CLI parity ==")
result = cli("search", {"query": "решение по мониторингу", "limit": 5, "max_chars": 100_000})
cli_hits = json.loads(result.stdout).get("hits", [])
check("cli call search matches the in-process order",
      result.returncode == 0 and [h["file_path"] for h in cli_hits]
      == [h["file_path"] for h in brain_hits("решение по мониторингу", 5)], result.stdout[:200])
result = cli("context", {"project": "P", "query": QUERY, "budget": 8000})
packet = json.loads(result.stdout)
check("cli call context notes carry why",
      result.returncode == 0 and packet.get("notes") and all("why" in n for n in packet["notes"]),
      result.stdout[:300])

# ------------------------------------------------------------------- project scoping

print("== project scoping ==")
V2 = TD / "vault2"
V2.mkdir()
(TD / "state2").mkdir()
for rel in ("p1.md", "p2.md", "p3.md"):
    shutil.copy(VAULT / rel, V2 / rel)
seed = cli("create", {"file_path": "seed.md", "title": "Seed", "content": "Стартовая заметка без терминов запроса [[p1]]",
                      "description": "Синхронизация индекса второго хранилища"},
           COG_BRAIN_VAULT=str(V2), COG_BRAIN_STATE_DIR=str(TD / "state2"), COG_BRAIN_SQLITE_DB=str(TD / "state2" / "sqlite.db"))
check("second vault indexed", seed.returncode == 0 and json.loads(seed.stdout).get("created") == "seed.md", seed.stdout[:200])
alone = cli("search", {"query": QUERY, "limit": 5, "max_chars": 100_000},
            COG_BRAIN_VAULT=str(V2), COG_BRAIN_STATE_DIR=str(TD / "state2"), COG_BRAIN_SQLITE_DB=str(TD / "state2" / "sqlite.db"))
alone_paths = [h["file_path"] for h in json.loads(alone.stdout).get("hits", [])]
check("project search is not starved by stronger notes of other projects",
      [h["file_path"] for h in scoped] == alone_paths == ["p1.md", "p2.md", "p3.md"],
      f"scoped={[h['file_path'] for h in scoped]} alone={alone_paths}")
check("scoped hits carry non-empty why",
      bool(scoped) and all(WHY <= set(h.get("why", {})) and h["why"].get("via") for h in scoped),
      str([(h["file_path"], sorted(h.get("why") or {})) for h in scoped]))
scoped1 = brain_hits(QUERY, 1, project="P")
check("project search with limit=1 lists the best P note",
      [h["file_path"] for h in scoped1] == alone_paths[:1], str([h["file_path"] for h in scoped1]))
check("a project without matching notes returns []", brain_hits(QUERY, 5, project="Q") == [], "")
MarkdownBackend().reset()
lex = brain_hits(QUERY, 5, project="P", lexical=True)
check("lexical project search is not starved either",
      [h["file_path"] for h in lex] == ["p1.md", "p2.md", "p3.md"], str([h["file_path"] for h in lex]))

# ------------------------------------------------------------------- reranker parity

print("== reranker parity ==")
RQ = "решение по мониторингу"
with patch.object(config, "RERANKER", "lexical"):
    for k in (3, 5):
        hits, sem = brain_hits(RQ, k), semantic_hits(RQ, k)
        check(f"order parity, reranker on: k={k}",
              [h["file_path"] for h in hits] == [h["file_path"] for h in sem],
              f"{[h['file_path'] for h in hits]} vs {[h['file_path'] for h in sem]}")
        mismatch = [(a["file_path"], sorted(a.get("why") or {}), sorted(b.get("why") or {}))
                    for a, b in zip(hits, sem) if a.get("why") != b.get("why")]
        check(f"why parity, reranker on: k={k}", not mismatch, str(mismatch[:1]))
    order = [h["file_path"] for h in brain_hits(RQ, 5)]
    check("reranker: title-hit beats body-hit on Brain.search too",
          order.index("title-hit.md") < order.index("body-hits.md")
          and "rerank_score" in (brain_hits(RQ, 1)[0].get("why") or {}), str(order))

# ------------------------------------------------------------------- reranker setting parity

print("== unsupported reranker ==")
with patch.object(config, "RERANKER", "qwen3-reranker"):
    raw = operations.semantic_search(RQ, k=3)
    try:
        Brain().search(RQ, limit=3)
        refusal = ""
    except ValueError as error:
        refusal = str(error)
    check("an unsupported reranker is refused the same way by both surfaces",
          raw.startswith("error: COG_BRAIN_RERANKER=") and refusal == raw, f"{refusal!r} vs {raw!r}")


class Counting:
    """Backend stand-in that records the size of every search it is asked for."""
    def __init__(self, inner):
        self.inner, self.sizes = inner, []

    def search(self, query, k, **options):
        self.sizes.append(k)
        return self.inner.search(query, k, **options)

    def count(self):
        return self.inner.count()


print("== scoping cost ==")
counting = Counting(operations.backend)
kept = operations.rank_candidates("зетов", 5, backend=counting, keep=lambda p: False)  # 3 matches, none kept
check("a query the backend has exhausted ends the scoped fetch after one call",
      kept == [] and len(counting.sizes) == 1, str(counting.sizes))

print(f"\n{'FAILED: ' + ', '.join(fails) if fails else 'ALL PASSED'} ({len(fails)} failed)")
sys.exit(1 if fails else 0)
