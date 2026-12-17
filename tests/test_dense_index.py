"""The sqlite dense vector index on a synthetic vault: orphan-free updates and
recreates (including FTS5 rowid reuse), the orphan detector, lexical-to-dense
migration, model and dimension migrations, embedding-failure isolation, partial
sync recovery, the filtered-KNN grow loop, and the declared cosine metric.
Every path comes from a tempdir with a deterministic fake embedder; the real
fastembed model is never downloaded here."""
import math
import os
import re
import struct
import sys
import tempfile
from pathlib import Path

TD = Path(tempfile.mkdtemp())
VAULT = TD / "vault"
VAULT.mkdir()
os.environ["COG_BRAIN_VAULT"] = str(VAULT)
os.environ["COG_BRAIN_BACKEND"] = "sqlite"
os.environ["COG_BRAIN_STATE_DIR"] = str(TD)
os.environ["COG_BRAIN_SQLITE_DB"] = str(TD / "fts.db")
os.environ["COG_BRAIN_CONFIG"] = str(TD / "none.toml")
os.environ["COG_BRAIN_SQLITE_VEC"] = "true"
SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from cog_brain import config  # noqa: E402
from cog_brain.backends.sqlite import _Embedder, SqliteBackend  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("  ok  " if cond else " FAIL ") + name + (f" — {detail}" if detail else ""))
    if not cond:
        fails.append(name)


class _Kw:
    """Keyword -> axis count vectors, L2-normalised, with optional exact-vector
    marks, a boom substring that raises, and a call counter (texts embedded)."""

    def __init__(self, dim=8, axes=None, exact=None, boom=None):
        self.dim, self.axes, self.exact, self.boom = dim, axes or {}, exact or {}, boom
        self.calls = 0

    def embed(self, texts, batch_size=16):
        self.calls += len(texts)
        out = []
        for text in texts:
            if self.boom and self.boom in text:
                raise ValueError(f"boom on {self.boom!r}")
            for mark, vec in self.exact.items():
                if mark in text:
                    out.append(list(vec))
                    break
            else:
                vec = [0.0] * self.dim
                for word in re.findall(r"[a-z]+", text.lower()):
                    axis = self.axes.get(word)
                    if axis is not None:
                        vec[axis] += 1.0
                norm = math.sqrt(sum(x * x for x in vec)) or 1.0
                out.append([x / norm for x in vec])
        return out


_ORIG = (_Embedder._model, _Embedder._failed, config.SQLITE_VEC,
         config.EMBED_MODEL_FASTEMBED, config.VAULT)


def install(fake):
    _Embedder._model = fake
    _Embedder._failed = False


def scenedir(name):
    vault = TD / name
    vault.mkdir(exist_ok=True)
    config.VAULT = vault
    return vault


def dnote(vault, rel, body, tags=None):
    path = vault / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    fm = f"---\ntitle: {rel}\n" + (f"tags: [{', '.join(tags)}]\n" if tags else "") + "---\n\n"
    path.write_text(fm + body + "\n", encoding="utf-8")
    return path


def vec_rows(b):
    if not b.con.execute("SELECT 1 FROM sqlite_master WHERE name='vec_chunks'").fetchone():
        return []
    return b.con.execute("SELECT chunk_rowid, rel_path FROM vec_chunks").fetchall()


def chunk_rows(b):
    return b.con.execute("SELECT rowid, rel_path FROM chunks").fetchall()


def complete(b):
    """Every chunk row carries exactly one vector for its own path."""
    v, c = sorted(vec_rows(b)), sorted(chunk_rows(b))
    return v == c


def orphans_of(b):
    chunk_paths = dict(chunk_rows(b))
    return sum(1 for rowid, rel in vec_rows(b) if chunk_paths.get(rowid) != rel)


def paths_of(hits):
    return [h.payload["file_path"] for h in hits]


def dense_paths(b, query, k=15, **kw):
    return [row[1] for row in b._dense(query, k, kw.get("tag"), kw.get("folder"), kw.get("exclude"))]


def cos_dist(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    return 1.0 - dot / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(x * x for x in b)))


AXES_A = {"alpha": 0, "beta": 1, "gamma": 2, "delta": 3, "filler": 4}
AXES_B = {"alpha": 4, "beta": 5, "gamma": 6, "delta": 7, "filler": 3}

try:
    fake = _Kw(dim=8, axes=AXES_A)
    install(fake)
    config.SQLITE_VEC = True

    # ------------------------------------------------------------- __init__ is inert

    vault = scenedir("v0")
    zero_db = TD / "zero.db"
    gets = []
    real_get = _Embedder.get
    _Embedder.get = classmethod(lambda cls: gets.append(1) or real_get())
    try:
        SqliteBackend(zero_db)
        SqliteBackend(zero_db)
    finally:
        _Embedder.get = real_get
    check("__init__ performs zero embed calls on a fresh index", fake.calls == 0, str(fake.calls))
    check("__init__ never even touches the embedder", gets == [], str(gets))

    # ------------------------------------------- update / delete / recreate, rowid reuse

    vault = scenedir("v1")
    for rel, word in (("a.md", "alpha"), ("b.md", "beta"), ("c.md", "gamma")):
        dnote(vault, rel, f"# {rel}\n\n{word} body.\n")
    calls0 = fake.calls
    b = SqliteBackend(TD / "v1.db")
    b.sync()
    check("initial sync: vectors == chunks", complete(b), str((vec_rows(b), chunk_rows(b))))
    check("initial sync: healthy index reports 0 orphans", orphans_of(b) == 0)
    check("initial sync: dense complete in health", b.health()["dense"] is True, str(b.health()))

    dnote(vault, "b.md", "# b.md\n\ngamma body.\n")
    b.sync()
    check("note update: vectors == chunks", complete(b))
    check("note update: no orphan", orphans_of(b) == 0)
    check("note update: no vector sits near the removed concept (a stale one would sit at ~0)",
          all(row[6] > 0.5 for row in b._dense("beta", 5, None, None, None)),
          str([(row[1], round(row[6], 3)) for row in b._dense("beta", 5, None, None, None)]))
    check("note update: the new text is dense-searchable",
          "b.md" in paths_of(b.search("gamma", 5))
          and any(h.dense_rank is not None for h in b.search("gamma", 5) if h.payload["file_path"] == "b.md"),
          str([(h.payload["file_path"], h.dense_rank) for h in b.search("gamma", 5)]))

    max_rowid = max(rowid for rowid, _ in chunk_rows(b))
    victim_rel = {rowid: rel for rowid, rel in chunk_rows(b)}[max_rowid]
    old_word = {"a.md": "alpha", "b.md": "beta", "c.md": "gamma"}[victim_rel]
    (vault / victim_rel).unlink()
    b.sync()
    check("note delete: vectors == chunks after delete", complete(b))
    check("note delete: no orphan after delete", orphans_of(b) == 0)
    dnote(vault, victim_rel, f"# {victim_rel}\n\ndelta body.\n")
    b.sync()
    new_rowid = {rel: rowid for rowid, rel in chunk_rows(b)}.get(victim_rel)
    check("FTS5 reuses the deleted max rowid for the recreated note",
          new_rowid == max_rowid, f"old={max_rowid} new={new_rowid}")
    check("delete-then-recreate at the same path: vectors == chunks", complete(b))
    check("delete-then-recreate: no orphan", orphans_of(b) == 0)
    check("delete-then-recreate: the reused rowid carries the new text's vector",
          victim_rel in dense_paths(b, "delta"), str(dense_paths(b, "delta")))
    check("delete-then-recreate: the reused rowid holds no vector near the old concept",
          all(row[6] > 0.5 for row in b._dense(old_word, 5, None, None, None)
              if row[1] == victim_rel),
          str([(row[1], round(row[6], 3)) for row in b._dense(old_word, 5, None, None, None)]))

    # ------------------------------------------------------------------ orphan detector

    dummy = struct.pack("8f", *([0.1] * 8))
    real_rowid = chunk_rows(b)[0][0]
    b.con.execute("INSERT INTO vec_chunks(embedding, chunk_rowid, rel_path) VALUES (?,?,?)",
                  (dummy, 424242, "ghost.md"))
    check("an injected orphan (chunk gone) is counted", b.health()["dense_orphans"] == 1,
          str(b.health()["dense_orphans"]))
    b.con.execute("INSERT INTO vec_chunks(embedding, chunk_rowid, rel_path) VALUES (?,?,?)",
                  (dummy, real_rowid, "wrong.md"))
    check("an injected orphan (rel no longer matching) is counted", b.health()["dense_orphans"] == 2,
          str(b.health()["dense_orphans"]))
    check("health reports dense incomplete while orphans exist", b.health()["dense"] is False)
    b.sync()
    check("sync repairs orphans: 0 orphans afterwards", b.health()["dense_orphans"] == 0, str(b.health()))
    check("sync repairs orphans: vectors == chunks", complete(b))
    check("sync repairs orphans: dense complete in health", b.health()["dense"] is True)

    # --------------------------------------------------------- lexical-to-dense migration

    config.SQLITE_VEC = False
    vault = scenedir("v3")
    for rel, word in (("m1.md", "alpha"), ("m2.md", "beta"), ("m3.md", "gamma")):
        dnote(vault, rel, f"# {rel}\n\n{word} body.\n")
    b3 = SqliteBackend(TD / "v3.db")
    b3.sync()
    check("lexical-only build: no vector table exists",
          b3.con.execute("SELECT 1 FROM sqlite_master WHERE name='vec_chunks'").fetchone() is None)
    config.SQLITE_VEC = True
    calls3 = fake.calls
    b3 = SqliteBackend(TD / "v3.db")
    h3 = b3.health()
    check("reopening a lexical-only index with vectors on reports dense incomplete",
          h3["dense"] is False and h3["dense_missing"] == 3, str(h3))
    b3.sync()
    h3 = b3.health()
    check("migration sync completes the dense index", h3["dense"] is True and h3["dense_missing"] == 0, str(h3))
    check("migration embeds each unchanged note exactly once",
          fake.calls - calls3 == 4, f"probe+3 chunks, got {fake.calls - calls3}")
    check("migrated index returns dense hits",
          "m1.md" in dense_paths(b3, "alpha"), str(dense_paths(b3, "alpha")))
    calls3 = fake.calls
    b3.sync()
    check("a no-change incremental sync embeds nothing", fake.calls - calls3 == 0, str(fake.calls - calls3))

    # --------------------------------------------------------------- dense disable/enable

    config.SQLITE_VEC = False
    b3 = SqliteBackend(TD / "v3.db")
    lex = b3.search("alpha", 5)
    check("vectors off: search works and stays lexical",
          bool(lex) and lex[0].lexical_rank is not None and lex[0].dense_rank is None
          and lex[0].payload["file_path"] == "m1.md", str(paths_of(lex)))
    check("vectors off: the lexical index is intact", b3.count() == 3 and b3.health()["dense"] is False)
    config.SQLITE_VEC = True
    calls3 = fake.calls
    b3 = SqliteBackend(TD / "v3.db")
    b3.sync()
    check("vectors on again: backfilled by sync without re-embedding",
          b3.health()["dense"] is True and fake.calls - calls3 == 0,
          f"dense={b3.health()['dense']} calls={fake.calls - calls3}")

    # ------------------------------------------------------ same-dimension model migration

    config.EMBED_MODEL_FASTEMBED = "kw-a"
    vault = scenedir("v5")
    for rel, word in (("a.md", "alpha"), ("b.md", "beta")):
        dnote(vault, rel, f"# {rel}\n\n{word} body.\n")
    fake_a = _Kw(dim=8, axes=AXES_A)
    install(fake_a)
    b5 = SqliteBackend(TD / "v5.db")
    b5.sync()
    config.EMBED_MODEL_FASTEMBED = "kw-b"
    fake_b = _Kw(dim=8, axes=AXES_B)
    install(fake_b)
    b5 = SqliteBackend(TD / "v5.db")
    h5 = b5.health()
    check("same-dimension model change marks the table stale in health()",
          h5["dense"] is False and (h5["dense_stale"] or "").startswith("model changed"), str(h5))
    lex5 = b5.search("alpha", 5)
    check("search degrades to lexical while stale, without error",
          bool(lex5) and lex5[0].dense_rank is None, str(paths_of(lex5)))
    calls_b = fake_b.calls
    b5.sync()
    h5 = b5.health()
    check("same-dimension model migration is rebuilt by sync()",
          h5["dense"] is True and h5["dense_stale"] is None
          and dict(b5.con.execute("SELECT key, value FROM meta"))["vec_model"] == "kw-b", str(h5))
    check("model migration re-embeds every chunk under the new model",
          fake_b.calls - calls_b == 3, f"probe+2 chunks, got {fake_b.calls - calls_b}")
    rows5 = b5._dense("alpha", 5, None, None, None)
    check("no mixed vectors: the top dense hit sits at cosine distance 0 under the new model",
          rows5 and rows5[0][1] == "a.md" and rows5[0][6] < 0.01, str(rows5[:2]))

    # --------------------------------------------------- different-dimension model migration

    config.EMBED_MODEL_FASTEMBED = "kw-a"
    install(fake_a)  # dim 8
    vault = scenedir("v6")
    dnote(vault, "a.md", "# a.md\n\nalpha body.\n")
    b6 = SqliteBackend(TD / "v6.db")
    b6.sync()
    config.EMBED_MODEL_FASTEMBED = "kw-c"
    fake_c = _Kw(dim=4, axes={"alpha": 0})
    install(fake_c)
    try:
        b6 = SqliteBackend(TD / "v6.db")
        check("__init__ survives a different-dimension model without exception", True)
    except Exception as error:  # noqa: BLE001
        check("__init__ survives a different-dimension model without exception", False, repr(error))
    try:
        lex6 = b6.search("alpha", 5)
        check("search survives a different-dimension model and returns lexical hits",
              bool(lex6) and lex6[0].payload["file_path"] == "a.md", str(paths_of(lex6)))
    except Exception as error:  # noqa: BLE001
        check("search survives a different-dimension model and returns lexical hits", False, repr(error))
    try:
        b6.sync()
        h6 = b6.health()
        check("sync survives a different-dimension model and rebuilds with the new dims",
              h6["dense"] is True
              and dict(b6.con.execute("SELECT key, value FROM meta"))["vec_dims"] == "4", str(h6))
    except Exception as error:  # noqa: BLE001
        check("sync survives a different-dimension model and rebuilds with the new dims", False, repr(error))
    check("rebuilt table answers dense queries with the new dimension",
          dense_paths(b6, "alpha") == ["a.md"], str(dense_paths(b6, "alpha")))

    # same model name, changed dimension: detected when a backfill embed returns the new dims
    install(_Kw(dim=8, axes=AXES_A))
    config.EMBED_MODEL_FASTEMBED = "kw-d"
    fake_d8 = _Kw(dim=8, axes=AXES_A)
    install(fake_d8)
    vault = scenedir("v6b")
    for rel in ("p.md", "q.md"):
        dnote(vault, rel, f"# {rel}\n\nalpha body.\n")
    b6b = SqliteBackend(TD / "v6b.db")
    b6b.sync()
    victim = b6b.con.execute("SELECT rowid FROM chunks ORDER BY rowid DESC LIMIT 1").fetchone()[0]
    b6b.con.execute("DELETE FROM vec_chunks WHERE chunk_rowid=?", (victim,))
    b6b.con.commit()
    fake_d4 = _Kw(dim=4, axes={"alpha": 0})
    install(fake_d4)
    b6b.sync()
    h6b = b6b.health()
    check("dimension drift under the same model name rebuilds the table",
          h6b["dense"] is True
          and dict(b6b.con.execute("SELECT key, value FROM meta"))["vec_dims"] == "4", str(h6b))
    check("rebuilt-by-drift table has vectors == chunks", complete(b6b))

    # ------------------------------------------------------------------ embedding failures

    config.EMBED_MODEL_FASTEMBED = "kw-a"
    fake_boom = _Kw(dim=8, axes=AXES_A, boom="boom")
    install(fake_boom)
    vault = scenedir("v7")
    dnote(vault, "a.md", "# a.md\n\nalpha body.\n")
    dnote(vault, "boom.md", "# boom\n\nbeta body.\n")
    b7 = SqliteBackend(TD / "v7.db")
    b7.sync()
    check("sync with a failing embedder does not raise", True)
    hits7 = b7.search("beta", 5)
    check("a note whose embedding failed stays searchable lexically",
          any(h.payload["file_path"] == "boom.md" and h.lexical_rank is not None for h in hits7),
          str([(h.payload["file_path"], h.lexical_rank, h.dense_rank) for h in hits7]))
    check("the embedding failure is reported in status()",
          "boom.md" in b7.status()["failed"], str(b7.status()["failed"]))
    h7 = b7.health()
    check("the embedding failure is visible in health()",
          h7["dense"] is False and h7["dense_missing"] == 1 and h7["dense_error"], str(h7))
    fake_good = _Kw(dim=8, axes=AXES_A)
    install(fake_good)
    b7.sync()
    hits7 = b7.search("beta", 5)
    check("the next good sync backfills the failed note",
          any(h.payload["file_path"] == "boom.md" and h.dense_rank is not None for h in hits7),
          str([(h.payload["file_path"], h.dense_rank) for h in hits7]))
    check("after backfill the failure is cleared from status()",
          b7.status()["failed"] == {} and b7.health()["dense"] is True,
          str((b7.status()["failed"], b7.health()["dense"])))
    fake_qboom = _Kw(dim=8, axes=AXES_A, boom="qmark")
    install(fake_qboom)
    try:
        hits7 = b7.search("qmark beta", 5)
        check("an embedder raising on the query still returns lexical hits",
              any(h.payload["file_path"] == "boom.md" for h in hits7), str(paths_of(hits7)))
    except Exception as error:  # noqa: BLE001
        check("an embedder raising on the query still returns lexical hits", False, repr(error))
    _Embedder._model, _Embedder._failed = None, True
    try:
        b7 = SqliteBackend(TD / "v7.db")
        lex7 = b7.search("alpha", 5)
        check("get() returning None: backend opens and lexical search works",
              bool(lex7) and lex7[0].payload["file_path"] == "a.md", str(paths_of(lex7)))
        check("get() returning None: health says dense off",
              b7.health()["dense"] is False, str(b7.health()["dense"]))
    except Exception as error:  # noqa: BLE001
        check("get() returning None: backend opens and lexical search works", False, repr(error))
    install(fake_good)

    # --------------------------------------------------------------- partial index recovery

    vault = scenedir("v8")
    for rel, word in (("a.md", "alpha"), ("b.md", "beta"), ("c.md", "gamma"), ("d.md", "delta")):
        dnote(vault, rel, f"# {rel}\n\n{word} body.\n")
    fake_ki = _Kw(dim=8, axes=AXES_A)

    real_embed = fake_ki.embed

    def embed_ki(texts, batch_size=16):
        if fake_ki.calls >= 2:  # probe + first note backfilled; the next note kills the sync
            raise KeyboardInterrupt("interrupted")
        return real_embed(texts, batch_size=batch_size)

    fake_ki.embed = embed_ki
    install(fake_ki)
    b8 = SqliteBackend(TD / "v8.db")
    try:
        b8.sync()
        interrupted = False
    except KeyboardInterrupt:
        interrupted = True
    check("an interrupted sync surfaces as KeyboardInterrupt, not corruption", interrupted)
    vectors_after = len(vec_rows(b8))
    check("the interrupted sync committed the notes it finished",
          vectors_after == 1, str(vec_rows(b8)))
    install(_Kw(dim=8, axes=AXES_A))
    b8 = SqliteBackend(TD / "v8.db")
    h8 = b8.health()
    check("reopening the partial index reports dense incomplete",
          h8["dense"] is False and h8["dense_missing"] == 3, str(h8))
    b8.sync()
    h8 = b8.health()
    check("the next sync completes the interrupted index",
          h8["dense"] is True and h8["dense_missing"] == 0 and h8["dense_orphans"] == 0, str(h8))
    st8 = b8.status()
    check("status() is consistent after recovery",
          st8["notes_indexed"] == 4 and st8["stale_count"] == 0 and st8["failed"] == {},
          str({k: st8[k] for k in ("notes_indexed", "stale_count", "failed")}))
    check("recovered index: vectors == chunks", complete(b8))

    # ------------------------------------------- writes while vectors are disabled

    install(_Kw(dim=8, axes=AXES_A))
    vault = scenedir("v11")
    for rel, word in (("a.md", "alpha"), ("b.md", "beta"), ("c.md", "gamma")):
        dnote(vault, rel, f"# {rel}\n\n{word} body.\n")
    b11 = SqliteBackend(TD / "v11.db")
    b11.sync()
    check("v11 precondition: index complete before the disabled phase",
          b11.health()["dense"] is True and complete(b11))

    config.SQLITE_VEC = False
    fake_off = _Kw(dim=8, axes=AXES_A)
    install(fake_off)
    b11 = SqliteBackend(TD / "v11.db")
    rowids = {rel: rowid for rowid, rel in chunk_rows(b11)}
    victim = max(rowids, key=rowids.get)  # FTS5 hands this rowid back to the rewrite
    gone = min(rowids, key=rowids.get)
    old_word = {"a.md": "alpha", "b.md": "beta", "c.md": "gamma"}[victim]
    dnote(vault, victim, f"# {victim}\n\ndelta body.\n")
    (vault / gone).unlink()
    calls_off = fake_off.calls
    b11.sync()
    check("writes while vectors are disabled do not embed", fake_off.calls - calls_off == 0,
          str(fake_off.calls - calls_off))
    check("the disabled phase keeps the lexical index current",
          {rel for _, rel in chunk_rows(b11)} == {"a.md", "b.md", "c.md"} - {gone}
          and bool(b11.search("delta", 5)), str(chunk_rows(b11)))
    config.SQLITE_VEC = True
    install(_Kw(dim=8, axes=AXES_A))
    b11 = SqliteBackend(TD / "v11.db")
    h11 = b11.health()
    check("reopening after vec-off writes reports the vectors stale",
          h11["dense"] is False and "disabled" in (h11["dense_stale"] or ""), str(h11))
    lex11 = b11.search("delta", 5)
    check("search degrades to lexical while the invalidation marker is set",
          bool(lex11) and all(h.dense_rank is None for h in lex11),
          str([(h.payload["file_path"], h.dense_rank) for h in lex11]))
    b11.sync()
    h11 = b11.health()
    check("vec-on sync rebuilds the invalidated vectors",
          h11["dense"] is True and h11["dense_missing"] == 0 and h11["dense_orphans"] == 0, str(h11))
    check("vectors == chunks after the invalidation rebuild", complete(b11))
    check("the invalidation marker is cleared after the rebuild",
          "vec_dirty" not in dict(b11.con.execute("SELECT key, value FROM meta")))
    rows11 = b11._dense("delta", 5, None, None, None)
    check("the rebuilt vector returns the new meaning",
          bool(rows11) and rows11[0][1] == victim and rows11[0][6] < 0.01,
          str([(r[1], round(r[6], 3)) for r in rows11]))
    near_old = [(r[1], round(r[6], 3)) for r in b11._dense(old_word, 5, None, None, None)]
    check("no vector remains near the pre-write meaning", all(d > 0.5 for _, d in near_old), str(near_old))
    check("the note deleted while disabled has no chunk and no vector",
          gone not in {rel for _, rel in chunk_rows(b11)}
          and gone not in {rel for _, rel in vec_rows(b11)})
    b11.sync()
    check("vec-on writes never set the invalidation marker",
          "vec_dirty" not in dict(b11.con.execute("SELECT key, value FROM meta")))

    # ------------------------------------------------ reset while vectors are disabled

    install(_Kw(dim=8, axes=AXES_A))
    vault = scenedir("v12")
    for rel, word in (("a.md", "alpha"), ("b.md", "beta")):
        dnote(vault, rel, f"# {rel}\n\n{word} body.\n")
    b12 = SqliteBackend(TD / "v12.db")
    b12.sync()
    config.SQLITE_VEC = False
    b12 = SqliteBackend(TD / "v12.db")
    b12.reset()
    config.SQLITE_VEC = True
    install(_Kw(dim=8, axes=AXES_A))
    b12 = SqliteBackend(TD / "v12.db")
    h12 = b12.health()
    check("reopening after a disabled reset reports the vectors stale",
          h12["dense"] is False and "disabled" in (h12["dense_stale"] or ""), str(h12))
    b12.sync()
    h12 = b12.health()
    check("sync after a disabled reset rebuilds a complete dense index",
          h12["dense"] is True and h12["dense_missing"] == 0 and h12["dense_orphans"] == 0
          and complete(b12), str(h12))
    search12 = b12.search("alpha", 5)
    check("sync after a disabled reset restores the lexical index too",
          paths_of(search12)[:1] == ["a.md"]
          and any(h.dense_rank is not None for h in search12),
          str([(h.payload["file_path"], h.dense_rank) for h in search12]))

    # ---------------------------------------------------- duplicate vectors per chunk

    install(_Kw(dim=8, axes=AXES_A))
    vault = scenedir("v13")
    dnote(vault, "a.md", "# a.md\n\nalpha body.\n")
    b13 = SqliteBackend(TD / "v13.db")
    b13.sync()
    live_rowid = chunk_rows(b13)[0][0]
    b13.con.execute("INSERT INTO vec_chunks(embedding, chunk_rowid, rel_path) VALUES (?,?,?)",
                    (struct.pack("8f", *([0.0, 1.0] + [0.0] * 6)), live_rowid, "a.md"))
    b13.con.commit()
    h13 = b13.health()
    check("duplicate vectors for one live chunk are counted as orphans",
          h13["dense_orphans"] == 1 and h13["dense_vectors"] == 2, str(h13))
    check("health does not report dense complete with duplicate vectors",
          h13["dense"] is False, str(h13))
    b13.sync()
    h13 = b13.health()
    check("sync repairs duplicate vectors down to one per chunk",
          h13["dense"] is True and h13["dense_vectors"] == 1 and complete(b13), str(h13))
    rows13 = b13._dense("alpha", 5, None, None, None)
    check("the kept vector is the original meaning, not the injected duplicate",
          bool(rows13) and rows13[0][1] == "a.md" and rows13[0][6] < 0.01,
          str([(r[1], round(r[6], 3)) for r in rows13]))

    # ------------------------------------------------- tag/folder/exclude over a decoy wall

    vault = scenedir("v9")
    for i in range(120):
        dnote(vault, f"decoy-{i:03d}.md", "# decoy\n\nalpha alpha alpha filler.\n")
    dnote(vault, "proj/t1.md", "# t1\n\nalpha filler.\n", tags=["t"])
    dnote(vault, "proj/t2.md", "# t2\n\nalpha filler filler.\n", tags=["t"])
    dnote(vault, "proj/t3.md", "# t3\n\nalpha filler filler filler.\n", tags=["t"])
    b9 = SqliteBackend(TD / "v9.db")
    b9.sync()
    wall = dense_paths(b9, "alpha")
    check("unfiltered dense hits are decoy-dominated (the wall a fixed fetch cannot pass)",
          len(wall) >= 15 and all(rel.startswith("decoy") for rel in wall[:15]), str(wall[:5]))
    texts = {rel: text for _, rel, text in
             b9.con.execute("SELECT rowid, rel_path, text FROM chunks WHERE rel_path LIKE 'proj/%'")}
    qvec = fake.embed(["alpha"])[0]
    brute = sorted(((cos_dist(qvec, fake.embed([text])[0]), rel) for rel, text in texts.items()))
    expected = [rel for _, rel in brute]
    check("the brute-force cosine order over tagged rows is t1, t2, t3",
          expected == ["proj/t1.md", "proj/t2.md", "proj/t3.md"], str(brute))
    got_tag = dense_paths(b9, "alpha", tag="t")
    check("a small tag inside a large decoy set returns the true top-k dense order",
          got_tag == expected, f"{got_tag} vs {expected}")
    got_folder = dense_paths(b9, "alpha", folder="proj/")
    check("a small folder inside a large decoy set returns the true top-k dense order",
          got_folder == expected, f"{got_folder} vs {expected}")
    got_excl = dense_paths(b9, "alpha", tag="t", exclude="proj/t2.md")
    check("exclude composes with the grow loop",
          got_excl == ["proj/t1.md", "proj/t3.md"], str(got_excl))
    search9 = paths_of(b9.search("alpha", 5, tag="t"))
    check("search-level tag filtering reaches the dense hits",
          set(search9) == set(expected), str(search9))

    # ------------------------------------------------------------------ declared metric

    fake_exact = _Kw(dim=8, exact={
        "t0mark": [2.0, 1.0] + [0.0] * 6,
        "t1mark": [1.0, -0.9] + [0.0] * 6,
        "qmark": [1.0, 0.0] + [0.0] * 6,
    })
    install(fake_exact)
    vault = scenedir("v10")
    dnote(vault, "m0.md", "# m0\n\nt0mark here.\n")
    dnote(vault, "m1.md", "# m1\n\nt1mark here.\n")
    b10 = SqliteBackend(TD / "v10.db")
    b10.sync()
    q = [1.0, 0.0] + [0.0] * 6
    check("the test case is one where L2 and cosine orders genuinely differ",
          cos_dist(q, [2.0, 1.0] + [0.0] * 6) < cos_dist(q, [1.0, -0.9] + [0.0] * 6)
          and math.dist(q, [2.0, 1.0] + [0.0] * 6) > math.dist(q, [1.0, -0.9] + [0.0] * 6))
    rows10 = b10._dense("qmark", 5, None, None, None)
    check("unnormalised vectors rank in cosine order (metric declared in DDL)",
          [row[1] for row in rows10] == ["m0.md", "m1.md"],
          str([(row[1], round(row[6], 4)) for row in rows10]))
    check("search agrees with the cosine order",
          paths_of(b10.search("qmark", 5))[:1] == ["m0.md"], str(paths_of(b10.search("qmark", 5))))

    # sqlite-vec limits KNN requests to 4096 even when the table is much smaller.
    try:
        large_request = paths_of(b10.search("qmark", 1920))
    except Exception as error:
        large_request = str(error)
    check("a large candidate request still returns the two cosine-ranked notes",
          large_request == ["m0.md", "m1.md"], str(large_request))

    vault = scenedir("v11")
    dnote(vault, "selected.md", "# Selected\n\nt1mark here.\n", tags=["selected"])
    b11 = SqliteBackend(TD / "v11.db")
    b11.sync()
    with b11.con:
        for i in range(4096):
            rel = f"decoy-{i:04d}.md"
            rowid = b11.con.execute(
                "INSERT INTO chunks(rel_path,tags,note_title,heading_path,text,tokens) "
                "VALUES (?,?,?,?,?,?)", (rel, ",decoy,", rel, "", "decoy", "decoy")).lastrowid
            b11.con.execute(
                "INSERT INTO vec_chunks(embedding,chunk_rowid,rel_path) VALUES (?,?,?)",
                (struct.pack("8f", *q), rowid, rel))
    try:
        beyond_cap = paths_of(b11.search("qmark", 5, tag="selected"))
    except Exception as error:
        beyond_cap = str(error)
    check("a filtered semantic hit beyond 4096 global neighbours remains reachable",
          beyond_cap == ["selected.md"], str(beyond_cap))
    try:
        all_dense = set(dense_paths(b11, "qmark", k=5000))
    except Exception as error:
        all_dense = {str(error)}
    check("a dense request larger than 4096 returns every available note",
          all_dense == {rel for _, rel in chunk_rows(b11)}, str(len(all_dense)))
finally:
    _Embedder._model, _Embedder._failed, config.SQLITE_VEC = _ORIG[0], _ORIG[1], _ORIG[2]
    config.EMBED_MODEL_FASTEMBED, config.VAULT = _ORIG[3], _ORIG[4]

print(f"\n{'FAILED: ' + ', '.join(fails) if fails else 'ALL PASSED'} ({len(fails)} failed)")
sys.exit(1 if fails else 0)
