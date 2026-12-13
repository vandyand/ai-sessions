# Compact peer messages in OpenCode

`peer-message.patch` applies to OpenCode `v2.5.1`, commit
`d98c6c183c72d0f9aa66108721b2a27c04936df2`.

The terminal view shows the sender and the first nonblank line of a peer
message when its envelope matches the native OpenCode message ID. Select the
preview to expand or collapse it. Find
opens the full text while a search is active. The stored message, model input,
and native message actions use the original envelope.

From a clean upstream checkout on a filesystem that supports workspace links,
use the Bun and Node versions pinned by upstream and run the following in
PowerShell. The build includes the native web interface.

```powershell
git apply --check PATH/peer-message.patch
git apply PATH/peer-message.patch
bun install --frozen-lockfile
Push-Location packages/tui
bun test test/routes/session/peer-message.test.ts
Pop-Location
$env:OPENCODE_VERSION = '2.5.1'
bun run packages/cli/script/build.ts --single --skip-install
```
