"""MCP is optional: install, Python API, CLI and hooks run without the mcp package;
only the MCP server surface needs the extra."""
import json
import os
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
GIT = "git+https://github.com/cog-sh/cog-brain"
PIN = "mcp>=1,<2"

fails = []


def check(name, cond, detail=""):
    print(("  ok  " if cond else " FAIL ") + name + (f" — {detail}" if detail else ""))
    if not cond:
        fails.append(name)


def run(argv, timeout=120, **kw):
    try:
        return subprocess.run(argv, text=True, capture_output=True, timeout=timeout, **kw)
    except subprocess.TimeoutExpired as e:
        # A server that ignores EOF instead of exiting with the hint; report as a failure.
        return subprocess.CompletedProcess(argv, returncode="timeout", stdout=e.stdout or "",
                                           stderr=e.stderr or "")


def env_for(root: Path) -> dict:
    return dict(os.environ, COG_BRAIN_VAULT=str(root / "vault"),
                COG_BRAIN_STATE_DIR=str(root / "state"),
                COG_BRAIN_SQLITE_DB=str(root / "state" / "sqlite.db"),
                COG_BRAIN_BACKEND="markdown")


# --------------------------------------------------------------------------- packaging metadata

pp = tomllib.loads((ROOT / "pyproject.toml").read_text())
deps = pp["project"]["dependencies"]
opt = pp["project"].get("optional-dependencies", {})
dev = pp.get("dependency-groups", {}).get("dev", [])
check("pyproject: mcp not in project.dependencies", all(not d.startswith("mcp") for d in deps), str(deps))
check("pyproject: mcp in optional-dependencies.mcp", any(d.startswith("mcp") for d in opt.get("mcp", [])),
      str(opt.get("mcp")))
check("pyproject: mcp in the dev group", any(d.startswith("mcp") for d in dev), str(dev))

lock = tomllib.loads((ROOT / "uv.lock").read_text())
entry = next((p for p in lock.get("package", []) if p.get("name") == "cog-brain"), {})
check("lock: cog-brain entry present", bool(entry))
lock_req = [d.get("name") for d in entry.get("dependencies", [])]
check("lock: mcp not a required dependency of cog-brain", "mcp" not in lock_req, str(lock_req))
lock_opt = {k: [d.get("name") for d in v] for k, v in entry.get("optional-dependencies", {}).items()}
check("lock: mcp under optional-dependencies.mcp", "mcp" in lock_opt.get("mcp", []), json.dumps(lock_opt))
lock_dev = {k: [d.get("name") for d in v] for k, v in entry.get("dev-dependencies", {}).items()}
check("lock: mcp under the dev group", "mcp" in lock_dev.get("dev", []), json.dumps(lock_dev))

# --------------------------------------------------------------------------- runtime independence (installed mcp stubbed out)

with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    code = ("import sys; sys.modules['mcp'] = None\n"
            "from cog_brain import Brain\n"
            "import cog_brain.cli, cog_brain.integration, cog_brain.bootstrap, cog_brain.harnesses\n"
            "print('runtime-ok')\n")
    r = run([sys.executable, "-c", code], env=dict(env_for(root), PYTHONPATH=str(SRC)))
    check("api/cli/hooks import with mcp stubbed out",
          r.returncode == 0 and "runtime-ok" in r.stdout, (r.stderr or r.stdout).strip()[:200])

# --------------------------------------------------------------------------- fresh venv without the extra

with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    venv = root / "venv"
    vpy = str(venv / "bin" / "python")
    r = run(["uv", "venv", "--python", "3.12", str(venv)], timeout=180)
    check("venv created", r.returncode == 0, (r.stderr or r.stdout).strip()[-160:])
    env = env_for(root)
    (root / "vault").mkdir()
    (root / "vault" / "alpha-decision.md").write_text(
        "---\ntitle: Alpha decision\ndescription: why alpha\n---\n"
        "alpha was chosen because tests must run offline.\n", encoding="utf-8")

    inst = run(["uv", "pip", "install", "--python", vpy, "--offline", str(ROOT)], timeout=600)
    check("plain install (no extra) succeeds", inst.returncode == 0, (inst.stderr or inst.stdout).strip()[-160:])

    r = run([vpy, "-c", "from cog_brain import Brain; print('api-ok')"], env=env)
    check("venv: Brain imports without mcp", r.returncode == 0 and "api-ok" in r.stdout,
          (r.stderr or r.stdout).strip()[:160])

    r = run([vpy, "-m", "cog_brain.cli", "call", "search"], env=env,
            input='{"query": "alpha", "limit": 5}')
    check("venv: cli call search returns hits",
          r.returncode == 0 and "alpha-decision.md" in r.stdout, r.stdout.strip()[:160])

    r = run([vpy, "-m", "cog_brain.cli", "hook", "--harness", "omp"], env=env,
            input=json.dumps({"cwd": str(root / "vault"), "prompt": "alpha decision"}))
    check("venv: cli hook omp prints context",
          r.returncode == 0 and "local memory is available through Python" in r.stdout, r.stdout.strip()[:160])

    r = run([vpy, "-c", "import cog_brain.server"], env=env)
    check("venv: import cog_brain.server raises ImportError naming the fix",
          r.returncode != 0 and "cog-brain[mcp]" in r.stderr and "Traceback" in r.stderr,
          r.stderr.strip()[-200:])
    for label, argv in [("python -m cog_brain.server", [vpy, "-m", "cog_brain.server"]),
                        ("bare cog-brain", [str(venv / "bin" / "cog-brain")]),
                        ("cog-brain --http", [str(venv / "bin" / "cog-brain"), "--http"])]:
        r = run(argv, env=env, input="", timeout=60)
        check(f"venv: {label} exits 1 with the hint, no traceback",
              r.returncode == 1 and "cog-brain[mcp]" in r.stderr and "Traceback" not in r.stderr,
              (r.stderr or r.stdout).strip()[:200])

    # The plain JSON API (contrib/nvim-second-brain.lua) is not MCP: it needs no extra.
    http = subprocess.Popen([str(venv / "bin" / "cog-brain"), "--simple-http"], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        answer = None
        for _ in range(50):  # waits up to 10 s for 127.0.0.1:8766
            try:
                request = urllib.request.Request(
                    "http://127.0.0.1:8766/search", method="POST",
                    data=json.dumps({"query": "alpha", "k": 3}).encode(),
                    headers={"Content-Type": "application/json"})
                answer = json.loads(urllib.request.urlopen(request, timeout=2).read())
                break
            except OSError:
                time.sleep(0.2)
        check("venv: cog-brain --simple-http answers search without the extra",
              isinstance(answer, list) and any(h.get("file_path") == "alpha-decision.md" for h in answer),
              str(answer)[:160])
    finally:
        http.terminate()
        http.wait(timeout=10)

    r = run([vpy, "-c", "import json; from cog_brain import harnesses as H; "
                        "print(json.dumps(H.launch_argv()))"], env=env)
    argv = json.loads(r.stdout) if r.stdout.strip().startswith("[") else []
    check("harnesses: default launch pins mcp>=1,<2",
          "--with" in argv and argv[argv.index("--with") + 1] == PIN
          and argv[argv.index("--from") + 1] == GIT, r.stdout.strip()[:200])
    r = run([vpy, "-m", "cog_brain.cli", "mcp-config", "--harness", "omp"], env=env)
    check("cli: mcp-config --harness omp pins mcp>=1,<2",
          "--with" in r.stdout and PIN in r.stdout and GIT in r.stdout, r.stdout.strip()[:200])
    r = run([vpy, "-m", "cog_brain.cli", "mcp-config", "--harness", "omp",
             "--source", str(root / "local-src")], env=env)
    check("cli: explicit local source keeps the mcp pin",
          PIN in r.stdout and str(root / "local-src") in r.stdout, r.stdout.strip()[:200])

    inst = run(["uv", "pip", "install", "--python", vpy, "--offline", f"{ROOT}[mcp]"], timeout=600)
    check("install with the [mcp] extra succeeds",
          inst.returncode == 0 and "does not have an extra" not in inst.stderr + inst.stdout,
          (inst.stderr or inst.stdout).strip()[-160:])
    r = run([vpy, "-c", "import mcp, cog_brain.server; print('server-ok')"], env=env)
    check("venv: cog_brain.server imports with the extra", r.returncode == 0 and "server-ok" in r.stdout,
          (r.stderr or r.stdout).strip()[:200])

print()
print("FAILED:" if fails else "ALL PASSED", ", ".join(fails) if fails else "")
sys.exit(1 if fails else 0)
