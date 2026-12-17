"""Recall evaluation of `semantic_search` against a frozen golden set (~/.config/cog-brain/eval/queries.json).

Read-only on the vault: the harness only searches. It writes `last_run.json` next to the
golden set and never a note. The written file is redacted: no absolute path, no home
directory, no note names (`vault` is the basename, `queries` the repo-relative path, items
carry only query/kind/rank); the console keeps the per-item top-5 evidence.

    uv run python tests/eval_recall.py                                  # live vault, installed config
    uv run python tests/eval_recall.py --vault /tmp/v --backend markdown  # temp vault
    uv run python tests/eval_recall.py --audit                           # check the golden set, no search

Run it as its own process: `cog_brain.config` freezes vault and backend at import, so
`--vault/--backend/--state-dir` are ignored inside a process that already imported cog_brain.

Every query is timed: the first query reports the cold latency, the rest the warm p50/p95.
The table adds MRR — the mean reciprocal rank of the first expected note.

Exit code: 1 only when overall recall@5 is below the proposed floor, else 0. An invalid
golden set or a failing backend exits 2. `--audit` exits 1 when an item breaks its rule.
"""
import argparse
import hashlib
import json
import math
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GOLDEN_SET = Path.home() / ".config" / "cog-brain" / "eval" / "queries.json"  # private: never tracked
KINDS = ("title", "lexical", "morphology", "semantic")
CUTS = (1, 5, 20)
K = CUTS[-1]
# Proposed floors, not measured targets (eval/README.md, "Acceptable recall"). `title@5` is
# no proposal of its own: it repeats the @1 floor so every kind weighs on the overall floor.
PROPOSED = {"title": {1: 0.85, 5: 0.85}, "lexical": {5: 0.85},
            "morphology": {5: 0.75}, "semantic": {5: 0.60}}
TOP_SHOWN = 5
MIN_NOTE_CHARS = 300
COMMON_DF_SHARE = 0.10  # a token in >= this share of notes is common vocabulary, not a term
COMMON_DF_MIN = 8  # ... but never fewer notes: a share alone means nothing in a tiny vault

_TOKEN = re.compile(r"[0-9A-Za-zА-Яа-яЁё_]+")  # the vocabulary the lexical backends index
_CYRILLIC = re.compile(r"\A[А-Яа-яЁё]+\Z")


class EvalError(Exception):
    """The run cannot produce a recall number (bad golden set, dead backend)."""


def _tokens(text: str) -> set[str]:
    return {t.lower() for t in _TOKEN.findall(text)}


def _stem_shared(query_token: str, note_token: str) -> bool:
    """Same stem, different ending («решения» vs «решение»): no prefix search can match."""
    common = len(os.path.commonprefix([query_token, note_token]))
    return common >= 4 and common >= min(len(query_token), len(note_token)) - 2


def _squeeze(text: str) -> str:
    return " ".join("".join(c if c.isalnum() else " " for c in text.lower()).split())


def _load(path: Path) -> list[dict]:
    try:
        items = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise EvalError(f"cannot read the golden set {path}: {error}") from error
    if not isinstance(items, list) or not items:
        raise EvalError(f"golden set {path} must be a non-empty JSON array")
    for n, item in enumerate(items, 1):
        ok = (isinstance(item, dict) and set(item) == {"query", "expect", "kind"}
              and isinstance(item["query"], str) and item["query"].strip()
              and isinstance(item["expect"], list) and item["expect"]
              and all(isinstance(rel, str) and rel.endswith(".md") for rel in item["expect"])
              and item["kind"] in KINDS)
        if not ok:
            raise EvalError(f'{path}: item {n} must be {{"query": str, "expect": ["note.md", ...], '
                            f'"kind": {"|".join(KINDS)}}}')
    return items


def _check_paths(items: list[dict], vault: Path) -> None:
    missing = sorted({rel for item in items for rel in item["expect"] if not (vault / rel).is_file()})
    if missing:
        raise EvalError(f"{len(missing)} expected notes are not in the vault {vault}: "
                        + "; ".join(missing[:5]))


def _audit(items: list[dict], chunking, frontmatter) -> list[str]:
    """One line per golden-set rule an item breaks (eval/README.md, "Building a golden set")."""
    notes: dict[str, dict] = {}
    df: Counter = Counter()
    for path, rel in chunking.iter_notes():
        try:
            chunks = chunking.chunks_for(path, rel)
            raw = path.read_text(encoding="utf-8")
            fm = frontmatter.parse(frontmatter.split(raw)[0])
        except Exception:  # noqa: BLE001 — a note the indexer cannot parse is not audit material
            continue
        tokens: set[str] = set()
        for chunk in chunks:
            tokens |= _tokens(chunk["embed_text"])
        notes[rel] = {"tokens": tokens, "body": _tokens(frontmatter.split(raw)[1]),
                      "title": str(chunks[0]["note_title"]), "stem": path.stem, "chars": len(raw),
                      "retracted": str(fm.get("retracted", "")).strip().lower() in ("true", "yes", "1")}
        df.update(tokens)
    common = max(COMMON_DF_SHARE * len(notes), COMMON_DF_MIN)

    problems = []
    for n, item in enumerate(items, 1):
        kind, expect = item["kind"], item["expect"]
        where = f"item {n} [{kind}] {item['query']!r}"
        for rel in expect:
            note = notes.get(rel)
            if note is None:
                problems.append(f"{where}: {rel} is not indexable")
                continue
            if note["chars"] < MIN_NOTE_CHARS:
                problems.append(f"{where}: {rel} has {note['chars']} chars < {MIN_NOTE_CHARS}")
            if any("daily" in part.lower() for part in Path(rel).parts[:-1]):
                problems.append(f"{where}: {rel} is a daily note")
            if note["retracted"]:
                problems.append(f"{where}: {rel} is retracted")
        known = [notes[rel] for rel in expect if rel in notes]
        if not known:
            continue
        have: set[str] = set().union(*(note["tokens"] for note in known))
        body: set[str] = set().union(*(note["body"] for note in known))
        exact, prefix, stem = [], [], []
        for token in dict.fromkeys(t.lower() for t in _TOKEN.findall(item["query"])):
            if df[token] >= common:  # common vocabulary may be shared by every kind
                continue
            if token in have:
                exact.append(token)
            elif any(len(token) >= 4 and t != token and t.startswith(token) for t in have):
                prefix.append(token)
            elif any(_stem_shared(token, t) for t in have):
                stem.append(token)
        if kind == "lexical" and not set(exact) & body:
            problems.append(f"{where}: no distinctive query term appears verbatim in the note body")
        if kind == "morphology":
            if exact or prefix:
                problems.append(f"{where}: shares a whole term with the note (exact={exact}, "
                                f"prefix={prefix}); only an inflected form may be shared")
            pairs = [(q, t) for q in stem for t in have
                     if _CYRILLIC.fullmatch(q) and _CYRILLIC.fullmatch(t) and _stem_shared(q, t)]
            if not pairs:
                problems.append(f"{where}: no Russian inflection differs from the note text")
        if kind == "semantic" and (exact or prefix or stem):
            problems.append(f"{where}: shares a term with the note (exact={exact}, "
                            f"prefix={prefix}, stem={stem})")
        if kind == "title":
            q = _squeeze(item["query"])
            if not any(q and (_squeeze(note[key]) == q or _squeeze(note[key]).startswith(q + " "))
                       for note in known for key in ("title", "stem")):
                problems.append(f"{where}: neither the title nor the file stem of {expect[0]} matches")
    return problems


def _recall(records: list[dict]) -> dict[str, dict]:
    table = {}
    for kind in (*KINDS, "overall"):
        rows = records if kind == "overall" else [r for r in records if r["kind"] == kind]
        if rows:
            hits = [sum(r["rank"] is not None and r["rank"] <= cut for r in rows) for cut in CUTS]
            mrr = sum(1 / r["rank"] for r in rows if r["rank"]) / len(rows)
            table[kind] = {"n": len(rows), **{f"recall@{cut}": round(hit / len(rows), 4)
                                              for cut, hit in zip(CUTS, hits)}, "mrr": round(mrr, 4)}
    return table


def _percentile(samples: list[float], share: float) -> float:
    """Nearest-rank percentile of wall-clock milliseconds."""
    ordered = sorted(samples)
    return ordered[min(len(ordered) - 1, max(0, math.ceil(share * len(ordered)) - 1))]


def _repo_rel(path: Path) -> str:
    """The golden-set location as the repo-relative path, or the bare name outside the repo."""
    try:
        return path.resolve().relative_to(REPO).as_posix()
    except ValueError:
        return path.name


def _run(items: list[dict], queries: Path, config, operations) -> tuple[dict, Path]:
    records, hits_total, with_why = [], 0, 0
    cold_ms, warm_ms = None, []
    for item in items:
        started = time.perf_counter()
        try:
            raw = operations.semantic_search(item["query"], k=K, chunks_per_note=1)
        except Exception as error:  # noqa: BLE001 — a dead backend is not a recall number
            raise EvalError(f"semantic_search failed on {item['query']!r}: "
                            f"{type(error).__name__}: {error}") from error
        elapsed_ms = (time.perf_counter() - started) * 1000
        if raw.startswith("error:"):
            raise EvalError(f"semantic_search rejected {item['query']!r}: {raw}")
        hits = json.loads(raw)
        paths = [hit.get("file_path") for hit in hits]
        rank = next((i for i, path in enumerate(paths, 1) if path in item["expect"]), None)
        if cold_ms is None:
            cold_ms = elapsed_ms  # the first query pays for backend init, the rest do not
        else:
            warm_ms.append(elapsed_ms)
        records.append({"query": item["query"], "kind": item["kind"], "expect": item["expect"],
                        "rank": rank, "top": paths[:TOP_SHOWN], "ms": round(elapsed_ms, 1)})
        hits_total += len(hits)
        with_why += sum(isinstance(hit.get("why"), dict) and bool(hit["why"]) for hit in hits)
    table = _recall(records)
    try:
        stats = operations.index_stats()
    except Exception as error:  # noqa: BLE001
        raise EvalError(f"index status failed: {type(error).__name__}: {error}") from error
    overall = table["overall"]
    floor = sum(cuts[5] * table[kind]["n"] for kind, cuts in PROPOSED.items() if kind in table) / overall["n"]
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "vault": config.VAULT.name, "backend": config.BACKEND, "k": K, "chunks_per_note": 1,
        "queries": _repo_rel(queries),
        "queries_sha256": hashlib.sha256(queries.read_bytes()).hexdigest(),
        "index": {key: stats.get(key) for key in
                  ("backend", "notes_on_disk", "notes_indexed", "last_run", "stale_count", "state")},
        "proposed": {f"{kind}@{cut}": target for kind, cuts in PROPOSED.items() for cut, target in cuts.items()},
        "recall": table,
        "overall_floor_at5": round(floor, 4),
        "hits": hits_total, "hits_with_why": with_why,
        "why_rate": round(with_why / hits_total, 4) if hits_total else 0.0,
        "latency": {"cold_ms": round(cold_ms, 1),
                    "warm_p50_ms": round(_percentile(warm_ms, 0.50) if warm_ms else cold_ms, 1),
                    "warm_p95_ms": round(_percentile(warm_ms, 0.95) if warm_ms else cold_ms, 1)},
        "verdict": "pass" if overall["recall@5"] >= floor else "fail",
        "items": records,
    }
    out = queries.parent / "last_run.json"
    # Redaction: the run file is tracked in a public repo, so it carries no home path, no
    # absolute path and no note names — the console keeps the per-item `top` evidence.
    public = {**report, "items": [{"query": r["query"], "kind": r["kind"], "rank": r["rank"]}
                                  for r in records]}
    out.write_text(json.dumps(public, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return report, out


def _print_report(report: dict, out: Path) -> None:
    index = report["index"]
    print(f"cog-brain recall eval: backend={report['backend']} vault={report['vault']}")
    print(f"index: {index.get('notes_indexed')}/{index.get('notes_on_disk')} notes indexed, "
          f"last run {index.get('last_run') or 'never'}, stale={index.get('stale_count')} ({index.get('state')})")
    print(f"\n{'kind':<11}{'n':>4}" + "".join(f"{f'recall@{cut}':>11}" for cut in CUTS) + f"{'mrr':>9}")
    for kind, row in report["recall"].items():
        print(f"{kind:<11}{row['n']:>4}" + "".join(f"{row[f'recall@{cut}']:>11.3f}" for cut in CUTS)
              + f"{row['mrr']:>9.3f}")
    print("\nproposed floors (eval/README.md):")
    for key, target in report["proposed"].items():
        kind, cut = key.split("@")
        value = report["recall"][kind][f"recall@{cut}"]
        print(f"  {key:<13}{value:>7.3f} {'>=' if value >= target else '< '} {target:.2f}  "
              f"{'ok' if value >= target else 'BELOW'}")
    print(f"\nwhy: present on {report['hits_with_why']} of {report['hits']} hits ({report['why_rate']:.1%})")
    latency = report["latency"]
    print(f"latency: cold {latency['cold_ms']:.1f} ms, warm p50 {latency['warm_p50_ms']:.1f} ms / "
          f"p95 {latency['warm_p95_ms']:.1f} ms (first query cold, rest warm)")
    missed = [r for r in report["items"] if r["rank"] is None or r["rank"] > 5]
    if missed:
        print("\nnot in the top 5:")
        for r in missed:
            print(f"  [{r['kind']}] {r['query']}  ->  rank={r['rank']}, top: {', '.join(r['top'][:3]) or '-'}")
    ok = report["verdict"] == "pass"
    value = report["recall"]["overall"]["recall@5"]
    print(f"\n{'PASS' if ok else 'FAIL'}: overall recall@5 {value:.3f} "
          f"{'>=' if ok else '<'} {report['overall_floor_at5']:.3f} (proposed floor); run written to {out}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--vault", help="vault root (default: the installed config)")
    parser.add_argument("--backend", choices=("sqlite", "qdrant", "markdown"),
                        help="memory backend (default: the installed config)")
    parser.add_argument("--state-dir",
                        help="index and manifest location; point it at a temp dir for a temp vault")
    parser.add_argument("--queries", type=Path, default=GOLDEN_SET,
                        help="golden set (default: ~/.config/cog-brain/eval/queries.json; private, never tracked)")
    parser.add_argument("--audit", action="store_true",
                        help="check the golden set against its construction rules; no search")
    args = parser.parse_args(argv)

    overrides = [("COG_BRAIN_VAULT", args.vault), ("COG_BRAIN_BACKEND", args.backend),
                 ("COG_BRAIN_STATE_DIR", args.state_dir)]
    frozen = "cog_brain.config" in sys.modules
    for key, value in overrides:
        if value is not None:
            os.environ[key] = str(value)
    if frozen and any(value is not None for _, value in overrides):
        print("warning: cog_brain is already imported in this process, so --vault/--backend/--state-dir "
              "may be ignored; run this file as its own process", file=sys.stderr)
    sys.path.insert(0, str(REPO / "src"))
    from cog_brain import chunking, config, frontmatter, operations

    try:
        items = _load(args.queries)
        _check_paths(items, config.VAULT)
        if args.audit:
            problems = _audit(items, chunking, frontmatter)
            for line in problems:
                print(line)
            print(f"audit: {len(problems)} problem(s) in {len(items)} items")
            return 1 if problems else 0
        report, out = _run(items, args.queries, config, operations)
    except EvalError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    _print_report(report, out)
    return 0 if report["verdict"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
