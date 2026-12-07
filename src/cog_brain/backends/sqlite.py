"""SQLite backend — the zero-service default.

One SQLite file holds both the FTS5 chunk index and the incremental manifest.
No daemon, no docker, no embedding server: works on a bare machine and scales to
large vaults. Ranking is BM25 (FTS5) over the stemmed, stopword-free tokens every
lexical backend shares (``search_text``): chunks holding every query term rank
first, the best partial matches follow.

Optional vector recall is an explicit extension point (``COG_BRAIN_SQLITE_VEC``)
to be layered on top of the same table; today BM25 is the whole story.
"""
from __future__ import annotations

import hashlib
import sqlite3
import sys
import time
from pathlib import Path

from cog_brain import chunking, config, search_text
from cog_brain.backends.base import Hit
from cog_brain.manifest import file_hash, snapshot_status

NAME = "sqlite"
_CHUNKS = ("CREATE VIRTUAL TABLE IF NOT EXISTS chunks USING fts5("
           "rel_path UNINDEXED, tags UNINDEXED, note_title UNINDEXED, heading_path UNINDEXED, "
           "text UNINDEXED, tokens, tokenize='unicode61')")


class SqliteBackend:
    name = NAME

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path or config.SQLITE_PATH)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(self.path)
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.execute("CREATE TABLE IF NOT EXISTS files (rel_path TEXT PRIMARY KEY, text_hash TEXT)")
        self.con.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        self.con.execute("CREATE TABLE IF NOT EXISTS snapshots (rel_path TEXT PRIMARY KEY, raw_hash TEXT)")
        self.con.execute("CREATE TABLE IF NOT EXISTS failures (rel_path TEXT PRIMARY KEY, error TEXT)")
        self.con.commit()
        self._ensure_chunks()

    def _ensure_chunks(self) -> None:
        """Create the chunk table. An index built before stemming has no ``tokens``
        column and cannot answer the new queries: drop it and rebuild from the vault
        right here, so no reader meets an index that looks present and returns nothing."""
        rebuild = False
        with self.con:  # check, drop and recreate commit or roll back together
            self.con.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in self.con.execute("PRAGMA table_info(chunks)")}
            if columns and "tokens" not in columns:
                self.con.execute("DROP TABLE chunks")
                for table in ("files", "snapshots", "failures"):
                    self.con.execute(f"DELETE FROM {table}")
                rebuild = True
            self.con.execute(_CHUNKS)
        if rebuild:
            self.sync()

    # ---------------------------------------------------------------- indexing

    def _forget(self, rel: str) -> None:
        self.con.execute("DELETE FROM chunks WHERE rel_path=?", (rel,))
        self.con.execute("DELETE FROM files WHERE rel_path=?", (rel,))
        self.con.execute("DELETE FROM snapshots WHERE rel_path=?", (rel,))
        self.con.execute("DELETE FROM failures WHERE rel_path=?", (rel,))

    def _index_file(self, p: Path, rel: str, full: bool) -> bool:
        raw_hash = file_hash(p)
        chunks = chunking.chunks_for(p, rel)
        h = hashlib.sha256((chunking.CHUNKER_VERSION + "\n" + "\n\x00\n".join(c["embed_text"] for c in chunks)).encode()).hexdigest()
        row = self.con.execute("SELECT text_hash FROM files WHERE rel_path=?", (rel,)).fetchone()
        changed = full or not row or row[0] != h
        with self.con:
            if changed:
                self._forget(rel)
                for c in chunks:
                    self.con.execute(
                        "INSERT INTO chunks(rel_path, tags, note_title, heading_path, text, tokens) "
                        "VALUES (?,?,?,?,?,?)",
                        (rel, "," + ",".join(c["tags"]) + ",", c["note_title"], c["heading_path"],
                         c["embed_text"], " ".join(search_text.tokenize(c["embed_text"]))))
                self.con.execute("INSERT OR REPLACE INTO files VALUES (?,?)", (rel, h))
            self.con.execute("INSERT OR REPLACE INTO snapshots VALUES (?,?)", (rel, raw_hash))
            self.con.execute("DELETE FROM failures WHERE rel_path=?", (rel,))
        return changed

    def sync(self, notes=None, full: bool = False) -> dict:
        notes = list(notes if notes is not None else chunking.iter_notes())
        changed = deleted = 0
        errors = {}
        t0 = time.time()
        current = set()
        for p, rel in notes:
            current.add(rel)
            try:
                if self._index_file(p, rel, full):
                    changed += 1
            except Exception as e:  # noqa: BLE001
                errors[rel] = str(e)
                self.con.execute("INSERT OR REPLACE INTO failures VALUES (?,?)", (rel, str(e)))
                self.con.commit()
                print(f"  !! {rel}: {e}", file=sys.stderr)
        for (rel,) in self.con.execute("SELECT rel_path FROM files").fetchall():
            if rel not in current:
                self._forget(rel)
                deleted += 1
        self.con.execute("INSERT OR REPLACE INTO meta VALUES ('last_run', ?)", (str(time.time()),))
        self.con.commit()
        return {"changed": changed, "deleted": deleted, "total": self.count(),
                "elapsed": round(time.time() - t0, 1), "errors": errors}

    # ------------------------------------------------------------------ search

    def search(self, query: str, k: int, *, tag: str | None = None,
               folder: str | None = None, exclude: str | None = None) -> list[Hit]:
        terms = search_text.terms(query)
        if not terms:
            return []
        sql = ("SELECT rowid, rel_path, note_title, heading_path, text, tokens, bm25(chunks) AS s "
               "FROM chunks WHERE chunks MATCH ?")
        args: list = []
        if tag:
            sql += " AND tags LIKE ?"
            args.append(f"%,{tag},%")
        if folder:
            sql += " AND rel_path LIKE ?"
            args.append(folder.rstrip("/") + "%")
        if exclude:
            sql += " AND rel_path <> ?"
            args.append(exclude)

        def rows(match: str, limit: int) -> list:
            # Equal BM25 scores resolve by note, then chunk (rowid grows with chunk index).
            return self.con.execute(sql + " ORDER BY s, rel_path, rowid LIMIT ?",
                                    [match, *args, limit]).fetchall()

        exact = rows(search_text.fts_query(terms, exact=True), k)
        rest: list = []
        if len(terms) > 1 and len(exact) < k:
            sql += f" AND rowid NOT IN ({','.join('?' * len(exact))})"
            args += [row[0] for row in exact]
            rest = rows(search_text.fts_query(terms, exact=False), k - len(exact))
        return [Hit(payload={"file_path": r[1], "note_title": r[2], "heading_path": r[3], "text": r[4]},
                    score=round(-r[6], 4), lexical_rank=rank,
                    matched_terms=search_text.matched(terms, r[5].split()))
                for rank, r in enumerate([*exact, *rest], 1)]

    # ------------------------------------------------------------------- state

    def count(self) -> int:
        return self.con.execute("SELECT count(*) FROM chunks").fetchone()[0]

    def status(self) -> dict:
        last = self.con.execute("SELECT value FROM meta WHERE key='last_run'").fetchone()
        indexed = dict.fromkeys((r for r, in self.con.execute("SELECT rel_path FROM files")), "")
        indexed.update(dict(self.con.execute("SELECT * FROM snapshots")))
        return {"backend": NAME, **snapshot_status(
            indexed, float(last[0]) if last else None,
            dict(self.con.execute("SELECT * FROM failures")))}

    def reset(self) -> None:
        self.con.execute("DELETE FROM chunks")
        self.con.execute("DELETE FROM files")
        self.con.execute("DELETE FROM meta")
        self.con.execute("DELETE FROM snapshots")
        self.con.execute("DELETE FROM failures")
        self.con.commit()

    def health(self) -> dict:
        return {"backend": NAME, "db": str(self.path), "chunks": self.count(),
                "infra": "none", **{k: v for k, v in self.status().items()
                                    if k in ("notes_on_disk", "notes_indexed", "last_run")}}
