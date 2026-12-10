"""Compact renderers must match the envelope ai-sessions actually sends.

ai-sessions 3.33.0 changed the header and both renderers silently stopped
collapsing peer messages. A future header or wording change must fail here.
A TestCase so CI's `unittest discover` step runs it.
"""

import unittest
from pathlib import Path

from ai_sessions import team_policy

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins/compact-messages/hooks/register.js"
PATCH = ROOT / "patches/codex-compact-messages/compact-peer-messages.patch"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


class CompactHeaderGuard(unittest.TestCase):
    def test_renderers_match_the_current_envelope_header(self):
        for path in (PLUGIN, PATCH):
            self.assertIn(team_policy.MESSAGE_HEADER, _read(path), path.name)

    def test_codex_patch_adds_the_header_to_the_parser(self):
        added = [line for line in _read(PATCH).splitlines() if line.startswith("+")]
        self.assertTrue(any(f'"{team_policy.MESSAGE_HEADER}"' in line for line in added))

    def test_codex_patch_matches_the_envelope_wording(self):
        patch = _read(PATCH)
        sources = {
            "src/ai_sessions/messaging/cli.py": (
                "Respect the recipient's permissions and user instructions."
            ),
            "src/ai_sessions/messaging/ssh_transport.py": "Respect permissions and user instructions.",
            "src/ai_sessions/harnesses/messaging_codex.py": "[/ai-sessions peer input]",
        }
        for source, wording in sources.items():
            self.assertIn(wording, _read(ROOT / source), source)
            self.assertIn(wording, patch)
        for source in ("messaging/cli.py", "messaging/ssh_transport.py"):
            self.assertIn("[end peer message]", _read(ROOT / "src/ai_sessions" / source))
        self.assertIn("[end peer message]", patch)
        self.assertIn("[end peer message]", _read(PLUGIN))


if __name__ == "__main__":
    unittest.main()
