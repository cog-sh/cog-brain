"""Shared note operations for the local API and MCP compatibility adapter.

Read:
  vault_status()                       -> index health (notes on disk vs indexed, last run, what changed)
  list_notes(tag, folder, limit, updated_since, updated_until, as_of) -> cheap inventory of notes
  outline(file_path)                   -> headings only, no body
  read_note(file_path, max_chars)      -> full note text
  semantic_search(query, k, tag, folder, chunks_per_note) -> ranked chunks with file_path citations
  find_related(file_path, k)           -> semantic neighbours + 1-hop wiki-link expansion
  backlinks(file_path, k)              -> who links here + where this note points
  broken_links(limit)                  -> wiki-links that resolve to no existing note

Write:
  write_note(...)   -> creates a schema-valid note (description required; link targets checked);
                       reports the existing notes close to it (`similar`, `retracted_similar`)
  update_note(...)  -> patches frontmatter and/or body in place, bumps `updated`
  find_similar(text, k)      -> notes that already say something close to `text`, scored 0..1
  promote_daily(day, apply)  -> which captures of a day deserve a root note (dry-run unless apply)
  index_now(full)   -> runs the incremental indexer (write/update call it automatically)
  normalize_notes(apply)  -> backfills frontmatter into plain notes (dry-run unless apply)

Everything here resolves wiki-link targets by note STEM and TITLE, so `[[some-note]]` and a
Russian `title` both work. The index lives in ``$COG_BRAIN_STATE_DIR/index.db`` + Qdrant;
``vault_status()`` is the authority on whether it is current — trust it before trusting a
search result.

Verify after editing this file: ``uv run python tests/test_server.py`` (exercises every tool
below against the live vault and exits non-zero on failure).
"""
import json
import re
import subprocess
import sys
from pathlib import Path
from datetime import date, datetime, timedelta, timezone


from cog_brain import chunking, config, search_text
from cog_brain.backends import get_backend
from cog_brain.backends.base import Hit
from cog_brain.graph import link_index, raw_links

VAULT = config.VAULT.resolve()

SYSTEM_PREFIXES = ("daily/", "attachments/", "90-meta/", "90-archive/", ".obsidian/", ".trash/", ".git/", ".smart-env/")
FM_ORDER = ["title", "type", "status", "date", "updated", "tags", "moc", "aliases", "description",
            "retracted", "supersedes", "superseded_by"]

from cog_brain import frontmatter, storage
from threading import local
from functools import wraps

class _Backend:
    """Lazy, thread-local connections: no transport startup or SQLite thread leak."""
    def __init__(self):
        self._state = local()

    def __getattr__(self, name):
        if not hasattr(self._state, "value"):
            self._state.value = get_backend()
        return getattr(self._state.value, name)

backend = _Backend()


# --------------------------------------------------------------------------- search

def cite(p) -> dict:
    pl = p.payload
    return {
        "file_path": pl.get("file_path"),
        "title": pl.get("note_title"),
        "heading_path": pl.get("heading_path"),
        "score": round(p.score, 4),
        "text": pl.get("text"),
        **note_flags(pl.get("file_path", "")),
    }


# --------------------------------------------------------------------------- paths & frontmatter

def resolve_path(file_path: str) -> Path | None:
    """Absolute path inside the vault, or None when it escapes."""
    p = (VAULT / file_path).resolve()
    return p if p.is_relative_to(VAULT) else None

def load_note(file_path: str) -> tuple[Path | None, str]:
    """(path, error). Error is "" on success."""
    if not file_path.endswith(".md"):
        return None, "error: file must be .md"
    p = resolve_path(file_path)
    if p is None:
        return None, f"error: path escapes the vault: {file_path}"
    if not p.is_file():
        return None, f"not found: {file_path}"
    return p, ""

split_frontmatter = frontmatter.split
parse_frontmatter = frontmatter.parse
dump_frontmatter = frontmatter.dump


def note_body(p: Path) -> str:
    return split_frontmatter(p.read_text(encoding="utf-8", errors="replace"))[1]

def _as_list(v) -> list[str]:
    return v if isinstance(v, list) else ([v] if v else [])

def _is_retracted(fm) -> bool:
    return str(fm.get("retracted", "")).strip().lower() in ("true", "yes", "1")

def note_flags(rel: str) -> dict:
    """Retraction state of a note, or {} when it is not retracted: `retracted` is
    the whole point of the convention only if a reader can SEE it (AI-GUIDE §failure-path)."""
    p = VAULT / rel
    if not p.is_file():
        return {}
    try:
        fm = parse_frontmatter(split_frontmatter(p.read_text(encoding="utf-8", errors="replace"))[0])
    except Exception as error:
        return {"metadata_error": type(error).__name__}
    flag = str(fm.get("retracted", "")).strip().lower() in ("true", "yes", "1")
    if not flag:
        return {}
    out = {"retracted": True}
    by = _as_list(fm.get("superseded_by"))
    if by:
        out["superseded_by"] = by
    return out


# --------------------------------------------------------------------------- wiki-links

def resolve_links(text: str, idx: dict[str, str] | None = None) -> tuple[list[str], list[str]]:
    """(resolved vault-relative paths, unresolved link targets)."""
    idx = idx or link_index()
    resolved, unresolved = [], []
    for tgt in raw_links(text):
        hit = idx.get(tgt.lower())
        (resolved if hit else unresolved).append(hit or tgt)
    return resolved, unresolved


# --------------------------------------------------------------------------- index health

def index_stats() -> dict:
    """Notes on disk, notes in the index, when it last ran, which notes changed since."""
    return backend.status()

def stale_count() -> int:
    """-1 when the index has never run; otherwise how many notes are newer than it."""
    try:
        return backend.status()["stale_count"]
    except Exception:
        return -1


# --------------------------------------------------------------------------- indexing

def run_indexer(full: bool = False) -> str:
    if config.BACKEND == "markdown":
        result = backend.sync(full=full)
        return f"backend=markdown changed=0 deleted=0 total={result['total']} elapsed=0s"
    # Same venv/package as this server, so no `uv` dependency resolution on every write.
    cmd = [sys.executable, "-m", "cog_brain.indexer"] + (["--full"] if full else [])
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800, check=False)
    except FileNotFoundError:
        return "error: python interpreter not found"
    except subprocess.TimeoutExpired:
        return "error: indexer timed out after 1800s"
    out = (r.stdout or "").strip()
    if "already running" in out:
        return "skipped: another indexer is already running"
    summary = out.splitlines()[-1] if out else "(no output)"
    if r.returncode != 0:
        err = (r.stderr or "").strip().splitlines()
        return f"error: indexer exit {r.returncode}: {err[-1] if err else summary}"
    return summary


def index_after_write(auto_index: bool) -> str:
    """Index failures must never hide an already committed Markdown write."""
    if not auto_index:
        return "skipped (auto_index=False)"
    try:
        return run_indexer()
    except Exception as error:
        return f"error: {error}"


# --------------------------------------------------------------------------- read tools

def vault_status() -> str:
    """Index health: notes on disk vs indexed, when the index last ran, and which notes changed since.

    Call this before trusting a search result: after a write the index is refreshed
    automatically, but a manual file edit from outside this server leaves it stale."""
    return json.dumps(index_stats(), ensure_ascii=False, indent=1)

def _as_date(value) -> date | None:
    """A frontmatter or argument value as a date; None when absent or not an ISO date."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.fromisoformat(str(value).strip().strip('"')).date()
    except ValueError:
        return None

def _day(fm) -> date | None:
    """When a note was last touched: `updated`, falling back to `date`."""
    return _as_date(fm.get("updated")) or _as_date(fm.get("date"))

def list_notes(tag: str | None = None, folder: str | None = None, limit: int = 200,
               updated_since: str | None = None, updated_until: str | None = None,
               as_of: str | None = None) -> str:
    """Cheap inventory of notes: file_path, title, type, status, tags. Filter by tag or folder prefix.

    `updated_since` and `updated_until` are ISO dates, inclusive, on `updated` (falling back to
    `date`); a note without either is left out of a date-filtered inventory. `as_of` is the
    vault as it stood on an ISO date: only notes dated on or before it, without the notes a
    note dated on or before it supersedes, without the retractions already in force by then."""
    if not 1 <= limit <= 1000:
        return "error: limit must be 1..1000"
    bounds = {}
    for name, value in (("updated_since", updated_since), ("updated_until", updated_until),
                        ("as_of", as_of)):
        if value is not None:
            if _as_date(value) is None:
                return f"error: {name} must be an ISO date (YYYY-MM-DD), got {value!r}"
            bounds[name] = _as_date(value)
    since, until, as_of = (bounds.get(name) for name in ("updated_since", "updated_until", "as_of"))
    out, superseding = [], []
    daily = folder is not None and (folder.rstrip("/") == "daily" or folder.startswith("daily/"))
    for p, rel in chunking.iter_notes(include_daily=daily):
        in_folder = not folder or rel.startswith(folder.rstrip("/") + "/")
        if not in_folder and as_of is None:
            continue
        try:
            fm, title, tags, _aliases, _body = chunking.parse_note(p)
        except Exception as e:
            print(f"list_notes: cannot parse {rel}: {e}", file=sys.stderr)
            continue
        if as_of is not None:
            # A note outside `folder` still supersedes notes inside it, so it is parsed too.
            created = _as_date(fm.get("date"))
            if created is None or created > as_of:
                continue
            if _as_list(fm.get("supersedes")):
                superseding.append(_as_list(fm.get("supersedes")))
        if not in_folder or (tag and tag not in tags):
            continue
        if since or until:
            day = _day(fm)
            if day is None or (since and day < since) or (until and day > until):
                continue
        if as_of is not None and _is_retracted(fm) and _day(fm) <= as_of:
            continue
        out.append({"file_path": rel, "title": str(title), "type": fm.get("type"),
                    "status": fm.get("status"), "tags": tags, "retracted": _is_retracted(fm)})
    if superseding:
        gone = set()
        for targets in superseding:
            gone.update(resolve_links(" ".join(f"[[{str(t).strip().strip('[]')}]]" for t in targets))[0])
        out = [note for note in out if note["file_path"] not in gone]
    out.sort(key=lambda x: x["file_path"])
    return json.dumps({"count": len(out), "notes": out[:limit]}, ensure_ascii=False, indent=1)

def normalize_notes(apply: bool = False) -> str:
    """Backfill frontmatter into plain notes: title (first H1 or file stem), description
    (first prose line), date/updated (file mtime), type=zettel. Dry-run by default.

    Existing frontmatter fields, comments and unknown keys are preserved; malformed YAML is
    reported under `skipped`, never rewritten. With apply=True each note is copied into
    ``STATE_DIR/backups/<UTC timestamp>/`` under its vault-relative path before it is rewritten
    (`backup_dir`, None when nothing changed); then the changed notes are written and the
    index is refreshed."""
    from contextlib import nullcontext
    from cog_brain import frontmatter, indexer, storage
    changed, skipped, backup = [], [], None
    for p, rel in chunking.iter_notes():
        # Same per-note lock as update_note: an edit made between read and write is never lost.
        with storage.note_lock(p) if apply else nullcontext():
            try:
                raw = p.read_text(encoding="utf-8")
                block, body = frontmatter.split(raw)
                fm = frontmatter.parse(block)
            except Exception as e:  # noqa: BLE001
                skipped.append({"file_path": rel, "reason": f"skipped: {e}"})
                continue
            day = date.fromtimestamp(p.stat().st_mtime).isoformat()
            fills = {"title": chunking.infer_title(body, p.stem),
                     "description": chunking.infer_description(body),
                     "date": day, "updated": day, "type": "zettel"}
            missing = [k for k, v in fills.items() if v and not str(fm.get(k, "")).strip()]
            if not missing:
                continue
            for k in missing:
                fm[k] = fills[k]
            text = frontmatter.dump(fm) + ("\n\n" + body.lstrip("\n") if body.strip() else "\n")
            changed.append({"file_path": rel, "fills": missing})
            if apply:
                backup = backup or _backup_dir()
                storage.atomic_write(backup / rel, raw, create=True)
                storage.atomic_write(p, text)
    if apply and changed:
        _backup_manifest(backup, "normalize_notes", overwritten=sorted(n["file_path"] for n in changed), created=[])
        print(indexer.run(), file=sys.stderr)
    return json.dumps({"applied": apply, "changed": len(changed), "notes": changed,
                       "skipped": skipped, "backup_dir": str(backup) if backup else None},
                      ensure_ascii=False, indent=1)


def outline(file_path: str) -> str:
    """Headings of a note with their levels — cheap context before reading the whole thing."""
    p, err = load_note(file_path)
    if err:
        return err
    body = re.sub(r"```.*?```", "", note_body(p), flags=re.DOTALL)
    heads = [{"level": len(m.group(1)), "heading": m.group(2).strip()}
             for m in re.finditer(r"^(#{1,6})\s+(.*)$", body, flags=re.MULTILINE)]
    return json.dumps({"file_path": p.relative_to(VAULT).as_posix(), "chars": len(note_body(p)),
                       "headings": heads}, ensure_ascii=False, indent=1)

def read_note(file_path: str, max_chars: int | None = None, section: str | None = None) -> str:
    """Read the full text of a vault note by its relative path (path from semantic_search/list_notes).

    `max_chars` bounds the result for a large note; the truncation is marked explicitly."""
    p, err = load_note(file_path)
    if err:
        return err
    text = p.read_text(encoding="utf-8", errors="replace")
    if section:
        text = section_text(text, section)
    if max_chars is not None and max_chars < 1:
        return "error: max_chars must be positive"
    flags = note_flags(p.relative_to(VAULT).as_posix())
    if flags:
        by = ", ".join(flags.get("superseded_by", []))
        text = ("[RETRACTED NOTE — its claim was withdrawn; the text is kept on purpose. "
                + (f"Superseded by: {by}. " if by else "")
                + "See its `Почему снято` / `Почему не сработало` section.]\n\n") + text
    if max_chars is not None and len(text) > max_chars:
        return text[:max_chars] + f"\n\n…[truncated: {len(text) - max_chars} of {len(text)} chars elided; use outline() to navigate]"
    return text


def section_text(text: str, section: str) -> str:
    """Read a heading and its descendants, ignoring headings in code fences."""
    lines = text.splitlines(keepends=True)
    start = None
    level = 0
    fenced = False
    wanted = section.split(" > ")[-1].strip()
    for i, line in enumerate(lines):
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        match = re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", line) if not fenced else None
        if match:
            if start is not None and len(match[1]) <= level:
                return "".join(lines[start:i])
            if start is None and match[2].strip() == wanted:
                start, level = i, len(match[1])
    if start is None:
        raise ValueError(f"section not found: {section}")
    return "".join(lines[start:])

def reranker_error() -> str:
    """Why the configured reranker cannot run: "" when it is off or "lexical"."""
    reranker = search_text.reranker()
    if not reranker or reranker == "lexical":
        return ""
    return (f"error: COG_BRAIN_RERANKER={reranker!r} is not supported: the Ollama endpoint has "
            "no rerank or score route; use 'lexical' or unset it")


def rank_candidates(query: str, k: int, *, backend, per_note: int = 1, rerank: bool = False,
                    tag: str | None = None, folder: str | None = None,
                    keep=None) -> list[tuple[dict, Hit]]:
    """The one ranking pipeline under `semantic_search` and `Brain.search`: fetch candidates with a
    per-note cap, then optionally re-rank them lexically. Returns (why, hit) pairs in final order;
    `why` is the hit's rank evidence, with `rerank_score` added when reranked.

    `keep` restricts candidates (a project filter): the fetch then grows, bounded by the backend's
    index size, until the rerank pool (`k` without a reranker) is filled with kept hits or the
    backend is exhausted, and the filter runs before the reranker's top-k cut — a scoped search
    collects the same candidate pool the unscoped one reranks, restricted to those notes, so a
    later title/phrase hit cannot be lost to k mediocre ones."""
    per_note = max(1, per_note)
    pool = max(k * 4, 50) if rerank else k
    fetch = pool * 3 * per_note
    ceiling = backend.count() if keep is not None else 0
    while True:
        rows = backend.search(query, fetch, tag=tag, folder=folder)
        candidates, seen = [], {}
        for p in rows:
            fp = p.payload.get("file_path")
            used = seen.get(fp, 0)
            if used >= per_note:
                continue
            seen[fp] = used + 1
            candidates.append(p)
            if keep is None and len(candidates) >= pool:
                break
        kept = candidates if keep is None else [p for p in candidates if keep(p)]
        # Fewer rows than asked for: the backend has nothing more for this query.
        if keep is None or len(kept) >= pool or len(rows) < fetch or fetch >= ceiling:
            break
        fetch = min(fetch * 2, ceiling)
    if rerank:
        query_terms = search_text.terms(query)
        scored = sorted(
            ((search_text.rerank_score(query_terms, p.matched_terms, p.payload.get("text") or "",
                                       p.payload.get("note_title") or "", p.payload.get("heading_path") or ""), p)
             for p in kept[:pool]), key=lambda pair: -pair[0])[:k]
    else:
        scored = [(None, p) for p in kept[:k]]
    out = []
    for rerank_score, p in scored:
        why = p.why()
        if rerank_score is not None:
            why["rerank_score"] = round(rerank_score, 4)
        out.append((why, p))
    return out

def semantic_search(query: str, k: int = 8, tag: str | None = None, folder: str | None = None,
                    chunks_per_note: int = 1) -> str:
    """Hybrid (dense+BM25, RRF) semantic search over the Obsidian vault. Returns chunks with file_path citations.

    `chunks_per_note` raises how many chunks one long note may contribute (default 1, the previous
    behaviour). Every result carries `index_stale`: how many notes changed since the last index —
    0 means the results are current, -1 means the index has never run. Trust accordingly.

    Every hit also carries `why`, the evidence for its rank: `matched_terms` (query terms found in
    the chunk, stemmed like the index), `lexical_rank` and `dense_rank` (1-based; null when the hit
    is not in that list or the backend has no dense part), `fused_score` (reciprocal-rank fusion,
    1/(1 + rank) per list) and `via` ("lexical", "semantic" or "hybrid"; "link" is reserved for
    wiki-link expansion). Lexical recall folds Russian endings and drops stopwords: a chunk holding
    every content term outranks partial matches.

    Reranking is off by default. `COG_BRAIN_RERANKER` (or `reranker` in the config file) set to
    "lexical" re-scores the top max(4k, 50) candidates by term coverage, adjacent query phrases and
    title/heading match, and adds `why.rerank_score`. Any other value is an error: the Ollama
    endpoint has no rerank or score route, so no model can be named yet."""
    per_note = max(1, chunks_per_note)
    if not 1 <= k <= 50 or not 1 <= per_note <= 10:
        return "error: k must be 1..50 and chunks_per_note 1..10"
    if error := reranker_error():
        return error
    stale = stale_count()
    out = []
    for why, p in rank_candidates(query, k, backend=backend, per_note=per_note,
                                  rerank=search_text.reranker() == "lexical", tag=tag, folder=folder):
        item = cite(p)
        item["index_stale"] = stale
        item.update(note_flags(item["file_path"]))   # a retracted note stays searchable, but says so
        item["why"] = why
        out.append(item)
    return json.dumps(out, ensure_ascii=False, indent=1)

def find_related(file_path: str, k: int = 10) -> str:
    """Find notes related to the given note: semantic neighbours + 1-hop wiki-link expansion."""
    p, err = load_note(file_path)
    if err:
        return err
    rel = p.relative_to(VAULT).as_posix()
    body = note_body(p)
    k = max(1, min(k, 50))
    sem = backend.search(body[:2000], k, exclude=rel)
    idx = link_index()
    out = {
        "semantic_neighbors": [cite(x) | {"text": (x.payload.get("text") or "")[:300]} for x in sem],
        "linked_notes": [],
    }
    for name in raw_links(body)[:k]:
        target = idx.get(name.lower())
        out["linked_notes"].append({"link": name, "file_path": target, "resolved": target is not None})
    return json.dumps(out, ensure_ascii=False, indent=1)

def backlinks(file_path: str, k: int = 50) -> str:
    """Who links to this note (`inbound`) and where this note points (`outbound`, with resolution).

    Frontmatter links count: `moc: "[[Rust MOC]]"` is a real reference."""
    p, err = load_note(file_path)
    if err:
        return err
    rel = p.relative_to(VAULT).as_posix()
    idx = link_index()
    inbound = []
    for q, qrel in chunking.iter_notes():
        if qrel == rel:
            continue
        raw = q.read_text(encoding="utf-8", errors="replace")
        for tgt in raw_links(raw):
            if idx.get(tgt.lower()) == rel:
                inbound.append({"file_path": qrel, "link": tgt})
                break
    outbound = [{"link": t, "file_path": idx.get(t.lower()), "resolved": t.lower() in idx}
                for t in raw_links(p.read_text(encoding="utf-8", errors="replace"))]
    return json.dumps({"file_path": rel, "inbound_count": len(inbound), "inbound": inbound[:k],
                       "outbound": outbound[:k]}, ensure_ascii=False, indent=1)

def broken_links(limit: int = 200) -> str:
    """Wiki-links that resolve to no existing note (by stem or title), grouped by source note."""
    idx = link_index()
    out = []
    for p, rel in chunking.iter_notes():
        raw = p.read_text(encoding="utf-8", errors="replace")
        for tgt in raw_links(raw):
            if tgt.lower() not in idx:
                out.append({"file_path": rel, "link": tgt})
    return json.dumps({"count": len(out), "links": out[:limit]}, ensure_ascii=False, indent=1)

def graph_overview(k: int = 15) -> str:
    """Knowledge-graph overview: hub notes (most outgoing wiki-links — MOC candidates) and orphans (no links at all)."""
    idx = link_index()
    outdegree, inbound_targets, all_fps = {}, set(), set()
    for p, rel in chunking.iter_notes():
        all_fps.add(rel)
        links = raw_links(p.read_text(encoding="utf-8", errors="replace"))
        if links:
            outdegree[rel] = len(links)
            for t in links:
                tgt = idx.get(t.lower())
                if tgt: inbound_targets.add(tgt)
    hubs = sorted(outdegree.items(), key=lambda x: -x[1])[:k]
    orphans = sorted(all_fps - inbound_targets - set(outdegree))
    return json.dumps({
        "hubs_top_outgoing": [{"file_path": f, "outgoing": n} for f, n in hubs],
        "orphan_notes": orphans[:k],
        "notes_total": len(all_fps),
    }, ensure_ascii=False, indent=1)


# --------------------------------------------------------------------------- write tools

def _guard_new_path(file_path: str) -> tuple[Path | None, str]:
    if not file_path.endswith(".md"):
        return None, "error: file must be .md"
    p = resolve_path(file_path)
    if p is None:
        return None, f"error: path escapes the vault: {file_path}"
    rel = p.relative_to(VAULT)
    if len(rel.parts) != 1:
        return None, "error: system folders are off-limits; create notes in the vault root"
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*\.md", rel.name):
        return None, "error: new note name must be kebab-case EN"
    return p, ""


def guard_update(file_path: str) -> None:
    p = resolve_path(file_path)
    if p is None:
        raise ValueError("path escapes the vault")
    if any(part in {x.rstrip('/') for x in SYSTEM_PREFIXES} for part in p.relative_to(VAULT).parts[:-1]):
        raise ValueError("system folders are off-limits")


def serialized_note(fn):
    @wraps(fn)
    def call(file_path, *args, **kwargs):
        try:
            guard_update(file_path)
            with storage.note_lock(resolve_path(file_path)):
                return fn(file_path, *args, **kwargs)
        except Exception as error:
            return f"error: {error}"
    return call

def _link_guard(content: str) -> tuple[str, list[str]]:
    """(error, unresolved link targets). At least ONE link must resolve to an existing note."""
    resolved, unresolved = resolve_links(content)
    if not resolved:
        msg = ("error: no [[wiki-link]] resolves to an existing note — the note must link at "
               "least one real note (targets resolve by file stem or by title)")
        return msg, unresolved
    return "", unresolved

# --------------------------------------------------------------------------- similarity

SIMILAR_FLOOR = 0.45    # lowest score still worth reporting next to a new note
SIMILAR_POOL = 50       # candidates asked from the backend; the floor never limits that query
NEAR_DUPLICATE = 0.90   # a capture this close to a live note is already written
_WORD = re.compile(r"[0-9A-Za-zА-Яа-яЁё_]+")
# The shared index tokenizer drops these, but negation and absence stay content words here:
# "not released" is not "released", so a contradiction must not read as a duplicate.
_NEGATION = frozenset("не нет ни никогда без not no never without dont".split())

def _content_tokens(text: str) -> set[str]:
    """Distinct content stems (the index tokenizer, so «решения» == «решение») plus negations."""
    words = {w.lower() for w in _WORD.findall(text)}
    return set(search_text.tokenize(text)) | (words & _NEGATION)

def _coverage(needles: set[str], words: set[str]) -> float:
    """Share of `needles` that `words` contains; 0 when there is nothing to compare."""
    return len(needles & words) / len(needles) if needles else 0.0

def _hit_paths(hits) -> list[str]:
    """Note paths of backend hits in ranking order, one per note; a hit without `file_path` is skipped."""
    paths, seen = [], set()
    for hit in hits:
        path = (getattr(hit, "payload", None) or {}).get("file_path")
        if isinstance(path, str) and path not in seen:
            seen.add(path)
            paths.append(path)
    return paths

def _note_words(rel: str) -> tuple[set[str], str, bool] | None:
    """(content words, title, retracted) of a note; None when it is gone from the vault."""
    p = resolve_path(rel)
    if p is None or not p.is_file():
        return None
    try:
        fm, title, _tags, aliases, body = chunking.parse_note(p)
    except Exception:  # noqa: BLE001  malformed frontmatter still counts as words
        fm, title, aliases, body = {}, p.stem, [], p.read_text(encoding="utf-8", errors="replace")
    words = _content_tokens(" ".join([str(title), *map(str, aliases), str(fm.get("description") or ""), body]))
    return words, str(title), _is_retracted(fm)

def _similar(text: str, k: int = 5) -> list[dict]:
    """`{"file_path", "title", "score", "retracted"}` for the notes closest to `text`, best first."""
    needles = _content_tokens(text)
    if not needles:
        return []
    ranked = []
    for order, rel in enumerate(_hit_paths(backend.search(text, SIMILAR_POOL))):
        note = _note_words(rel)
        if note is None:
            continue
        score = _coverage(needles, note[0])
        if score >= SIMILAR_FLOOR:
            ranked.append((-score, order, {"file_path": rel, "title": note[1],
                                           "score": round(score, 4), "retracted": note[2]}))
    ranked.sort(key=lambda item: item[:2])
    return [item for _score, _order, item in ranked[:k]]

def find_similar(text: str, k: int = 5) -> str:
    """Notes that already say something close to `text`.

    `score` is the share of the text's content words a note also contains, so it means the
    same on every backend: 1.0 is the same wording, `NEAR_DUPLICATE` and up is safe to treat
    as already written, `SIMILAR_FLOOR` is the lowest score listed. The backend search supplies
    the `SIMILAR_POOL` candidates; the floor is applied here, never to that query. A retracted
    note stays listable with `retracted: true`."""
    if not 1 <= k <= 50:
        return "error: k must be 1..50"
    if not text or not text.strip():
        return "error: text is required"
    return json.dumps({"similar": _similar(text, int(k))}, ensure_ascii=False, indent=1)

@serialized_note
def write_note(file_path: str, title: str, content: str, description: str | None = None,
               tags: list[str] | None = None, moc: str | None = None, type: str = "zettel",
               status: str = "seedling", aliases: list[str] | None = None,
               retracted: bool = False, supersedes: list[str] | None = None,
               auto_index: bool = True, project: str | None = None,
               repo: str | None = None, author: str | None = None,
               source: str | None = None) -> str:
    """Create a new vault note. Flat vault: file_path is kebab-case EN in the vault root.

    `description` is required (one sentence — it is the RAG chunk title) and `moc` takes either
    `Rust MOC` or `[[Rust MOC]]`. The body must link at least one EXISTING note; links that do
    not resolve yet are reported back rather than rejected, so a hub may be written before its
    spokes. `author` and `source` are stored in the frontmatter when given. The index is
    refreshed automatically (set `auto_index=False` to batch).

    The result also lists the existing notes close to `title` + `description`: `similar`, and
    the retracted ones apart under `retracted_similar` (a withdrawn claim being repeated is
    worth noticing). That lookup is advisory — it never rejects or changes the write; when it
    fails the note is still written and `similar_error` says why."""
    if not description or not description.strip():
        return "error: description is required — one sentence, it is the RAG chunk title"
    if not title.strip() or status not in ("seedling", "sapling", "evergreen"):
        return "error: nonempty title and status seedling/sapling/evergreen are required"
    p, err = _guard_new_path(file_path)
    if err:
        return err
    if p.exists():
        return f"error: note already exists — use update_note('{file_path}', ...) instead of duplicating"
    if "[[" not in content:
        return "error: note must link to at least one existing note via [[wiki-link]]"
    link_err, unresolved = _link_guard(content)
    if link_err:
        return link_err
    fm = {
        "title": title,
        "type": type,
        "status": status,
        "date": date.today().isoformat(),
        "updated": date.today().isoformat(),
        "tags": [str(t) for t in (tags or [])],
        "moc": f"[[{(moc or '').strip().strip('[]')}]]" if (moc or "").strip().strip("[]") else "",
        "aliases": [str(a) for a in (aliases or [])],
    }
    for key, value in (("author", author), ("source", source)):
        if value is not None and str(value).strip():
            fm[key] = str(value).strip()
    fm.update(
        description=description.strip(),
        retracted=retracted,
        supersedes=[f"[[{s.strip().strip('[]')}]]" for s in (supersedes or []) if s.strip()],
        superseded_by=[],
    )
    if project:
        fm["project"] = project
    if repo:
        fm["repo"] = str(Path(repo).expanduser().resolve())
    _, unresolved = resolve_links(content + "\n" + dump_frontmatter(fm))
    close, close_error = [], None
    try:
        close = _similar(f"{title}\n{description}")
    except Exception as error:  # noqa: BLE001  advisory: a failed lookup must not block the write
        close_error = f"{error}"
    p.parent.mkdir(parents=True, exist_ok=True)
    storage.atomic_write(p, dump_frontmatter(fm) + "\n\n" + content.strip() + "\n", create=True)
    index = index_after_write(auto_index)
    result = {
        "created": p.relative_to(VAULT).as_posix(),
        "unresolved_links": unresolved,
        "index": index,
        "index_state": "failed" if index.startswith("error") else "pending" if index.startswith("skipped") else "indexed",
        "revision": storage.revision(p.read_text(encoding="utf-8")),
        "similar": [item for item in close if not item["retracted"]],
        "retracted_similar": [item for item in close if item["retracted"]],
    }
    if close_error:
        result["similar_error"] = close_error
    return json.dumps(result, ensure_ascii=False, indent=1)

@serialized_note
def update_note(file_path: str, content: str | None = None, append: bool = False,
                title: str | None = None, description: str | None = None,
                tags: list[str] | None = None, moc: str | None = None, type: str | None = None,
                status: str | None = None, aliases: list[str] | None = None,
                retracted: bool | None = None, supersedes: list[str] | None = None,
                superseded_by: list[str] | None = None,
                auto_index: bool = True, expected_hash: str | None = None,
                project: str | None = None, repo: str | None = None) -> str:
    """Patch an existing note in place: frontmatter fields and/or body, bumping `updated`.

    Only the arguments you pass are changed. `content` replaces the body, or appends to it with
    `append=True`. The result is re-checked for at least one resolvable [[wiki-link]]."""
    p, err = load_note(file_path)
    if err:
        return err
    raw = p.read_text(encoding="utf-8", errors="replace")
    if title is not None and not title.strip():
        return "error: title must not be blank"
    if description is not None and not description.strip():
        return "error: description must not be blank"
    if status is not None and status not in ("seedling", "sapling", "evergreen"):
        return "error: status must be seedling/sapling/evergreen"
    before = storage.revision(raw)
    if expected_hash is not None and before != expected_hash:
        return "error: conflict: note changed; read it again before updating"
    block, body = split_frontmatter(raw)
    fm = parse_frontmatter(block)
    changed = []
    for key, value in (("project", project), ("repo", repo)):
        if value is not None:
            fm[key] = value
            changed.append(key)
    for key, val in (("title", title), ("description", description), ("type", type), ("status", status)):
        if val is not None:
            fm[key] = val.strip() if isinstance(val, str) else val
            changed.append(key)
    if tags is not None:
        fm["tags"] = [str(t) for t in tags]
        changed.append("tags")
    if aliases is not None:
        fm["aliases"] = [str(a) for a in aliases]
        changed.append("aliases")
    if moc is not None:
        bare = moc.strip().strip("[]")
        fm["moc"] = f"[[{bare}]]" if bare else ""
        changed.append("moc")
    for key, val in (("supersedes", supersedes), ("superseded_by", superseded_by)):
        if val is not None:
            fm[key] = [f"[[{s.strip().strip('[]')}]]" for s in val if s.strip()]
            changed.append(key)
    if retracted is not None:
        fm["retracted"] = retracted
        changed.append("retracted")
    if content is not None:
        body = (body.rstrip() + "\n\n" + content.strip()) if append else content.strip()
        changed.append("body(append)" if append else "body")
    if not changed:
        return "error: nothing to update — pass content, append, or at least one frontmatter field"
    final_text = body + " " + dump_frontmatter(fm)
    if "[[" not in final_text:
        return "error: the result would have no [[wiki-link]] — a note without links is a bug"
    link_err, unresolved = _link_guard(final_text)
    if link_err:
        return link_err
    fm["updated"] = date.today().isoformat()
    storage.atomic_write(p, frontmatter.render(fm, body), expected=before)
    index = index_after_write(auto_index)
    result = {
        "updated": p.relative_to(VAULT).as_posix(),
        "changed": changed,
        "unresolved_links": unresolved,
        "index": index,
        "index_state": "failed" if index.startswith("error") else "pending" if index.startswith("skipped") else "indexed",
        "revision": storage.revision(p.read_text(encoding="utf-8")),
    }
    return json.dumps(result, ensure_ascii=False, indent=1)


# --------------------------------------------------------------------------- bulk writes

def _backup_dir() -> Path:
    """Fresh ``STATE_DIR/backups/<UTC timestamp>`` for one bulk write."""
    directory = config.STATE_DIR / "backups" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    directory.mkdir(parents=True)
    return directory

def _backup_manifest(directory: Path, operation: str, *, overwritten: list[str],
                     created: list[str]) -> None:
    """What a backup holds and what it only records. Restoring = copy `overwritten` back and
    delete `created`: a created note had no earlier state to copy."""
    storage.atomic_write(directory / "manifest.json", json.dumps(
        {"operation": operation, "vault": str(VAULT), "overwritten": overwritten, "created": created},
        ensure_ascii=False, indent=1) + "\n", create=True)


# --------------------------------------------------------------------------- daily promotion

def daily_path(day: str) -> Path:
    """Where `capture` files a day: ``daily/daily-<YYYY-MM-DD>.md``."""
    return VAULT / "daily" / f"daily-{day}.md"

def _first_sentence(text: str, limit: int) -> str:
    """Opening sentence of a capture (first line, up to terminal punctuation), capped at `limit`."""
    line = text.strip().split("\n", 1)[0].strip()
    for match in re.finditer(r"[.!?](?=\s|$)", line):
        if " " in line[:match.start()].strip():  # "см. https://…" is not a one-word sentence
            line = line[:match.end()]
            break
    if len(line) > limit:
        cut = line[:limit]
        space = cut.rfind(" ")
        line = cut[:space] + "…" if space > limit // 4 else cut + "…"
    return line

_SLUG_STOPWORDS = frozenset("""a an the and or but if then else when of to in on at by for with from is are
    was were be been being it its this that these those as i we you he she they them their our me us so
    before after during between about into over under up down out""".split())

def _slug(text: str, fallback: str) -> str:
    """Kebab-case EN file stem from the words of `text`, or `fallback` when it has fewer than two."""
    words = [w for w in re.findall(r"[a-z][a-z0-9]*", text.lower()) if w not in _SLUG_STOPWORDS]
    stem = "-".join(words)
    return (stem if len(stem) <= 60 else stem[:60].rpartition("-")[0]) if len(words) > 1 else fallback

def _free_stem(stem: str, taken: set[str]) -> str:
    """`stem`, else `stem-2`, `stem-3`…: never the name of an existing or planned note."""
    free, n = stem, 2
    while free in taken or (VAULT / f"{free}.md").exists():
        free, n = f"{stem}-{n}", n + 1
    taken.add(free)
    return free

def _near_duplicate(similar: list[dict]) -> dict | None:
    """The closest live note that already says it, or None: a retracted note withdrew its claim."""
    return next((item for item in similar if item["score"] >= NEAR_DUPLICATE and not item["retracted"]), None)

def daily_entries(body: str) -> list[dict]:
    """Captures of a daily body: one per ``## <ISO timestamp>`` heading that `capture` writes.

    Each is `{"captured", "source", "content"}`: the event marker is dropped and a leading
    `Source:` line becomes `source`. A capture runs until the next one; headings inside code
    fences do not count."""
    entries, current, fenced = [], None, False
    for line in body.splitlines(keepends=True):
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        heading = None if fenced else re.match(r"^## (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\S*)\s*$", line)
        if heading:
            current = (heading.group(1), [])
            entries.append(current)
        elif current is not None:
            current[1].append(line)
    out = []
    for captured, lines in entries:
        kept = [line for line in lines if not line.strip().startswith("<!-- cog-brain-event:")]
        content = "".join(kept).strip()
        source = ""
        if content.startswith("Source:"):
            head, _, content = content.partition("\n")
            source = head[len("Source:"):].strip()
        if content.strip():
            out.append({"captured": captured, "source": source, "content": content.strip()})
    return out

def promote_daily(day: str | None = None, apply: bool = False) -> str:
    """First mechanical pass over a daily capture note: what in it is already known.

    Every capture of the day (see `daily_entries`) is a candidate carrying the notes close to
    it (`find_similar`). A capture within `NEAR_DUPLICATE` of a live note, or of a note written
    earlier in this run, goes to `skipped_duplicates`. Any other becomes a root note through
    `write_note` — author `promote`, `source` = the daily note, body = links to its closest
    live notes plus the captured text — and one with no live note to link goes to
    `skipped_no_link` instead. No model is called: a capture that merely overlaps a note is
    still written.

    Dry-run by default; it reports the same decisions without writing. With apply=True
    `backup_dir` records the created notes (they had no earlier state to copy)."""
    try:
        day = (date.today() - timedelta(days=1) if day is None else date.fromisoformat(day)).isoformat()
    except (TypeError, ValueError):
        return f"error: day must be an ISO date (YYYY-MM-DD), got {day!r}"
    daily = daily_path(day)
    where = daily.relative_to(VAULT).as_posix()
    if not daily.is_file():
        return f"not found: {where}"
    try:
        candidates = daily_entries(split_frontmatter(daily.read_text(encoding="utf-8"))[1])
    except (OSError, UnicodeDecodeError, ValueError) as error:
        return f"error: cannot read {where}: {error}"
    for candidate in candidates:
        candidate["similar"] = _similar(candidate["content"])
    duplicates, unlinked, plan, fresh, taken = [], [], [], [], set()
    for number, candidate in enumerate(candidates, 1):
        needles = _content_tokens(candidate["content"])
        duplicate = _near_duplicate(candidate["similar"]) or next(
            ({"file_path": rel, "score": round(_coverage(needles, words), 4)}
             for rel, words in fresh if _coverage(needles, words) >= NEAR_DUPLICATE), None)
        if duplicate is not None:
            duplicates.append({"content": candidate["content"], "duplicate_of": duplicate["file_path"],
                               "score": duplicate["score"]})
            continue
        live = [item["file_path"] for item in candidate["similar"] if not item["retracted"]]
        if not live:
            unlinked.append({"content": candidate["content"]})
            continue
        stem = _free_stem(_slug(_first_sentence(candidate["content"], 80), f"promoted-{day}-{number}"), taken)
        plan.append((candidate, stem, live))
        fresh.append((f"{stem}.md", needles))
    written, failed, backup = [], [], None
    if apply and plan:
        backup = _backup_dir()
        _backup_manifest(backup, "promote_daily", overwritten=[], created=[f"{stem}.md" for _c, stem, _l in plan])
        for candidate, stem, live in plan:
            lead = f"Captured {candidate['captured']}"
            if candidate["source"]:
                lead += f"; source: {candidate['source']}"
            related = " ".join(f"[[{Path(item).stem}]]" for item in live)
            created = write_note(f"{stem}.md", _first_sentence(candidate["content"], 80),
                                 f"Related: {related}\n\n{lead}\n\n{candidate['content']}",
                                 description=_first_sentence(candidate["content"], 200),
                                 author="promote", source=where, auto_index=False)
            if created.startswith("error:"):
                failed.append({"content": candidate["content"], "error": created[len("error:"):].strip()})
                continue
            written.append({"file_path": f"{stem}.md", "content": candidate["content"]})
    result = {"applied": apply, "day": day,
              "candidates": [{"content": c["content"], "similar": c["similar"]} for c in candidates],
              "written": written, "skipped_duplicates": duplicates, "skipped_no_link": unlinked,
              "backup_dir": str(backup) if backup else None}
    if apply:
        result["failed"] = failed
        result["index"] = index_after_write(True) if written else "skipped (nothing written)"
    return json.dumps(result, ensure_ascii=False, indent=1)

def index_now(full: bool = False) -> str:
    """Run the vault indexer now (incremental; `full=True` re-embeds everything).

    Concurrent runs are safe: the indexer holds a lock and a second run exits immediately."""
    return run_indexer(full)
