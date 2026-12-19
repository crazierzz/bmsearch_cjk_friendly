# bmsearch

Read-only command-line search over a **bitmagnet** PostgreSQL database, built
for a mechanical-disk-backed instance and for CJK queries.

**Tuned for CJK.** Chinese/Japanese/Korean text is not in the full-text index
(`tsv` has no Han characters), so CJK queries go through `--mode name` and the
2-gram GIN index on `lower(name)`: CJK bigrams are naturally selective, so a
typical word costs a few hundred pages instead of a full scan. Queries are
segmented with jieba into AND-ed terms (a 1-character fragment is kept inside
its token, since a 2-gram index cannot use it), `-word` exclusions are applied
in memory after recall, and results are reranked in memory with no extra
database read.

## Contents

1. [Install](#install)
2. [First-time database setup](#first-time-database-setup) — the `pg_bigm` plugin
3. [Configure](#configure)
4. [First search](#first-search)
5. [Using bmsearch](#using-bmsearch)
6. [Which mode for which query](#which-mode-for-which-query)
7. [Maintenance](#maintenance)
8. [Troubleshooting](#troubleshooting)
9. [Development](#development)

---

## Install

Requirements: **Python ≥ 3.11** and a bitmagnet database you can reach
(PostgreSQL 16 is what this has been tested on).

```bash
git clone <this repository> bmsearch
cd bmsearch
python -m pip install -e .
# or, for a system-wide install:
python -m pip install .
```

That gives you the `bmsearch` command. Dependencies: `asyncpg`, `jieba` (CJK
segmentation), `rich` (terminal output).

Skip straight to [Configure](#configure) if your database already has
`pg_bigm` and the 2-gram index on `torrents`; checking takes one command:

```bash
psql "$DSN" -c "SELECT extversion FROM pg_extension WHERE extname = 'pg_bigm'"
psql "$DSN" -c "SELECT indexdef FROM pg_indexes WHERE indexdef LIKE '%gin_bigm_ops%'"
```

---

## First-time database setup

bmsearch is read-only: **it never creates anything**. A stock bitmagnet
database is enough for `--mode fts`, but `--mode name` needs two things that
bitmagnet does not install:

| Dependency | Provided by | If missing |
|---|---|---|
| `gin (lower(name) gin_bigm_ops)` on `torrents` | **you** (this section) | `--mode name` exits 3 |
| `pg_bigm` extension | **you** (this section) | `--mode name` exits 3 |
| `gin (content_type, tsv)` on `torrent_contents` | bitmagnet migrations | `--mode fts` still correct, just slow (stderr warning) |

Three one-time steps: **compile the plugin → mount it into the postgres
container → build the index**. After that it survives bitmagnet upgrades as
long as the postgres major version does not change.

### 1. Why compile it inside the container

`pg_bigm` is not in the `postgres:16-alpine` image, nor in Alpine's package
repository. It is a C extension, so it must be compiled with the **exact same
`pg_config`** as the server (a `.so` built against another build fails to load,
often with an ABI error). The easy way is to build inside the same image.

### 2. Compile

```bash
# same image as your bitmagnet's postgres service — not a different tag
docker run --rm -it --entrypoint sh postgres:16-alpine

# inside the container:
apk add --no-cache build-base curl
pg_config --version                 # must match the server; alpine keeps it in /usr/local/bin

PG_BIGM_VER=v1.2
curl -L -o /tmp/pg_bigm.tar.gz \
  "https://github.com/pgbigm/pg_bigm/archive/refs/tags/${PG_BIGM_VER}.tar.gz"
cd /tmp && tar xzf pg_bigm.tar.gz && cd pg_bigm-*

# with_llvm=no skips bitcode generation
make USE_PGXS=1 with_llvm=no -j"$(nproc)"
make USE_PGXS=1 with_llvm=no install DESTDIR=/out
```

**About `with_llvm=no`**: the image's clang does not match the LLVM version
PostgreSQL was built with, so the bitcode step fails. Skipping it loses only
JIT inlining — `pg_bigm`'s behaviour and index quality are unchanged.

The install produces exactly three files under `/out`:

```
/out/usr/local/lib/postgresql/pg_bigm.so
/out/usr/local/share/postgresql/extension/pg_bigm.control
/out/usr/local/share/postgresql/extension/pg_bigm--1.2.sql
```

Copy them out to the host (or straight into a mounted directory):

```bash
mkdir -p /mnt/data/bitmag/pg_bigm
docker cp <build-container-id>:/out/usr/local/lib/postgresql/pg_bigm.so                    /mnt/data/bitmag/pg_bigm/
docker cp <build-container-id>:/out/usr/local/share/postgresql/extension/pg_bigm.control   /mnt/data/bitmag/pg_bigm/
docker cp <build-container-id>:/out/usr/local/share/postgresql/extension/pg_bigm--1.2.sql  /mnt/data/bitmag/pg_bigm/
```

### 3. Mount into the postgres container and preload

Add **three single-file read-only mounts**, at the paths the image uses
(`pg_config --pkglibdir` / `--sharedir`):

```yaml
services:
  postgres:
    image: postgres:16-alpine
    # ...
    volumes:
      - /mnt/data/bitmag/postgres:/var/lib/postgresql/data
      - /mnt/data/bitmag/pg_bigm/pg_bigm.so:/usr/local/lib/postgresql/pg_bigm.so:ro
      - /mnt/data/bitmag/pg_bigm/pg_bigm.control:/usr/local/share/postgresql/extension/pg_bigm.control:ro
      - /mnt/data/bitmag/pg_bigm/pg_bigm--1.2.sql:/usr/local/share/postgresql/extension/pg_bigm--1.2.sql:ro
```

Then set `shared_preload_libraries=pg_bigm` (as a `command:` flag or in
`postgresql.conf`). The extension does not require preloading, but bmsearch's
self-check reads `pg_bigm.gin_key_limit`, which is only available when the
library is preloaded. Changing `shared_preload_libraries` needs a **restart**
(`reload` is not enough):

```bash
docker compose up -d postgres
docker compose exec postgres psql -U postgres -d bitmagnet -c "SHOW pg_bigm.gin_key_limit"
# expected: 0   (an error here means the library is not loaded)
```

Keep `pg_bigm.gin_key_limit` at `0`. Limiting the number of bigrams that go
into the index makes false positives explode — measured on `remastered`:
limit 0 → 17,731 pages, limit 4 → 97,525, limit 2 → 295,196.

### 4. Create the extension (one-time DDL)

```sql
CREATE EXTENSION IF NOT EXISTS pg_bigm;
```

### 5. Build the 2-gram index (one-time DDL, slow)

```sql
CREATE INDEX CONCURRENTLY IF NOT EXISTS torrents_name_lower_bigm
    ON torrents USING gin (lower(name) gin_bigm_ops);
```

| item | note |
|---|---|
| Why `lower(name)` | recall is `lower(name) LIKE likequery(...)`; the index expression must match the query expression **exactly** |
| Why `CONCURRENTLY` | does not block bitmagnet's writes/crawl; slower, and a failure leaves an `INVALID` index |
| Duration / space | hours on an 18.6M-row / 9 GB `torrents`; reserve disk roughly the size of the table |
| Progress | `SELECT phase, blocks_done, blocks_total FROM pg_stat_progress_create_index;` |
| If interrupted | `\d torrents` shows `INVALID`; `DROP INDEX CONCURRENTLY torrents_name_lower_bigm;` and start over (an invalid index is never used) |
| Afterwards | `ANALYZE torrents;` (optional, helps the planner accept the new index sooner) |

Why `lower(name)` and not `name` or `ILIKE`? The index expression has to match
the query literally:

| query | plan | index used |
|---|---|---|
| `lower(name) LIKE likequery('示例')` | `Bitmap Index Scan` | `torrents_name_lower_bigm` |
| `name LIKE likequery('example')` | `Bitmap Index Scan` | only a non-`lower` bigram index |
| `name ILIKE likequery('示例')` | `Parallel Seq Scan` | **none** — `gin_bigm_ops` does not index `~~*` |

### 6. Verify

```sql
-- the index exists
SELECT indexdef FROM pg_indexes
 WHERE tablename = 'torrents' AND indexdef ILIKE '%gin_bigm_ops%';

-- it is really used
EXPLAIN (COSTS OFF)
SELECT info_hash, name FROM torrents
 WHERE lower(name) LIKE likequery('示例')
 LIMIT 10;
-- expect: Bitmap Index Scan on torrents_name_lower_bigm
```

Do **not** probe with `EXPLAIN SELECT 1 ... LIMIT 1`: the planner picks a
`Seq Scan` there simply because the query is too cheap, which looks like "the
index is not used". Likewise, very common terms make the planner refuse the
index — verify with a selective term such as `示例`.

```bash
bmsearch --mode name 示例 --page-size 10 --no-pager
# 248 rows, ~5 s cold / ms warm
```

bmsearch's own self-check runs on every start:

| exit code | message | what is missing |
|---|---|---|
| 3 | `pg_bigm extension is not installed` | step 4 |
| 3 | `no gin index on lower(name) found` | step 5 |
| 0 + stderr warning | `warning: no gin index on torrent_contents.tsv` | the fts index — slower, still correct |

### 7. Mode fts index

bitmagnet's migrations already create it:

```sql
SELECT indexdef FROM pg_indexes
 WHERE tablename = 'torrent_contents' AND indexdef ILIKE '%gin%' AND indexdef ILIKE '%tsv%';
```

Without it (`torrent_contents_content_type_tsv_idx`), `tsv @@` degrades to a
sequential scan — bmsearch prints a warning and the results are still correct.

---

## Configure

Search order: `$BMSEARCH_CONFIG`, `./bmsearch.toml`,
`~/.config/bmsearch/config.toml`, `~/bmsearch.toml` — the first existing file
wins. A config file is optional.

```toml
[db]
dsn = "postgresql://postgres:postgres@localhost:5432/bitmagnet"

[magnet]
# extra trackers appended to every magnet link
trackers = ["udp://tracker.opentrackr.org:1337/announce"]

[search]
page_size = 10       # rows per page (non-interactive: rows printed)
pool = 2000          # recall cap for both modes

[timeout]
fts_ms = 240000      # a cold first page measures ~130 s
name_ms = 45000      # a normal CJK query is <= 6 s cold
```

Precedence, low to high: built-in defaults → config file → `$BMSEARCH_DSN` →
CLI flags. `--dsn` and `$BMSEARCH_DSN` override the file's `[db] dsn`.

| flag | meaning | default |
|---|---|---|
| `--mode fts\|name` | recall mode — **required** | — |
| `--page-size N` | rows per page | 10 |
| `--pool N` | recall cap (both modes) | 2000 |
| `--timeout-fts MS` | `statement_timeout` for mode fts | 240000 |
| `--timeout-name MS` | `statement_timeout` for mode name | 45000 |
| `--json` | structured output (all recalled rows) | off |
| `--no-pager` | print one page and exit | auto (pager on a TTY) |
| `--no-progress` | disable the progress indicator (search) | off |
| `--explain` | print each statement + `EXPLAIN (VERBOSE)` plan to stderr | off |
| `--width N` | render width, min 60 | terminal width |
| `--dsn DSN` | database | `[db] dsn` / `$BMSEARCH_DSN` |
| `--config PATH` | explicit config file | auto |

`bmsearch --help` and `bmsearch show --help` list everything.

---

## First search

```bash
# Latin / numeric titles: relevance order, same order as the official search
bmsearch --mode fts  example 1999

# CJK (or any name substring): reranked file names
bmsearch --mode name 示例 第四季

# scriptable
bmsearch --mode fts example 1999 --json | jq '.hits[0].info_hash'

# details for one torrent (copy the info_hash line a search prints)
bmsearch show 8fe419f224a23b9732edb2565b797336e982abb8
```

`--mode` is mandatory, and the two modes never mix: each one runs its own
query, prints its own rows, and has its own timeout.

## Using bmsearch

### What a result looks like

```
terms: 示例 | 第四季
 [1] ────────────────────────────────────────────────────────────────
 name         Example.Body.S01.2160p.WEB-DL.H265.AAC-ADWeb
 size         153.66 GiB   ext mkv     files    32
 content      tv           added 2025-06-10 23:21
 video        V2160p · WEB-DL · H265
 seed/leech   12 / 4
 info_hash    18bb4bbc1b5430d29822b887c27153e24a2103ff
 magnet       magnet:?xt=urn:btih:18bb4bbc1b5430d29822b887c27153e24a2103ff&dn=...
page 1/25 · 10 per page · 248 rows   [n]next  [p]prev  [number]details  [q]quit
```

* both modes print the same block in the same order: `name` → `size`
  (`ext`/`files` as fixed sub-columns) → `content` + `added` → optional
  `video` / `languages` → `seed/leech` → `info_hash` → `magnet`;
* `rank` is not printed (it is the SQL sort key; `--json` still carries it),
  and neither is `files_status` (use `show`);
* the **magnet line is never wrapped** — it may be wider than `--width`. That
  is deliberate: copy-paste reliability beats alignment;
* the footer: interactive shows `page X/Y`, non-interactive prints
  `N rows · showing first K (--json shows all)`. Mode `name` adds
  `2000+ rows (pool=2000 hit, incomplete)` when its arbitrary pool was cut;
  mode `fts` is relevance-ordered, so the rows past `pool` are the least
  relevant and the cut is silent;
* the progress bar goes to stderr and shows elapsed / budget / remaining only —
  PostgreSQL has no progress view for a `SELECT`, so a percentage would be a
  lie. `--no-progress` turns it off.

### Interactive keys

When stdout is a terminal (and `--no-pager` is not given), bmsearch pages in
memory over the recalled pool:

| key | action |
|---|---|
| `n`, Enter, space | next page |
| `p`, `b` | previous page |
| `<number>` | details for that row on the current page (then Enter returns) |
| `q` | quit |

### Operators

Only AND and exclusion (`-`) — nothing else:

```bash
bmsearch --mode name 示例 -sample -预告     # AND 示例, exclude sample / 预告
bmsearch --mode fts 'example 1999' -cam     # tsquery: "example" "1999" -"cam"
```

* `-word` excludes; `+word` is rejected (exit 2) — there is no weighting;
* at least one positive term is required; `-sample -cam` alone exits 2
  (`NOT LIKE` cannot use a 2-gram index and `tsv @@ !'x'` matches nearly the
  whole table);
* every term must be at least 2 characters after normalization (`7`, `红`,
  `C++` exit 2 before connecting);
* exclusion granularity differs by mode on purpose: `fts` excludes a tsv
  *token* (`WebCAM` is one token, so `-cam` keeps it), `name` excludes a
  normalized *substring* (`-cam` drops `WebCAM` too);
* a name starting with `-` cannot be searched directly (`-RARBG` is always an
  exclusion); search a neighbouring word and confirm with `show`.

### Quotes are punctuation

There is no phrase syntax. `"` behaves like `.` or `/` and is dropped during
normalization: `"The Example"`, `The.Example` and `The Example` are the same two
AND terms. Shells strip quotes before bmsearch sees them anyway, and `tsv` has
no punctuation, so a quoted phrase could not be honoured at the index level.

```bash
bmsearch --mode name 示例第四季        # terms: 示例 | 第四季
bmsearch --mode name '"示例第四季"'    # identical
```

Want a narrower result? Add words (`example 1999`) or exclude (`-cam`).

### `show`

`show` takes a 40-character hex `info_hash` (the search output prints it on its
own line). Magnet links, Base32 and `urn:btih:` are rejected with exit 2.

```bash
bmsearch show 18bb4bbc1b5430d29822b887c27153e24a2103ff
bmsearch show 18bb4bbc1b5430d29822b887c27153e24a2103ff --verbose
bmsearch show 18bb4bbc1b5430d29822b887c27153e24a2103ff --json --verbose
```

`--verbose` adds raw rows, `tsv`, `content_attributes`, tags/hints/pieces,
per-extension statistics and a longer file list; `--files N` sets how many file
rows are listed (10, or 50 with `--verbose`); `--verify` checks `sum(files.size)`
against `torrents.size`. `show` has a 15 s timeout.

### `--json`

`--json` returns the **whole recalled pool** (not just the printed page) as one
object: `mode`, `terms`, `pool`, `candidates`, `returned`, `dropped`,
`excluded`, `page_exhausted` and `results`. Every result has the block's common
fields (`name`, `size`, `size_human`, `extension`, `files_count`,
`files_status`, `private`, `created_at`, `updated_at`, `info_hash`, `magnet`),
plus per mode:

* `fts`: `rank`, `content_type`, `content_source`, `content_id`, `video`,
  `languages`, `seeders`, `leechers`, `published_at`;
* `name`: `score`, `feats` (the rerank breakdown), `content_types`.

Pools are bounded by `--pool`; `page_exhausted` is only ever `true` in mode
`name`.

### `--explain`

`--explain` wraps the connection, so **every** statement of the run is printed
to stderr with its bind parameters and `EXPLAIN (VERBOSE)` plan — self-checks,
the tsquery probe, the recall, the enrichment query, and all of `show`'s
sub-queries. Nothing is executed twice (no `ANALYZE`): no timings, no buffer
counts, just the plans. Large arrays are abbreviated (`<356 items>`).

### Exit codes

| code | meaning |
|---|---|
| 0 | results found |
| 1 | no results |
| 2 | usage error (bad query/arguments — exits before connecting) |
| 3 | database error (connection, timeout, missing extension/index) |
| 130 | interrupted by the user |

---

## Which mode for which query

Both modes are cheap for some queries and expensive for others; nothing is
universally faster. (Query strings below are placeholders; the figures are from
measurements on a reference database and show orders of magnitude.) Cost is measured in pages touched (roughly 2–16 ms per page
on a cold cache):

| query | `--mode name` | `--mode fts` |
|---|---|---|
| `示例` (CJK, 248 rows) | **311 pages** | not applicable (tsv has no Han characters) |
| `示例 第四季` (CJK, 20 rows) | **138 pages** | not applicable |
| `example 1999` | **8,722** | 16,902 |
| `demo and video s01` | 16,107 | **3,187** |
| `remastered` | **17,725** | 20,253 |
| `demo` | **8,763** | 58,178 |

Rules of thumb:

| situation | use | why |
|---|---|---|
| Chinese / Japanese / Korean | `--mode name` | the only option; 2-gram on CJK is selective |
| several **rare** latin words (`example 1999`) | either; `name` is usually cheaper | both intersect index postings |
| several latin words, some common (`demo and video s01`) | `--mode fts` | fts intersects lexeme lists; name explodes |
| a **single** latin word (`remastered`, `demo`) | `--mode name`, better: add a word | fts has to rank every match |
| a few results expected | either | cheap either way |

The rules above were verified against the reference database (the page counts in
the table are those measurements).

More:

* `--pool` helps only when the true matches are dense: `demo` drops from 8,729
  pages (pool 2001) to 69 (pool 20), while `remastered` stays at ~16,000
  pages either way — the cost there is pg_bigm's lossy bigram recheck, not the
  number of rows kept;
* a query that times out in `--mode name` usually has bigrams that are too
  common; the hint points at `--mode fts`;
* use `--explain` to see whether the planner picked `Bitmap Index Scan` (name)
  or the tsv index (fts).

---

## Maintenance

### Self-check on every start

bmsearch verifies the prerequisites on the control connection before the query
runs (see the exit-code table in the setup section): `pg_bigm` installed, the
`gin (lower(name) gin_bigm_ops)` index present (exit 3 if not), and the
`torrent_contents.tsv` index present (warning only). If the planner is about to
fall back to a sequential scan, `--explain` shows it.

### Index hygiene

Nothing here needs to be added — this is the result of measuring the
alternatives, not a guess.

**Worth dropping** (less write amplification for the crawl, more cache for the
indexes that are used):

| index | size | `idx_scan` | note |
|---|---|---|---|
| `torrents_name_idx` (btree `name`) | 2.0 GB | 1 | bmsearch only sends `lower(name) LIKE …`; confirm with bitmagnet's own usage before dropping |
| 19 single-column indexes on `torrent_contents` (`size`, `episodes`, `video_*`, `seeders`, `leechers`, …) | ~3 GB | 0 | created by bitmagnet migrations, never scanned |

```sql
SELECT indexrelname, idx_scan FROM pg_stat_user_indexes WHERE relname = 'torrents';
DROP INDEX CONCURRENTLY IF EXISTS torrents_name_idx;
```

**Not worth adding** (each measured):

* `torrents(created_at DESC, info_hash)`: common matches are dense — `demo`
  would have to scan ~950k rows, `example` ~8.9M, to collect 2001 rows, versus
  8.7k pages through the GIN index today;
* `pg_trgm` on `lower(name)`: `remastered` has 1,337 true matches vs 1,967
  rows containing all 10 bigrams and 1,337 containing all 10 trigrams — 630
  fewer candidates for 1.5–2 GB more index and worse CJK;
* `torrent_files(info_hash, size DESC)`: at most 100 rows per hash, sorting is
  free; that table already has 35 GB of indexes;
* **a materialized rank column + index**: `ts_rank_cd(tsv, tsquery)` depends on
  the query, so it cannot be stored. A static score (seeders, size, "quality")
  can, but then PostgreSQL can only pick one access path — walking the score
  index row by row and rechecking `@@` — which loses to the GIN index for every
  real query (densities above). It only makes sense for a *browse* mode
  ("newest 100", "most seeders 1000"), never for search.

`work_mem` is irrelevant: 4 / 64 / 256 MB give identical plans and page counts
(the bitmap is exact, `lossy = 0`).

### Monitoring and cancelling

```sql
-- what bmsearch is doing right now
SELECT pid, state, wait_event_type, now() - query_start AS dur, left(query, 60)
  FROM pg_stat_activity
 WHERE application_name = 'bmsearch'
 ORDER BY dur DESC;

-- stop it without touching anything else
SELECT pg_cancel_backend(<pid>);
```

Each run uses one query connection plus one short control connection (used for
`pg_cancel_backend` and verification). Sessions are read-only and never open a
transaction, so no `idle in transaction` row can be left behind.

If the crawl is writing heavily, the slow queries are slow *at the margin*:
their cost is disk pages, not lock waits. Schedule big queries off-peak, or add
a term.

### Upgrading

* **bitmagnet minor/patch**: nothing to do;
* **postgres major version (16 → 17)**: the `pg_bigm.so` must be compiled
  against the new image (repeat the compile section), the three mounts stay,
  and the 2-gram index is rebuilt on the new cluster.

---

## Troubleshooting

| symptom | cause | fix |
|---|---|---|
| `could not access file "pg_bigm": No such file or directory` | `.so` not mounted at the image's `libdir` | `docker inspect` mounts; compare with `pg_config --pkglibdir` |
| `unrecognized configuration parameter "pg_bigm.gin_key_limit"` | reloaded instead of restarted | `docker compose restart postgres` |
| `operator class "gin_bigm_ops" does not exist` | extension not created **in this database** | run `CREATE EXTENSION pg_bigm` in `bitmagnet` |
| `could not open extension control file .../pg_bigm.control` | `.control` missing or in the wrong `sharedir` | path is `pg_config --sharedir` + `/extension/` |
| `CREATE EXTENSION` cannot find `pg_bigm--1.2.sql` | file version ≠ `default_version` in the `.control` | they must match |
| index built but `EXPLAIN` still shows `Seq Scan` | new index invalid / match too common / probed with `LIMIT 1` | check with the verification query; recall must be `lower(name) LIKE likequery($1)` |
| queries slow after an interrupted build | left an `INVALID` index | `DROP INDEX CONCURRENTLY` and rebuild |
| `make` says `postgres.h: No such file or directory` | image has no server headers | build in the same image (`apk add postgresql16-dev` or the same-version source `src/include`) — never use the host's `pg_config` |
| `ERROR term too short` | a term is 1 character (`7`, `红`) | the hint names the constraint: 2-gram index (name) or 1-char tsv posting list (fts). Drop it or pick a longer word |
| `ERROR mode fts cannot search CJK` | `tsv` has no Han characters | `--mode name` |
| `ERROR query has no positive term` | query is only exclusions | add at least one positive word |
| `ERROR missing --mode` | `--mode` is required | choose `fts` or `name` |
| query times out (exit 3) | too common a term, or a cold single-word fts page | add a word; switch mode; raise `--timeout-*` deliberately; `--explain` shows the plan |

---

## Development

```bash
python -m pytest tests -q                                        # offline suite
BMSEARCH_DSN=postgresql://... python -m pytest tests -q          # + integration
```

The integration suite proves the cancel path really stops the backend and that
no `idle in transaction` session can exist.

Docs: `docs/design.md` — the engineering reference: schema facts, measured
timings, both SQL shapes, rerank weights, failure modes.

## License

MIT — see [LICENSE](LICENSE).
