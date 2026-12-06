"""frontmatter inference (chunking) + normalize backfill (operations) against a synthetic vault."""
import json
import os
import sys
import tempfile
from pathlib import Path

TD = tempfile.mkdtemp()
os.environ["COG_BRAIN_VAULT"] = TD
os.environ["COG_BRAIN_BACKEND"] = "markdown"
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cog_brain import chunking, graph, operations  # noqa: E402

V = Path(TD)
fails = []


def check(name, cond, detail=""):
    print(("  ok  " if cond else " FAIL ") + name + (f" — {detail}" if detail else ""))
    if not cond:
        fails.append(name)


(V / "bare-h1.md").write_text("# Заголовок заметки\n\nПервое предложение тела.\nВторая строка.\n", encoding="utf-8")
(V / "bare-noh1.md").write_text("Просто текст без заголовка.\n", encoding="utf-8")
(V / "partial.md").write_text('---\ntitle: Частичная\n# комментарий\n---\n\nТело частичной.\n', encoding="utf-8")
(V / "full.md").write_text('---\ntitle: Полная\ndescription: Есть описание\n'
                           'date: 2026-01-01\nupdated: 2026-01-01\ntype: concept\n---\n\nТело полной.\n', encoding="utf-8")
(V / "bad.md").write_text('---\ntitle: [unclosed\n---\n\nТело.\n', encoding="utf-8")
(V / "linker.md").write_text("# Линкер\n\nsee [[bare-h1]] and [[Заголовок заметки]]\n", encoding="utf-8")

# --- inference ---
_, title, _, _, _ = chunking.parse_note(V / "bare-h1.md")
check("H1 title fallback", title == "Заголовок заметки", str(title))
ch = chunking.chunks_for(V / "bare-h1.md", "bare-h1.md")[0]
check("inferred description", ch["description"] == "Первое предложение тела.", ch["description"])
check("description in embed_text", "Первое предложение тела." in ch["embed_text"])

_, title2, _, _, _ = chunking.parse_note(V / "bare-noh1.md")
check("stem title fallback", title2 == "bare-noh1", str(title2))
check("inferred description, no H1",
      chunking.chunks_for(V / "bare-noh1.md", "bare-noh1.md")[0]["description"] == "Просто текст без заголовка.")

_, title3, _, _, _ = chunking.parse_note(V / "partial.md")
check("fm title wins", title3 == "Частичная", str(title3))
check("partial: description inferred",
      chunking.chunks_for(V / "partial.md", "partial.md")[0]["description"] == "Тело частичной.")
check("full: description kept",
      chunking.chunks_for(V / "full.md", "full.md")[0]["description"] == "Есть описание")

# H1 title must not break stem-based link resolution; H1 itself becomes resolvable
idx = graph.link_index()
check("stem link resolves for bare note", idx.get("bare-h1") == "bare-h1.md", str(idx.get("bare-h1")))
check("H1 title link resolves", idx.get("заголовок заметки") == "bare-h1.md")

# --- normalize dry-run (bare-h1, bare-noh1, partial, linker need fills; full is complete; bad is skipped) ---
res = json.loads(operations.normalize_notes())
check("dry-run: no writes", (V / "bare-h1.md").read_text(encoding="utf-8").startswith("# Заголовок"))
check("dry-run: changed count", res["changed"] == 4, json.dumps(res["notes"], ensure_ascii=False))
check("dry-run: bad skipped",
      res["skipped"] and res["skipped"][0]["file_path"] == "bad.md", json.dumps(res["skipped"], ensure_ascii=False)[:120])
check("dry-run: full untouched",
      "full.md" not in [n["file_path"] for n in res["notes"]])

# --- normalize apply ---
res2 = json.loads(operations.normalize_notes(apply=True))
check("apply: changed count", res2["changed"] == 4, json.dumps(res2["notes"], ensure_ascii=False))
raw = (V / "bare-h1.md").read_text(encoding="utf-8")
check("apply: frontmatter added", raw.startswith("---\n"), raw[:60])
check("apply: title filled", "Заголовок заметки" in raw.split("---")[1], raw[:200])
check("apply: body preserved", "Первое предложение тела." in raw)
check("apply: type filled", "zettel" in raw)
praw = (V / "partial.md").read_text(encoding="utf-8")
check("apply: comment preserved", "# комментарий" in praw, praw[:200])
check("apply: original title kept", "Частичная" in praw)
check("apply: description filled", "description:" in praw)

# idempotent
res3 = json.loads(operations.normalize_notes(apply=True))
check("apply: idempotent", res3["changed"] == 0, json.dumps(res3, ensure_ascii=False)[:120])

# nothing inferable (heading + code only): not reported, not rewritten; invalid UTF-8: skipped, untouched
(V / "nonprose.md").write_text("---\ntitle: T\ndate: 2026-01-01\nupdated: 2026-01-01\ntype: zettel\n---\n\n# T\n\n```\ncode\n```\n",
                               encoding="utf-8")
(V / "bin.md").write_bytes(b"\xff\xfe\x00no frontmatter\n")
res4 = json.loads(operations.normalize_notes(apply=True))
touched = [n["file_path"] for n in res4["notes"]]
check("non-prose note not reported", "nonprose.md" not in touched, json.dumps(res4, ensure_ascii=False)[:200])
check("non-prose note untouched", (V / "nonprose.md").read_text(encoding="utf-8").startswith("---\ntitle: T\n"))
check("invalid UTF-8 skipped", "bin.md" in [s["file_path"] for s in res4["skipped"]], json.dumps(res4["skipped"], ensure_ascii=False))
check("invalid UTF-8 untouched", (V / "bin.md").read_bytes() == b"\xff\xfe\x00no frontmatter\n")

# malformed untouched
check("apply: bad untouched",
      (V / "bad.md").read_text(encoding="utf-8") == '---\ntitle: [unclosed\n---\n\nТело.\n')

print("\n" + ("FAILURES: " + ", ".join(fails) if fails else "all ok"))
sys.exit(1 if fails else 0)