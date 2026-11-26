import os
import unittest
from pathlib import Path
from unittest.mock import patch

from qli_data_fetcher.config import Settings


class SettingsTests(unittest.TestCase):
    def test_lava_worker_count_is_clamped_between_one_and_eight(self):
        with patch.dict(os.environ, {"MAX_WORKERS_LAVA": "32", "GITHUB_AUTH_MODE": "gh"}, clear=True):
            self.assertEqual(Settings.load(Path("missing-test-env")).lava_workers, 8)

        with patch.dict(os.environ, {"MAX_WORKERS_LAVA": "0", "GITHUB_AUTH_MODE": "gh"}, clear=True):
            self.assertEqual(Settings.load(Path("missing-test-env")).lava_workers, 1)


if __name__ == "__main__":
    unittest.main()
