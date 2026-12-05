#!/usr/bin/env python3
"""Standalone helper for the browser tool's `chess_move` action.

Runs *inside* the workshop sandbox. Reads one JSON object on stdin and writes
one JSON object on stdout. Its job is deliberately small: turn a chess position
plus a move into the list of agent-browser commands that plays that move on a
chess.com board. It never talks to the host and never sees a Discord message.

Input:
    {
      "sans": ["e4", "e5", "Nf3"],   # main-line moves from the game's move list
      "orientation": "white",         # which colour is at the bottom of the screen
      "board": {"x": 100, "y": 200, "width": 400, "height": 400},
      "move": {"from": "e2", "to": "e4", "promotion": "q"},  # optional
      "depth": 8
    }

When `move` is absent the best move is computed with Stockfish. When it is
present (for example, chosen from a screenshot by a vision-capable model) the
engine is skipped and the move is only checked for legality when `sans` are
available.
"""
import json
import re
import shutil
import subprocess
import sys

FILES = "abcdefgh"
BESTMOVE = re.compile(r"\bbestmove\s+([a-h][1-8][a-h][1-8][qrbn]?)")


def out(payload):
    sys.stdout.write(json.dumps(payload))
    sys.stdout.flush()


def fail(message):
    out({"ok": False, "error": message})
    raise SystemExit(1)


def replay(sans):
    """Rebuild the current position from the move list. Stops at the first SAN
    it can't parse (variations and annotations aren't part of the main line)."""
    import chess

    board = chess.Board()
    played = []
    for san in sans or ():

        try:
            board.push_san(str(san).strip())
        except (ValueError, AssertionError):
            break
        played.append(str(san).strip())
    return board, played


def engine_move(fen, depth):
    if not shutil.which("stockfish"):
        return None, "Stockfish isn't installed in this workshop"
    script = f"position fen {fen}\ngo depth {max(1, min(32, int(depth)))}\nquit\n"
    try:
        proc = subprocess.run(["stockfish"], input=script, text=True,
                              capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"Stockfish couldn't run: {exc}"
    match = BESTMOVE.search(proc.stdout or "")
    return (match.group(1) if match else None), None


def square_xy(square, board, orientation):
    """Pixel centre of a square, from the board's bounding box and orientation.
    Chess.com flips both axes when the viewer plays Black."""
    file_index = FILES.index(square[0])
    rank_index = int(square[1]) - 1
    if orientation == "black":
        file_index = 7 - file_index
        rank_index = 7 - rank_index
    x = board["x"] + (file_index + 0.5) * board["width"] / 8.0
    y = board["y"] + (7 - rank_index) * board["height"] / 8.0
    return round(x, 1), round(y, 1)


def click_commands(x1, y1, x2, y2):
    """Chessground accepts click-to-select then click-to-move, which is far more
    forgiving than a drag at RPi4 frame rates. A short wait lets the animation
    settle before the confirming snapshot."""
    return [
        ["mouse", "move", str(x1), str(y1)],
        ["mouse", "down"],
        ["mouse", "up"],
        ["mouse", "move", str(x2), str(y2)],
        ["mouse", "down"],
        ["mouse", "up"],
        ["wait", "400"],
        ["snapshot", "-i"],
    ]


def main():
    try:
        data = json.load(sys.stdin)
    except (ValueError, TypeError) as exc:
        fail(f"chess_move needs JSON on stdin: {exc}")

    board_box = data.get("board") or {}
    try:
        for key in ("x", "y", "width", "height"):
            board_box[key] = float(board_box[key])
        if board_box["width"] <= 0 or board_box["height"] <= 0:
            raise ValueError("empty board box")
    except (KeyError, TypeError, ValueError):
        fail("the board's bounding box is missing; I can't map squares to pixels")

    orientation = "black" if str(data.get("orientation", "white")).lower() in (
        "black", "b", "dark") else "white"

    warnings = []
    try:
        import chess
    except ImportError:
        fail("python-chess isn't installed in this workshop")

    board, played = replay(data.get("sans"))
    fen = board.fen()

    supplied = data.get("move") or {}
    if supplied:
        uci = "".join(str(supplied.get(part) or "") for part in ("from", "to", "promotion"))
        uci = uci.lower()
        if not re.fullmatch(r"[a-h][1-8][a-h][1-8][qrbn]?", uci):
            fail(f"move must be two squares like e2e4, got {uci!r}")
        try:
            move = chess.Move.from_uci(uci)
        except ValueError:
            fail(f"that isn't a chess move: {uci!r}")
        if played and move not in board.legal_moves:
            warnings.append(f"{uci} isn't legal in the position I reconstructed")
    else:
        uci, error = engine_move(fen, data.get("depth", 8))
        if error:
            warnings.append(error)
        if not uci:
            fail("no move could be chosen; give me `move` from a screenshot instead")

    try:
        from_square, to_square = chess.Move.from_uci(uci[:4]).from_square, chess.Move.from_uci(uci[:4]).to_square
    except ValueError:
        fail(f"couldn't read the chosen move {uci!r}")
    x1, y1 = square_xy(chess.square_name(from_square), board_box, orientation)
    x2, y2 = square_xy(chess.square_name(to_square), board_box, orientation)

    if not played and not supplied:
        warnings.append("I couldn't read any moves from the page, so I assumed the starting position; "
                        "pass from_square and to_square if that's wrong")
    if len(uci) == 5:
        warnings.append("promotion: confirm the piece in the dialog if one appears")

    try:
        san = board.san(chess.Move.from_uci(uci)) if played else uci
    except ValueError:
        san = uci

    out({
        "ok": True,
        "fen": fen,
        "move": uci,
        "san": san,
        "commands": click_commands(x1, y1, x2, y2),
        "summary": f"Played {san} ({uci}) from {fen}",
        "warnings": warnings,
    })


if __name__ == "__main__":
    main()
