import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import memory
from ingest import turns


class MemoryTests(unittest.TestCase):
    def test_scopes_and_write(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(memory, "VAULT", Path(tmp) / "markdown"),
            patch.object(memory, "STATE", Path(tmp) / "state"),
        ):
            a = memory.write(
                "personal", "codex", "Private household", "calendar interest"
            )
            b = memory.write("30plus1", "antigravity", "Shorts", "calendar experiment")
            self.assertEqual(
                [x["path"] for x in memory.search("calendar", "30plus1")],
                [str(b.relative_to(memory.VAULT))],
            )
            self.assertEqual(len(memory.search("calendar", "all")), 2)
            self.assertEqual(a.stat().st_mode & 0o777, 0o600)

    def test_public_only(self):
        import json

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "t.jsonl"
            data = [
                dict(
                    type="response_item",
                    payload=dict(
                        type="message",
                        role="assistant",
                        channel=c,
                        content=[dict(type="output_text", text=t)],
                    ),
                )
                for c, t in [("analysis", "private chain"), ("final", "public answer")]
            ]
            p.write_text("\n".join(map(json.dumps, data)))
            self.assertEqual(turns(p, "codex")[1], ["assistant: public answer"])

    def test_path_and_redaction(self):
        with self.assertRaises(ValueError):
            memory.write("../bad", "codex", "x", "x")
        self.assertNotIn("abcsecret", memory.redact("token=abcsecret"))


if __name__ == "__main__":
    unittest.main()
