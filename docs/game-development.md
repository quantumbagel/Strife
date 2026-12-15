# Game development

Build a game, run it locally, ship it. Method tables: [game-api.md](game-api.md). Install/uninstall: [plugins.md](plugins.md). Player/operator surfaces: [interfaces.md](interfaces.md).

## Quick start

1. Builtin: `python scripts/scaffold_game.py my_game "My Game"`
2. Or **Use this template** on `templates/game-plugin/`, then `strife/install <git-url>`
3. Implement `play()` in `game.py`. Third-party libs go in `plugin.toml`, not the platform `pyproject.toml`
4. `python scripts/run_game.py my_game`

No `bot.py` or `strife.session` edits. The host loads `plugin.toml` at startup.

### Local tests with `MockContext`

For unit tests or quick loops without Discord, use the same host helpers as the CLI:

```python
import random
from pathlib import Path
from strife.config.emoji import load_emoji_config
from strife.engine.testing import MockContext
from strife.presentation.emoji import EmojiResolver
from my_game.game import MyGame

players = [...]  # list[Player]
game = MyGame(players, settings={}, rng=random.Random(1))
ctx = MockContext(
    game,
    emoji=EmojiResolver(load_emoji_config(Path("config/emoji.yaml"))),
    script=[(0, "tile_00", {}), (1, "tile_11", {})],
)
outcome = await game.play(ctx)
assert ctx.recorded  # same Move log shape as a live match
```

Use `interactive=True` to prompt on stdin when the script runs out; `verbose=True` mirrors `run_game.py` logging. In interactive mode an `until="any"` window that includes a human asks which seat acts (bots are marked); a failed bot move there doesn't count toward the stall cap, because the human could still act. If every bot move keeps failing and no human can act, `play()` raises `MatchStalled` after `BOT_TIMEOUT_RUN_LIMIT` (128) timeouts in a row, where the live host would abandon the match.

### Preview command screens

Use `python scripts/preview_screen.py --help` to list presets. Pass screen names in order to compare a flow through the actual Strife view builders. For example:

```sh
python scripts/preview_screen.py about background about attributions changes
python scripts/preview_screen.py changes-games changes-game catalog --game chess --page 2
python scripts/preview_screen.py lobby settings settings-access settings-rules --game chess
python scripts/preview_screen.py settings --game chess --readonly
python scripts/preview_screen.py confirm-end confirm-reset --game chess
python scripts/preview_screen.py forfeit results replay
python scripts/preview_screen.py profile-empty profile server error success
```

The default is offline. Append `--publish --capture` to use the same configured test channel, message and screenshot workflow as game previews below. Each name produces one numbered frame in the requested order. `--page` starts at 1 and applies to all paged screens in the command. Forfeit, results and replay use sample Tic-Tac-Toe data. The confirmation presets show the question without taking the action. Profile, lobby, server and feedback examples use synthetic data; mock mentions may not resolve.

These are screen previews, **not slash command invocations**. They do not start matches, read user records, update server settings or verify button callbacks. Normally ephemeral screens appear as regular channel messages without Discord's private footer. Keep the preview channel isolated. For a cross-screen review use the project skill `strife-visual-review`.

### Preview actual game frames

From the repository root with the project environment active:

```sh
python scripts/preview_game.py tictactoe --move '0:tile_00:{}'
python scripts/preview_game.py chess --seed 42 --bots --frame 3 --count 4
python scripts/preview_game.py coup --players 4 --seat 0 --query peek
python scripts/preview_game.py mafia --seat 0
```

The default is offline: execute `play()` with `MockContext`, compile Discord Components V2, and print frame labels, controls, query names and attachments. No screenshot, token or database needed. As with `run_game.py`, run only trusted plugins.

- `--frame` counts **public board updates**, starting at 1, including a game's `final_view` if present. There can be multiple prompts per turn. Re-run with the same options and a different frame to navigate. `--count` selects up to 30 consecutive frames, stopping at game end or when inputs run out.
- Repeat `--move 'seat:source:args_json'` to script moves (zero-based seats). Without `--frame`, start at the next update after the script, or the opening board for an empty script. `--bots` fills unscripted inputs with the game's bots. `--seed` seeds the game, bot decisions and multi-player races. Use explicit moves for exact scenarios if a plugin depends on timing or external randomness.
- `--seat` selects the last DM sent to that seat by the selected update. For a query button, add `--query SOURCE` to call the game's handler at that frame instead. Missing private views fail rather than falling back to the board.

#### Publish to a private Discord test channel

Use a dedicated development bot in an **empty private text channel** with View Channel, Send Messages, Read Message History, Embed Links and Attach Files. Enable Discord Developer Mode to copy the server and channel IDs. Create `.preview/.env` locally (Git and Docker ignore `.preview/`), or export these variables. Never paste the token into chat or commands.

```dotenv
STRIFE_PREVIEW_TOKEN=your-development-bot-token
STRIFE_PREVIEW_GUILD_ID=your-server-id
STRIFE_PREVIEW_CHANNEL_ID=your-channel-id
```

To reuse Strife's bot, omit `STRIFE_PREVIEW_TOKEN` and set `STRIFE_PREVIEW_USE_STRIFE_TOKEN=true`. Only then will the publisher read `STRIFE_DISCORD_TOKEN` from the project `.env` at login. The preview token takes precedence. You can keep the two IDs and the opt-in in `.preview/destination` (same syntax, overrides `.preview/.env`); exported variables take precedence over both files.

```sh
python scripts/preview_game.py chess --bots --frame 3 --publish
python scripts/preview_game.py coup --players 4 --seat 0 --query peek --publish --allow-private
```

`--publish` uses bot REST only, checks the destination guild, syncs emoji in memory and sends one silent message with mentions disabled. Subsequent frames and runs edit that same message. Delete the preview message in Discord to start a new one. Run only one publisher at a time. The controls are visual: change moves in the CLI, not by clicking them. `--allow-private` explicitly posts the simulated DM/query as a **normal channel message** visible to everyone there. It stays until edited or deleted. The tool does not check channel privacy.

### Capture a Discord preview on macOS

On macOS 14+ with Swift installed, open a dedicated Discord window on a private test channel. The capture includes the whole window, including sidebars and in-app notifications. Hide anything sensitive. This utility doesn't post messages, click controls, or need a bot token.

From the repo root, list the Discord app's on-screen windows **locally** (the output can contain private titles):

```sh
swift scripts/capture_preview.swift list com.hnc.Discord
```

For Discord Web in Chrome use `com.google.Chrome` instead. If prompted, allow Screen Recording for the app running the command in System Settings → Privacy & Security, then restart that app if required. A terminal and Zed may need separate permissions.

Copy the numeric ID and exact title from the same row. Replace the example ID and title below:

```sh
swift scripts/capture_preview.swift capture com.hnc.Discord 123 'Discord | #preview | Test Server'
```

Open `.preview/discord.png` after a successful command. Each success replaces the last capture; on failure any old file is **not** a fresh preview. The script checks the window ID, app and title before and after capture, but can't verify the channel contents. Keep the window on the preview channel and don't minimize it.

#### Capture each published frame

Measure the message pane in the PNG, excluding sidebars, header and composer. Add these fields to `.preview/.env` (example values; **quote the title**). The crop format is `fullWidthxfullHeight:left,top,width,height` in PNG pixels, not macOS points.

```dotenv
STRIFE_PREVIEW_BUNDLE_ID=com.hnc.Discord
STRIFE_PREVIEW_WINDOW_ID=123
STRIFE_PREVIEW_TITLE="Discord | #preview | Test Server"
STRIFE_PREVIEW_CROP=3800x2256:700,150,2640,1970
```

```sh
python scripts/preview_game.py tictactoe --bots --count 3 --publish --capture
python scripts/preview_game.py chess --seed 42 --bots --frame 3 --publish --capture --delay 3
```

Keep Discord at the bottom of the test channel. With `--capture`, the publisher checks the configured window identity before logging in. It waits `--delay` seconds (default 1.5) after each send/edit, then saves only the configured rectangle to `.preview/run-*/frame-NNNN.png`. Compare the first few screenshots with Discord behind Zed to confirm that the client repaints. Increase the delay for slow attachments; the tool can't confirm which frame the client has painted. A capture failure stops the run but **does not undo the published message**.

The crop rejects changed window dimensions; recalibrate after resizing, changing zoom, sidebars or display scale. It is not content-aware: other messages in the rectangle will appear. Recheck the window ID and title after reopening Discord. Delete local screenshots when done.

## Turn-based games

Subclass `TurnBasedGame`. See [`strife/games/tictactoe/`](../strife/games/tictactoe/).

```python
from strife.engine import (
    TurnBasedGame,
    game_metadata_from,
    PlayerCount,
    PlayerOrder,
    BotRequest,
    Move,
)


@game_metadata_from(
    key="my_game",
    name="My Game",
    summary="Short tagline",
    player_count=PlayerCount(fixed=2),
    player_order=PlayerOrder.RANDOM,
)
class MyGame(TurnBasedGame):
    def __init__(self, players, settings, rng):
        super().__init__(players, settings, rng)
        self.current = 0

    def apply_move(self, move: Move) -> None: ...
    def render(self, ctx, *, lead=None, prefix_emoji=None) -> LayoutView: ...
    async def play(self, ctx) -> GameOutcome:
        move = await self.take_turn(ctx, {"tile_00"})
        ...

    async def bot_move(self, request: BotRequest) -> Move: ...
```

`take_turn` renders, waits, and calls `apply_move` — live play and replay share that path. Wrap live buttons in `add_controls(container, ctx, row)` so they disappear in replay.

Override `render_replay(ctx, live_view)` to reveal hidden information in replays. Optional `replay_label()` sets frame titles. Override `final_view` for the end screen.

## Metadata and settings

Attach metadata with `@game_metadata_from(...)` or `@game_metadata(META)`.

In `plugin.toml`: `version` is this game’s semver; `platform_version` is the API it targets (this host is `3.5.0`; a `3.0.0` game still loads). The host copies both onto metadata and skips the game if the platform doesn’t match. See [game-api.md](game-api.md#versions).

`changelog.toml` sits next to `plugin.toml`. Newest `[[release]]` first. Bump it when you bump `version`. Players see it in `/strife about` → What’s New.

Lobby knobs are `SettingOption`. Read them with `self.setting("key")` (falls back to the default).

```python
SettingOption(
    key="first_move",
    title="First Move",
    description="Who plays X (moves first)",
    type=OptionType.CHOICE,
    default="random",
    choices=("random", "creator"),
    emoji="first_move",
    choice_emojis=(("random", "restart"), ("creator", "creator")),
)
```

Missing `choice_emojis` fall back to the option’s `emoji`, then `"pointing"`.

If the player count changes what a setting really does (Mafia caps its mafia count and drops the doctor below five players), set `effective_settings` on the metadata so the lobby card shows what the current table will play. It gets every option’s saved value and the player count, and returns the values that table plays; keys it leaves out are shown as saved. Changed lines read like `Mafia Count: 1 (set to 4; adjusted for a table of 4)`. Have the game’s own setup call the same function so the card and the deal cannot drift.

```python
def dealt_setup(settings, player_count):
    return {"mafia_count": min(int(settings["mafia_count"]), max(1, (player_count - 2) // 2))}

META = GameMetadata(..., effective_settings=dealt_setup)
```

Capabilities:

- `bots=(BotSpec(...),)` — implement `bot_move()`
- Override `remove_player()` — registration infers `supports_player_removal` from that override (`supports_player_removal=False` opts out)

## Game loop

| Call                                                                                             | When                                                                                                                                              |
| ------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ctx.request_input(view, actor=seat, sources={...})`                                             | One player                                                                                                                                        |
| `ctx.request_inputs(view, actors={...}, until="all"\|"any", per_seat=..., conceal_actors=False)` | Several players. `SeatPrompt` overrides `sources` / `description` per seat. `conceal_actors=True` hides who is acting (header, warnings, timeout) |
| `ctx.turn_deadline(seconds=None)`                                                                | One clock across several requests (no-op on replay/CLI)                                                                                           |
| `ctx.update(view)`                                                                               | Refresh the board                                                                                                                                 |
| `ctx.send_private(seat, view)`                                                                   | DM hidden info (`announce_failure=False` skips the thread notice)                                                                                 |
| `ctx.record_event(source, arguments)`                                                            | Log a non-input event                                                                                                                             |
| `ctx.respond_query(view)`                                                                        | Reply to a peek / query button                                                                                                                    |

| Component     | `Move.args`                                             |
| ------------- | ------------------------------------------------------- |
| Button        | `{}`                                                    |
| Single select | `{"value": "id"}`                                       |
| Multi select  | `{"values": ["a", "b"]}`                                |
| Form select   | Next move: `args[select.source]` (`str` or `list[str]`) |

## Buttons

**Moves** must be in `sources`. They resolve `request_input` and go in the log.

```python
row.add_button(Button(source="vote_guilty", label="Guilty", style=ButtonStyle.DANGER))
move = await ctx.request_input(
    view, actor=seat, sources={"vote_guilty", "vote_innocent"}
)
```

**Forms** (`Select(..., form=True)`) store a pick on that seat. They are not moves and are not logged. The value is attached to the next move as `args[select.source]`. Bots return that submit move with the form args already filled.

```python
row.add_select(Select(source="action", choices=choices, form=True))
row.add_button(Button(source="submit", label="Submit", style=ButtonStyle.PRIMARY))
async with ctx.turn_deadline(30.0):
    while True:
        move = await ctx.request_input(view, actor=seat, sources={"submit"})
        if move.args.get("action"):
            break
        self._notice = "Select an action."
```

**Queries** (`query=True`) are peeks, help, or a private panel. They are not moves, even if you list them in `sources`. Handle them in `handle_query`:

```python
row.add_button(Button(source="pass", label="Pass"))
row.add_button(Button(source="peek", label="Peek", emoji="peek", query=True))
move = await ctx.request_input(view, actor=seat, sources={"pass"})


async def handle_query(self, seat, source, ctx) -> bool:
    if source == "peek":
        view = query_panel(
            ctx, title=f"Your role: {self.role[seat]}", prefix_emoji="user"
        )
        await ctx.respond_query(view)
        return True
    return False
```

Return `True` if you handled it. Use `query_panel` for peeks and query errors — don’t send Discord messages from game code.

**Links** open a URL. No `source`:

```python
Button(
    label="How to Play",
    style=ButtonStyle.LINK,
    url="https://en.wikipedia.org/wiki/Example",
)
```

**Ephemeral then act** (Coup): a query button opens a private panel; the control _inside_ that panel is the real move (`sources={"exchange_select"}`). Form selects on that panel attach `keep` to the submit. See [`strife/games/coup/`](../strife/games/coup/).

## Recording and replay

| What             | Examples                      | In the log?               | Replay frame?       |
| ---------------- | ----------------------------- | ------------------------- | ------------------- |
| Solo move        | Tile click, pass              | `game` (auto)             | Yes                 |
| Group ballots    | Each vote click               | `game` per seat           | Yes                 |
| Group resolution | Vote tally                    | one `game` `record_event` | Yes                 |
| System           | Forfeit, cancel, bot takeover | `system` (host)           | Banner / early stop |
| Peek / link      | Peek role, rules URL          | No                        | No                  |

Several players acting at once: `request_inputs` logs each answer, then emit one `record_event` with the combined result.

```python
votes = await ctx.request_inputs(
    day_view,
    actors=set(self.alive),
    sources={"vote"},
    until="all",
)
await ctx.record_event("day_outcome", {"lynched": lynched, "votes": {...}})
```

Replays re-run `play()` via `run_replay` (same seed, log-driven context). `render_replay(ctx, live_view)` defaults to the live board; override to show secrets. Matches stored with `log_format < 3` cannot be replayed.

Don’t record peeks. Don’t emit `forfeit` / `game_end` / `bot_takeover` / `timeout` / `timeout_strike` — the host does that. `record_event` args must be JSON-serializable with sorted keys (no sets, mixed int/str keys, or NaN).

Test with `python scripts/run_game.py <key> --replay`.

## Bots

`async def bot_move(self, request: BotRequest) -> Move` — use `request.seat`, `request.difficulty`, `request.sources` (resolved allowed move sources, a frozenset that may be empty), `request.form` (field source → legal values), and `request.form_fields` (`FormSpec` with cardinality and default). Same `source` strings as your buttons. Form-select games: return one submit move with `args[field]`; the host fills omitted defaults like a human submit. Return a `kind` GAME move, never a system source. The host caps the call at 10s and validates the returned move against the request. A crash or invalid move is a system timeout for that turn, not a match end. If those timeouts keep coming and nobody makes a real move, the host abandons the match.

`self.rng` is **rules-only** and seeded from the match seed (replays stay deterministic). Bot heuristics use `self.bot_rng` (unseeded). The live host uses its own RNG for “which bot acts” in `until="any"` windows — never `self.rng`.

Heavy search goes through `run_cpu` (`strife.engine.workers`): it runs on a `ThreadPoolExecutor`, which avoids blocking the asyncio loop but does not parallelize pure Python across cores (GIL). It helps when the callable releases the GIL (native code, image work, I/O). A tight loop on the event loop still freezes the whole bot; the timeout can’t interrupt it.

## Roles and DMs

Declare `roles` (`RoleSpec`) for catalog copy and DMs. Assign in `__init__` / `play()` and set `player.role_key`. If players pick, use `request_inputs`, not the lobby.

`ctx.send_private(seat, view)` DMs a player. `request_inputs(..., until="all")` waits for everyone; `until="any"` returns on the first answer. Hidden-role prompts that would leak who is acting use `conceal_actors=True`.

## Look and feel

Match catalog / about / settings. Details in [`strife/presentation/style.py`](../strife/presentation/style.py).

- One `Container` per message
- Header `### {emoji} Title`; breadcrumbs use `forward`
- One `-#` subtitle
- Custom application emoji only (no ⚠️ 🕵️ 📍)
- Sentence-case copy, Title Case buttons
- `SECONDARY` default, `PRIMARY` for the main action, `SUCCESS` / `DANGER` only when the click itself confirms or destroys

Plugin art: `<package>/emoji/<stem>.webp` → `{key}_{stem}`. `ctx.emoji.get("duke")` is Coup’s `duke.webp`. Platform chrome (`loading`, `error`, `peek`, …) is in [`base_emojis.py`](../strife/presentation/base_emojis.py); pass `base=True`.

Helpers in [`game_ui.py`](../strife/presentation/game_ui.py): `action_status`, `message_lead`, `game_container`, `query_panel`.

## Forfeits

The host injects `forfeit` and `game_end`. Use `forfeit_outcome()` from [`outcomes.py`](../strife/engine/outcomes.py). When you override `remove_player(seat)`, the host may remove forfeiting seats mid-match. Faction games should override `forfeit_end_outcome(forfeiter_seat, reason)` so a timeout doesn't award every other seat. `TurnBasedGame` defaults `on_timeout` and `on_forfeit` to `advance()` (next active seat).

`player.mention` / `str(player)` is the display name by default. Discord mention markup is installed by the host.

## Checklist

- [ ] Name, summary, player count, tags. Versions live in `plugin.toml`
- [ ] `__init__.py` exports `GAME`
- [ ] `changelog.toml` latest version matches `plugin.toml`
- [ ] `play()` returns `GameOutcome` with per-seat `Result` values and `player_descriptions`
- [ ] Bots for every declared difficulty
- [ ] Replays work, including forfeits and bot takeovers
- [ ] Query buttons have `query=True` and a `handle_query` handler
- [ ] Replay views hide action rows (`add_controls` or `if not ctx.is_replay`)
- [ ] Rules randomness only from `self.rng`; no wall-clock time or query side effects in rules. Use `ctx.turn_deadline` (not `time.monotonic`) when a clock should span re-asks
- [ ] Hidden-info games override `render_replay` to reveal what live play hid
- [ ] Art in `<package>/emoji/` (`game.webp`, pieces, roles)
- [ ] `python scripts/run_game.py <key>`

## Examples

| Game                                        | Why                           |
| ------------------------------------------- | ----------------------------- |
| [tictactoe](../strife/games/tictactoe/)     | Smallest `TurnBasedGame`      |
| [connectfour](../strife/games/connectfour/) | Emoji grid, turn-based replay |
| [test](../strife/games/test/)               | Every API feature             |
| [coup](../strife/games/coup/)               | Phases, peek, semantic events |
| [mafia](../strife/games/mafia/)             | Roles, DMs, player removal    |
