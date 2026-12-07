"""Agent surface on a synthetic vault: error codes, token-budgeted context, CLI subcommands
and MCP parity with the Python API. Never touches personal notes."""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
ROOT = Path(tempfile.mkdtemp()).resolve()
V = ROOT / "vault"
V.mkdir()
os.environ["COG_BRAIN_VAULT"] = str(V)
os.environ["COG_BRAIN_STATE_DIR"] = str(ROOT / "state")
os.environ["COG_BRAIN_SQLITE_DB"] = str(ROOT / "state" / "sqlite.db")
os.environ["COG_BRAIN_BACKEND"] = "markdown"
sys.path.insert(0, str(SRC))

from cog_brain import Brain, errors, frontmatter, server  # noqa: E402
from cog_brain.api import MIN_TOKENS, call_operation, estimate_tokens  # noqa: E402
from cog_brain.backends.markdown import MarkdownBackend  # noqa: E402
from cog_brain.integration import hook_context  # noqa: E402

fails = []
hooks = 0


def check(name, cond, detail=""):
    print(("  ok  " if cond else " FAIL ") + name + (f" — {detail}" if detail else ""))
    if not cond:
        fails.append(name)


def note(name, fields, body):
    path = V / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(frontmatter.render(fields, body), encoding="utf-8")
    return path


def cli(*args, stdin=None, entry="cog_brain.cli"):
    """One console entry point in a fresh process against this vault."""
    return subprocess.run([sys.executable, "-m", entry, *args], input=stdin, text=True,
                          capture_output=True, timeout=120, env=dict(os.environ, PYTHONPATH=str(SRC)))


def mcp_call(name, arguments):
    """(text, is error) of one tool call through the FastMCP registry, without stdio."""
    result = asyncio.run(server.mcp.call_tool(name, arguments))
    blocks = result.content if hasattr(result, "content") else result
    return blocks[0].text, bool(getattr(result, "isError", False))


def tokens(packet):
    return estimate_tokens(json.dumps(packet, ensure_ascii=False))


def raised(call):
    try:
        call()
    except ValueError as error:
        return str(error)
    return ""


def root_notes():
    return sorted(p.name for p in V.glob("*.md"))


def context(**options):
    MarkdownBackend().reset()  # the lexical backend caches a vault scan for two seconds
    return brain.context(cwd=repo, budget=16_000, lexical=True, **options)


def hook(**options):
    """The packet a lifecycle hook emits for this repository."""
    global hooks
    hooks += 1
    event = {"cwd": str(repo), "prompt": "поиск индекс", "session_id": f"session-{hooks}-{options}",
             "hook_event_name": "UserPromptSubmit"}
    text = hook_context(event, harness="codex", **options)
    return json.loads(text.split("\n", 1)[1])  # a fixed instruction line, then the packet


note("hub.md", {"title": "Hub", "aliases": ["Центр"]}, "Existing hub [[knowledge]]")
note("knowledge.md", {"title": "Knowledge", "project": "demo"}, "verified knowledge [[hub]]")
(V / "broken.md").write_text("---\ntitle: [broken\n---\n[[hub]]", encoding="utf-8")
repo, repo2 = ROOT / "repo", ROOT / "repo2"
for path in (repo, repo2):
    path.mkdir()
brain = Brain()
PARA = "Проверенное знание про поиск и индекс. "
brain.project("demo.md", "Demo", cwd=repo, description="Project demo", auto_index=False,
              content="## Goal\nДержать [[knowledge]]\n\n## Current state\n" + PARA * 6)
for i in (1, 2, 3):
    note(f"n{i}.md", {"title": f"N{i}", "project": "demo"},
         f"Поиск номер {i}. " + "знание поиск индекс " * (4 - i) + "[[hub]]")

# --------------------------------------------------------------------------- error codes
print("== error codes ==")
check("description is required -> E_DESCRIPTION_REQUIRED",
      errors.code_of("error: description is required — one sentence, it is the RAG chunk title") == "E_DESCRIPTION_REQUIRED")
check("a missing note -> E_NOT_FOUND", errors.code_of("not found: a.md") == "E_NOT_FOUND")
check("text that is not a classified error has no code",
      errors.code_of("error: something no registry knows") is None and errors.code_of('{"ok": true}') is None)
check("a fresh client has no error code", brain.last_error_code() is None)
knowledge = (V / "knowledge.md").read_text(encoding="utf-8")
for code, call in (
        ("E_DESCRIPTION_REQUIRED", lambda: brain.create("x.md", "T", "body [[hub]]", auto_index=False)),
        ("E_NO_RESOLVED_LINK", lambda: brain.create("lonely.md", "L", "no link [[no-such-note]]", description="d",
                                                    auto_index=False)),
        ("E_NO_RESOLVED_LINK", lambda: brain.update("knowledge.md", content="no link at all",
                                                    expected_hash=brain.read("knowledge.md")["revision"],
                                                    auto_index=False)),
        ("E_EXISTS", lambda: brain.create("hub.md", "Hub", "[[knowledge]]", description="d", auto_index=False)),
        ("E_CONFLICT", lambda: brain.update("knowledge.md", content="Replacement [[hub]]", expected_hash="stale",
                                            auto_index=False)),
        ("E_SYSTEM_FOLDER", lambda: brain.update("90-meta/x.md", title="t", auto_index=False)),
        ("E_PATH_ESCAPES", lambda: brain.read("../outside.md")),
        ("E_NOT_FOUND", lambda: brain.read("nope.md")),
        ("E_LIMIT", lambda: brain.list_notes(limit=0)),
        ("E_MALFORMED_YAML", lambda: brain.update("broken.md", content="addition", append=True, auto_index=False)),
        ("E_TEXT_REQUIRED", lambda: brain.find_similar("   ")),
        ("E_BAD_DATE", lambda: brain.promote_daily(day="yesterday")),
        ("E_BAD_DATE", lambda: brain.list_notes(as_of="soon"))):
    text = raised(call)
    check(f"{code} is raised as the unchanged message", text.startswith(("error:", "not found:"))
          and brain.last_error_code() == code, f"{text[:90]!r} -> {brain.last_error_code()}")
check("the rejected writes changed nothing",
      not (V / "x.md").exists() and not (V / "lonely.md").exists()
      and (V / "knowledge.md").read_text(encoding="utf-8") == knowledge
      and (V / "broken.md").read_text(encoding="utf-8") == "---\ntitle: [broken\n---\n[[hub]]")
text = raised(lambda: brain.update("knowledge.md", auto_index=False))
check("an error without a code clears the previous one",
      text.startswith("error:") and brain.last_error_code() is None, text[:90])
text = raised(lambda: brain.update("knowledge.md", content="Replacement [[hub]]", auto_index=False))
check("a guard raised by the client itself also clears the previous code",
      "expected_hash" in text and brain.last_error_code() is None, text[:90])

# --------------------------------------------------------------------------- token budget
print("== token budget ==")
check("estimator: Cyrillic / 2.2, the rest / 4, rounded up",
      estimate_tokens("а" * 22) == 10 and estimate_tokens("a" * 40) == 10
      and estimate_tokens("а" * 11 + "bb") == 6)
full = context(query="поиск индекс")
ranked = [hit["file_path"] for hit in full["notes"]]
check("retrieval ranks the three project notes", len(ranked) == 3, str(ranked))
check("without max_tokens the packet is unchanged and reports nothing dropped", "dropped" not in full)
kept_counts = []
for budget in (10_000, 340, 300, MIN_TOKENS):
    out = context(query="поиск индекс", max_tokens=budget)
    kept = [hit["file_path"] for hit in out.get("notes", [])]
    lost = [item["file_path"] for item in out.get("dropped", [])]
    kept_counts.append(len(kept))
    parts = (([out["card"]] if out.get("card") else []) + out.get("notes", []))
    fits = tokens(out) <= budget and sum(estimate_tokens(part["text"]) for part in parts) <= budget
    named = kept + lost == ranked if "notes" in out else "Context exceeds budget" in out["warnings"]
    check(f"max_tokens={budget}: packet fits the budget and names what it dropped", fits and named,
          f"{tokens(out)} tokens, kept {kept}, dropped {lost}")
check("a smaller budget keeps fewer ranked notes, down to the minimal packet",
      kept_counts[0] == len(ranked) and kept_counts[-1] == 0
      and kept_counts == sorted(kept_counts, reverse=True) and kept_counts[1] < len(ranked), str(kept_counts))
check("a budget below the floor is rejected",
      raised(lambda: brain.context(cwd=repo, max_tokens=MIN_TOKENS - 1)) == f"max_tokens must be at least {MIN_TOKENS}")
packet = hook(max_tokens=340)
check("lifecycle hook honors max_tokens", tokens(packet) <= 340 and packet["dropped"], str(packet.get("dropped")))
check("lifecycle hook without max_tokens is unchanged", "dropped" not in hook())

# --------------------------------------------------------------------------- MCP parity
print("== MCP parity ==")
tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
check("MCP exposes capture, handoff, project, context, find_similar",
      {"capture", "handoff", "project", "context", "find_similar"} <= set(tools), str(sorted(tools)))
text, is_error = mcp_call("capture", {"content": "raw idea from MCP", "source": "test"})
captured = json.loads(text)
check("MCP capture appends to today's daily", not is_error and captured["duplicate"] is False
      and (V / captured["file_path"]).is_file(), text[:160])
text, is_error = mcp_call("capture", {"content": "raw idea from MCP", "source": "test", "event_id": "e1"})
text, again = mcp_call("capture", {"content": "raw idea from MCP", "source": "test", "event_id": "e1"})
check("MCP capture is idempotent per event_id", not again and json.loads(text)["duplicate"] is True, text[:160])
text, is_error = mcp_call("project", {"file_path": "second.md", "title": "Second", "cwd": str(repo2),
                                      "content": "Goal [[hub]]", "description": "Second card", "auto_index": False})
check("MCP project creates a card bound to its repository", not is_error
      and json.loads(text)["created"] == "second.md" and brain.context(cwd=repo2)["card"]["file_path"] == "second.md",
      text[:160])
text, is_error = mcp_call("handoff", {"file_path": "nope.md", "state": "s", "next_step": "n"})
check("MCP handoff on a missing card returns the error text", is_error and text.startswith("not found:"), text)
text, is_error = mcp_call("handoff", {"file_path": "second.md", "state": "State via MCP", "next_step": "Step via MCP",
                                      "verification": "checked", "auto_index": False})
card = brain.read("second.md")["text"]
check("MCP handoff updates the operational sections", not is_error and "State via MCP" in card
      and "Step via MCP" in card and "checked" in card, text[:160])
text, is_error = mcp_call("project", {"file_path": "My Card.md", "title": "T", "cwd": str(repo2), "content": "x",
                                      "description": "d"})
check("MCP project keeps the write guards", is_error and text.startswith("error:"), text)
MarkdownBackend().reset()
text, is_error = mcp_call("context", {"cwd": str(repo), "query": "поиск индекс", "lexical": True, "max_tokens": 340})
packet = json.loads(text)
check("MCP context honors max_tokens", not is_error and tokens(packet) <= 340 and packet["dropped"], text[:200])
MarkdownBackend().reset()
text, is_error = mcp_call("find_similar", {"text": "знание поиск индекс", "k": 3})
similar = json.loads(text)["similar"]
check("MCP find_similar lists close notes best first", not is_error and similar
      and "n1.md" in {item["file_path"] for item in similar} and similar[0]["score"] == 1.0
      and len(similar) <= 3 and set(similar[0]) == {"file_path", "title", "score", "retracted"}
      and [item["score"] for item in similar] == sorted((item["score"] for item in similar), reverse=True),
      text[:300])

# --------------------------------------------------------------------------- CLI
print("== CLI ==")
help_text = cli("--help").stdout
check("--help lists promote, find-similar and eval",
      all(word in help_text for word in ("promote", "find-similar", "eval")), help_text[-400:])
for command, flags in (("promote", ("--day", "--apply")), ("find-similar", ("--k",)),
                       ("eval", ("--vault PATH --backend sqlite",))):
    result = cli(command, "--help")
    check(f"{command} --help names its arguments",
          result.returncode == 0 and all(flag in result.stdout for flag in flags), result.stdout[-300:])
check("call offers find_similar and promote_daily",
      all(op in cli("call", "--help").stdout for op in ("find_similar", "promote_daily")))
for command in ("promote", "find-similar", "eval"):
    result = cli(command, "--help", entry="cog_brain.server")
    check(f"`cog-brain {command}` reaches the CLI, not the MCP server",
          result.returncode == 0 and "usage:" in result.stdout, (result.stdout + result.stderr)[-200:])

result = cli("context", "--cwd", str(repo), "--query", "поиск индекс", "--lexical", "--max-tokens", "340")
packet = json.loads(result.stdout)
check("context --max-tokens bounds the packet", result.returncode == 0 and tokens(packet) <= 340
      and packet["dropped"], result.stdout[:200])
result = cli("call", "context", stdin=json.dumps({"cwd": str(repo), "query": "поиск индекс", "lexical": True,
                                                   "max_tokens": 340}))
packet = json.loads(result.stdout)
check("call context accepts max_tokens", result.returncode == 0 and tokens(packet) <= 340 and packet["dropped"],
      result.stdout[:200])
result = cli("call", "create", stdin=json.dumps({"file_path": "x.md", "title": "T", "content": "body [[hub]]"}))
failure = json.loads(result.stdout)
check("call reports the stable code next to the unchanged error text",
      result.returncode == 1 and failure["code"] == "E_DESCRIPTION_REQUIRED"
      and failure["error"].startswith("error: description is required"), result.stdout)
check("the rejected call wrote nothing", not (V / "x.md").exists())
result = cli("hook", "--harness", "omp", "--max-tokens", "340",
             stdin=json.dumps({"cwd": str(repo), "prompt": "поиск индекс"}))
packet = json.loads(result.stdout.split("\n", 1)[1])
check("hook --max-tokens bounds the emitted packet", result.returncode == 0 and tokens(packet) <= 340
      and packet["dropped"], result.stdout[:200])

for label, result in (("find-similar", cli("find-similar", "знание поиск индекс", "--k", "3")),
                      ("call find_similar", cli("call", "find_similar",
                                                stdin=json.dumps({"text": "знание поиск индекс", "k": 3})))):
    similar = json.loads(result.stdout)["similar"]
    check(f"{label} returns the candidates as JSON", result.returncode == 0 and similar
          and similar[0]["score"] == 1.0 and len(similar) <= 3, result.stdout[:200])
check("an operation this build lacks is reported, with its code",
      call_operation("no_such_operation") == "error: not available in this build"
      and errors.code_of("error: not available in this build") == "E_UNAVAILABLE")

brain.capture("Сырая заметка про поиск и индекс")
day = date.today().isoformat()
before = root_notes()
result = cli("promote", "--day", day)
plan = json.loads(result.stdout)
check("promote is a dry run by default", result.returncode == 0 and plan["applied"] is False
      and plan["day"] == day and plan["candidates"] and all("similar" in c for c in plan["candidates"])
      and root_notes() == before, result.stdout[:300])
result = cli("promote", "--day", day, "--apply")
done = json.loads(result.stdout)
check("promote --apply runs for the day", result.returncode == 0 and done["applied"] is True
      and done["day"] == day, result.stdout[:300])
result = cli("promote", "--day", "2000-01-01")
check("promote of a day without a capture note is a not-found error",
      result.returncode == 1 and result.stdout.startswith("not found:"), result.stdout)

# The harness lives in the repository's tests dir, not in the package: a copy without it says so.
installed = ROOT / "installed"
shutil.copytree(SRC / "cog_brain", installed / "cog_brain", ignore=shutil.ignore_patterns("__pycache__"))
result = subprocess.run([sys.executable, "-m", "cog_brain.cli", "eval"], text=True, capture_output=True, timeout=120,
                        input="", env=dict(os.environ, PYTHONPATH=str(installed)))
check("eval without the harness says so",
      result.returncode == 1 and result.stdout.strip() == "error: eval harness not found", result.stdout + result.stderr[-300:])
if (SRC.parent / "tests" / "eval_recall.py").is_file():
    result = cli("eval", "--vault", str(V), "--backend", "markdown")
    output = result.stdout + result.stderr
    check("eval runs the repository harness on this vault", result.returncode in (0, 1, 2)
          and "Traceback" not in output and "SyntaxError" not in output, output[-300:])
    result = cli("eval", "--backend", "not-a-backend")
    check("eval hands a known flag to the harness", result.returncode == 2
          and "invalid choice: 'not-a-backend'" in result.stderr, result.stderr[-300:])
    result = cli("eval", "--definitely-not-a-harness-flag")
    check("eval hands an unknown flag to the harness", result.returncode == 2
          and "unrecognized arguments: --definitely-not-a-harness-flag" in result.stderr, result.stderr[-300:])
    result = cli("status", "--bogus")
    check("every other command still rejects an unknown argument", result.returncode == 2
          and "unrecognized arguments: --bogus" in result.stderr, result.stderr[-200:])

print("\n" + ("FAILURES: " + ", ".join(fails) if fails else "all ok"))
sys.exit(1 if fails else 0)
