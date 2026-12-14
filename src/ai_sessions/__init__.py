"""Browse, bridge, and resume Codex CLI, Claude Code, OpenCode, and Grok sessions."""

__version__ = "3.64.24"

from .diagnostics import trace_context, trace_event

trace_context(__file__)
trace_event("start package.import")

# The built-in harnesses install themselves when the registry is first used.
