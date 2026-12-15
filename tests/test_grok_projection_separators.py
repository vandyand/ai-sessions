import json
import tempfile
import unittest
from pathlib import Path

from ai_sessions.desk.grok_projection import projection_path, sync


def update(kind, text=""):
    body = {"sessionUpdate": kind}
    if text:
        body["content"] = {"type": "text", "text": text}
    return json.dumps({"method": "session/update", "params": {"update": body}}, ensure_ascii=False)


class ProjectionSeparatorTests(unittest.TestCase):
    def test_unicode_line_separators_inside_a_record_do_not_split_it(self):
        folder = Path(tempfile.mkdtemp())
        source = folder / "updates.jsonl"
        text = "cap\u2028profit\x85loss\u2029end"
        lines = [
            update("user_message_chunk", "go"),
            update("agent_message_chunk", text),
            update("turn_completed"),
        ]
        source.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.assertEqual(sync(source), 1)
        row = json.loads(projection_path(source).read_text(encoding="utf-8").split("\n")[0])
        self.assertEqual(row["assistant"], text)
        self.assertEqual(row["user"], "go")


if __name__ == "__main__":
    unittest.main()
