# Browser chess quickstart and spike

`workshop.desktop: browser` now drives a persistent [agent-browser](https://agent-browser.dev)
daemon inside the scope. The first `browser` action installs a pinned native
CLI (SHA-256 checked), the distro Chromium, Stockfish and `python-chess`. That
install can take a few minutes on an RPi4; later actions are short CLI calls
against the already-warm browser.

## Playing a move

One `browser` call is enough:

```json
{"action": "chess_move"}
```

The driver reads the game's main-line moves from the page, reconstructs the
position with `python-chess`, asks Stockfish for a move, and plays it with a
single `agent-browser batch` (click source square, click destination, snapshot
to confirm). If the model picked a move from a screenshot instead, it can pass
it explicitly and skip the engine:

```json
{"action": "chess_move", "from_square": "e2", "to_square": "e4"}
```

Any multi-step browser task can use `batch` directly:

```json
{"action": "batch", "commands": ["snapshot -i", ["click", "@e3"], "snapshot -i"]}
```

`snapshot` returns `@eN` refs; pass one as `selector` to `click`/`type` on the
next turn. `eval` runs JavaScript when the data you need isn't in the snapshot.

## Go/no-go spike on a real game

Before relying on this in a timed game, open a game in the workshop and ask
the bot to run these checks (they are also the failure modes to watch):

1. `browser open https://www.chess.com/play/online` loads a real board, not a
   Cloudflare challenge. Headless browsers on datacenter IPs can be blocked;
   if that happens, no amount of tuning helps — use a long time control or a
   logged-in browser profile instead.
2. `browser eval` with the JS below returns a non-empty `sans` array and the
   right `orientation`. If `sans` is empty the page uses a move-list structure
   this version doesn't recognise; a screenshot-driven `chess_move`
   (`from_square`/`to_square`) still works.
3. `browser snapshot -i` shows the page and `get box cg-board` returns a box.
   The driver falls back to `#board`, `.board` and `board`.
4. A `chess_move` call results in a new move in the on-screen move list. If the
   click-click sequence doesn't register, the batch needs to be switched to a
   drag (`mouse down`, `mouse move --steps`, `mouse up`).

Spike JS for step 2:

```js
(() => {
  const b = document.querySelector('cg-board');
  const cls = (b ? b.className : '') + ' ' + (b && b.parentElement ? b.parentElement.className : '');
  const orientation = /orientation-black/.test(cls) ? 'black' : 'white';
  const sanRe = /^(?:O-O(?:-O)?|[KQRBN]?[a-h]?[1-8]?x?[a-h][1-8](?:=[QRBN])?[+#]?)$/;
  const sans = Array.from(document.querySelectorAll('move, .move, .move-node, [class*="move"], [data-san]'))
    .map(e => (e.getAttribute('data-san') || e.getAttribute('title') || e.innerText || '').trim())
    .filter(t => sanRe.test(t)).slice(0, 400);
  return JSON.stringify({orientation, sans});
})()
```

## Two behaviours worth knowing

- **`open` is idempotent.** Calling it again with the same URL doesn't reload
  the page — it returns a snapshot and tells the model to act instead. Use
  `navigate` when you really want a reload. This prevents a model that keeps
  re-opening chess.com from restarting the whole page (and all its ad
  requests) every turn.
- **Ad/tracker routes are installed before the first navigation** of each
  daemon. They cut the flood of `egress allowed ... doubleclick.net` style log
  lines and make page loads much faster on a small host. Chess.com's own APIs,
  Cloudflare and Google sign-in are not blocked.

## Troubleshooting

`egress refused CONNECT www.chess.com:443: no valid credential` means Chrome
is still using a proxy credential that was retired on the last workshop
restart. The browser tool fingerprints the current credential in
`/workspace/.browser/session-credential` and closes the stale daemon before
the next action, which makes the next command start a fresh one. If the error
persists after a bot restart, ask the bot for a `browser open` action (not a
bare bash command) — that's the path that performs the check — and make sure
chess.com was mentioned in the conversation so the grant is minted.

If the bot opens chess.com but never plays, post the **exact game URL** in
Discord. It gives the model a concrete destination and grants that host, instead
of leaving it to navigate the homepage and try to create an invite through the
UI. Discord replies arrive at the end of a turn, so a turn stuck in a tool loop
produces no message at all — the repeated-call warning in the log is the sign
to look for.

## Notes

- Each scope gets its own agent-browser session, so two channels never share a
  board, cookies or proxy grant. Actions in one scope are serialized, so only
  one daemon (one browser) can exist for it at a time. When the bot shuts down,
  the workshop closes every browser daemon before it tears down the proxy —
  no orphaned browsers are left behind. The profile lives at
  `/workspace/.browser/profile`; logins survive restarts and the daemon has no
  idle timeout.
- `chess.com` is granted to the scope when someone mentions it, even without a
  full URL. The workshop proxy still checks public IP, port 443 and SNI.
- Promotions currently need a manual confirmation in the dialog that appears.
- A new tool shape needs a fresh scope install: the setup markers are
  versioned (`ready-v2`), so existing scopes re-provision on first use.
