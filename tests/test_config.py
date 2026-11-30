import os
import unittest
from pathlib import Path
from unittest.mock import patch

from qli_data_fetcher import config
from qli_data_fetcher.config import Settings


def loaded(**env):
    base = {"GITHUB_AUTH_MODE": "gh"}
    base.update({key: value for key, value in env.items() if value is not None})
    with patch.dict(os.environ, base, clear=True):
        return Settings.load(Path("missing-test-env"))


def workers(value=None):
    return loaded(MAX_WORKERS_LAVA=value).lava_workers


def log_workers(value=None):
    return loaded(MAX_WORKERS_LAVA_LOGS=value).lava_log_workers


class SettingsTests(unittest.TestCase):
    def test_an_explicit_worker_count_is_honoured(self):
        self.assertEqual(workers("32"), 32)
        self.assertEqual(workers("1"), 1)
        self.assertEqual(log_workers("4"), 4)

    def test_the_worker_count_is_clamped_to_the_ceiling_and_to_one(self):
        for value, expected in (("500", config.LAVA_WORKER_CEILING),
                                ("0", 1),
                                ("-4", 1)):
            with self.subTest(value=value):
                self.assertEqual(workers(value), expected)
                self.assertEqual(log_workers(value), expected)

    def test_an_unset_or_blank_count_falls_back_to_the_measured_default(self):
        for value in (None, "", "   "):
            with self.subTest(value=value):
                self.assertEqual(workers(value), config.DEFAULT_LAVA_WORKERS)
                self.assertEqual(log_workers(value), config.DEFAULT_LAVA_LOG_WORKERS)

    def test_the_two_pools_are_sized_independently(self):
        # Metadata is latency-bound and scales past 8; log download is
        # bandwidth-bound and gets slower past 8. One env var must not move both.
        settings = loaded(MAX_WORKERS_LAVA="24")
        self.assertEqual(settings.lava_workers, 24)
        self.assertEqual(settings.lava_log_workers, config.DEFAULT_LAVA_LOG_WORKERS)

        settings = loaded(MAX_WORKERS_LAVA_LOGS="3")
        self.assertEqual(settings.lava_log_workers, 3)
        self.assertEqual(settings.lava_workers, config.DEFAULT_LAVA_WORKERS)

    def test_the_defaults_sit_inside_the_ceiling(self):
        self.assertLessEqual(config.DEFAULT_LAVA_WORKERS, config.LAVA_WORKER_CEILING)
        self.assertLessEqual(config.DEFAULT_LAVA_LOG_WORKERS, config.LAVA_WORKER_CEILING)
        self.assertGreaterEqual(config.DEFAULT_LAVA_LOG_WORKERS, 1)


if __name__ == "__main__":
    unittest.main()
