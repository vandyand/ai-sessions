import { execFile } from "node:child_process"
import { realpathSync } from "node:fs"
import path from "node:path"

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
    const directory = process.env.AI_SESSIONS_OPENCODE_SUPERVISOR_DIRECTORY
    const normalize = (resource) => {
      const normalized = path.normalize(resource)
      return process.platform === "win32" ? normalized.toLowerCase() : normalized
    }
    const directoryResource = directory && path.isAbsolute(directory)
      ? normalize(path.join(directory, "*"))
      : undefined
    const realDirectory = (folder) => {
      try {
        return realpathSync.native(folder)
      } catch {
        return undefined
      }
    }
    const matchesDirectory = (resource) => {
      if (normalize(resource) !== directoryResource) return false
      const approved = realDirectory(directory)
      return !!approved && approved === realDirectory(path.dirname(resource))
    }
    const permissionHook = supervisor && directoryResource && ctx.permission
      ? await ctx.permission.hook("evaluate", (event) => {
          if (
            event.sessionID === sessionID &&
            event.effect === "ask" &&
            event.action === "external_directory" &&
            event.resources.length > 0 &&
            event.resources.every(matchesDirectory)
          ) {
            event.effect = "allow"
          }
        })
      : undefined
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
      await permissionHook?.dispose()
      await promptHook?.dispose()
      await contextHook.dispose()
    }
  },
}
