import { execFile } from "node:child_process"

export default {
  id: "ai-sessions-loop",
  setup(context) {
    const sessionID = process.env.OPENCODE_SESSION_ID
    const python = process.env.AI_SESSIONS_OPENCODE_PYTHON
    if (!sessionID || !python) return

    const run = (input) => {
      const route = context.ui.router.current()
      if (route.type !== "session" || route.sessionID !== sessionID) {
        context.ui.toast.show({ message: "Open the managed session before running /loop.", variant: "warning" })
        return
      }
      const text = typeof input === "string" ? input.trim() : ""
      let args = ["status"]
      if (text === "stop") args = ["stop"]
      else if (text && text !== "status") {
        const match = /^([1-9][0-9]*[smhd])\s+([\s\S]+)$/.exec(text)
        if (!match) {
          context.ui.toast.show({ message: "Use /loop 5m PROMPT, /loop status, or /loop stop.", variant: "info" })
          return
        }
        args = ["start", match[1], "--message=" + match[2]]
      }
      execFile(python, ["-m", "ai_sessions", "loop", ...args, "--session", sessionID],
        { encoding: "utf8", windowsHide: true, timeout: 15000 }, (error, stdout, stderr) => {
          context.ui.toast.show({
            message: error ? stderr.trim() || "Loop command could not reach this session." : stdout.trim(),
            variant: error ? "error" : "success",
          })
        },
      )
    }

    context.keymap.layer(() => ({
      mode: "global",
      commands: [{
        id: "ai-sessions.loop",
        title: "Repeat a prompt",
        palette: true,
        slash: { name: "loop", arguments: true },
        run,
      }],
    }))
  },
}
