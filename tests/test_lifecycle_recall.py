"""Offline check of the F9 decision in hook_context: a lifecycle hook must use the
configured backend's index when it is an sqlite index that has run, and keep the lexical
vault scan otherwise (no index yet, or a non-sqlite backend). Qdrant must never open a
network connection from the hook. Synthetic tempdir vault, never the real config."""
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
ROOT = Path(tempfile.mkdtemp()).resolve()
V = ROOT / "vault"
V.mkdir()
STATE = ROOT / "state"
os.environ["COG_BRAIN_VAULT"] = str(V)
os.environ["COG_BRAIN_STATE_DIR"] = str(STATE)
os.environ["COG_BRAIN_SQLITE_DB"] = str(STATE / "sqlite.db")
os.environ["COG_BRAIN_SQLITE_VEC"] = "false"
os.environ["COG_BRAIN_CONFIG"] = str(ROOT / "none.toml")
os.environ["COG_BRAIN_OLLAMA"] = "http://127.0.0.1:1/api/embed"
os.environ["COG_BRAIN_QDRANT_URL"] = "http://127.0.0.1:1"
sys.path.insert(0, str(SRC))

from cog_brain import frontmatter  # noqa: E402
from cog_brain.backends import get_backend  # noqa: E402
from cog_brain.backends.sqlite import SqliteBackend  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("  ok  " if cond else " FAIL ") + name + (f" — {detail}" if detail else ""))
    if not cond:
        fails.append(name)


def note(rel, fields, body):
    path = V / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(frontmatter.render(fields, body), encoding="utf-8")


REPO = ROOT / "repo"
REPO.mkdir()
note("hub.md", {"title": "Hub", "aliases": ["Центр"]}, "Existing hub [[knowledge]]")
note("knowledge.md", {"title": "Knowledge", "project": "demo"}, "знание поиск индекс [[hub]]")
# The card bound to the synthetic repository, so the hook's retrieval block runs at all.
note("demo.md", {"title": "Demo", "type": "project", "project": "demo", "repo": str(REPO)},
     "Project demo card. [[knowledge]]")

HOOKS = 0


def hook(event=None):
    """The packet a lifecycle hook emits for this repository."""
    global HOOKS
    HOOKS += 1
    from cog_brain.integration import hook_context
    event = {"cwd": str(REPO), "prompt": "поиск индекс",
             "session_id": f"f9-{HOOKS}", "hook_event_name": "UserPromptSubmit", **(event or {})}
    text = hook_context(event, harness="omp")
    return json.loads(text.split("\n", 1)[1])  # a fixed instruction line, then the packet


def set_backend(name):
    os.environ["COG_BRAIN_BACKEND"] = name
    import cog_brain.integration as integration
    integration.config.BACKEND = name
    from cog_brain import operations
    operations.backend._state = __import__("threading").local()


set_backend("sqlite")

# ---------------------------------------------------------------- no index yet: lexical scan
print("== sqlite, index never ran ==")
packet = hook()
check("no index: retrieval stays lexical", "lexical retrieval" in packet["warnings"], str(packet["warnings"]))
check("no index: the reported index backend is markdown", packet["index"]["backend"] == "markdown",
      str(packet["index"]))

# --------------------------------------------------------------- sqlite index that ran: index
print("== sqlite, index ran ==")
get_backend().sync()
check("the index ran and is ready", SqliteBackend().status()["last_run"] is not None)
packet = hook()
check("index ran: hook_context uses the configured backend's index",
      packet["index"]["backend"] == "sqlite" and "lexical retrieval" not in packet["warnings"],
      f"backend={packet['index']['backend']} warnings={packet['warnings']}")

# --------------------------------------------------------------------- markdown: lexical scan
print("== markdown backend ==")
set_backend("markdown")
packet = hook()
check("markdown: the hook is the lexical scan itself",
      "lexical retrieval" in packet["warnings"] and packet["index"]["backend"] == "markdown",
      f"backend={packet['index']['backend']} warnings={packet['warnings']}")

# ---------------------------------------------------- qdrant: lexical, no backend connection
print("== qdrant backend opens no connection ==")
set_backend("qdrant")
with mock.patch("cog_brain.backends.get_backend",
                side_effect=AssertionError("the hook must not construct a qdrant backend")):
    packet = hook()
check("qdrant: hook stays lexical and never calls get_backend", "lexical retrieval" in packet["warnings"],
      str(packet["warnings"]))

print("\n" + ("FAILURES: " + ", ".join(fails) if fails else "all ok"))
sys.exit(1 if fails else 0)
