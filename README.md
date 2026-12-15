# Strife

Strife is board games in Discord.

This is the rescoped rewrite of [PlayCord](https://github.com/PlayCord/bot). This project has taken me a lot of time and effort to get right, so a star and a follow would be greatly appreciated (I love seeing number go up)

## Invite

You can use the link below:

#### [Invite Strife](https://discord.com/oauth2/authorize?client_id=1516990040235053116&permissions=326417894464&scope=bot+applications.commands)

_PSA: the bot is NOT hosted currently because I'm still trying to polish it._

In the [Discord Developer Portal](https://discord.com/developers/applications), create an app, add a bot, and turn on:

- Server Members
- Message Content

Invite with `applications.commands` and `bot`. Permissions:

- View Channels, Send Messages, Send Messages in Threads
- Create Public Threads, Manage Threads
- Embed Links, Attach Files, Use External Emojis
- Add Reactions, Read Message History

In the channel picked with `/strife server`, the bot needs View Channel, Send Messages, Embed Links, Create Public Threads, Send Messages in Threads, and Manage Threads.

After starting the bot, upload application emoji with `strife/emoji`

If you end up hosting the bot, **point the app’s privacy-policy URL** at [docs/privacy.md](docs/privacy.md) (or a similarly worded copy).

## Commands

I tried my best to make this as intuitive as possible. Suggestions are appreciated :3

All slash commands work in servers only (not in DMs).

| Command                                                  | What it does                                                                                                        |
| -------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------- |
| `/play`                                                  | Start a lobby (`game:` required). `private:true` requires host approval; it does not hide the lobby or game thread. |
| `/strife catalog`                                        | Browse games. **Create Lobby** posts a public lobby in the channel                                                  |
| `/strife profile`                                        | Wins, losses, and recent matches in this server (`user:`, `game:`, `page:` optional)                                |
| `/strife replay`                                         | Open a finished match from this server by the 6-character code shown on its results                                 |
| `/strife forfeit`                                        | Review and confirm forfeiting a live match. To leave a lobby, use **Leave** or `/strife lobby leave`.               |
| `/strife settings`                                       | The host edits rules and access; members can view a summary.                                                        |
| `/strife server`                                         | Default lobby channel. Requires the Administrator permission                                                        |
| `/strife about`                                          | About, What's New, Background, and Credits                                                                          |
| `/strife lobby join` / `leave` / `ready`                 | Join by creator; leave (also withdraws a pending join request); toggle ready                                        |
| `/strife lobby kick` / `end` / `clear-ready`             | Creator: kick a player, end the lobby, clear everyone's ready                                                       |
| `/strife lobby privacy` / `approve` / `deny`             | Creator: make the lobby public or private; approve or deny join requests                                            |
| `/strife lobby preapprove` / `revoke-approval`           | Creator: pre-approve a player for a private lobby, or undo it                                                       |
| `/strife lobby blacklist-add` / `blacklist-remove`       | Creator: block a player from the lobby, or unblock them                                                             |
| `/strife lobby option` / `reset-rules` / `reset-privacy` | Creator: set a game rule, reset rules to defaults, reset privacy and access lists                                   |
| `/strife bot add`                                        | Add bots to your lobby (`difficulty:`, `number:` optional)                                                          |
| `/strife bot remove`                                     | Remove a bot from your lobby (`name:`)                                                                              |

Most lobby actions are also buttons on the lobby message. In Settings, **End Lobby** and **Reset Access** ask for confirmation. Their slash-command equivalents (`/strife lobby end` and `/strife lobby reset-privacy`) take effect immediately.

Games with slash moves also register a top-level group (e.g. `/chess move`).

## Games

Tic-Tac-Toe, Connect Four, Chess, Coup, Mafia, Spyfall, Liar’s Dice.

There is also an API Test game used for development that is disabled by default.

## Self-host

Needs **Python 3.14** and PostgreSQL.

```bash
cp .env.example .env
# Required: STRIFE_DISCORD_TOKEN. Compose sets STRIFE_DATABASE_URL.
# STRIFE_OWNER_IDS is optional. See .env.example for the rest.

docker compose up --build
```

Compose publishes its Postgres on `127.0.0.1:5432`. If a host Postgres already uses that port, set `POSTGRES_HOST_PORT` (e.g. `5433`) in `.env`.

Run only one bot per database. A starting process waits up to `STRIFE_SINGLE_INSTANCE_WAIT` seconds (default 60) for a previous one to stop, then exits with status 1 and a short message; it never serves alongside the other. This holds for a laptop started on the production URL too. `STRIFE_SINGLE_INSTANCE=false` turns the check off; you then have to make sure only one process runs yourself.

Behind PgBouncer in transaction pooling mode, set both `STRIFE_DATABASE_PGBOUNCER=true` (turns off asyncpg's prepared-statement cache, which transaction pooling breaks) and `STRIFE_SINGLE_INSTANCE=false` (the guard needs a session-level lock; the bot refuses to start with the first and not the second). Migrations take only transaction-scoped locks, so they are safe there. Session pooling mode or a direct connection needs neither setting.

Or run the bot on the host against local Postgres (not officially supported):

```bash
python -m pip install -e .
python -m strife
```

Game extras (Chess: `chess`, `resvg-py`) live in each plugin’s `plugin.toml`, not this package. Docker installs shipped extras at image build. A host install pip-installs missing extras on boot unless `STRIFE_SYNC_PLUGIN_DEPS=false`. Compose mounts `./plugins`. `strife/install` needs `git` on PATH (the Docker image has it).

Once the bot is online, in a server where you are in `STRIFE_OWNER_IDS`:

- run `strife/sync` to register slash commands (`STRIFE_SYNC_ON_START=true` to sync every boot, probably not recommended)
- run `strife/emoji` to upload `assets/emoji/` and each plugin’s `emoji/` folder into Discord's backend

## Owner (message) commands

Type `strife/…` at the **start** of a message. You **must** be in `STRIFE_OWNER_IDS` for this to work.

| Command                          | What it does                                                                                                                                                                                                                                                                           |
| -------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `strife/sync`                    | Push slash commands (global, `local`, or a guild id)                                                                                                                                                                                                                                   |
| `strife/emoji`                   | Re-upload application emoji (lists any that failed; those keep their Unicode fallback)                                                                                                                                                                                                 |
| `strife/dbreset confirm`         | Wipe the database and re-run migrations. Refused while games or lobbies are live, while live matches are stored or waiting to resume, or while finished results are still saving. Closes open rematch offers; match numbers keep counting so old replay buttons don’t open new matches |
| `strife/plugins`                 | List builtin and installed games and whether each is loaded                                                                                                                                                                                                                            |
| `strife/install <git-url> [ref]` | Install a game from git (`https://` optional; `ref` = branch, tag, or commit). Rolled back if it fails to load                                                                                                                                                                         |
| `strife/install <key>`           | Restore an uninstalled builtin                                                                                                                                                                                                                                                         |
| `strife/update <key> [ref]`      | Replace a git plugin’s files; keep match history. Refused while that game has live matches or lobbies; new lobbies of that game are refused until the update finishes. Reuses the recorded ref unless you pass one; restores the old files if the new code fails to load               |
| `strife/uninstall <key> confirm` | Remove a game and delete its match history                                                                                                                                                                                                                                             |

If a command errors, the bot replies with the error and logs the traceback.

Every loaded game is listed unless `config/games.yaml` says otherwise: to hide a game without deleting history, set `enabled: false` there. Uninstall wipes matches and stats. See [docs/plugins.md](docs/plugins.md).

## Write a game yourself!

| Doc                                               | For                          |
| ------------------------------------------------- | ---------------------------- |
| [game-development.md](docs/game-development.md)   | Tutorial                     |
| [game-api.md](docs/game-api.md)                   | Methods and move log         |
| [plugins.md](docs/plugins.md)                     | Install / update / uninstall |
| [game-architecture.md](docs/game-architecture.md) | How the host loads a game    |

```bash
python scripts/scaffold_game.py my_game "My Game"
python scripts/run_game.py my_game
```

Third-party games: GitHub template in `templates/game-plugin/`, then `strife/install <url>`. Each plugin has `plugin.toml` and `changelog.toml` (shown in `/strife about` → What’s New).

## Tests

The end-to-end suite boots the real bot (migrations, plugins, slash commands, lobbies, matches, replays) against a throwaway Postgres and an in-memory fake of Discord, then plays through it the way Discord users would: running commands, clicking buttons, restarting the bot mid-match.

```bash
python -m pip install -e '.[dev]'
python -m pytest
```

It needs Docker (it starts `postgres:16-alpine` on a random port and removes it afterwards) or `STRIFE_TEST_DATABASE_URL` pointing at a Postgres server where it may create databases. Without either the tests skip; set `STRIFE_TEST_REQUIRE_DB=1` to make that a failure. Tests never read `.env`. See [tests/README.md](tests/README.md).

## License

GPLv3: [LICENSE](LICENSE). Data privacy notes: [docs/privacy.md](docs/privacy.md).
