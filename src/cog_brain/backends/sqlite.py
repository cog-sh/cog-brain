"""SQLite backend — the zero-service default, now with dense semantics.

One SQLite file holds the FTS5 chunk index, the incremental manifest, and (when
``COG_BRAIN_SQLITE_VEC`` is on, the default) a sqlite-vec virtual table of local
ONNX embeddings. No daemon, no docker, no embedding server: fastembed runs the
model in-process. Ranking fuses BM25 (FTS5) over the stemmed, stopword-free tokens
every lexical backend shares (``search_text``) with dense cosine KNN, by
reciprocal-rank fusion — the same ``fuse`` the Qdrant backend reports, so hits
carry ``lexical_rank``, ``dense_rank`` and ``via`` like everywhere else.

The vec0 table declares ``distance_metric=cosine`` in its DDL (a column
constraint; vec0's default is L2, which ranks unnormalised vectors differently).
Vector compatibility — model name, dimension, metric — is stored in ``meta`` and
decided at open without any embedding: opening an index never embeds and never
rebuilds. A changed model or dimension — or a write made while
``COG_BRAIN_SQLITE_VEC`` was off, recorded as a ``vec_dirty`` marker because the
vec0 module is not loaded to clean up itself — only marks the table stale:
``search`` degrades to lexical and never mutates the index, and the next
``sync()`` drops and rebuilds the table, embedding exactly the chunks that still
lack a vector — an incremental sync of a current index embeds nothing. Embedding
failures never raise out of ``search`` and never block a note's lexical indexing;
they surface in ``status()``/``health()``, and the next sync backfills.

Set ``COG_BRAIN_SQLITE_VEC=false`` for BM25-only behaviour (the pre-0.3 default).
"""
from __future__ import annotations

import hashlib
import sqlite3
import struct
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
_VEC_METRIC = "cosine"

_EMBED_BATCH = 16


def _vec_ddl(dims: int) -> str:
    # distance_metric is a vec0 column constraint (sqlite-vec >= 0.1.9); without it
    # the table silently ranks by L2, which differs from cosine on unnormalised vectors.
    return ("CREATE VIRTUAL TABLE IF NOT EXISTS vec_chunks USING vec0("
            f"embedding float[{dims}] distance_metric={_VEC_METRIC}, "
            "chunk_rowid INTEGER, rel_path TEXT)")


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
        self._stale: str | None = None
        self._vec_error: str | None = None
        self._ensure_vec()
        self._ensure_chunks()

    def _vec_table(self) -> bool:
        return bool(self.con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vec_chunks'").fetchone())

    def _vec_meta(self) -> dict:
        rows = dict(self.con.execute("SELECT key, value FROM meta WHERE key LIKE 'vec\\_%' ESCAPE '\\'"))
        return {"dims": int(rows["vec_dims"]) if "vec_dims" in rows else None,
                "model": rows.get("vec_model"), "metric": rows.get("vec_metric"),
                "dirty": "vec_dirty" in rows}

    def _mark_vec_dirty(self) -> None:
        """Persisted invalidation for vectors that could not be cleaned up because
        the vec0 module is not loaded (``COG_BRAIN_SQLITE_VEC=false``): the next
        vec-on sync drops and rebuilds instead of trusting rows we could not touch.
        Only set when a vector table actually exists, and never during vec-on
        writes, which clean up directly."""
        if self._vec is None and self._vec_table():
            self.con.execute("INSERT OR REPLACE INTO meta VALUES ('vec_dirty', '1')")

    def _model_stale(self, model: str | None) -> str | None:
        if model is not None and model != config.EMBED_MODEL_FASTEMBED:
            return f"model changed: {model} -> {config.EMBED_MODEL_FASTEMBED}"
        return None

    def _vec_stale_reason(self, meta: dict, table: bool) -> str | None:
        """Why the vector table cannot be used as it is, if at all: a changed
        model, writes made while vectors were disabled, or a table predating the
        stored metric/dimension."""
        model_stale = self._model_stale(meta["model"])
        if model_stale:
            return model_stale
        if meta["dirty"]:
            return "vectors invalidated by writes made while vectors were disabled"
        if table and (meta["metric"] != _VEC_METRIC or meta["dims"] is None):
            return "vector table without stored metric/dimension metadata"
        return None

    def _ensure_vec(self) -> None:
        """Decide vector compatibility from ``meta`` alone — opening an index never
        embeds and never rebuilds. A changed model, or a table predating the stored
        metric/dimension, only marks the table stale: search degrades to lexical,
        and the next sync() drops and rebuilds the table."""
        if self._vec is None:
            return
        meta = self._vec_meta()
        self._stale = self._vec_stale_reason(meta, self._vec_table())
        if self._stale is None and meta["dims"] is not None:
            self._dims = meta["dims"]
            self.con.execute(_vec_ddl(self._dims))
            self.con.commit()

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
                if self._vec is not None and self._vec_table():
                    # Old vectors would alias onto the rebuilt chunks: FTS5 hands the
                    # freed rowids straight back out. The sync below re-embeds all.
                    self.con.execute("DELETE FROM vec_chunks")
                else:
                    self._mark_vec_dirty()
                rebuild = True
            self.con.execute(_CHUNKS)
        if rebuild:
            self.sync()

    # ---------------------------------------------------------------- indexing

    def _forget(self, rel: str) -> None:
        # Vectors first: their rows key on chunk rowids, and FTS5 hands a deleted
        # rowid to the very next insert — deleting chunks first would weld an old
        # vector onto the new text. Without the extension loaded we cannot touch
        # vec0 at all; the dirty marker makes the next vec-on sync rebuild instead.
        if self._vec is None:
            self._mark_vec_dirty()
        elif self._vec_table():
            self.con.execute("DELETE FROM vec_chunks WHERE rel_path=?", (rel,))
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
        self._sync_vec()
        self.con.execute("INSERT OR REPLACE INTO meta VALUES ('last_run', ?)", (str(time.time()),))
        self.con.commit()
        return {"changed": changed, "deleted": deleted, "total": self.count(),
                "elapsed": round(time.time() - t0, 1), "errors": errors}

    def _probe_vec_dims(self) -> int | None:
        """Dimension of the configured model, or None when the model is unusable."""
        try:
            probe = _Embedder.embed(["dimension probe"])
        except Exception as e:  # noqa: BLE001
            self._vec_error = f"dimension probe failed: {e}"
            return None
        return len(probe[0]) if probe else None

    def _create_vec_table(self, dims: int) -> None:
        """Adopt ``dims`` as the vector dimension: ensure the table, persist the
        compatibility triple (dimension, model, metric) it was built with."""
        self._dims = dims
        self._stale = None
        self._vec_error = None
        self.con.execute(_vec_ddl(dims))
        self.con.execute("INSERT OR REPLACE INTO meta VALUES ('vec_dims', ?)", (str(dims),))
        self.con.execute("INSERT OR REPLACE INTO meta VALUES ('vec_model', ?)", (config.EMBED_MODEL_FASTEMBED,))
        self.con.execute("INSERT OR REPLACE INTO meta VALUES ('vec_metric', ?)", (_VEC_METRIC,))
        self.con.commit()

    def _drop_vec_orphans(self) -> set[int]:
        """A vector whose chunk is gone — or whose chunk now carries other text (FTS5
        reuses deleted rowids) — would serve old text as a hit for new, and two
        vectors on one chunk would both rank. Deletes such rows (oldest duplicate
        wins) and returns the chunk rowids that still carry exactly one vector."""
        vec_rows = self.con.execute(
            "SELECT rowid, chunk_rowid, rel_path FROM vec_chunks ORDER BY rowid").fetchall()
        chunk_paths = dict(self.con.execute("SELECT rowid, rel_path FROM chunks"))
        dead: list[int] = []
        have: set[int] = set()
        for rowid, chunk_rowid, rel_path in vec_rows:
            if chunk_paths.get(chunk_rowid) != rel_path or chunk_rowid in have:
                dead.append(rowid)
            else:
                have.add(chunk_rowid)
        if dead:
            self.con.executemany("DELETE FROM vec_chunks WHERE rowid=?", [(rowid,) for rowid in dead])
            self.con.commit()
        return have

    def _note_failure(self, rel: str, error: str) -> None:
        """Record an embedding failure where status() shows it; the note stays
        searchable lexically and the next sync retries."""
        self._vec_error = error
        self.con.execute("INSERT OR REPLACE INTO failures VALUES (?,?)", (rel, error))
        self.con.commit()
        print(f"  !! {rel}: {error}", file=sys.stderr)

    def _reembed_all(self, dims: int) -> None:
        """Restart the vector pass from scratch around an observed dimension."""
        self.con.execute("DROP TABLE vec_chunks")
        self.con.execute("DELETE FROM meta WHERE key IN ('vec_dims', 'vec_model', 'vec_metric', 'vec_dirty')")
        self.con.commit()
        self._create_vec_table(dims)
        self._embed_missing(dims, retried=True)

    def _embed_missing(self, dims: int, retried: bool = False) -> None:
        """Embed exactly the chunks that still lack a vector, grouped per note so
        one bad note cannot stop the others."""
        have = self._drop_vec_orphans()
        missing: dict[str, list] = {}
        for rowid, rel, text in self.con.execute(
                "SELECT rowid, rel_path, text FROM chunks ORDER BY rowid"):
            if rowid not in have:
                missing.setdefault(rel, []).append((rowid, text))
        for rel, rows in missing.items():
            try:
                vectors = _Embedder.embed([text for _, text in rows])
            except Exception as e:  # noqa: BLE001 — one broken note must not stop the others
                self._note_failure(rel, f"embedding failed: {e}")
                continue
            if len(vectors) != len(rows) or any(len(v) != dims for v in vectors):
                if retried:  # the model cannot make up its mind; give up for this sync
                    self._vec_error = "model returns vectors of inconsistent dimension"
                    continue
                # The real dimension drifted from the stored one: rebuild the table
                # around the observed dimension and redo the pass from scratch.
                return self._reembed_all(len(vectors[0]) if vectors else dims)
            self.con.executemany(
                "INSERT INTO vec_chunks(embedding, chunk_rowid, rel_path) VALUES (?,?,?)",
                [(struct.pack(f"{dims}f", *v), rowid, rel)
                 for (rowid, _), v in zip(rows, vectors)])
            self.con.commit()

    def _sync_vec(self) -> None:
        """Bring vec_chunks in line with chunks: drop a table stale by model,
        metric or dimension drift, then backfill everything missing. Embedding
        failures are per note (visible in status()) and never raise."""
        if self._vec is None or _Embedder.get() is None:
            return  # no embedder: keep whatever table exists, dense stays off
        meta = self._vec_meta()
        table = self._vec_table()
        stale = self._stale or self._vec_stale_reason(meta, table)
        dims = None if stale else meta["dims"]
        if dims is None:
            dims = self._probe_vec_dims()
            if dims is None:
                return  # unusable model: health() keeps reporting dense off
        if stale and table:
            self.con.execute("DROP TABLE vec_chunks")
        if stale:
            self.con.execute("DELETE FROM meta WHERE key IN ('vec_dims', 'vec_model', 'vec_metric', 'vec_dirty')")
            self.con.commit()
        self._create_vec_table(dims)
        self._embed_missing(dims)

    # ------------------------------------------------------------------ search

    def _filters(self, tag: str | None, folder: str | None, exclude: str | None,
                 prefix: str = "") -> tuple[str, list]:
        sql, args = "", []
        if tag:
            sql += f" AND {prefix}tags LIKE ?"
            args.append(f"%,{tag},%")
        if folder:
            sql += f" AND {prefix}rel_path LIKE ?"
            args.append(folder.rstrip("/") + "%")
        if exclude:
            sql += f" AND {prefix}rel_path <> ?"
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

    def _knn_rows(self, qbytes: bytes, k: int, where: str, args: list) -> list[tuple]:
        """The nearest ``k`` rows surviving ``where``. sqlite-vec requires LIMIT
        inside the KNN query itself and the filters run in the join outside it, so
        the over-fetch grows until enough matching rows survive or the table is
        exhausted — the result stays the true top-k among the matching rows."""
        total = self.con.execute("SELECT count(*) FROM vec_chunks").fetchone()[0]
        if not total:
            return []
        sql = ("SELECT k.chunk_rowid, c.rel_path, c.note_title, c.heading_path, c.text, c.tokens, k.distance "
               "FROM (SELECT chunk_rowid, distance FROM vec_chunks WHERE embedding MATCH ? "
               "ORDER BY distance LIMIT ?) k "
               "JOIN chunks c ON k.chunk_rowid = c.rowid" + where + " ORDER BY k.distance")
        ceiling = min(total, 4096)  # sqlite-vec's hard KNN k limit
        limit = min(max(k * 4, 50), ceiling)
        while True:
            rows = self.con.execute(sql, [qbytes, limit, *args]).fetchall()
            if len(rows) >= k or limit >= total:
                return rows
            if limit == ceiling:
                # A cap alone would hide scoped hits beyond the first 4096 neighbours.
                return self.con.execute(
                    "SELECT c.rowid, c.rel_path, c.note_title, c.heading_path, c.text, c.tokens, "
                    "vec_distance_cosine(v.embedding, ?) AS distance "
                    "FROM vec_chunks v JOIN chunks c ON v.chunk_rowid=c.rowid "
                    "WHERE 1" + where + " ORDER BY distance, c.rel_path, c.rowid LIMIT ?",
                    [qbytes, *args, k]).fetchall()
            limit = min(limit * 4, ceiling)

    def _dense(self, query: str, k: int, tag, folder, exclude) -> list[tuple]:
        """Dense KNN rows: [(chunk_rowid, rel_path, note_title, heading_path, text, tokens, distance)]."""
        if self._vec is None or self._dims is None:
            return []
        try:
            vectors = _Embedder.embed([query])
        except Exception:  # noqa: BLE001 — a failing embedder must not break lexical search
            return []
        if not vectors or len(vectors[0]) != self._dims:
            return []
        qbytes = struct.pack(f"{self._dims}f", *vectors[0])
        where, args = self._filters(tag, folder, exclude, prefix="c.")
        return self._knn_rows(qbytes, k, where, args)

    def _fused_hits(self, lexical_rows: list, dense_rows: list, terms: list[str]) -> list[Hit]:
        """Fuse the two recall lists by rowid — a chunk found by both gets both ranks."""
        lex_by_rowid = {r[0]: (rank, r) for rank, r in enumerate(lexical_rows, 1)}
        den_by_rowid = {r[0]: (rank, r) for rank, r in enumerate(dense_rows, 1)}
        hits: list[Hit] = []
        for rowid in set(lex_by_rowid) | set(den_by_rowid):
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
        return hits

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
        hits = self._fused_hits(lexical_rows, dense_rows, terms)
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
        if self._vec is not None and self._vec_table():
            self.con.execute("DELETE FROM vec_chunks")
        self.con.execute("DELETE FROM files")
        self.con.execute("DELETE FROM meta")
        self.con.execute("DELETE FROM snapshots")
        self.con.execute("DELETE FROM failures")
        # After meta is gone the marker must be (re)written, or a later vec-on open
        # would trust the rows reset could not delete.
        if self._vec is None:
            self._mark_vec_dirty()
        self.con.commit()

    def _vec_counts(self) -> dict:
        """The numbers behind ``dense``: vectors stored, chunks still missing one,
        orphaned vectors — rows beyond one per live chunk count as orphans."""
        vec_rows = (self.con.execute("SELECT chunk_rowid, rel_path FROM vec_chunks").fetchall()
                    if self._vec_table() else [])
        chunk_paths = dict(self.con.execute("SELECT rowid, rel_path FROM chunks"))
        have: set[int] = set()
        healthy_rows = 0
        for chunk_rowid, rel_path in vec_rows:
            if chunk_paths.get(chunk_rowid) == rel_path and chunk_rowid not in have:
                healthy_rows += 1
                have.add(chunk_rowid)
        if self._dims is not None:
            missing = sum(1 for rowid in chunk_paths if rowid not in have)
        elif not self._vec_table():
            missing = len(chunk_paths)  # vectors were never built: every chunk is missing
        else:
            missing = None  # stale table: unknown until the rebuild
        return {"dense_vectors": len(vec_rows), "dense_missing": missing,
                "dense_orphans": len(vec_rows) - healthy_rows}

    def _dense_health(self) -> dict:
        """``dense`` stays a boolean — recall complete and compatible; the numbers
        beside it explain a False: the stale reason, chunks still missing a vector,
        orphaned vectors, the last embedding error."""
        if self._vec is None:
            return {"dense": False, "dense_stale": None, "dense_missing": None,
                    "dense_orphans": 0, "dense_vectors": 0, "dense_error": None}
        counts = self._vec_counts()
        # `_model` None with `_failed` set means a load already failed; checking the
        # flags directly avoids triggering another (possibly downloading) load here.
        broken = _Embedder._model is None and _Embedder._failed
        return {"dense": self._dims is not None and self._stale is None and not broken
                        and counts["dense_missing"] == 0 and counts["dense_orphans"] == 0,
                "dense_stale": self._stale, **counts,
                "dense_error": self._vec_error or ("fastembed unavailable" if broken else None)}

    def health(self) -> dict:
        return {"backend": NAME, "db": str(self.path), "chunks": self.count(), "infra": "none",
                **self._dense_health(),
                **{k: v for k, v in self.status().items()
                   if k in ("notes_on_disk", "notes_indexed", "last_run")}}
