import tempfile
import unittest
import json
from pathlib import Path
from unittest.mock import Mock
from bookmarks import sync


class BookmarkTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.vault = self.root / "vault"
        self.client = Mock()
        self.writer = Mock()

    def page(self, ids, cursor=None):
        result = Mock()
        result.json.return_value = {
            "data": [
                dict(id=str(i), text="fixture", author_id="12", created_at="2009-01-01")
                for i in ids
            ],
            "meta": {"next_token": cursor} if cursor else {},
        }
        return result

    def call(self, limit=20):
        return sync(
            self.client,
            "12",
            vault=self.vault,
            state=self.state,
            writer=self.writer,
            limit=limit,
        )

    def test_no_duplicate_processing_or_pagination(self):
        self.state.mkdir()
        (self.state / "bookmarks.json").write_text(
            json.dumps(dict(user_id="12", seen=["10"], resume=None))
        )
        self.client.get.return_value = self.page([10], "older")
        result = self.call()
        self.assertEqual(result["new"], 0)
        self.assertEqual(result["returned"], 1)
        self.writer.assert_not_called()
        self.client.get.assert_called_once()

    def test_new_then_boundary(self):
        self.state.mkdir()
        (self.state / "bookmarks.json").write_text(
            json.dumps(dict(user_id="12", seen=["10"], resume=None))
        )
        self.client.get.side_effect = [
            self.page([30], "second"),
            self.page([20], "third"),
            self.page([10], "older"),
        ]
        result = self.call()
        self.assertEqual(result["new"], 2)
        self.assertEqual(self.writer.call_count, 2)
        self.assertEqual(self.client.get.call_count, 3)
        self.assertFalse(result["backlog"])

    def test_capped_run_resumes(self):
        self.client.get.side_effect = [
            self.page([30], "second"),
            self.page([20], "third"),
        ]
        result = self.call(limit=2)
        self.assertTrue(result["backlog"])
        self.assertEqual(result["returned"], 2)
        self.client.get.reset_mock()
        self.client.get.side_effect = [self.page([10])]
        result = self.call(limit=2)
        self.assertFalse(result["backlog"])
        self.assertEqual(
            self.client.get.call_args.kwargs["params"]["pagination_token"], "third"
        )

    def test_failure_leaves_items_retryable(self):
        response = self.page([30])
        response.raise_for_status.side_effect = RuntimeError("fixture")
        self.client.get.return_value = response
        with self.assertRaises(RuntimeError):
            self.call()
        self.assertFalse((self.state / "bookmarks.json").exists())
        self.writer.assert_not_called()

    def test_legacy_urls_are_recognized(self):
        folder = self.vault / "sources/x/2026/01"
        folder.mkdir(parents=True)
        (folder / "old.md").write_text(
            "---\nurl: https://x.com/someone/status/10\n---\nexisting"
        )
        self.client.get.return_value = self.page([10], "older")
        self.assertEqual(self.call()["new"], 0)


if __name__ == "__main__":
    unittest.main()
