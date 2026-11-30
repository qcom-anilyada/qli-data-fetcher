import unittest

import yaml

from qli_data_fetcher import parsing
from qli_data_fetcher.qtlogs import parse_entries

# A LAVA job log is a YAML sequence of mappings with these keys.
LOG = """
- {"dt": "2026-11-01T00:00:00", "lvl": "info", "msg": "<LAVA_SIGNAL_STARTRUN 1_smoke smoke>"}
- {"dt": "2026-11-01T00:00:01", "lvl": "target", "msg": "running smoke"}
- {"dt": "2026-11-01T00:00:02", "lvl": "error", "msg": "it broke: 'quoted'"}
- {"dt": "2026-11-01T00:00:03", "lvl": "info", "msg": "<LAVA_SIGNAL_ENDRUN 1_smoke smoke>"}
"""


class YamlLoaderTests(unittest.TestCase):
    def test_libyaml_is_used_when_the_installed_wheel_provides_it(self):
        # The pure-Python loader holds the GIL for seconds on a real multi-MB
        # log, which serialises the log-fetch pool. Fail loudly if it is back.
        if not hasattr(yaml, "CSafeLoader"):
            self.skipTest("installed PyYAML wheel has no libyaml extension")
        self.assertIs(parsing._YAML_LOADER, yaml.CSafeLoader)

    def test_yaml_load_agrees_with_safe_load(self):
        self.assertEqual(parsing.yaml_load(LOG), yaml.safe_load(LOG))

    def test_yaml_load_raises_yaml_error_on_invalid_input(self):
        with self.assertRaises(yaml.YAMLError):
            parsing.yaml_load("- [unclosed\n  bracket: yes")

    def test_parse_entries_still_reads_a_log_document(self):
        entries = parse_entries(LOG)
        self.assertEqual(len(entries), 4)
        self.assertEqual(entries[2]["msg"], "it broke: 'quoted'")

    def test_parse_entries_falls_back_line_by_line_for_a_broken_document(self):
        # One bad entry must not discard the whole log; the fallback path uses
        # the same loader, so this also covers it.
        text = '- {"lvl": "info", "msg": "good"}\n- {broken\n- {"lvl": "error", "msg": "also good"}\n'
        self.assertEqual([x["msg"] for x in parse_entries(text)], ["good", "also good"])


if __name__ == "__main__":
    unittest.main()
