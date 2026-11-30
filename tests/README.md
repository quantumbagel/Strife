# Strife end-to-end tests

This suite boots a real `StrifeBot` against an in-memory Discord (`FakeDiscord`) and a throwaway Postgres database per test. Tests drive the bot the way a user would: slash commands, button clicks, selects, modal submits, and gateway events. They do not call production internals to plant state.

## Harness

`BotHarness.start` copies `config/`, optionally shortens timers, patches the AFK scheduler to a fast clock (`tick_seconds=0.25`), and runs `setup_hook` + `GUILD_CREATE` so the bot is live. `FakeUser` actors (`harness.alice`, `harness.bob`, …) send real interaction payloads; `tests/harness/render.py` reads what those users would see.

Useful API:

- `harness.alice.slash(name, /, subcommand=None, *, channel=..., **options)` — `name` is positional-only so a command option literally named `name` (e.g. `/strife bot remove name:`) can be passed as a keyword. Same for `.autocomplete(...)`.
- `.click(...)`, `.click(..., allow_disabled=True)`, `.click_custom_id(...)`, `.select(...)`, `.submit_modal(...)`, `.say(...)`
- `.dispatch_component(message, custom_id)` — fires a component interaction without requiring a successful callback (forged/expired ids)
- `harness.discord.grant(guild_id, user_id, administrator=True)` / `manage_guild=True`
- `harness.discord.user_delete_message` / `user_bulk_delete` / `user_delete_channel` / `user_archive_thread` / `member_leave` / `delete_channel_silently` / `close_dms` / `fail_next` (a queued fault the bot never hits fails the test at teardown)
- `harness.discord.ensure_dm_channel(user_id)` / `harness.ensure_dm_channel(user)` — DM-context slash
- `harness.restart(before_boot=..., signing_key=..., sync_on_start=..., sync_plugin_deps=...)`
- `boot(..., sync_on_start=False, sync_plugin_deps=False)` — `sync_plugin_deps=True` is refused unless the test fakes `subprocess.run` at `strife.plugins.deps` first
- `boot(..., settings_overrides={"database_command_timeout": 1.0})` — replace `Settings` fields for this bot and its restarts
- `harness.match_row`, `harness.moves`, `harness.player_seats`, `harness.player_results(match_id)`, `harness.thread_for`, `harness.settle`, `harness.wait_for`
- `harness.wait_status(match, *statuses)`, `harness.wait_live_rematch(exclude_ids=...)`, `harness.signed_custom_id(prefix, resource_id, source, payload=...)`, `harness.terminate_bot_backends()`, `harness.game_name(key)`, `harness.enabled_games()`, `harness.add_text_channel(name)`
- `start_match` / `play_until_finished` (bot-friendly: prefers pass/submit/bid/vote_guilty, skips peek-only and until=any `pass` when bots should act) / `open_settings` / `open_settings_tab(user, view, key)` / `click_tile` / `wait_source(message, source)` / `apply_lobby_settings` / `wait_spyfall_secrets` / `spyfall_spy_and_location` / `create_lobby` / `join_lobby` / `set_default_channel` / `select_source` / `forfeit` / `wait_finished` / `submit_coup_action` / `pass_window` / `occupancy` / `assert_released` / `wait_resumed` / `live_game` (steering only; assert on what players see) in `tests/harness/driver.py`
- `text`, `private_blob`, `buttons`, `selects`, `tile_button`, `all_public_text`, `find_lobby(source="join")`, `find_board(..., source_prefix=)`, `find_message(..., source=)`, `find_live_rematch` (skips disabled/expired offers), `refresh_message`, `find_button`, `has_source`, `enabled_select`, `select_type`, `custom_id_for`, `modal_fields`, `shows_user`, `tictactoe_board` in `tests/harness/render.py`
- Owner `strife/` commands and local plugin repos: `owner_command`, `git`, `git_plugin_repo`, `stamp_template`, `bump_and_commit`, `plugins_yaml`, `play_choices` in `tests/harness/operator.py`
- Direct row writes for resume and history fixtures only: `insert_move`, `next_turn_index`, `clone_match`, `nth_code` in `tests/harness/planting.py`
- `InteractionResult.text()` flattens the callback message and its followups (live edits included); `.view()` returns the live original/followup payload

Assert against `harness.t` / `harness.shows` / `harness.t_pattern`, click by `source`, and derive catalog counts from `harness.enabled_games()` — never hard-code user-facing wording, game display names, or plugin counts.

## How to run

Postgres is required. Either export a URL (the harness creates a database per test on that server):

```bash
export STRIFE_TEST_DATABASE_URL=postgresql://user:pass@127.0.0.1:5432/postgres
.venv/bin/python -m pytest tests -q
```

or omit the URL and let the session fixture start a throwaway `postgres:16-alpine` Docker container. With pytest-xdist, every worker shares that one container (a `FileLock` + JSON file under `tmp_path_factory.getbasetemp().parent`); the last worker out (and the controller on session finish) removes it. With `STRIFE_TEST_DATABASE_URL`, every worker shares that server and still gets a unique database per test.

The default `addopts` does **not** force `-n`. For parallel runs:

```bash
.venv/bin/python -m pytest tests -q -n auto
# or a fixed worker count, e.g. -n 8
```

Set `STRIFE_TEST_REQUIRE_DB=1` to fail instead of skip when Postgres is unreachable.

Warnings are errors except verified third-party noise (`DeprecationWarning` from `discord` / `discord.*`).

## Writing a test

Act only through Discord-facing actions. Example:

```python
async def test_alice_opens_a_lobby(harness):
    await harness.alice.slash("play", game="tictactoe")
    lobby = find_lobby(harness, source="join")
    await harness.bob.click(lobby, source="join")
```

Do not insert rows, patch bot methods, or forge match state in Postgres except when the test is explicitly about migrations or resume-after-crash fixtures.
