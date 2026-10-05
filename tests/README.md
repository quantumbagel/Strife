# Strife end-to-end tests

This suite boots a real `StrifeBot` against an in-memory Discord (`FakeDiscord`) and a throwaway Postgres database per test. Tests drive the bot the way a user would: slash commands, button clicks, selects, modal submits, and gateway events. They do not call production internals to plant state.

## Harness

`BotHarness.start` copies `config/`, optionally shortens timers, patches the AFK scheduler to a fast clock (`tick_seconds=0.25`), and runs `setup_hook` + `GUILD_CREATE` so the bot is live. `FakeUser` actors (`harness.alice`, `harness.bob`, …) send real interaction payloads; `tests/harness/render.py` reads what those users would see.

Useful API:

- `harness.alice.slash(...)`, `.autocomplete(...)`, `.click(...)`, `.click(..., allow_disabled=True)`, `.click_custom_id(...)`, `.select(...)`, `.submit_modal(...)`, `.say(...)`
- `harness.discord.grant(guild_id, user_id, administrator=True)` / `manage_guild=True`
- `harness.discord.user_delete_message` / `user_bulk_delete` / `user_delete_channel` / `user_archive_thread` / `delete_channel_silently` / `close_dms` / `fail_next`
- `harness.restart(before_boot=..., signing_key=...)`
- `harness.match_row`, `harness.moves`, `harness.player_seats`, `harness.thread_for`, `harness.settle`, `harness.wait_for`
- `start_match` / `play_until_finished` in `tests/harness/driver.py`
- `text`, `buttons`, `selects`, `tile_button`, `all_public_text` in `tests/harness/render.py`

## How to run

Postgres is required. Either export a URL (the harness creates a database per test on that server):

```bash
export STRIFE_TEST_DATABASE_URL=postgresql://user:pass@127.0.0.1:5432/postgres
.venv/bin/python -m pytest tests -q
```

or omit the URL and let the session fixture start a throwaway `postgres:16-alpine` Docker container.

Set `STRIFE_TEST_REQUIRE_DB=1` to fail instead of skip when Postgres is unreachable.

## Writing a test

Act only through Discord-facing actions. Example:

```python
async def test_alice_opens_a_lobby(harness):
    await harness.alice.slash("play", game="tictactoe")
    lobby = find_message(
        harness.discord.messages_in(harness.games_channel_id),
        button_label="Join",
    )
    await harness.bob.click(lobby, label="Join")
```

Do not insert rows, patch bot methods, or forge match state in Postgres except when the test is explicitly about migrations or resume-after-crash fixtures.
