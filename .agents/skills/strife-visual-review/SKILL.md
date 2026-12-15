---
name: strife-visual-review
description: Use when reviewing, improving, debugging, or verifying Strife's Discord UX across slash commands, About, catalog, profiles, lobby and server settings, feedback, replays, game boards, turns, private prompts and results. Preview related screens with real builders, inspect native Discord screenshots, and check consistency before and after changes.
---

# Strife visual review

Use Strife's actual game code and Discord's renderer. A passing test or compiled view is not visual verification. For review-only requests, report findings without changing the game. For implementation requests, capture a baseline before editing whenever possible.

## Command screens and cross-screen consistency

Run from the repository root. For normal bot screens use `scripts/preview_screen.py --help` to see the available scenarios. Start offline, then append `--publish --capture` only in the approved test environment described below. Example paths:

```sh
.venv/bin/python scripts/preview_screen.py about background about changes changes-games changes-game --game chess
.venv/bin/python scripts/preview_screen.py catalog lobby settings settings-rules settings-access --game chess
.venv/bin/python scripts/preview_screen.py settings settings-rules --game chess --readonly
.venv/bin/python scripts/preview_screen.py profile-empty profile replay server error success
```

These are ordered **snapshots**, not simulated clicks. Each name produces one frame. Use `--page` for a different catalog/changelog page or sample replay frame. The harness uses real builders and synthetic data; never invoke a live admin command, change a guild, or access real user history to construct a fixture. The preview is an ordinary channel message, not an ephemeral response. It cannot validate the private footer, navigation callbacks, modals or permissions. If an important state is missing, add a reproducible fixture using its existing builder rather than copying the UI.

For a consistency review, compare at least a parent and detail screen, and follow a related path into a game when relevant. Check:

- **Orientation:** recognizable root title, clear current location, consistent icon and breadcrumb treatment, obvious return path. Keep the active player's next action prominent on the board instead of adding navigation chrome everywhere.
- **Hierarchy and copy:** concise first line, grouped details, quiet metadata, consistent names for the same action. Inspect actual line breaks, empty states and long text; don't rely on source formatting.
- **Controls:** primary action, secondary navigation, destructive actions and links should have distinct, predictable roles. Check wrapped rows, Back placement, disabled states, read-only settings and pagination.
- **Shared patterns:** compare `config/text.toml`, `strife/presentation/style.py`, `game_ui.py`, and the relevant builders. Treat existing screens as evidence, not templates to copy blindly. Fix recurring issues at their common source and recheck affected commands and games; preserve each game's specific interaction needs.

## Game scenarios

Run commands from the repository root using the project Python environment. See `docs/game-development.md` under “Preview actual game frames” for setup and `scripts/preview_game.py --help` for options. Use trusted plugins only.

Start offline. Choose the smallest scenario that exposes the issue, including the adjacent frame if the transition matters. Examples:

```sh
.venv/bin/python scripts/preview_game.py tictactoe --move '0:tile_00:{}'
.venv/bin/python scripts/preview_game.py chess --seed 42 --bots --frame 3 --count 2
.venv/bin/python scripts/preview_game.py coup --players 4 --seed 42 --bots --count 3
.venv/bin/python scripts/preview_game.py coup --players 4 --seat 0 --query peek
.venv/bin/python scripts/preview_game.py mafia --seat 0
```

- `--frame` counts public board updates from 1, not player turns. Multiple updates can share a phase. `--count` is an upper bound. Check actual frame numbers, labels, controls, queries and attachments in the output.
- Repeat `--move 'seat:source:args_json'` for exact inputs. Without `--frame`, the preview starts at the next update after the script. `--bots` fills unscripted inputs. Record the exact command so the scenario can be repeated. Prefer scripted moves if bot behavior changes between runs.
- Seats start at 0. `--seat` selects the latest DM by that frame, which may be from an earlier phase. `--seat` with `--query` invokes an offered query at that frame. Don't assume a missing DM means the player has no private UI.

## Capture in Discord

Use only the configured, user-approved development destination and dedicated Discord window. If authorization or the destination is unclear, stay offline and ask before publishing. Never print tokens, read secret files into the conversation, change destinations to bypass a check, or automate the user's Discord account. Let `scripts/preview_discord.py` load credentials and verify the guild/channel. Don't start a second live bot.

For public boards or non-sensitive command fixtures, append `--publish --capture` to the chosen command. For example:

```sh
.venv/bin/python scripts/preview_game.py coup --players 4 --seed 42 --bots --count 3 --publish --capture
```

- Run one publisher at a time. It sends or edits one real message. Keep the client open and unminimized with the preview message in view. Editing an older preview doesn't move it below newer replies. If an ephemeral card obscures or resembles the preview, ask the user to dismiss it or reposition the preview; don't mistake that card for the newly rendered frame. The preview controls are visual only; simulate actions through the CLI.
- **Never publish a private view by default.** `--allow-private` makes a simulated DM or query visible to everyone in the channel. Only use it with explicit permission for that view in an isolated test channel. Restore the public preview afterward.
- The harness checks the configured window before posting. If it fails, ask the user to reopen the channel or refresh the window settings per `docs/game-development.md`. Don't fall back to full-screen capture. A later capture failure does not undo an edit.
- Open the **new PNGs printed by this run** with the editor's image reader. Check that the intended board, turn and attachments actually appear. If stale, retry once with `--delay 3` or longer. If clipped, distinguish a bad crop or scroll position from a layout problem. Never treat old files as fresh evidence. The crop can include other messages; share only the relevant board region. Keep captures in `.preview/` and out of version control.

## Review and iterate

1. Read the screenshot as a player: who acts, what changed, what can I do now, and what am I waiting for? Check the next frame for feedback and changes in available actions.
2. Inspect visual hierarchy, wrapping, scrolling, repeated copy, selectable versus disabled controls, emoji, board legibility and consistency across phases. Check that public views conceal secrets and each approved private perspective explains the right player's choices.
3. For requested changes, fix the smallest responsible game or presentation code. Don't change shared styling for a single-game problem. Rerun the identical scenario and open the new images alongside the baseline. If shared components changed, also check a different game that uses them.
4. Run relevant game tests. For preview harness changes, run `.venv/bin/python -m pytest -q tests/test_preview_game.py tests/test_preview_screen.py`. Screenshots do not verify live click routing, true ephemeral delivery or native mobile rendering.
5. Report the scenario, concrete visual observations, changes, test results and any remaining gaps. If native capture was unavailable, explicitly say **not visually verified in Discord** and give the next step. Don't claim success from CLI output alone.
