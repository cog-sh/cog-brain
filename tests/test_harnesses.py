"""Harness emitter: every dialect renders, TOML merge keeps foreign tables."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from cog_brain import harnesses as H  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("  ok  " if cond else " FAIL ") + name + (f" — {detail}" if detail else ""))
    if not cond:
        fails.append(name)


spec = H.build_spec(source="git+https://example.com/x", env={"COG_BRAIN_VAULT": "~/V"})
KEY = {H.FMT_MCPSERVERS: "mcpServers", H.FMT_VSCODE: "servers", H.FMT_OPENCODE: "mcp"}

for name in sorted(H.HARNESSES):
    h = H.resolve(name)
    text = H.render(h, spec)
    check(f"render {name}", bool(text.strip()))
    if h.fmt == H.FMT_CODEX:
        check(f"{name} toml table", f"[mcp_servers.{H.NAME}]" in text)
        check(f"{name} toml env table", f"[mcp_servers.{H.NAME}.env]" in text)
    else:
        d = json.loads(text)
        entry = d[KEY[h.fmt]][H.NAME]
        check(f"{name} key {KEY[h.fmt]}", H.NAME in d[KEY[h.fmt]])
        if h.fmt == H.FMT_OPENCODE:
            check(f"{name} command is an array", isinstance(entry["command"], list), str(entry["command"]))
        else:
            check(f"{name} has command+args", entry.get("command") and entry.get("args"))

check("alias claude -> claude-code", H.resolve("claude").name == "claude-code")
check("pi is independent", H.resolve("pi").global_path == "~/.pi/agent/mcp.json")
try:
    H.resolve("nope")
    check("unknown harness raises", False)
except KeyError:
    check("unknown harness raises", True)

# every emitted launcher pins the runtime mcp dependency, whatever the source points at
check("default argv pins mcp>=1,<2",
      H.launch_argv() == ["uvx", "--with", "mcp>=1,<2", "--from",
                          "git+https://github.com/cog-sh/cog-brain", H.NAME],
      str(H.launch_argv()))
local = H.launch_argv(source="/tmp/local-repo")
check("local source preserved and pinned", "--with" in local and local[local.index("--with") + 1] == "mcp>=1,<2"
      and local[local.index("--from") + 1] == "/tmp/local-repo", str(local))
gitv = H.launch_argv(source="git+https://example.com/x")
check("git source preserved and pinned", "--with" in gitv and gitv[gitv.index("--with") + 1] == "mcp>=1,<2"
      and gitv[gitv.index("--from") + 1] == "git+https://example.com/x", str(gitv))
src = str(Path(__file__).resolve().parents[1] / "src")
envr = subprocess.run([sys.executable, "-c",
                       "import json, sys; sys.path.insert(0, sys.argv[1]); "
                       "from cog_brain import harnesses; print(json.dumps(harnesses.launch_argv()))", src],
                      capture_output=True, text=True, timeout=60,
                      env=dict(os.environ, COG_BRAIN_MCP_SOURCE="git+https://example.com/env"))
envv = json.loads(envr.stdout or "[]")
check("env override source preserved", "--from" in envv and envv[envv.index("--from") + 1] == "git+https://example.com/env",
      envr.stdout.strip() or envr.stderr.strip()[:120])
check("env override still pins mcp", "--with" in envv and envv[envv.index("--with") + 1] == "mcp>=1,<2",
      envr.stdout.strip())

with tempfile.TemporaryDirectory() as td:
    p = Path(td) / "config.toml"
    p.write_text(f'[other]\nx = 1\n\n[mcp_servers.{H.NAME}]\ncommand = "old"\n')
    H.merge(p, H.resolve("codex"), spec)
    body = p.read_text()
    check("codex keeps foreign table", "[other]" in body)
    check("codex has exactly one cog-brain block", body.count(f"[mcp_servers.{H.NAME}]") == 1, body)
    check("codex updated the command", '"old"' not in body and '"uvx"' in body)

with tempfile.TemporaryDirectory() as td:
    p = Path(td) / "mcp.json"
    H.merge(p, H.resolve("cursor"), spec)
    H.merge(p, H.resolve("cursor"), spec)
    d = json.loads(p.read_text())
    check("json merge is idempotent", list(d["mcpServers"]) == [H.NAME], str(list(d)))

print()
print("FAILED:" if fails else "ALL PASSED", ", ".join(fails) if fails else "")
sys.exit(1 if fails else 0)
