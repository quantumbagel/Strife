# Strife performance measurements

Measured against the pre-optimization checkpoint `9715876` on macOS arm64, CPython 3.14.11, discord.py 2.7.1, asyncpg 0.32.0, and disposable PostgreSQL 16 in Docker. No production traffic, user data or Discord token is required. These are **local workloads**, not an estimate of overall bot speed, RSS, storage or network use.

## Reproduce

From the repository root with the development dependencies installed:

```sh
.venv/bin/python -m scripts.bench_board_ai --repeat 7 --profile
.venv/bin/python -m scripts.bench_runtime --repeat 6 --postgres
.venv/bin/python -m pytest -q tests/test_board_ai_performance.py tests/test_runtime_performance.py
STRIFE_TEST_REQUIRE_DB=1 .venv/bin/python -m pytest -q -n 6
```

Omit `--postgres` to skip the write benchmark. It uses `tests/harness/postgres.py`: by default a temporary Docker server, or a fresh database on `STRIFE_TEST_DATABASE_URL` if set. Use a test server only. The database is dropped afterward. This measures local round trips on tmpfs, not production disk latency.

To run the same drivers on the baseline, export `9715876` into an empty directory and copy both `scripts/bench_*.py` there. Run from the export with the same interpreter by absolute path. Check that `python -c 'import strife; print(strife.__file__)'` resolves to the export. Run one version at a time, with the same CPU load and no simultaneous test run. Compare repeated medians, not single samples. Profiling runs separately from timings.

## Results

Board timings are medians per sweep of legal positions, not per-move latencies. Three baseline repetitions and seven optimized repetitions, after a warm-up. Cold Tic-Tac-Toe clears scores before **each position**. Bot construction, intentional pacing delays, the executor and Discord are outside these measurements.

| Search | Before | After | Speedup |
| --- | ---: | ---: | ---: |
| Connect Four hard, 10 positions | 265.31 ms | 1.277 ms | 208× |
| Connect Four medium | 1.674 ms | 0.0547 ms | 31× |
| Tic-Tac-Toe hard, 8 positions, cold | 1,991.79 ms | 2.198 ms | 906× |
| Tic-Tac-Toe hard, warm | 1,959.32 ms | 0.0305 ms | 64,240× |
| Tic-Tac-Toe medium | 0.1048 ms | 0.0107 ms | 9.8× |

Connect Four still searches four plies. Each bit represents one of the 69 possible four-disc windows. Updating counts for just the windows touched by a drop avoids rescanning the board. Tic-Tac-Toe stores exact scores, not decisions, so ties still consume the same seeded random choices. An intermediate LRU prototype retained ~1.2 MB on this sweep. The final score arrays use 78,732 payload bytes per loaded bot module, trading some cold performance for bounded memory. Easy moves were essentially unchanged.

Runtime timings are medians of six runs unless noted. The chess driver plays Anderssen–Kieseritzky (London, 1851) through `Chess.play` and `MockContext`, then replays the resulting 90 log rows. The PNG cache is cleared before each rebuild. The first/full attachment measurements **include** the rebuild and local file conversion, but not Discord HTTP.

| Workload | Before | After |
| --- | ---: | ---: |
| Chess: reconstruct 46 frames | 853.35 ms | 5.93 ms |
| Reconstruction process CPU time | 852.88 ms | 5.42 ms |
| Reconstruct and materialize first image | 853.40 ms | 23.31 ms |
| Reconstruct and materialize every image | 854.81 ms | 812.97 ms |
| 1,000 oversized signed control encode/decode pairs, cache full | 241.06 ms | 7.48 ms |
| 10,000 ordinary non-command messages, command check only | 17.59 ms | 0.98 ms |
| One scheduler tick, 2,000 waiting sessions | 8.06 ms | 0.86 ms |
| Two one-row move appends | 2.80 ms | 1.13 ms |
| Same two rows in one batch | 1.43 ms | 1.31 ms |
| Finish 90-row match including two players' stats | 4.39 ms | 3.01 ms |

The replay improvement mostly comes from not rendering unseen images. Viewing every frame still pays for rasterization, and revisiting an image after eviction from the 16-entry cache can render it again. The routing workload stresses the fallback for IDs too long to inline, **not** typical short buttons. Its expiry heap and per-resource index cost extra memory. The scheduler still scans sessions; due, locked and stalled sessions still get independent tasks.

| Resource sample | Before | After |
| --- | ---: | ---: |
| Python allocations retained after 1,000 distinct Tic-Tac-Toe sends | 7,733,652 B | 20,175 B |
| Persistent callback views left in discord.py | 1,000 | 0 |
| Idle scheduler transient peak | 2,098,951 B | 1,213 B |
| Idle scheduler tasks created | 2,000 | 0 |
| Reconstructed replay retained before viewing | 1,756,420 B | 102,753 B |
| Four board edits, two status-only: file bodies | 142,942 B | 71,666 B |
| PostgreSQL: 630 stored move rows, summed `pg_column_size` | 55,507 B | 55,507 B |

Memory samples use `tracemalloc` separately from timings, not total process RSS or native memory. The sends use discord.py's real send path with HTTP replaced locally. Signed controls are routed through `StrifeBot.on_interaction`; compiled layouts don't need a second, persistent callback registration. The edit sample counts attachment body bytes only. The bot also no longer requests unused gateway streams such as typing, reactions and voice state; the actual savings depend on server activity. Guild, member, message and message-content intents remain necessary.

Move history was **not** shortened or made less durable. Finish verifies existing rows and inserts missing ones rather than attempting every insert again. `pg_column_size` measures logical row size, not indexes, WAL, or table bloat. No migration is needed.

## Regression checks and next measurements

`tests/test_board_ai_performance.py` checks all reachable nonterminal Tic-Tac-Toe positions for both starting seats, ordered ties and RNG state, and compares Connect Four to an independent full-width evaluator. `tests/test_runtime_performance.py` checks work counts, equivalent PNG output across variants, attachment invalidation, expiry order, idle scheduling, duplicate/conflicting writes, atomicity and backfill. These tests avoid machine-dependent time assertions. The full FakeDiscord suite exercises buttons, selects, modals, owner commands, takeover, outage recovery and replay navigation.

For fleet estimates, compare matched staging windows with the same active-game mix and shard count. Collect p50/p95/p99 interaction latency, event-loop lag, CPU seconds per completed match, RSS after steady state, gateway and HTTP bytes, pool wait, and PostgreSQL relation and WAL growth per match. Keep message bodies, tokens, player identities and hidden game state out of performance telemetry. Do not multiply these microbenchmark ratios together.
