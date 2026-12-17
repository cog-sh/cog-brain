# cog-brain: корректность retrieval и устойчивость интеграций

Дата: 2026-12-17. Baseline: `f29bc63`. Область: dense-слой sqlite backend, публичные поверхности retrieval (`Brain.search`, `operations.semantic_search`, JSON CLI, MCP-адаптер), lifecycle recall, упаковка (MCP), eval artifacts.

Это отчёт evidence-first: каждый finding проверялся независимо от внешнего аудита regression check, написанным до фикса и запущенным на коде baseline; падающий вывод приведён дословно. Тесты — script-файлы в `tests/`, офлайн, на tempdir-хранилищах с детерминированным fake embedder. Реальный vault читался только там, где это названо (Phase 4, `eval_recall.py --audit`, `test_server.py`).

## Вывод

- Подтверждены все 10 findings. F7 распадается на две независимые причины — backend и API — и закрыт с двух сторон. Уточнение одно, на вывод не влияет: в sqlite-vec 0.1.9 `distance_metric` — constraint столбца, а не опция таблицы.
- Исправлено в `backends/sqlite.py`: orphan vectors (F1), несохраняемая совместимость модели (F2), отсутствие backfill (F3), слепой `health()` (F4), неизоляция ошибок embedding (F5), L2 вместо заявленного cosine (F6), starvation фильтрованного KNN (F7, backend). В API: starvation project-scoping (F7, API) и расхождение ranking/provenance/reranking (F8).
- MCP перестал быть обязательной зависимостью установки и runtime; существующие MCP-клиенты получают именованную подсказку и миграцию, а не traceback.
- По ходу работы найдены и закрыты ещё восемь дефектов вне списка аудита — раздел «Найдено сверх списка»: среди них жёсткий лимит sqlite-vec на KNN `k` (ронял lifecycle/scoped-поиск на реальном индексе) и подмена реальной модели fake embeddings в сравнительном harness.
- Qdrant дозамерен во втором прогоне, когда endpoint включили: r@1 0.675, r@5 0.700, r@20 0.900, MRR 0.709 — лучший r@1 и r@20, r@5 ниже sqlite-hybrid.
- F10 закрыт решением владельца: golden set вынесен из репозитория, история переписана и принудительно запушена (`origin/main` = `0aa60d5`). 11 коммитов этой работы лежат поверх локально, без push, и ждут внешнего ревью.
- Коммиты поверх переписанного baseline: `fix(sqlite): keep dense vectors consistent with chunks`; `fix(search): one ranking pipeline for Brain.search and semantic_search`; `build!: make mcp an optional extra`; `test(eval): comparative benchmark harness with MRR, latency and redacted artifacts`; `fix(sqlite): invalidate vectors written while disabled, repair duplicates`; `fix(sqlite): honour sqlite-vec's 4096 KNN limit without losing scoped hits` (+ regression checks отдельным коммитом); `fix(search): scoped reranking sees the same candidate pool as unscoped`; `fix(install): every emitted MCP launcher pins mcp`; `feat(hook): lifecycle recall uses the sqlite index (F9)`; этот отчёт. Публичный tip — `chore(eval)!: move the golden set out of the repository` поверх переписанного `f29bc63` (`f05360b`).

## Findings

| # | Finding | Verdict | Доказательство на baseline | Regression checks | Фикс |
|---|---|---|---|---|---|
| F1 | `_forget()` удаляет chunks до vec_chunks | подтверждён | `sqlite.py:134-139`: subquery пуст после первого DELETE | `tests/test_dense_index.py` | `sqlite.py` `_forget`, `_ensure_chunks`, `_drop_vec_orphans` |
| F2 | `vec_dims` не сохраняется, смена модели не rebuild | подтверждён | `sqlite.py:117-128` | то же | `_vec_meta` / `_vec_stale_reason` / `_create_vec_table` |
| F3 | lexical→dense без backfill | подтверждён | `sqlite.py:144-170`: embed только в ветке `changed` | то же | `_embed_missing` внутри `sync()` |
| F4 | dense health без полноты и совместимости | подтверждён | `sqlite.py:328-332` | то же | `_dense_health` |
| F5 | ошибки probe/embed ломают degradation | подтверждён | `sqlite.py:117`, `:160-172`, `:244` | то же | `__init__` без embed, `_note_failure`, try в `_dense` |
| F6 | заявлен cosine, по факту default vec0 | подтверждён | DDL без `distance_metric`; default = L2 (замер) | то же | `_vec_ddl` + `vec_metric` в compatibility check |
| F7 backend | tag/folder после ограниченного KNN | подтверждён | `sqlite.py:251` `limit = max(k*4, 50)` | то же | `_knn_rows` |
| F7 API | project filter после global pool | подтверждён | `api.py:128`, `:134-136` | `tests/test_retrieval_parity.py` | `rank_candidates(keep=…)` |
| F8 | Brain.search ≠ semantic_search | подтверждён | `api.py:109-147`, `operations.py:369-425` | то же | один pipeline `operations.rank_candidates` |
| F9 | lifecycle recall `lexical=True` | подтверждён | `integration.py:23` | `tests/test_lifecycle_recall.py` | по замеру, раздел Phase 4 |
| F10 | публичные eval artifacts раскрывают vault | подтверждён | репозиторий PUBLIC; в истории `eval/queries.json`, `eval/last_run.json`, `eval/README.md` | `tests/test_eval_harness.py` | golden set вне репозитория, история переписана и запушена |

Ни один finding не отвергнут.

### F1 — orphan vectors и rowid reuse

Baseline: `_forget` выполняет `DELETE FROM chunks WHERE rel_path=?`, затем `DELETE FROM vec_chunks WHERE chunk_rowid IN (SELECT rowid FROM chunks WHERE rel_path=?)` — subquery уже пуст. Тот же путь в `_ensure_chunks` (DROP TABLE chunks без `vec_chunks`), в `reset()` при выключенных vectors и при sync, оборванном после вставки chunks. FTS5 отдаёт освобождённый максимальный rowid следующей вставке (проверено: old=4, new=4), поэтому старый vector склеивается с новым текстом.

Дословно, код baseline, `tests/test_dense_index.py`:

```
 FAIL note update: vectors == chunks
 FAIL note update: no orphan
 FAIL note delete: vectors == chunks after delete
 FAIL note delete: no orphan after delete
 FAIL delete-then-recreate at the same path: vectors == chunks
 FAIL delete-then-recreate: no orphan
```

Фикс: `_forget` удаляет vectors по `rel_path` до chunks; rebuild в `_ensure_chunks` чистит vector table; перед каждым backfill `_drop_vec_orphans` удаляет строки без chunk или с другой `rel_path`. Detector доступен в `health()` как `dense_orphans`.

### F2 — совместимость модели не сохранялась

Baseline читал `meta.vec_dims`, который никто не писал, и писал `meta.vec_model`, который никто не читал. Смена модели не обнаруживалась ни при равной, ни при другой размерности.

Фикс: тройка `vec_dims` / `vec_model` / `vec_metric` пишется в `_create_vec_table` и читается при открытии. Изменённая модель только помечает table stale: `search` деградирует до lexical и не мутирует индекс, следующий `sync()` пересоздаёт table и пере-embed'ит ровно недостающие chunks. Дрейф размерности при том же имени модели ловится на backfill (`_reembed_all`).

Ограничение: полный индекс с неизменёнными текстами не заметит смену размерности при том же имени модели до первого отсутствующего vector.

### F3 — lexical→dense без backfill

Baseline embed'ил только внутри ветки `changed` в `_index_file`; note с неизменным `text_hash` навсегда оставался без vector, dense recall молча пуст.

```
 FAIL reopening a lexical-only index with vectors on reports dense incomplete (dense_missing: 3 → 0 после sync)
```

Фикс: `_embed_missing` внутри `sync()` embed'ит ровно chunks без vector. Проверено: миграция embed'ит каждый unchanged note ровно один раз; no-change incremental sync — 0 embeds.

### F4 — `health()` не проверял индекс

Baseline: `"dense": self._vec is not None and self._dims is not None`.

Фикс: `dense` остаётся boolean («полн и совместим»), рядом `dense_stale` (причина), `dense_missing`, `dense_orphans`, `dense_vectors`, `dense_error`. Потребители (`cli doctor` печатает dict, `operations` читает только `status()`) не менялись.

### F5 — изоляция ошибок embedding

Baseline: dimension probe в `__init__` без try; embed внутри транзакции note (один сбой откатывал и lexical rows); embed запроса в `_dense` без try.

```
 FAIL __init__ performs zero embed calls on a fresh index — 2
 FAIL __init__ never even touches the embedder — [1, 1]
```

Фикс: `__init__` не вызывает embedder; `_index_file` чисто lexical; `_dense` ловит исключение и возвращает lexical hits; ошибка embedding note попадает в `failures` → `status()["failed"]`, note остаётся searchable, следующий sync backfill'ит.

### F6 — cosine заявлен, L2 доставлялся

Замер на sqlite-vec 0.1.9: default metric — L2; для q=(1,0), v0=(2,1), v1=(1,−0.9) порядок default `[(1, 0.8999), (0, 1.4142)]`, с cosine constraint `[(0, 0.10557), (1, 0.25671)]` — порядок меняется. Реальная default model `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` (384 dims) выдаёт не нормализованные vectors: norms 4.063 и 5.384, то есть L2 подмешивает длину embedding'а к углу.

Фикс: `_vec_ddl` объявляет `distance_metric=cosine`; `vec_metric` входит в compatibility check, table со старым DDL помечается stale и пересоздаётся.

### F7 backend — starvation фильтрованного KNN

Baseline: один KNN с `LIMIT max(k*4, 50)`, tag/folder/exclude применялись после JOIN. Сценарий: 120 decoy ближе к запросу, чем 3 заметки с тегом.

```
 FAIL a small tag inside a large decoy set returns the true top-k dense order
```

Фикс: `_knn_rows` наращивает over-fetch, пока не наберётся `k` строк, переживших фильтры, или table не исчерпана; результат равен brute-force cosine по отфильтрованным строкам.

### F7 API — starvation project scoping

Baseline `Brain.search(project=…)` брал `backend.search(query, max(limit*5, 50))` глобально и отбрасывал чужое в Python.

```
 FAIL project search is not starved by stronger notes of other projects — scoped=[] alone=['p1.md', 'p2.md', 'p3.md']
 FAIL project search with limit=1 lists the best P note — []
 FAIL lexical project search is not starved either — []
```

Фикс: фильтр проекта выполняется внутри ranking pipeline (`keep`), fetch растёт до размера индекса и останавливается при исчерпании backend; фильтр — до cut reranker'а.

### F8 — два ranking pipeline

```
 FAIL why parity: 'решение по мониторингу' k=1 — [('body-hits.md', [], ['dense_rank', 'fused_score', 'lexical_rank', 'matched_terms', 'via'])]
 FAIL order parity, reranker on: k=3 — ['body-hits.md', 'long.md', 'monitoring.md'] vs ['title-hit.md', 'monitoring.md', 'body-hits.md']
 FAIL mcp context notes match the scoped Brain.search order and carry why
 FAIL cli call context notes carry why
```

Фикс: `operations.rank_candidates` — единственный путь кандидатов и rerank для `semantic_search` и `Brain.search`. Формы выходов не менялись: `semantic_search` — тот же JSON list; `Brain.search` — `{hits, index, backend, warnings}`, каждый hit дополнительно несёт `why`. `Brain.context`, JSON CLI (`call search`, `call context`) и MCP tools (`semantic_search`, `context`) наследуют один ranking. Дополнительно выровнено: неподдерживаемый `COG_BRAIN_RERANKER` теперь отвергается обеими поверхностями одинаково (раньше `Brain.search` молча его игнорировал).

### F10 — публичные eval artifacts

`gh repo view cog-sh/cog-brain --json visibility` → `PUBLIC`. До переписывания истории в git отслеживались `eval/queries.json` и `eval/last_run.json`.

- `eval/queries.json`: 40 запросов, 45 `expect`-записей, 45 имён заметок: 4 корпоративные во вложенных папках проектов, 6 личных в домашней папке, 35 заголовков root-заметок DevOps/SRE; тексты запросов описывают темы работы владельца.
- `eval/last_run.json`: абсолютные домашние пути, `items[].top` — 200 путей результатов, 155 имён заметок сверх golden set (включая номера корпоративных тикетов), размер индекса.

Решение владельца (2026-12-17): rewrite history. Сделано:

- golden set перенесён из репозитория в `~/.config/cog-brain/eval/queries.json` (sha256 `7c9fc1e7…dc638` без изменений; `--queries` перекрывает); harness по умолчанию читает его оттуда и пишет `last_run.json` рядом, вне репозитория;
- `eval/queries.json`, `eval/last_run.json` и старый `eval/README.md` с примерами удалены из всей истории (`git filter-repo`: `--invert-paths` по трём путям, домашний путь заменён на `~`);
- история переписана и принудительно запушена: `origin/main` = `0aa60d5` — 19 переписанных коммитов плюс `chore(eval)!: move the golden set out of the repository`; 11 коммитов этой работы лежат поверх локально и ждут ревью;
- проверка переписанной истории: 156 blobs, ни одного имени из golden set, ни одного запроса, ни одного домашнего пути;
- fork'ов и pull request'ов у репозитория нет.

Не удаляется force-push'ом: старые коммиты остаются доступны на GitHub по SHA до сборки мусора — нужен запрос в GitHub Support. Вне scope переписывания и осталось как есть: `tests/test_server.py` и `tests/probe_e2e.py` ссылаются на личные учебные заметки владельца (корпоративных данных в них нет), а коммиты несут email автора. Backup прежней истории — `cog-brain-pre-rewrite-2026-12-17.bundle` рядом с репозиторием; он содержит private-файлы.

## Найдено сверх списка

| Дефект | Доказательство | Фикс |
|---|---|---|
| sqlite-vec жёсткий лимит KNN `k` = 4096 | `k value in knn query too large, provided 5760 and the limit is 4096` на реальном индексе | `_knn_rows`: LIMIT ≤ min(размер table, 4096); при нехватке строк на cap — точный `vec_distance_cosine` по отфильтрованным строкам, scoped hits за пределами 4096 соседей остаются достижимы |
| Запись при `SQLITE_VEC=false` оставляла старый vector на переиспользованном rowid | `FAIL no vector remains near the pre-write meaning — [('a.md', 0.0), ('c.md', 1.0)]` | persisted `meta.vec_dirty`; при включении vectors — stale, lexical-only, полный rebuild |
| Дубликаты vectors на chunk считались здоровыми | `FAIL health does not report dense complete with duplicate vectors — {'dense': True, 'dense_vectors': 2, 'dense_orphans': 0}` | старейший rowid побеждает, излишек считается в `dense_orphans`, sync чинит |
| `--source` / `COG_BRAIN_MCP_SOURCE` без pin mcp | `local source preserved and pinned — ['uvx', '--from', '/tmp/local-repo', 'cog-brain']` | `launch_argv`: `uvx --with 'mcp>=1,<2' --from <source> cog-brain` |
| Неподдерживаемый reranker молча игнорировался `Brain.search` | `'' vs "error: COG_BRAIN_RERANKER='qwen3-reranker' is not supported…"` | `operations.reranker_error`, общий для обеих поверхностей |
| Scoped fetch повторял одинаковые запросы после исчерпания backend | `[15, 30, 60, 74]` вызовов | остановка при `len(rows) < fetch`; 1 вызов |
| Scoped reranker обрезал candidates по `k`, а не по pool | scoped reranked `limit=2` пропускал title hit `r3.md` за 160 более сильных чужих заметок | рост до rerank pool (`max(4k, 50)`), cut `kept[:pool]` |
| Hybrid leg сравнительного harness embed'ил fake 64-dim model | `FAIL the hybrid leg embeds with the real model unless this check opts into the fake` | реальная модель по умолчанию; fake только через `COG_BRAIN_EVAL_FAKE_EMBEDDER=1` |

## Phase 2 — обязательные тесты

Все в `tests/test_dense_index.py` (88 checks, офлайн, fake embedder):

| Требование | Checks |
|---|---|
| update/delete/recreate note | `note update: vectors == chunks`, `note delete: …`, `delete-then-recreate at the same path`, `FTS5 reuses the deleted max rowid…` |
| orphan vector detection | `an injected orphan (chunk gone) is counted`, `… (rel no longer matching)`, `sync repairs orphans` |
| lexical-to-dense migration | `reopening a lexical-only index with vectors on reports dense incomplete`, `migration sync completes the dense index`, `migration embeds each unchanged note exactly once` |
| dense disable/enable | `vectors off: search works and stays lexical`, `vectors on again: backfilled by sync…`, `reopening after vec-off writes reports the vectors stale`, `the rebuilt vector returns the new meaning` |
| same-dimension model migration | `same-dimension model change marks the table stale in health()`, `no mixed vectors…` |
| different-dimension migration | `__init__ survives a different-dimension model…`, `sync survives… and rebuilds with the new dims`, `dimension drift under the same model name rebuilds the table` |
| embedding failure | `sync with a failing embedder does not raise`, `an embedder raising on the query still returns lexical hits`, `get() returning None: …` |
| partial index recovery | `reopening the partial index reports dense incomplete`, `the next sync completes the interrupted index` |
| API parity | `tests/test_retrieval_parity.py`: ranking и `why` parity (reranker off/on), CLI `call search`/`call context`, MCP `semantic_search`/`context` |

Дополнительно: `__init__ performs zero embed calls`, cosine против L2 на случае с разным порядком, KNN-лимит 4096 (три checks, включая table на 4097 vectors).

## Phase 3 — контракт API и упаковка

- Python API и JSON CLI first-class: `cog-brain call search` и `call context` дают тот же ranking, что `Brain` in-process; MCP-адаптер (`semantic_search`, `context`) — тонкая обёртка над теми же operations.
- MCP больше не обязателен: `mcp` вынесен в `[project.optional-dependencies] mcp` и в dev group (test suite импортирует `server`). Без extra работают Python API, JSON CLI (`call`, `context`, `hook`) и `--simple-http` (перенесён в mcp-free `cli.py`; используется `contrib/nvim-second-brain.lua`). MCP server без extra печатает одну строку с командой установки и выходит с кодом 1.
- Миграция существующих MCP-клиентов: после upgrade server печатает именованную подсказку; пере-эмитировать конфиг клиента (`cog-brain install …`) или переустановить с extra. Каждый эмитируемый launcher сам добавляет `--with 'mcp>=1,<2'`, любой uvx source работает.
- Не ломает существующих клиентов: формы выходов `semantic_search` и `Brain.search` сохранены, `why` в `Brain.search` — аддитивное поле; `health()["dense"]` остаётся boolean.
- Документация: README (установка с и без extra, миграция, честное упоминание загрузки модели при первом index build, `COG_BRAIN_SQLITE_VEC=false` как отказ от dense), `docs/reference.md`, карта репозитория в `AGENTS.md`.

## Phase 4 — benchmark

Метод: два frozen-снапшота vault (копии только для чтения; 631 индексируемая заметка, 1874 chunk, одинаковый SHA256 корпуса в обоих запусках), один и тот же private golden set (40 запросов, sha256 `7c9fc1e7…dc638`), каждый backend — отдельный subprocess. `sqlite-hybrid` — реальная модель `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` (384 dims). Команда:

```
.venv/bin/python tests/eval_compare.py --vault <snapshot> --repo . --state-dir <run> --out <run>.json --collection cog_brain_phase4_scratch
```

| backend | r@1 | r@5 | r@20 | MRR | cold ms (1 / 2) | warm p50 / p95 ms (1 / 2) | build s (1 / 2) | scope@5 | plain@5 |
|---|---|---|---|---|---|---|---|---|---|
| sqlite-lexical | 0.575 | 0.650 | 0.700 | 0.598 | 69 / 72 | 78/126 · 76/89 | 1.2 / 1.4 | 0.857 | 0.857 |
| sqlite-hybrid | 0.600 | 0.725 | 0.775 | 0.650 | 1020 / 744 | 148/202 · 91/104 | 68.5 / 28.5 | 1.000 | 0.857 |
| markdown-lexical | 0.550 | 0.675 | 0.700 | 0.589 | 646 / 1097 | 85/653 · 134/1136 | 0 | 0.857 | 0.857 |
| qdrant | — | — | — | — | — | — | — | — | — |

- Recall детерминирован между запусками (колонки recall и MRR совпали). Latency — первый запрос в свежем процессе на занятой машине; разбег между запусками — шум. Cold у hybrid — загрузка fastembed, которую платит каждый новый процесс с dense-поиском.
- По типам запросов (`last_run.json` sqlite-hybrid, файл вне репозитория): title 1.000@1 и @5, lexical 1.000@5, morphology 0.625@5, semantic 0.333@5; overall recall@5 0.725 ниже предложенного порога 0.755. Это измерение, а не изменение: morphology и semantic порог не достигают.
- Project-scoped: project identity есть только у 7 из 40 items (33 не scoped), поэтому comparison стоит на 7 точках: hybrid 1.000 против 0.857 unscoped, lexical backends 0.857 и 0.857.
- No-op incremental sync (стоимость каждого `write_note(auto_index=True)`): 430 ms (FTS-only), 990 ms (hybrid).
- Qdrant в этих двух запусках не участвовал: endpoint был выключен, docker не запускался.

Второй прогон — когда endpoint включили, на живом vault (632 заметки, 1875 chunk, тот же golden set, один запуск; `--collection cog_brain_phase4_scratch`, scratch collection удалена):

```
.venv/bin/python tests/eval_compare.py --vault ~/SECOND_BRAIN --repo . --state-dir <run> --out <run>/compare.json --collection cog_brain_phase4_scratch
```

| backend | r@1 | r@5 | r@20 | MRR | cold ms | warm p50 / p95 ms | build s | scope@5 | plain@5 |
|---|---|---|---|---|---|---|---|---|---|
| sqlite-lexical | 0.575 | 0.650 | 0.700 | 0.598 | 76.4 | 76.6 / 86.9 | 1.4 | 0.857 | 0.857 |
| sqlite-hybrid | 0.600 | 0.725 | 0.775 | 0.650 | 804.1 | 93.8 / 110.1 | 30.3 | 1.000 | 0.857 |
| markdown-lexical | 0.550 | 0.675 | 0.700 | 0.589 | 545.8 | 72.6 / 83.5 | 0 | 0.857 | 0.857 |
| qdrant | 0.675 | 0.700 | 0.900 | 0.709 | 752.0 | 131.0 / 158.2 | 618.8 | 1.000 | 0.857 |

Qdrant (Ollama `qwen3-embedding:0.6b`, sparse BM25, RRF) даёт лучший r@1, r@20 и MRR; sqlite-hybrid — лучший r@5. Build Qdrant в 20 раз дольше (618.8 s против 30.3 s), warm p50 на 40 % выше. Recall трёх sqlite/markdown legs совпал с frozen-прогонами до третьего знака.

### F9 — lifecycle recall

Baseline: `integration.py:23` жёстко `lexical=True`. Правило решения: индексный путь не медленнее lexical scan более чем на 1000 ms (median 5 свежих процессов). Замер на реальном vault с реальным packet (карточка + 3 заметки, ~6.5 тыс. символов, ~2.0 тыс. tokens), `python -m cog_brain.cli hook --harness omp`:

| leg | median ms | 5 запусков, ms |
|---|---|---|
| markdown lexical scan (поведение baseline) | 1721 | 1813, 1700, 1725, 1714, 1721 |
| sqlite FTS index | 1260 | 1417, 1255, 1260, 1255, 1267 |
| sqlite hybrid index | 1809 | 1968, 1809, 1804, 1792, 1825 |

Packet во всех трёх legs одинаковый (те же 3 заметки). Правило выполнено: FTS быстрее scan на 461 ms, hybrid медленнее на 88 ms — hook переведён на настроенный индекс. Первый замер benchmark-агента (86 ms против 139 ms) шёл без привязанной карточки (packet 135 символов, retrieval не выполнялся) и как доказательство не используется.

Что сохранилось: `markdown` и `qdrant` остаются на `lexical=True` (qdrant не открывает соединение в hook — проверено патчем `get_backend`); sqlite без единого запуска индекса (`last_run` пуст) и с нечитаемым индексом падает обратно на lexical scan.

```
 FAIL index ran: hook_context uses the configured backend's index — backend=markdown warnings=['lexical retrieval']
```

Regression: `tests/test_lifecycle_recall.py` (6 checks).

Стоимость injection: packet ограничен `budget=6000` символов; измеренные packets — 1306 tokens (prompt harness'а) и ~2020 tokens (реалистичный промпт). Hook стоит ≥ 1.2 s во всех legs при разнице между legs < 0.6 s, то есть dominирует не retrieval, а остальная работа hook (запуск процесса, скан карточек по всем заметкам, бюджетный цикл) — [INFERENCE] по разности legs, профиль не снимался.

## Verification

Финальный прогон после последней правки (`uv run python tests/<file>.py`):

| Скрипт | Результат |
|---|---|
| `test_local_api.py` | OK, 20 tests |
| `test_dense_index.py` | ALL PASSED, 88 checks |
| `test_retrieval_parity.py` | ALL PASSED, 77 checks |
| `test_no_mcp.py` | ALL PASSED, 23 checks (свежий venv без extra и с extra) |
| `test_eval_harness.py` | 0 failures, 38 checks |
| `test_lifecycle_recall.py` | all ok, 6 checks |
| `test_agent_surface.py`, `test_write_path.py`, `test_search_quality.py` | all ok |
| `test_search_backend.py`, `test_harnesses.py`, `test_graph_ingest.py`, `test_normalize.py`, `test_config.py` | ALL PASSED |
| `test_setup_clients.py` | OK, 19 tests |
| `eval_recall.py --audit` | 0 problems in 40 items |
| `cog-brain lint`, `cog-brain health` | exit 0 |
| `test_server.py` — документированный вид (живой vault, backend qdrant) | exit 1, 3 FAIL: `vault_status has counts` (manifest был пуст до первого index run), `write_note moc is single-wrapped` и `update_note preserved title` (кавычки frontmatter — устаревшие assertions: `frontmatter.py` менялся 2026-11-03, здесь не трогался). Цикл write → auto-index → search → delete на живом Qdrant зелёный, временные заметки удалены |
| `probe_e2e.py` — реальный MCP stdio | exit 1, 2 FAIL: `vault_status counts` (633/634 — transient из-за собственной временной заметки probe; после прогона manifest 633/633, записей без файла нет), `chunks_per_note yields >1 chunk` (верхние hits живого индекса — одночанковые заметки; путь кода эквивалентен baseline). Handshake и tools/list зелёные |

`uv sync` чист; `dryer` на изменённых source — дубликатов ≥ 0.8 нет. Переписанная история перепроверена scan'ом всех blobs.

## Неподтверждённое, ограничения, риски

- Qdrant измерен одним прогоном на живом vault после включения endpoint (см. Phase 4); в двух frozen-прогонах leg пропущен. Latency Qdrant на одной машине с Ollama — ориентир, не сравнение с выделенным сервером.
- `tests/test_server.py` и `tests/probe_e2e.py` в документированном виде (живой vault, Qdrant) остаются не зелёными по причинам вне этой работы — пустой manifest на старте прогона, устаревшие assertions о кавычках frontmatter и содержимое живого индекса (см. Verification). Первый index run после пустого manifest пере-embed'ит весь vault через Ollama: ~12 минут на 1875 chunk.
- Recall@5 sqlite-hybrid 0.725 ниже предложенного порога 0.755: morphology 0.625 (порог 0.75) и semantic 0.333 (порог 0.60). Dense-слой корректен, но default model `paraphrase-multilingual-MiniLM-L12-v2` на этом corpus порог не вытягивает; выбор модели и chunking — отдельная работа, здесь не менялись.
- Project-scoped recall стоит на 7 items из 40: направление (scoped лучше unscoped на hybrid) устойчиво в двух запусках, статистическая база слабая.
- Cold latency hybrid 0.7–1.0 s в каждом свежем процессе (CLI one-shot, hook) — загрузка fastembed; warm 90–150 ms. Latency-замеры на занятой машине шумят, cold читать как ориентир.
- Hook стоит ≥ 1.2 s независимо от backend: dominирует работа вне retrieval, профиль не снимался — кандидат на отдельный slice.
- Project scoping при включённом dense слое: рост fetch добавляет новые dense-KNN кандидаты, поэтому порядок scoped результатов prefix-stable для lexical backend'ов и не строго гарантирован для dense части (parity asserted только на lexical путях).
- Полный индекс не обнаружит смену размерности при том же имени модели до первого отсутствующего vector.
- `rank_candidates` и `Brain.search` — сложные функции (CC 19 и покрытие 100 % / 95 % на первом замере; после доработки pool-логики не перемеряно); упрощать не стал — рост fetch и memoization фильтра и есть источник сложности.
- `mutator` не запускался: pytest-suite в репозитории нет. `dryer` на изменённых source: дубликатов ≥ 0.8 нет. `crapper`: в изменённых source функций с CRAP > 10 нет (худшая `_sync_vec` 10.0); в `tests/eval_recall.py` выше порога предсуществующие `_audit`, `_load`, `_run`, `_print_report`, `main`.
- F10 после force-push: старые коммиты остаются доступны на GitHub по SHA до сборки мусора — запрос в GitHub Support делает владелец. Другие клоны репозитория нужно пересоздать или сбросить на новую `origin/main`. Backup bundle рядом с репозиторием содержит private-файлы — удалить после проверки.
- `COG_BRAIN_EVAL_FAKE_EMBEDDER=1` — тестовый opt-in fake embedder'а в harness (только для офлайн self-check); по умолчанию hybrid leg использует реальную модель.
- Снапшоты vault и индексы benchmark лежали в `/tmp` и удалены по завершении.
