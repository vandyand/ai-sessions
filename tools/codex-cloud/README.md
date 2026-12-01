# codex-cloud

A small command-line tool that runs Codex cloud conversations without the TUI. cloudwork's Codex
driver (`src/ai_sessions/cloudwork/codex_cloud.py`) calls it.

It is built on `codex-cloud-client`, the Rust library in openai/codex that the Codex TUI's Cloud mode
uses. It is pinned to one openai/codex commit in `Cargo.toml`. That library is a preview with no
compatibility promise, so expect to bump the pin and fix a field now and then.

## Sign-in

The tool uses Codex's own `AuthManager` on the normal `CODEX_HOME`. Refreshing works the same way as in
the `codex` CLI: it refreshes only when the stored login is unchanged, so it can't sign the CLI out.
The tool never prints a token. If you see "not signed in", run `codex login`.

## Build

```powershell
$env:PATH = "$HOME\.cargo\bin;$env:PATH"
$env:CARGO_TARGET_DIR = "$HOME\.cache\codex-cloud-target"
$env:CARGO_NET_GIT_FETCH_WITH_CLI = "true"
cargo build --release --manifest-path tools\codex-cloud\Cargo.toml
```

The driver looks for the tool in this order: `CODEX_CLOUD_EXE`, then
`~\.cache\codex-cloud-target\release\codex-cloud.exe`, then `codex-cloud` on PATH.

## Commands

Each command prints one JSON line: `{"ok":true,"result":...}` or `{"ok":false,"error":...}`.

| Command | Does |
|---|---|
| `envs` | Lists saved cloud environments (`asenvcfg_...`). |
| `start --env ID --message-id ID --text-file PATH [--model M]` | Creates a thread in that environment and sends the first message. |
| `send --thread ID --message-id ID --text-file PATH [--mode start\|steer\|queue]` | Sends a follow-up. |
| `turns --thread ID [--limit N]` | Lists the latest turns (newest first) with their status. |
| `items --thread ID [--turn ID] [--limit N]` | Lists messages, commands and file changes (newest first). |
| `interrupt --thread ID --turn ID` | Stops one turn. |

Sends are never retried. A failed send may still have been accepted, so read `turns` before you try
again.
