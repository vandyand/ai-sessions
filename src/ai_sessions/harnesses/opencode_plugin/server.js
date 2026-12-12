import { execFile } from "node:child_process"

function brief(python, sessionID) {
  return new Promise((resolve) => {
    const child = execFile(
      python,
      ["-m", "ai_sessions.supervisor.hook", "user-prompt-submit"],
      { encoding: "utf8", timeout: 7000, maxBuffer: 262144, windowsHide: true },
      (error, stdout) => {
        if (error || !stdout.trim()) return resolve("")
        try {
          resolve(JSON.parse(stdout).hookSpecificOutput?.additionalContext ?? "")
        } catch {
          resolve("")
        }
      },
    )
    child.stdin.on("error", () => {})
    child.stdin.end(JSON.stringify({ session_id: sessionID }))
  })
}

export default {
  id: "ai-sessions-supervisor",
  async setup(ctx) {
    const sessionID = process.env.AI_SESSIONS_OPENCODE_SUPERVISOR_SESSION
    const python = process.env.AI_SESSIONS_OPENCODE_PYTHON
    const teamSession = process.env.AI_SESSIONS_OPENCODE_TEAM_SESSION
    const teamRule = process.env.AI_SESSIONS_OPENCODE_TEAM_RULE
    const supervisor = sessionID && python
    if (!supervisor && !teamSession) return
    let context = ""
    const promptHook = supervisor
      ? await ctx.session.hook("prompt", async (event) => {
          if (event.sessionID === sessionID) context = await brief(python, sessionID)
        })
      : undefined
    const contextHook = await ctx.session.hook("context", (event) => {
      if (event.sessionID === teamSession && teamRule) {
        event.system.push({ type: "text", text: teamRule })
      }
      if (event.sessionID === sessionID && context) {
        event.system.push({ type: "text", text: context })
      }
    })
    return async () => {
      await promptHook?.dispose()
      await contextHook.dispose()
    }
  },
}
