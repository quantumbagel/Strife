# How games plug in

A game is an in-process plugin. It talks to the host only through `GameContext` and Discord-free layout objects. Same `play()` runs live, in replay, and on the CLI.

This is not a security sandbox. `strife/install` is owner-only; review third-party repos. A buggy `play()` should ruin **that match**, not the bot.

Player/operator surfaces: [interfaces.md](interfaces.md). Methods: [game-api.md](game-api.md). Tutorial: [game-development.md](game-development.md).

```
Discord / CLI / replay
        │
   commands, catalog, routing
        │
   LiveContext / ReplayContext / MockContext
        │
   GameContext          ← games stop here
        │
   Game subclass
```

## Plugin layout

```
strife/games/tictactoe/     # or plugins/my_game/
  plugin.toml
  changelog.toml            # /strife about → What’s New
  __init__.py               # GAME = the class
  game.py
  bot.py                    # optional
  emoji/                    # optional; {key}_{stem}
```

`plugin.toml` is read **before** import (`key`, `version`, `platform_version`, `dependencies`). The host stamps versions onto metadata. `metadata.key` must match.

Games may import `strife.engine`, `strife.presentation`, and extras listed in `plugin.toml`. Not matchmaking, routing, persistence, `strife.session`, or `strife.bot`.

## Load

On boot, `PluginManager` reads `strife/games/*/plugin.toml` (skip `plugins.yaml` `removed`) and `plugins/*/plugin.toml`, optionally pip-installs missing extras, then imports and registers `GAME`.

Skipped (logged, not fatal): missing `GAME`, bad versions, missing extras, capability mismatch (`bots` but no `bot_move`), duplicate key, import error.

`registry.create(key, players, settings, seed)` builds `random.Random(seed)` and constructs the class with copies of `players` (the game owns its own `Player` objects; the session keeps the originals). Replays and live resume after a restart use the same seed.

A registered game can still be hidden. `config/games.yaml` `enabled: false` keeps it out of `/play` and the catalog so old replays still load. Uninstall drops the plugin and deletes that game’s history. See [plugins.md](plugins.md).

```yaml
games:
  tictactoe:
    enabled: true
    turn_timeout_seconds: 60
  test:
    enabled: false
```

A loaded game with no row is enabled with the `defaults` tuning (boot logs that it has no row); only an explicit `enabled: false` hides it. `scripts/scaffold_game.py` adds an `enabled: true` row to `games.yaml` when it creates a builtin game.

| Field | Effect |
|-------|--------|
| `enabled` | Catalog, `/play`, new lobbies |
| `turn_timeout_*` | Copied onto the session |
| `play_hang_seconds` | Cancel `play()` if the host sees no real progress for this long (default 45). Silence and a run of failed bot moves both count |
| `settings_overrides` | Operator defaults over metadata |

## What games can call

| Surface | For |
|---------|-----|
| `self.rng`, `self.players`, `self.settings` on `Game` | Seeded rules RNG, seats, lobby settings |
| `self.bot_rng` on `Game` | Bot decision jitter (not seeded) |
| `ctx.emoji` | Emoji keys |
| `ctx.started_at`, `ctx.is_replay`, `ctx.is_bot(seat)` | Clock, hide controls, skip DMs |
| `ctx.turn_timeout_seconds` | Host per-turn budget (`None` on CLI/replay) |
| `ctx.turn_deadline(seconds)` | One clock across several `request_input` calls (no-op on replay/CLI) |
| `self.setting(key)` | Setting with metadata default (on `Game`, not `ctx`) |
| `ctx.update(view)` | Edit the board |
| `ctx.request_input` / `request_inputs` | Wait for a move (or `bot_move`). `per_seat` takes `SeatPrompt` overrides. `conceal_actors=True` hides who is being waited on |
| `ctx.send_private(seat, view)` | DM (thread notice if DMs fail; `announce_failure=False` skips it) |
| `ctx.record_event` | One `game` log row |
| `ctx.respond_query(view)` | Peek panel, only inside `handle_query` |

A click becomes `Move(actor_seat, source, args)` after the host checks seat and allowed sources. Use `ViewFile` for live attachments or `DeferredViewFile` for on-demand replay images (Game API 3.5.0).

Don’t import `discord`, encode `custom_id`s, set `route_prefix` on board controls, touch the database, or emit system log names (`forfeit`, `game_end`, `bot_takeover`, `timeout`, `timeout_strike`, `outage`). `record_event` args must be JSON-serializable with sorted keys (no sets, no mixed int/str dict keys, no NaN), since replay compares them that way. `Player.mention` is format-agnostic; Discord markup is installed by the host.

Layout is dataclasses (`LayoutView`, `Button`, …), not `discord.ui`. Emoji is a string key. The host compiles, signs `custom_id`s, and sends. Limits (40 components, 4000 chars, 100-char ids) fail in the host.

A live match has two messages: header (`replay_noop:`, clicks do nothing) and board (`g_move:`, `resource_id` = thread id).

## Three hosts

| Host | Context | Input | Used by |
|------|---------|-------|---------|
| Live | `LiveContext` | Wait on pending futures; bots via `bot_move` (10s) | `game.play(ctx)` |
| Replay | `ReplayContext` (`strife.engine.replay`) | Answers from stored log | `run_replay` → `game.play(ctx)` |
| CLI | `strife.engine.testing.MockContext` | stdin / `--move`; same bot and log path as live | `python scripts/run_game.py <key>` |

Replay builds a fresh game with the stored seed and re-runs `play()` against the log. Frames come from `render_replay` at each `update` / `request_*` boundary.

Seat events (removals, bot takeovers) are applied by the engine at the position of their log row — when `play()` next calls `request_input` / `request_inputs` / `record_event`, or before the move that follows them is returned. `remove_player` is called by the engine exactly once; games must not call it. `ctx.is_bot(seat)` is the game’s view of that seat (updated at those sync points).

Timeouts, forfeits, persist, rematch, and thread lock stay in the session. `timeout_consequence=AUTO_PASS` is valid if at least one seat’s resolved sources include `"pass"`; seats without it get a system `timeout`. A bot that crashes or returns an invalid move gets a system timeout for that turn. If those timeouts keep coming and nobody makes a real move, the host abandons the match. `MockContext` stops at the same cap (`BOT_TIMEOUT_RUN_LIMIT` in a row) by raising `MatchStalled`.

## Restarts

Live matches are written as they run (match row at start, moves retried until stored; one live match per thread). After a crash or graceful restart, the host re-runs `play()` against that log until it catches up, then continues live — another reason `play()` must be deterministic given seed, players, settings, and log. Turn-deadline clocks and timeout strikes survive catch-up; the board and DMs are re-sent. If the plugin is gone or its build fingerprint (content hash of `*.py` and `plugin.toml`) changed while a match was live, the next boot abandons it instead. Rows with no stored build still compare `game_version`.

## Discord exposure

Catalog and `/play` autocomplete = registered games with `enabled: true`. Catalog Play is not a game move (`cat_nav:` + `{"play": key}`).

Cards come from `GameMetadata` only. The class is constructed when a lobby starts. Settings UI comes from `metadata.settings`.

`slash_moves` become `/<key> …` (Chess: `/chess move`). The callback completes the same pending input a button would. Disabled games don’t get slash groups until re-enabled + `strife/sync`.

## Click path

`custom_id` → `Route(prefix, resource_id, source, payload)`. Game prefixes:

1. `session.handle_query` — if it returns True, done (not logged)
2. else `session.submit` → pending `request_input` future

Stale sessions disable the components and report `common.game_ended`.

Lobby start: `registry.create` → public thread `{Game} (#{code})` → header + board → `game.play(ctx)`. Exceptions in `play` abandon that match. Caps: `bot_move` 10s, `handle_query` 5s, `final_view` 5s, `run_replay` 15s. If `play()` yields but never touches `GameContext` for `play_hang_seconds`, the session is cancelled. A run of failed bot moves does not refresh that clock.

A tight CPU loop (no await) still freezes the process. `run_cpu` offloads to a thread pool so the event loop can breathe; pure Python still holds the GIL unless the work releases it (native libs, rendering, I/O). A native crash kills the process; Docker restarts it and live matches resume from the stored log.

## Adding a game (host side)

1. `plugin.toml` + `GAME` export. `changelog.toml` for What’s New
2. Key matches, versions valid, extras installed, not in `plugins.yaml` `removed`
3. Not `enabled: false` in `config/games.yaml` (a missing row means enabled)
4. Optional `strife/emoji`. Install/update/uninstall publish slash commands only with `STRIFE_SYNC_ON_START=true`; otherwise run `strife/sync`

No edits to `bot.py`, the router, or `strife.session`.

## Also

- [game-api.md](game-api.md) — methods and move log
- [game-development.md](game-development.md) — tutorial
- [plugins.md](plugins.md) — install / uninstall
- `scripts/scaffold_game.py`, `templates/game-plugin/`, `scripts/run_game.py`
- `strife/games/tictactoe/` — smallest complete game
- `strife/games/chess/` — slash moves, extras, file attachments
