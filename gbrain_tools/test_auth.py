import json
import tempfile
import unittest
import time
from pathlib import Path
from unittest.mock import patch, MagicMock
import x_oauth


class AuthTests(unittest.TestCase):
    def test_missing_connection(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(x_oauth, "CONFIG", Path(folder) / "missing"),
        ):
            with self.assertRaises(RuntimeError):
                x_oauth.session()

    def test_expiry_refresh(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = root / "client.json"
            token = root / "token.json"
            config.write_text(json.dumps({"client_id": "fixture"}))
            token.write_text(
                json.dumps(
                    {
                        "access_token": "old_fixture",
                        "refresh_token": "refresh_fixture",
                        "expires_at": time.time() - 10,
                    }
                )
            )
            fake = MagicMock()
            fake.token = {
                "access_token": "new_fixture",
                "refresh_token": "rotated_fixture",
                "expires_at": time.time() + 7200,
            }
            with (
                patch.object(x_oauth, "CONFIG", config),
                patch.object(x_oauth, "TOKEN", token),
                patch.object(x_oauth, "OAuth2Session", return_value=fake),
            ):
                self.assertIs(x_oauth.session(), fake)
                fake.refresh_token.assert_called_once()
                self.assertEqual(
                    json.loads(token.read_text())["refresh_token"], "rotated_fixture"
                )
                self.assertEqual(token.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
