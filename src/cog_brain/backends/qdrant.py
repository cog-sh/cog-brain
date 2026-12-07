"""Qdrant backend: dense (Ollama) + sparse BM25, RRF fusion, incremental sync.

The high-quality option. Needs a Qdrant endpoint and an Ollama-compatible
embedding endpoint (see ``config``). Owns its own manifest (``config.DB``).

The sparse side is BM25 over the stemmed tokens every lexical backend shares
(``search_text``); the server's IDF modifier supplies the IDF term. Fusion is
Qdrant's RRF, applied client-side to the two rank lists so every hit can report
both of its ranks.
"""
from __future__ import annotations

import hashlib
import sys
import time
import uuid

import requests
from qdrant_client import QdrantClient, models

from cog_brain import chunking, config, search_text
from cog_brain.backends.base import Hit, fuse
from cog_brain.manifest import Manifest, file_hash

NAME = "qdrant"
DIMS = 1024
QUERY_PREFIX = (
    "Instruct: Given a user query, retrieve relevant notes from a personal knowledge base\nQuery: "
)


def _note_key(point) -> tuple:
    """(note path, chunk index): the fixed order of equally scored points."""
    return point.payload.get("file_path") or "", point.payload.get("idx") or 0


def _stable(point) -> tuple:
    """Server score first, ties broken by note, then chunk."""
    return -point.score, _note_key(point)


class QdrantBackend:
    name = NAME

    def __init__(self) -> None:
        self._client: QdrantClient | None = None
        self._manifest = Manifest(config.DB)

    @property
    def client(self) -> QdrantClient:
        if self._client is None:
            self._client = QdrantClient(url=config.QDRANT_URL, timeout=60)
        return self._client

    # ------------------------------------------------------------------ embed

    def _embed_texts(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), 16):
            batch = texts[i : i + 16]
            for attempt in range(3):
                try:
                    r = requests.post(config.OLLAMA, json={"model": config.EMBED_MODEL,
                                      "input": batch, "keep_alive": "24h"}, timeout=(5, 120))
                    r.raise_for_status()
                    out.extend(r.json()["embeddings"])
                    break
                except (requests.RequestException, KeyError, ValueError) as e:
                    if attempt == 2:
                        raise
                    print(f"  embed retry {attempt + 1} (batch {i // 16}): {e}", file=sys.stderr)
                    time.sleep(2 * (attempt + 1))
        return out

    def _embed_query(self, q: str) -> list[float]:
        r = requests.post(config.OLLAMA, json={"model": config.EMBED_MODEL,
                          "input": [QUERY_PREFIX + q], "keep_alive": "24h"}, timeout=300)
        r.raise_for_status()
        return r.json()["embeddings"][0]

    def _sparse(self, texts: list[str]) -> list[models.SparseVector]:
        """Sparse BM25 vector per text over the shared stemmed tokens."""
        return [models.SparseVector(indices=indices, values=values)
                for indices, values in map(search_text.sparse, map(search_text.tokenize, texts))]

    # ----------------------------------------------------------------- index

    def ensure(self) -> None:
        if self.client.collection_exists(config.COLLECTION):
            return
        self.client.create_collection(
            config.COLLECTION,
            vectors_config={"dense": models.VectorParams(size=DIMS, distance=models.Distance.COSINE)},
            sparse_vectors_config={"bm25": models.SparseVectorParams(modifier=models.Modifier.IDF)},
            hnsw_config=models.HnswConfigDiff(m=16, ef_construct=100))
        for field, schema in [
            ("file_path", models.KeywordIndexParams(type=models.KeywordIndexType.KEYWORD)),
            ("note_title", models.TextIndexParams(type=models.TextIndexType.TEXT,
             tokenizer=models.TokenizerType.MULTILINGUAL, lowercase=True)),
            ("tags", models.KeywordIndexParams(type=models.KeywordIndexType.KEYWORD)),
            ("mtime", models.DatetimeIndexParams(type=models.DatetimeIndexType.DATETIME)),
        ]:
            self.client.create_payload_index(config.COLLECTION, field, schema)

    @staticmethod
    def _point_id(rel: str, idx: int) -> str:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{rel}#{idx}"))

    def _delete_file(self, rel: str) -> None:
        self.client.delete(config.COLLECTION, points_selector=models.FilterSelector(
            filter=models.Filter(must=[models.FieldCondition(
                key="file_path", match=models.MatchValue(value=rel))])))

    def _index_file(self, p, rel: str, full: bool) -> bool:
        raw_hash = file_hash(p)
        chunks = chunking.chunks_for(p, rel)
        texts = [c["embed_text"] for c in chunks]
        h = hashlib.sha256("\n\x00\n".join(texts).encode()).hexdigest()
        row = self._manifest.get(rel)
        if row and row == (h, chunking.CHUNKER_VERSION, config.EMBED_MODEL) and not full:
            self._manifest.snapshot(rel, raw_hash)
            return False
        dense, sp = self._embed_texts(texts), self._sparse(texts)
        if len(dense) != len(chunks) or any(len(vector) != DIMS for vector in dense):
            raise ValueError("embedding endpoint returned an unexpected count or dimension")
        points = [
            models.PointStruct(
                id=self._point_id(rel, c["idx"]),
                vector={"dense": dense[i], "bm25": sp[i]},
                payload={"file_path": rel, "note_title": c["note_title"],
                         "heading_path": c["heading_path"], "text": c["text"],
                         "tags": c["tags"], "aliases": c["aliases"], "links": c["links"],
                         "type": c["type"], "status": c["status"], "mtime": c["mtime"],
                         "idx": c["idx"], "content_hash": h})
            for i, c in enumerate(chunks)
        ]
        self.client.upsert(config.COLLECTION, points=points, wait=True)
        # Publish replacement points before deleting surplus chunks from the old version.
        self.client.delete(config.COLLECTION, points_selector=models.FilterSelector(
            filter=models.Filter(must=[models.FieldCondition(
                key="file_path", match=models.MatchValue(value=rel))],
                must_not=[models.HasIdCondition(has_id=[point.id for point in points])])), wait=True)
        self._manifest.set(rel, h, chunking.CHUNKER_VERSION, config.EMBED_MODEL)
        self._manifest.snapshot(rel, raw_hash)
        return True

    def sync(self, notes=None, full: bool = False) -> dict:
        notes = list(notes if notes is not None else chunking.iter_notes())
        self.ensure()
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
                self._manifest.fail(rel, str(e))
                print(f"  !! {rel}: {e}", file=sys.stderr)
        for rel in self._manifest.rels():
            if rel not in current:
                self._delete_file(rel)
                self._manifest.delete(rel)
                deleted += 1
        self._manifest.set_last_run(time.time())
        return {"changed": changed, "deleted": deleted, "total": self.count(),
                "elapsed": round(time.time() - t0, 1), "errors": errors}

    # ---------------------------------------------------------------- search

    def _filter(self, tag: str | None, folder: str | None,
                exclude: str | None = None) -> models.Filter | None:
        must, must_not = [], []
        if tag:
            must.append(models.FieldCondition(key="tags", match=models.MatchValue(value=tag)))
        if folder:
            must.append(models.FieldCondition(key="file_path", match=models.MatchText(text=folder)))
        if exclude:
            must_not.append(models.FieldCondition(key="file_path", match=models.MatchValue(value=exclude)))
        return models.Filter(must=must, must_not=must_not) if (must or must_not) else None

    @staticmethod
    def _matched(point, wanted: dict[int, str]) -> list[str]:
        """Query terms whose token id the point's sparse vector holds."""
        ids = set(point.vector["bm25"].indices)
        return [term for token, term in wanted.items() if token in ids]

    def search(self, query: str, k: int, *, tag: str | None = None,
               folder: str | None = None, exclude: str | None = None) -> list[Hit]:
        if not self.client.collection_exists(config.COLLECTION):
            return []
        flt = self._filter(tag, folder, exclude)
        terms = search_text.terms(query)
        wanted = {search_text.token_id(term): term for term in terms}

        def ranked(using: str, vector) -> list[tuple]:
            """One recall list as [(point, matched query terms)], best first."""
            points = self.client.query_points(
                config.COLLECTION, query=vector, using=using, limit=max(20, k), query_filter=flt,
                with_payload=True, with_vectors=["bm25"]).points
            hits = [(point, self._matched(point, wanted)) for point in points]
            hits.sort(key=lambda hit: _stable(hit[0]))  # equal server scores resolve by note, then chunk
            if using == "bm25":  # same lexical order as the other backends: full matches first
                hits.sort(key=lambda hit: len(hit[1]) == len(terms), reverse=True)
            return hits

        # Two requests instead of one server-side fusion: the same two lists, so the
        # same fused order, but each hit keeps the rank it holds in either list.
        indices, values = search_text.sparse_query(terms)
        lexical = ranked("bm25", models.SparseVector(indices=indices, values=values)) if terms else []
        dense = ranked("dense", self._embed_query(query))
        found: dict = {}  # point id -> [point, lexical_rank, dense_rank, matched_terms]
        for slot, hits in enumerate((lexical, dense)):
            for rank, (point, found_terms) in enumerate(hits, 1):
                entry = found.setdefault(point.id, [point, None, None, found_terms])
                entry[1 + slot] = rank
        # A top lexical-only hit and a top dense-only hit fuse to the same score, and so
        # do mirrored rank pairs: order those by note, then chunk, so the cut never flips.
        ordered = sorted(found.values(), key=lambda e: (-fuse(e[1], e[2]), _note_key(e[0])))
        return [Hit(payload=point.payload, score=round(fuse(lex, den), 4), lexical_rank=lex,
                    dense_rank=den, matched_terms=found_terms)
                for point, lex, den, found_terms in ordered[:k]]

    # ----------------------------------------------------------------- state

    def count(self) -> int:
        return self.client.count(config.COLLECTION, exact=True).count

    def status(self) -> dict:
        return {"backend": NAME, **self._manifest.status()}

    def reset(self) -> None:
        if self.client.collection_exists(config.COLLECTION):
            self.client.delete_collection(config.COLLECTION)
        self._manifest.clear()

    def health(self) -> dict:
        try:
            return {"backend": NAME, "infra": config.QDRANT_URL,
                    "chunks": self.count(), **{k: v for k, v in self.status().items()
                                               if k in ("notes_on_disk", "notes_indexed", "last_run")}}
        except Exception as e:  # noqa: BLE001
            return {"backend": NAME, "infra": config.QDRANT_URL, "error": str(e)}
