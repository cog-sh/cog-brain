"""Retrieval baseline: records the CURRENT behaviour of `operations.semantic_search` on a temp
sqlite vault (BM25/FTS5), so later retrieval changes can be compared against it.

Every check passes when the behaviour is merely observed; only exceptions, error strings and an
empty result for the plain lexical query fail. Observed values are printed — keep them."""
import json
import os
import sys
import tempfile
from pathlib import Path

TD = tempfile.mkdtemp()
os.environ["COG_BRAIN_VAULT"] = TD
os.environ["COG_BRAIN_BACKEND"] = "sqlite"
os.environ["COG_BRAIN_STATE_DIR"] = TD
os.environ["COG_BRAIN_SQLITE_DB"] = str(Path(TD) / "index.db")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cog_brain import operations  # noqa: E402

V = Path(TD)
fails = []


def check(name, cond, detail=""):
    print(("  ok  " if cond else " FAIL ") + name + (f" — {detail}" if detail else ""))
    if not cond:
        fails.append(name)


def search(query, k=8):
    """Parsed hits; a returned error string is reported as a failure, not raised."""
    raw = operations.semantic_search(query, k=k)
    if raw.startswith(("error:", "not found:")):
        raise AssertionError(f"semantic_search({query!r}) returned {raw!r}")
    return json.loads(raw)


NOTES = {
    "monitoring.md": (
        "---\ntitle: Мониторинг\ndescription: Решение по мониторингу и дашбордам\n"
        "tags: [infra]\n---\n\n# Мониторинг\n\n"
        "Принято решение по мониторингу: метрики собирает VictoriaMetrics.\n"
        "См. [[Alerting]] и [[Runbook]].\n"),
    "alerting.md": (
        "---\ntitle: Alerting\ndescription: Правила оповещения\n---\n\n# Alerting\n\n"
        "Alert rules live in Grafana; see [[Мониторинг]].\n"),
    "runbook.md": (
        "---\ntitle: Runbook\ndescription: Что делать при сбое\n---\n\n# Runbook\n\n"
        "При сбое сначала проверь дашборды, потом [[Alerting]].\n"),
    "deploy.md": (
        "---\ntitle: Deployment checklist\ndescription: Порядок выката\n---\n\n"
        "# Deployment checklist\n\nDeploy canary first, then promote the release.\n"),
    "orphan-stub.md": (
        "---\ntitle: Квоты в kubernetes\ndescription: Заглушка\n---\n\n"
        "# Квоты в kubernetes\n\nTBD: limits и requests.\n"),
    "snippet.md": (
        "---\ntitle: Snippet\ndescription: Только код\n---\n\n# Snippet\n\n"
        "```bash\npromtool check rules alerting.yaml\n```\n"),
}
for rel, text in NOTES.items():
    (V / rel).write_text(text, encoding="utf-8")

summary = operations.run_indexer(full=True)
print(f"index: {summary}")
check("indexer ran", not summary.startswith("error:"), summary)


def paths(hits):
    return [h["file_path"] for h in hits]


# --- (a) morphology: inflected query against a note with a different inflection ---
try:
    a = search("решения по мониторингу")
    check("a. morphology «решения по мониторингу» vs «решение по мониторингу»", True,
          f"hits={paths(a)} target_hit={'monitoring.md' in paths(a)}")
except Exception as e:  # noqa: BLE001
    check("a. morphology", False, repr(e))

# --- (b) stopwords: do «и», «в», «на», «the» change the hit count? ---
try:
    base = search("решение мониторинг")
    with_sw = search("решение и в на the мониторинг")
    scores_base = {h["file_path"]: h["score"] for h in base}
    scores_sw = {h["file_path"]: h["score"] for h in with_sw}
    check("b. stopwords", True,
          f"plain={len(base)} {scores_base} | with_stopwords={len(with_sw)} {scores_sw} | "
          f"count_changed={len(base) != len(with_sw)} order_changed={paths(base) != paths(with_sw)}")
except Exception as e:  # noqa: BLE001
    check("b. stopwords", False, repr(e))

# --- (c) exact key set of every hit (before `why` is added) ---
try:
    c = search("дашборды", k=8)
    keysets = sorted({tuple(sorted(h)) for h in c})
    check("c. hit key set", bool(keysets), " | ".join(",".join(ks) for ks in keysets))
except Exception as e:  # noqa: BLE001
    check("c. hit key set", False, repr(e))

# --- (d) an orphan stub (no inbound links) is retrievable ---
try:
    d = search("квоты kubernetes")
    check("d. orphan stub retrievable", True,
          f"hits={paths(d)} orphan_hit={'orphan-stub.md' in paths(d)}")
except Exception as e:  # noqa: BLE001
    check("d. orphan stub retrievable", False, repr(e))

# --- (e) a code-fence-only note is not returned for a prose query ---
try:
    e1 = search("canary release")
    check("e. code-fence note absent for prose query", True,
          f"hits={paths(e1)} code_note_returned={'snippet.md' in paths(e1)}")
except Exception as e:  # noqa: BLE001
    check("e. code-fence note", False, repr(e))

# --- the plain lexical query must return something ---
try:
    plain = search("мониторинг")
    check("plain lexical query «мониторинг» returns hits", bool(plain), f"hits={paths(plain)}")
except Exception as e:  # noqa: BLE001
    check("plain lexical query", False, repr(e))

print(f"\n{len(fails)} failed" if fails else "\nall ok")
sys.exit(1 if fails else 0)
