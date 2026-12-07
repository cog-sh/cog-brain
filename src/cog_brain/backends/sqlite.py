"""SQLite backend — the zero-service default, now with dense semantics.

One SQLite file holds the FTS5 chunk index, the incremental manifest, and (when
``COG_BRAIN_SQLITE_VEC`` is on, the default) a sqlite-vec virtual table of local
ONNX embeddings. No daemon, no docker, no embedding server: fastembed runs the
model in-process. Ranking fuses BM25 (FTS5) over the stemmed, stopword-free tokens
every lexical backend shares (``search_text``) with dense cosine KNN, by
reciprocal-rank fusion — the same ``fuse`` the Qdrant backend reports, so hits
carry ``lexical_rank``, ``dense_rank`` and ``via`` like everywhere else.

Set ``COG_BRAIN_SQLITE_VEC=false`` for BM25-only behaviour (the pre-0.3 default).
"""
from __future__ import annotations

import hashlib
import sqlite3
import sys
import time
from pathlib import Path

from cog_brain import chunking, config, search_text
from cog_brain.backends.base import Hit, fuse
from cog_brain.manifest import file_hash, snapshot_status

NAME = "sqlite"
_CHUNKS = ("CREATE VIRTUAL TABLE IF NOT EXISTS chunks USING fts5("
           "rel_path UNINDEXED, tags UNINDEXED, note_title UNINDEXED, heading_path UNINDEXED, "
           "text UNINDEXED, tokens, tokenize='unicode61')")

_EMBED_BATCH = 16


def _load_vec(con: sqlite3.Connection):
    """Load the sqlite-vec extension into ``con``; None when it is unavailable."""
    try:
        import sqlite_vec
    except ImportError:
        return None
    try:
        con.enable_load_extension(True)
        sqlite_vec.load(con)
        con.enable_load_extension(False)
        return con
    except (AttributeError, sqlite3.OperationalError):
        return None


class _Embedder:
    """Lazy fastembed model; one instance per process, shared by every backend."""

    _model = None
    _failed = False

    @classmethod
    def get(cls):
        if cls._model is not None or cls._failed:
            return cls._model
        try:
            from fastembed import TextEmbedding
            cls._model = TextEmbedding(config.EMBED_MODEL_FASTEMBED)
        except Exception as e:  # noqa: BLE001 — a broken model must not break lexical search
            print(f"  fastembed unavailable ({e}); dense recall off", file=sys.stderr)
            cls._failed = True
        return cls._model

    @classmethod
    def embed(cls, texts: list[str]) -> list[list[float]]:
        model = cls.get()
        if model is None:
            return []
        return [list(map(float, v)) for v in model.embed(texts, batch_size=_EMBED_BATCH)]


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
        self._vec = _load_vec(self.con) if config.SQLITE_VEC else None
        self._dims: int | None = None
        self._ensure_vec()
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

    def _ensure_vec(self) -> None:
        """Create the vector table once the embedding dimension is known. A stale
        dimension (model changed) drops and rebuilds; embeddings are cheap locally."""
        if self._vec is None:
            return
        model = _Embedder.get()
        if model is None:
            return
        probe = list(model.embed(["dimension probe"]))[0]
        dims = len(probe)
        row = self.con.execute("SELECT value FROM meta WHERE key='vec_dims'").fetchone()
        if row and int(row[0]) != dims:
            self.con.execute("DROP TABLE IF EXISTS vec_chunks")
            self.con.execute("DELETE FROM meta WHERE key='vec_model'")
        self._dims = dims
        self.con.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS vec_chunks USING vec0("
            "embedding float[%d], chunk_rowid INTEGER, rel_path TEXT)" % dims)
        if not self.con.execute("SELECT 1 FROM meta WHERE key='vec_model'").fetchone():
            self.con.execute("INSERT OR REPLACE INTO meta VALUES ('vec_model', ?)",
                             (config.EMBED_MODEL_FASTEMBED,))
        self.con.commit()

    # ---------------------------------------------------------------- indexing

    def _forget(self, rel: str) -> None:
        self.con.execute("DELETE FROM chunks WHERE rel_path=?", (rel,))
        if self._vec is not None:
            self.con.execute(
                "DELETE FROM vec_chunks WHERE chunk_rowid IN "
                "(SELECT rowid FROM chunks WHERE rel_path=?)", (rel,))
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
                if self._vec is not None and self._dims is not None:
                    vectors = _Embedder.embed([c["embed_text"] for c in chunks])
                    if len(vectors) == len(chunks):
                        for (rowid,), vector in zip(
                                self.con.execute(
                                    "SELECT rowid FROM chunks WHERE rel_path=? ORDER BY rowid", (rel,)),
                                vectors):
                            if len(vector) == self._dims:
                                import struct
                                self.con.execute(
                                    "INSERT INTO vec_chunks(embedding, chunk_rowid, rel_path) VALUES (?,?,?)",
                                    (struct.pack(f"{self._dims}f", *vector), rowid, rel))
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

    def _filters(self, tag: str | None, folder: str | None, exclude: str | None) -> tuple[str, list]:
        sql, args = "", []
        if tag:
            sql += " AND tags LIKE ?"
            args.append(f"%,{tag},%")
        if folder:
            sql += " AND rel_path LIKE ?"
            args.append(folder.rstrip("/") + "%")
        if exclude:
            sql += " AND rel_path <> ?"
            args.append(exclude)
        return sql, args

    def _lexical(self, query_terms: list[str], k: int, tag, folder, exclude) -> list[tuple]:
        """BM25 rows: [(rowid, rel_path, note_title, heading_path, text, tokens, bm25)]."""
        terms = search_text.terms(query_terms) if isinstance(query_terms, str) else query_terms
        if not terms:
            return []
        sql = ("SELECT rowid, rel_path, note_title, heading_path, text, tokens, bm25(chunks) AS s "
               "FROM chunks WHERE chunks MATCH ?")
        filters, args = self._filters(tag, folder, exclude)
        sql += filters

        def rows(match: str, limit: int) -> list:
            # Equal BM25 scores resolve by note, then chunk (rowid grows with chunk index).
            return self.con.execute(sql + " ORDER BY s, rel_path, rowid LIMIT ?",
                                    [match, *args, limit]).fetchall()

        exact = rows(search_text.fts_query(terms, exact=True), k)
        rest: list = []
        if len(terms) > 1 and len(exact) < k:
            sql2 = sql + f" AND rowid NOT IN ({','.join('?' * len(exact))})"
            args2 = [*args, *[row[0] for row in exact]]
            rest = self.con.execute(sql2 + " ORDER BY s, rel_path, rowid LIMIT ?",
                                    [search_text.fts_query(terms, exact=False), *args2, k - len(exact)]).fetchall()
        return [*exact, *rest]

    def _dense(self, query: str, k: int, tag, folder, exclude) -> list[tuple]:
        """Dense KNN rows: [(chunk_rowid, rel_path, note_title, heading_path, text, tokens, distance)]."""
        if self._vec is None or self._dims is None:
            return []
        vectors = _Embedder.embed([query])
        if not vectors or len(vectors[0]) != self._dims:
            return []
        import struct
        qbytes = struct.pack(f"{self._dims}f", *vectors[0])
        # sqlite-vec requires LIMIT inside the KNN query itself; over-fetch so filters
        # can cut without starving the list.
        limit = max(k * 4, 50)
        # KNN subquery with LIMIT first, then JOIN + filters outside.
        sql = ("SELECT k.chunk_rowid, c.rel_path, c.note_title, c.heading_path, c.text, c.tokens, k.distance "
               "FROM (SELECT chunk_rowid, distance FROM vec_chunks WHERE embedding MATCH ? ORDER BY distance LIMIT ?) k "
               "JOIN chunks c ON k.chunk_rowid = c.rowid")
        args: list = [qbytes, limit]
        where = ""
        if tag:
            where += " AND c.tags LIKE ?"
            args.append(f"%,{tag},%")
        if folder:
            where += " AND c.rel_path LIKE ?"
            args.append(folder.rstrip("/") + "%")
        if exclude:
            where += " AND c.rel_path <> ?"
            args.append(exclude)
        sql += where + " ORDER BY k.distance"
        return self.con.execute(sql, args).fetchall()

    def search(self, query: str, k: int, *, tag: str | None = None,
               folder: str | None = None, exclude: str | None = None) -> list[Hit]:
        terms = search_text.terms(query)
        if not terms:
            # Empty, punctuation-only, or stopword-only: nothing to match or embed.
            return []
        lexical_rows = self._lexical(terms, k * 3, tag, folder, exclude)
        # Dense recall runs alongside BM25 whenever the vector table exists — finding
        # what BM25 misses is the point. No distance floor: garbage and genuine
        # paraphrases overlap in distance under the model, so a floor would cost recall.
        dense_rows = self._dense(query, k * 3, tag, folder, exclude) if self._vec is not None else []
        if not lexical_rows and not dense_rows:
            return []

        # Fuse by rowid: a chunk found by both lists gets both ranks.
        lex_by_rowid = {r[0]: (rank, r) for rank, r in enumerate(lexical_rows, 1)}
        den_by_rowid = {r[0]: (rank, r) for rank, r in enumerate(dense_rows, 1)}
        all_rowids = set(lex_by_rowid) | set(den_by_rowid)

        hits: list[Hit] = []
        for rowid in all_rowids:
            lex = lex_by_rowid.get(rowid)
            den = den_by_rowid.get(rowid)
            source = (lex or den)[1]
            matched = search_text.matched(terms, source[5].split()) if terms else []
            hits.append(Hit(
                payload={"file_path": source[1], "note_title": source[2],
                         "heading_path": source[3], "text": source[4]},
                score=round(fuse(lex[0] if lex else None, den[0] if den else None), 4),
                lexical_rank=lex[0] if lex else None,
                dense_rank=den[0] if den else None,
                matched_terms=matched))
        hits.sort(key=lambda h: (-h.fused_score, h.payload["file_path"], h.payload.get("idx", 0)))
        return hits[:k]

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
        if self._vec is not None:
            self.con.execute("DELETE FROM vec_chunks")
        self.con.execute("DELETE FROM files")
        self.con.execute("DELETE FROM meta")
        self.con.execute("DELETE FROM snapshots")
        self.con.execute("DELETE FROM failures")
        self.con.commit()

    def health(self) -> dict:
        return {"backend": NAME, "db": str(self.path), "chunks": self.count(),
                "dense": self._vec is not None and self._dims is not None,
                "infra": "none", **{k: v for k, v in self.status().items()
                                    if k in ("notes_on_disk", "notes_indexed", "last_run")}}