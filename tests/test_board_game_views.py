"""Board presentation must follow the accepted move, not an attempted input."""

import random
from pathlib import Path
from types import SimpleNamespace

import pytest

from strife.config.emoji import load_emoji_config
from strife.engine.players import Move, Player
from strife.engine.testing import MockContext
from strife.games.chess.game import Chess
from strife.games.connectfour.game import ConnectFour
from strife.games.tictactoe.game import TicTacToe
from strife.presentation.components import TextDisplay
from strife.presentation.emoji import EmojiResolver


@pytest.fixture
def emoji():
    return EmojiResolver(
        load_emoji_config(Path(__file__).resolve().parents[1] / "config/emoji.yaml")
    )


def _players():
    return [Player(0, 11, "Alice"), Player(1, 12, "Bob")]


def _text(view):
    return "\n".join(
        item.markdown_content
        for container in view.containers
        for item in container.children
        if isinstance(item, TextDisplay)
    )


def test_tictactoe_last_square_survives_skipped_turn_and_clears_on_reset(emoji):
    game = TicTacToe(_players(), {}, random.Random(42))
    ctx = MockContext(game, emoji=emoji.bind_game("tictactoe"))
    assert "empty square" in _text(game.render(ctx))
    game.apply_move(Move(game.current, "tile_20"))
    game.on_timeout(Move(game.current, "timeout"))
    assert f"Move 2 · Last: {ctx.emoji.get('x')} top right" in _text(game.render(ctx))
    game.reset()
    assert "Last:" not in _text(game.render(ctx))


def test_column_numbers_map_to_live_controls_only(emoji):
    game = ConnectFour(_players(), {}, random.Random(42))
    ctx = MockContext(game, emoji=emoji.bind_game("connect_four"))
    game.apply_move(Move(game.current, "col_6"))
    live = _text(game.render(ctx))
    assert "1️⃣ 2️⃣ 3️⃣ 4️⃣ 5️⃣ 6️⃣ 7️⃣" in live
    assert "Last drop: column 7" in live
    replay = _text(game.render(SimpleNamespace(emoji=ctx.emoji, is_replay=True)))
    assert "1️⃣" not in replay and "Last drop" not in replay
    game.reset()
    assert "Choose a column" in _text(game.render(ctx))


async def test_chess_san_caption_is_read_only_and_finished_board_has_no_move_hint(
    emoji,
):
    game = Chess(_players(), {"creator_id": 11, "color": "white"}, random.Random(42))
    ctx = MockContext(game, emoji=emoji.bind_game("chess"))
    for san in ("f3", "e5", "g4"):
        game.apply_move(Move(game.current, san))
    stack = list(game.board.move_stack)
    live = game.render(ctx, lead=game._action_status(ctx, game.current))
    assert "Last move: `2. g4`" in _text(live) and "/chess move" in _text(live)
    assert game.board.move_stack == stack
    game.apply_move(Move(game.current, "Qh4#"))
    final = await game.final_view(ctx, game._outcome())
    assert "2...Qh4#" in _text(final).replace(" ", "")
    assert "checkmate" in _text(final) and "/chess move" not in _text(final)
    assert "Qh4#" in final.files[0].description
    replay = game.render(SimpleNamespace(emoji=ctx.emoji, is_replay=True))
    assert "/chess move" not in _text(replay)
    assert replay.files[0].data == final.files[0].data
