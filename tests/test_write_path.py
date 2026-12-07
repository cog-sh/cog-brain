"""write-path safety in operations: find_similar, the advisory similarity of write_note,
promote_daily, list_notes date filters and bulk-write backups, against a synthetic vault."""
import json
import os
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

TD = Path(tempfile.mkdtemp())
os.environ["COG_BRAIN_VAULT"] = str(TD / "vault")
os.environ["COG_BRAIN_STATE_DIR"] = str(TD / "state")
os.environ["COG_BRAIN_BACKEND"] = "markdown"
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cog_brain import Brain, frontmatter, operations  # noqa: E402
from cog_brain.backends.base import Hit  # noqa: E402

V = Path(os.environ["COG_BRAIN_VAULT"])
(V / "daily").mkdir(parents=True)
fails = []


def check(name, cond, detail=""):
    print(("  ok  " if cond else " FAIL ") + name + (f" — {detail}" if detail else ""))
    if not cond:
        fails.append(name)


def seed(name, fields, body):
    path = V / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(frontmatter.render(fields, body), encoding="utf-8")


def text(name):
    return (V / name).read_text(encoding="utf-8")


def meta(name):
    return frontmatter.parse(frontmatter.split(text(name))[0])


def root_notes():
    return sorted(p.name for p in V.glob("*.md"))


NEAR = "Postgres advisory locks are released at the end of the session, not on commit"
seed("hub.md", {"title": "Hub"}, "Existing hub of the synthetic vault.")
seed("advisory-locks.md", {
    "title": "Advisory locks live until session end", "type": "zettel", "status": "seedling",
    "date": "2026-01-01", "updated": "2026-01-02", "tags": ["postgres"], "description": NEAR},
    "A session-level advisory lock survives every commit and disappears when the session ends. [[hub]]")
seed("lock-timeouts.md", {
    "title": "Advisory lock timeouts", "type": "zettel", "status": "seedling",
    "date": "2026-01-03", "updated": "2026-01-03",
    "description": "Postgres advisory locks are checked with lock_timeout before the session ends"},
    "Set lock_timeout so a stuck pg_advisory_lock fails fast. [[hub]]")
seed("old-claim.md", {
    "title": "Old renewal claim", "type": "zettel", "status": "seedling",
    "date": "2026-01-01", "updated": "2026-01-05", "retracted": True, "superseded_by": ["[[hub]]"],
    "description": "Retracted claim: certbot standalone renewal works behind the panel"},
    "certbot standalone renewal could not bind port 80. [[hub]]")
operations.index_now()

# --- find_similar ---
res = json.loads(operations.find_similar(NEAR))
check("find_similar: only key is `similar`", list(res) == ["similar"])
first, second = res["similar"][0], res["similar"][1]
check("find_similar: near-duplicate ranks first",
      first["file_path"] == "advisory-locks.md" and first["score"] == 1.0,
      json.dumps(res["similar"], ensure_ascii=False))
check("find_similar: partial overlap ranks below it",
      second["file_path"] == "lock-timeouts.md" and 0.45 <= second["score"] < 0.9, str(second["score"]))
check("find_similar: item keys", set(first) == {"file_path", "title", "score", "retracted"})
check("find_similar: k bounds the list",
      json.loads(operations.find_similar(NEAR, k=1))["similar"] == [first])
res = json.loads(operations.find_similar("certbot standalone renewal could not bind port 80"))
check("find_similar: a retracted note stays listable and says so",
      res["similar"][0]["file_path"] == "old-claim.md" and res["similar"][0]["retracted"] is True,
      json.dumps(res, ensure_ascii=False))
check("find_similar: nothing shared, nothing listed",
      json.loads(operations.find_similar("Quarterly budget review for the design team")) == {"similar": []})
check("find_similar: bad arguments are error strings",
      operations.find_similar(NEAR, k=0).startswith("error:") and operations.find_similar("  ").startswith("error:"))


class _BareBackend:
    """A hit shape with nothing but `file_path`: the similarity must not depend on more."""
    def search(self, text, k, **options):
        return [Hit(payload={"file_path": "advisory-locks.md"}, score=0.0)]


real_backend, operations.backend = operations.backend, _BareBackend()
bare = json.loads(operations.find_similar(NEAR))["similar"]
operations.backend = real_backend
check("find_similar: reads only file_path from a hit",
      [i["file_path"] for i in bare] == ["advisory-locks.md"] and bare[0]["score"] == 1.0
      and bare[0]["retracted"] is False, json.dumps(bare, ensure_ascii=False))

# --- write_note: advisory similarity, author ---
res = json.loads(operations.write_note("locks-again.md", "Postgres advisory locks",
                                       "Same claim written again without checking first. [[hub]]",
                                       description=NEAR, author="agent-x"))
check("write_note: a near-duplicate never blocks the write", res.get("created") == "locks-again.md",
      json.dumps(res, ensure_ascii=False)[:300])
check("write_note: the near-duplicate is reported under `similar`",
      res["similar"][0]["file_path"] == "advisory-locks.md" and res["similar"][0]["score"] >= 0.9,
      json.dumps(res["similar"], ensure_ascii=False))
check("write_note: author lands in frontmatter", meta("locks-again.md")["author"] == "agent-x",
      text("locks-again.md")[:200])
check("write_note: author sits before description",
      text("locks-again.md").index("author:") < text("locks-again.md").index("description:"))
res = json.loads(operations.write_note("certbot-again.md", "Certbot renewal", "body [[hub]]",
                                       description="certbot standalone renewal could not bind port 80"))
check("write_note: a retracted neighbour is reported apart under `retracted_similar`",
      [i["file_path"] for i in res["retracted_similar"]] == ["old-claim.md"] and res["similar"] == [],
      json.dumps(res, ensure_ascii=False)[:300])
check("write_note: no author key when none is given", "author" not in meta("certbot-again.md"),
      str(meta("certbot-again.md")))
check("write_note: positional arguments keep their places",
      json.loads(operations.write_note("positional.md", "T", "[[hub]]", "d"))["created"] == "positional.md")
check("write_note: hard guards keep their error strings",
      operations.write_note("x1.md", "T", "[[hub]]", description=" ").startswith("error: description is required")
      and operations.write_note("x2.md", "T", "no link", description="d").startswith("error: note must link")
      and operations.write_note("x3.md", "T", "[[no-such-note-xyz]]", description="d").startswith(
          "error: no [[wiki-link]] resolves to an existing note")
      and operations.write_note("hub.md", "T", "[[hub]]", description="d").startswith("error: note already exists"))


def _boom(text, k=5):
    raise RuntimeError("search down")


real_similar, operations._similar = operations._similar, _boom
res = json.loads(operations.write_note("search-down.md", "T", "[[hub]]", description="d"))
operations._similar = real_similar
check("write_note: a failed similarity lookup still writes and says so",
      res["created"] == "search-down.md" and res["similar"] == [] and "search down" in res["similar_error"],
      json.dumps(res, ensure_ascii=False)[:300])

# --- promote_daily ---
brain = Brain()
TODAY = date.today().isoformat()
YESTERDAY = (date.today() - timedelta(days=1)).isoformat()
DAILY = f"daily/daily-{YESTERDAY}.md"
ITEM_DUP = NEAR
ITEM_NEW = ("Postgres advisory locks are checked before the schema migration starts so a stuck "
            "pg_advisory_lock fails fast instead of hanging")
ITEM_ORPHAN = "Quarterly budget review moves to the first Monday of each month"
SLUG = "postgres-advisory-locks-checked-schema-migration-starts"
brain.capture(ITEM_DUP, source="session", event_id="one")
brain.capture(ITEM_NEW, source="session", event_id="two")
brain.capture(ITEM_NEW, source="hook", event_id="three")
brain.capture(ITEM_ORPHAN, event_id="four")
(V / "daily" / f"daily-{TODAY}.md").rename(V / DAILY)

before, daily_before = root_notes(), text(DAILY)
dry = json.loads(operations.promote_daily())
check("promote dry-run: not applied, day defaults to yesterday",
      dry["applied"] is False and dry["day"] == YESTERDAY, json.dumps(dry, ensure_ascii=False)[:200])
check("promote dry-run: one candidate per capture, each with its similar notes",
      [c["content"] for c in dry["candidates"]] == [ITEM_DUP, ITEM_NEW, ITEM_NEW, ITEM_ORPHAN]
      and all(set(c) == {"content", "similar"} for c in dry["candidates"])
      and sorted(i["file_path"] for i in dry["candidates"][0]["similar"] if i["score"] == 1.0)
      == ["advisory-locks.md", "locks-again.md"]
      and [i["file_path"] for i in dry["candidates"][1]["similar"]] == ["lock-timeouts.md"],
      json.dumps(dry["candidates"], ensure_ascii=False)[:700])
check("promote dry-run: duplicate and no-link decisions are reported",
      [(s["content"], s["score"]) for s in dry["skipped_duplicates"]] == [(ITEM_DUP, 1.0), (ITEM_NEW, 1.0)]
      and dry["skipped_duplicates"][0]["duplicate_of"] in ("advisory-locks.md", "locks-again.md")
      and dry["skipped_duplicates"][1]["duplicate_of"] == SLUG + ".md"
      and [s["content"] for s in dry["skipped_no_link"]] == [ITEM_ORPHAN],
      json.dumps([dry["skipped_duplicates"], dry["skipped_no_link"]], ensure_ascii=False))
check("promote dry-run: writes nothing",
      root_notes() == before and dry["written"] == [] and dry["backup_dir"] is None
      and text(DAILY) == daily_before and not (TD / "state" / "backups").exists())

res = json.loads(operations.promote_daily(apply=True))
check("promote apply: one deduped root note written",
      [w["file_path"] for w in res["written"]] == [SLUG + ".md"] and res["written"][0]["content"] == ITEM_NEW
      and res["applied"] is True and res["failed"] == [], json.dumps(res, ensure_ascii=False)[:700])
fields = meta(SLUG + ".md")
check("promote apply: author promote, type zettel, source = the daily note",
      fields["author"] == "promote" and fields["type"] == "zettel" and fields["source"] == DAILY, str(fields))
check("promote apply: description is the first sentence", fields["description"] == ITEM_NEW, str(fields["description"]))
body = text(SLUG + ".md")
check("promote apply: links its closest live note by stem, not the daily",
      "Related: [[lock-timeouts]]" in body and "[[daily-" not in body, body[:260])
check("promote apply: keeps the captured text, timestamp and source",
      ITEM_NEW in body and "source: session" in body and "Captured 20" in body, body[:260])
check("promote apply: the new note adds no broken link",
      all(link["file_path"] != SLUG + ".md" for link in json.loads(operations.broken_links())["links"]))
check("promote apply: same skips as the dry run",
      [s["duplicate_of"] for s in res["skipped_duplicates"]] == [s["duplicate_of"] for s in dry["skipped_duplicates"]]
      and [s["content"] for s in res["skipped_no_link"]] == [ITEM_ORPHAN]
      and text(DAILY) == daily_before, json.dumps(res, ensure_ascii=False)[:700])
backup = Path(res["backup_dir"])
manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
check("promote apply: backup dir holds the pre-write state",
      backup.is_dir() and manifest["created"] == [SLUG + ".md"] and manifest["overwritten"] == []
      and not (backup / (SLUG + ".md")).exists(), str(manifest))
check("promote apply: index refreshed once", res["index"].startswith("backend=markdown"), res["index"])
again = json.loads(operations.promote_daily(apply=True))
check("promote apply: re-run writes nothing and needs no backup",
      again["written"] == [] and len(again["skipped_duplicates"]) == 3
      and [s["content"] for s in again["skipped_no_link"]] == [ITEM_ORPHAN] and again["backup_dir"] is None,
      json.dumps(again, ensure_ascii=False)[:400])
check("promote: unknown day and malformed day",
      operations.promote_daily(day="1999-01-01").startswith("not found:")
      and operations.promote_daily(day="yesterday").startswith("error:"))

# --- list_notes: date filters ---
seed("old-decision.md", {"title": "Old decision", "type": "zettel", "status": "seedling",
                        "date": "2026-01-01", "updated": "2026-01-10",
                        "description": "Retire the blue deploy first"},
     "Blue is retired before green. [[hub]]")
seed("new-decision.md", {"title": "New decision", "type": "zettel", "status": "seedling",
                         "date": "2026-02-01", "updated": "2026-02-01",
                         "supersedes": ["[[old-decision]]", "[[pending]]"],
                         "description": "Retire the green deploy first"},
     "Green is retired before blue. [[hub]]")
seed("decisions/pending.md", {"title": "Pending", "type": "zettel", "status": "seedling",
                              "date": "2026-01-05", "updated": "2026-01-05",
                              "description": "Undecided deploy order"},
     "Still undecided. [[hub]]")
seed("withdrawn.md", {"title": "Withdrawn", "type": "zettel", "status": "seedling",
                      "date": "2026-01-01", "updated": "2026-03-01", "retracted": True,
                      "description": "A claim withdrawn in March"},
     "Withdrawn text. [[hub]]")
seed("dated-only.md", {"title": "Dated only", "type": "zettel", "status": "seedling",
                       "date": "2026-01-20", "description": "No updated field"},
     "Body. [[hub]]")
operations.index_now()


def paths(**filters):
    return [n["file_path"] for n in json.loads(operations.list_notes(**filters))["notes"]]


check("list_notes: no filter keeps the whole inventory", {"old-decision.md", "hub.md"} <= set(paths()))
check("list_notes: positional arguments keep their places",
      len(json.loads(operations.list_notes(None, None, 5))["notes"]) == 5)
check("list_notes: updated_since is inclusive and reads `updated`",
      "new-decision.md" in paths(updated_since="2026-02-01") and "old-decision.md" not in paths(updated_since="2026-01-15"))
check("list_notes: updated_until is inclusive",
      "old-decision.md" in paths(updated_until="2026-01-10") and "new-decision.md" not in paths(updated_until="2026-01-31"))
check("list_notes: both bounds, `date` when `updated` is missing",
      paths(updated_since="2026-01-20", updated_until="2026-01-20") == ["dated-only.md"])
check("list_notes: a date filter leaves out undated notes", "hub.md" not in paths(updated_until="2026-12-31"))
check("list_notes: as_of hides notes dated later, keeps the note not yet superseded",
      "old-decision.md" in paths(as_of="2026-01-15") and "new-decision.md" not in paths(as_of="2026-01-15"))
check("list_notes: as_of hides the superseded note once its successor is dated",
      "old-decision.md" not in paths(as_of="2026-02-15") and "new-decision.md" in paths(as_of="2026-02-15"))
check("list_notes: as_of sees a superseding note outside the filtered folder",
      paths(as_of="2026-01-15", folder="decisions") == ["decisions/pending.md"]
      and paths(as_of="2026-02-15", folder="decisions") == [])
standing = {n["file_path"]: n for n in json.loads(operations.list_notes(as_of="2026-02-15"))["notes"]}
check("list_notes: as_of keeps a later retraction visible and flagged",
      standing["withdrawn.md"]["retracted"] is True)
check("list_notes: as_of hides a retraction already in force", "withdrawn.md" not in paths(as_of="2026-03-01"))
check("list_notes: invalid dates are error strings",
      operations.list_notes(as_of="2026-13-45").startswith("error:")
      and operations.list_notes(updated_since="yesterday").startswith("error:")
      and operations.list_notes(updated_until="2026-02-30").startswith("error:"))

# --- bulk writes back up what they touch ---
(V / "guides").mkdir()
(V / "guides" / "nested.md").write_text("# Nested\n\nA bare note one folder down. [[hub]]\n", encoding="utf-8")
pres = {p.relative_to(V).as_posix(): p.read_text(encoding="utf-8") for p in V.rglob("*.md")}
check("normalize dry-run: no backup", json.loads(operations.normalize_notes())["backup_dir"] is None)
res = json.loads(operations.normalize_notes(apply=True))
backup = Path(res["backup_dir"])
changed = sorted(n["file_path"] for n in res["notes"])
check("normalize apply: every rewritten note is copied under its vault-relative path",
      changed == ["dated-only.md", "guides/nested.md", "hub.md"]
      and all((backup / rel).read_text(encoding="utf-8") == pres[rel] for rel in changed)
      and text("hub.md") != pres["hub.md"], str(backup))
check("normalize apply: manifest lists the rewritten notes",
      json.loads((backup / "manifest.json").read_text(encoding="utf-8"))["overwritten"] == changed)
res = json.loads(operations.normalize_notes(apply=True))
check("normalize apply: nothing rewritten, no backup", res["changed"] == 0 and res["backup_dir"] is None)

# stems: an inflected capture still meets its note; negation keeps a contradiction apart
(V / "inflected.md").write_text("---\ntitle: Решение по мониторингу принято\ndescription: Решение по мониторингу принято быстро\n"
                               "date: 2026-01-01\nupdated: 2026-01-01\ntype: zettel\n---\n\nРешение по мониторингу принято быстро.\n",
                               encoding="utf-8")
s1 = json.loads(operations.find_similar("Решения по мониторингу принимаются быстро"))["similar"]
check("find_similar: inflection still brings the note up with most stems shared", any(
    i["file_path"] == "inflected.md" and i["score"] >= 0.7 for i in s1), str(s1))
s2 = json.loads(operations.find_similar("Решение по мониторингу не принято"))["similar"]
check("find_similar: negation lowers the score below near-duplicate", all(
    i["file_path"] != "inflected.md" or i["score"] < operations.NEAR_DUPLICATE for i in s2), str(s2))
(V / "inflected.md").unlink()
operations.run_indexer(full=True)

print("\n" + ("FAILURES: " + ", ".join(fails) if fails else "all ok"))
sys.exit(1 if fails else 0)
