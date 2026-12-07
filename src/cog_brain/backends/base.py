"""Backend contract shared by every memory engine."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Mapping, Protocol

RRF_K = 2  # Qdrant's default ranking constant: fused_score equals the server-side fusion it replaces


def fuse(*ranks: int | None) -> float:
    """Reciprocal-rank fusion of the 1-based ranks a hit holds; absent lists add nothing."""
    return sum(1.0 / (RRF_K + rank - 1) for rank in ranks if rank is not None)


@dataclass
class Hit:
    """One search result. ``payload`` mirrors the historical Qdrant payload keys
    (``file_path``, ``note_title``, ``heading_path``, ``text``, ``tags``, …) so
    citation/formatting code is backend-independent.

    The remaining fields explain the rank: 1-based position in the lexical (BM25)
    and the dense list — ``None`` when the hit is not in that list or the backend has
    no such part — and the query terms found in the chunk, stemmed like the index.
    """
    payload: Mapping
    score: float
    lexical_rank: int | None = None
    dense_rank: int | None = None
    matched_terms: list[str] = field(default_factory=list)

    @property
    def fused_score(self) -> float:
        return fuse(self.lexical_rank, self.dense_rank)

    @property
    def via(self) -> str | None:
        """Which recall paths produced the hit; None when the backend reported no rank.
        ``"link"`` is reserved for hits reached through wiki-link expansion."""
        if self.lexical_rank is not None and self.dense_rank is not None:
            return "hybrid"
        if self.dense_rank is not None:
            return "semantic"
        if self.lexical_rank is not None:
            return "lexical"
        return None

    def why(self) -> dict:
        """Evidence for the rank, attached to every ``semantic_search`` hit."""
        return {"matched_terms": list(self.matched_terms), "lexical_rank": self.lexical_rank,
                "dense_rank": self.dense_rank, "fused_score": round(self.fused_score, 6),
                "via": self.via}


class Backend(Protocol):
    """A storage + retrieval engine. Swapping it must not change the tools."""

    name: str

    def sync(self, notes: Iterable[tuple] | None = None, full: bool = False) -> dict:
        """Bring the index in line with the vault. Returns
        ``{"changed", "deleted", "total", "elapsed"}``. Must be safe to call when
        already current (incremental)."""
        ...

    def search(self, query: str, k: int, *, tag: str | None = None,
               folder: str | None = None, exclude: str | None = None) -> list[Hit]:
        """Ranked hits for ``query``. Must never raise on an empty/missing index.
        Lexical hits that contain every content term come first, the best partial
        matches follow."""
        ...

    def count(self) -> int:
        """Approximate number of indexed chunks (0 when there is no index)."""
        ...

    def status(self) -> dict:
        """Health for ``vault_status``: notes_on_disk, notes_indexed, last_run,
        stale_count, stale (a bounded sample), backend."""
        ...

    def reset(self) -> None:
        """Drop all indexed state (does not touch the vault)."""
        ...

    def health(self) -> dict:
        """Diagnostics for `cog-brain doctor`."""
        ...
