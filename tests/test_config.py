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


def github_workers(value=None):
    return loaded(MAX_WORKERS_GITHUB=value).github_workers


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

    def test_the_pools_are_sized_independently(self):
        # The two LAVA pools do different work against different endpoints, and
        # GitHub is a third limit entirely. One env var must not move the rest.
        settings = loaded(MAX_WORKERS_LAVA="24")
        self.assertEqual(settings.lava_workers, 24)
        self.assertEqual(settings.lava_log_workers, config.DEFAULT_LAVA_LOG_WORKERS)
        self.assertEqual(settings.github_workers, config.DEFAULT_GITHUB_WORKERS)

        settings = loaded(MAX_WORKERS_LAVA_LOGS="3")
        self.assertEqual(settings.lava_log_workers, 3)
        self.assertEqual(settings.lava_workers, config.DEFAULT_LAVA_WORKERS)

        settings = loaded(MAX_WORKERS_GITHUB="5")
        self.assertEqual(settings.github_workers, 5)
        self.assertEqual(settings.lava_workers, config.DEFAULT_LAVA_WORKERS)
        self.assertEqual(settings.lava_log_workers, config.DEFAULT_LAVA_LOG_WORKERS)

    def test_the_github_pool_has_its_own_lower_ceiling(self):
        # GitHub's secondary rate limits punish high concurrency, so this pool
        # must not inherit the much larger LAVA ceiling.
        self.assertLess(config.GITHUB_WORKER_CEILING, config.LAVA_WORKER_CEILING)
        self.assertEqual(github_workers("500"), config.GITHUB_WORKER_CEILING)
        self.assertEqual(github_workers("0"), 1)
        for value in (None, "", "   "):
            with self.subTest(value=value):
                self.assertEqual(github_workers(value), config.DEFAULT_GITHUB_WORKERS)

    def test_the_defaults_sit_inside_their_ceilings(self):
        self.assertLessEqual(config.DEFAULT_LAVA_WORKERS, config.LAVA_WORKER_CEILING)
        self.assertLessEqual(config.DEFAULT_LAVA_LOG_WORKERS, config.LAVA_WORKER_CEILING)
        self.assertGreaterEqual(config.DEFAULT_LAVA_LOG_WORKERS, 1)
        self.assertLessEqual(config.DEFAULT_GITHUB_WORKERS, config.GITHUB_WORKER_CEILING)
        self.assertGreaterEqual(config.DEFAULT_GITHUB_WORKERS, 1)


if __name__ == "__main__":
    unittest.main()
