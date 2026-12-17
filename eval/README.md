# Recall eval

A recall benchmark for the retrieval path (`operations.semantic_search`): a **golden set** of
queries, each with the notes it must find, a harness that runs it (`tests/eval_recall.py`) and
a comparative driver for several backends (`tests/eval_compare.py`).

## The golden set is private

A golden set is written from real notes, so it carries vault metadata: note names, folder
names, the owner's topics. It is never tracked in this repository (it was, with a run
artifact, until 2026-12-17; both were removed from the history). The harness reads it from
`~/.config/cog-brain/eval/queries.json` (override with `--queries PATH`) and writes every run
artifact next to it (`last_run.json`), never into the repository.

## Run

```bash
uv run python tests/eval_recall.py                                   # installed config, private golden set
uv run python tests/eval_recall.py --audit                           # check the golden set, no search
uv run python tests/eval_recall.py --vault /tmp/v --backend markdown # temp vault
cog-brain eval --backend sqlite                                       # the same harness through the CLI
```

The plain run searches every query with `k=20` and `chunks_per_note=1`, times every query
(first = cold, rest = warm) and prints recall@1/@5/@20 and MRR per kind and overall, the warm
p50/p95 latency and the rate of hits that carry a `why` dict. It writes `last_run.json` next
to the golden set: no absolute path (`vault` is the vault's basename, `queries` the path
relative to the repository when it is inside it, else its file name), and per item only
`query`, `kind` and `rank`; the console output keeps the per-item top-5 evidence for local
reading.

| Exit code | Meaning |
|---|---|
| 0 | overall recall@5 is at or above the proposed floor |
| 1 | overall recall@5 is below the proposed floor (plain run), or an item breaks its rule (`--audit`) |
| 2 | the golden set is missing or invalid, an expected note is missing, or the backend failed |

Flags: `--vault`, `--backend sqlite|qdrant|markdown`, `--state-dir` (index and manifest
location), `--queries` (another golden set; the run is written next to it). The overrides are
read from the environment at import time, so run the file as its own process — inside a process
that already imported `cog_brain` they are ignored (the harness prints a warning).

Temp vaults: `markdown` needs no index. `sqlite` and `qdrant` need an index built for that
vault in that state dir, e.g.
`COG_BRAIN_VAULT=/tmp/v COG_BRAIN_BACKEND=sqlite COG_BRAIN_STATE_DIR=/tmp/state python -m cog_brain.indexer`.
Point `COG_BRAIN_COLLECTION` at a scratch collection before using `qdrant` with a temp vault.

The harness never writes a note and makes no chat/LLM calls. Embedding the query is part of
`semantic_search` itself (Ollama embeddings for the `qdrant` backend).

## Building a golden set

Write every item from the **body of the target note, before any search is run**, then freeze
the file. `--audit` re-checks the rules below against the vault.

Shared definitions. A token is a run of `[0-9A-Za-zА-Яа-яЁё_]`, the vocabulary the lexical
backends index. Document frequency (df) is counted over the index text of every indexable note
(title, aliases, tags, headings, description, body). A token is **distinctive** when it appears
in fewer than 10% of notes (never fewer than 8). A distinctive query token is *exact* in a note
when it occurs there verbatim, a *prefix* when it is a 4+ character prefix of a note token (BM25
prefix search matches it), and *same stem* when both share a prefix of at least 4 characters
that covers all but the last two of the shorter form («решения» vs «решение» — a different
inflection that no prefix search can match).

Targets are indexable notes of at least 300 characters; no daily note, no retracted note, and
no note is used twice.

| kind | rule |
|---|---|
| `lexical` | a distinctive term of the query occurs verbatim in the **body** of the target (not only in its title), inside a natural phrase |
| `semantic` | a paraphrase of what the note is about; no distinctive token is exact, a prefix, or the same stem as any token of the target — only common vocabulary overlaps |
| `title` | the query is the note's title or file stem as a person types it: lower case, separators as spaces, no emoji, the leading words of a long title. Near-duplicate notes that share a title are all listed in `expect` |
| `morphology` | the query puts a Russian word in another inflected form than the note text («планировщика» vs «планировщик»). Nothing else links the query to the target: no exact term, no prefix — only the shared stem |

An item that shares a term with its target for any other reason, or whose target is too short,
is rewritten before the freeze. A reference set mixes mostly Russian with several English
queries and includes colloquial phrasing and a typo in a non-keyword word. Do not edit a query,
an `expect` list or a kind after looking at results; a changed set needs a new baseline. Add
items only by the rules above and keep `--audit` clean, and record the set's sha256 with every
baseline.

## Acceptable recall (proposals)

These floors are proposals to be confirmed by the vault owner, not measured targets.

| kind | floor | why this level |
|---|---|---|
| title | recall@1 ≥ 0.85 | typing a note's name should put it first almost every time |
| lexical | recall@5 ≥ 0.85 | a verbatim distinctive term is what BM25 is built for |
| morphology | recall@5 ≥ 0.75 | BM25 does not inflect; only the dense leg can carry it |
| semantic | recall@5 ≥ 0.60 | a paraphrase shares no term with the note — the hardest kind |
| overall | recall@5 ≥ 0.755 | count-weighted mean of the per-kind recall@5 floors (title@5 uses its recall@1 floor) |

The overall floor is the harness's exit-code gate.

## Baseline

Measured 2026-12-07 on commit `e4f3ba9` — the search path (`operations.semantic_search` and
`backends/`) as it was before any other slice changed it — with backend `qdrant` (dense: Ollama
`qwen3-embedding:0.6b`, sparse: `Qdrant/bm25`, RRF fusion) over the owner's private golden set:
40 items (8 title, 12 lexical, 8 morphology, 12 semantic), 636 indexed notes. Excerpt of
`uv run python tests/eval_recall.py` (header, per-floor lines and the per-item miss list
omitted):

```
kind          n   recall@1   recall@5  recall@20
title         8      0.875      1.000      1.000
lexical      12      0.917      1.000      1.000
morphology    8      0.250      0.500      0.875
semantic     12      0.000      0.250      0.583
overall      40      0.500      0.675      0.850

why: present on 0 of 800 hits (0.0%)

FAIL: overall recall@5 0.675 < 0.755 (proposed floor)
```

- `title` and `lexical` meet their floors: every item is in the top 5, one of each kind is
  second instead of first.
- `morphology` (0.500) and `semantic` (0.250) are below their floors at recall@5. Five of the
  12 semantic queries and one of the 8 morphology queries are not in the top 20 at all.
- No hit carries a `why` dict.

Noise: six runs of the same search code over the same index (three on a clean export of the
commit, three in the working tree while its search path was still identical to it) gave overall
recall@5 0.650–0.675 and recall@1 0.475–0.525, semantic recall@5 0.167–0.250, morphology
recall@5 0.500 every time. Each leg is deterministic by itself; the fused list is not, because
RRF gives points that sit at the same rank in one leg the same score and Qdrant returns such
ties in arbitrary order. An item on a cut can flip between runs, so read a difference of one
item as noise.

## Comparing backends (tests/eval_compare.py)

```bash
uv run python tests/eval_compare.py --collection cog_brain_eval_scratch --repo ~/CODES/h/cog-brain
uv run python tests/eval_compare.py --vault /tmp/v --queries /tmp/v/queries.json
```

One frozen vault and golden set (default: the private golden set); every backend runs in its
own subprocess, because `cog_brain.config` freezes at import. `sqlite-lexical`
(`COG_BRAIN_SQLITE_VEC=false`) and `sqlite-hybrid` (dense leg on the real local fastembed
model — the offline self-check opts into a deterministic fake embedder by setting
`COG_BRAIN_EVAL_FAKE_EMBEDDER=1`) build their indexes with `python -m cog_brain.indexer --full`
into `--state-dir` (default: a fresh tempdir); `markdown-lexical` needs no index; `qdrant` runs
only with `--collection`, only when the configured Qdrant and Ollama endpoints answer within
2 s (docker is never started), never under the configured collection name, and its scratch
collection is deleted afterwards. The vault is read-only throughout.

Metrics per backend: recall@1/5/20 and MRR per kind and overall, cold and warm p50/p95 query
latency, index build time, project-scoped vs unscoped recall@5 (`Brain.search` with the
expected note's `project` frontmatter value or first tag as identity; items without an
identity are reported as not scoped), and — with `--repo` — the lifecycle context-injection
cost of `hook_context` (lexical, as shipped) and `Brain().context(lexical=False)`: cold and
warm wall time, packet chars, estimated tokens.

Output: one comparison table on stdout, one aggregated JSON at `--out` (default: a tempdir
file). The JSON holds numbers only — no paths, no note names, no query texts.
