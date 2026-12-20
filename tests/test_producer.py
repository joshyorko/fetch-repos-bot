import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fetchbot import config, seed


class ProducerInputs(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {"FRB_RUN_ID": "test", "FRB_STATE_DIR": temp.name}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.cfg = config.apply_role_env("producer")

    def test_existing_input_wins_even_with_force_and_unreadable_file(self):
        os.environ["FRB_ORG"] = "original"
        adapter, inputs = seed.prepare(self.cfg)
        self.assertEqual(inputs, [{"org": "original"}])
        seed.publish(self.cfg, adapter, inputs)
        os.environ.update(FRB_SEED_FORCE="1", FRB_INPUT_FILE="does-not-exist.json")
        _, inputs = seed.prepare(self.cfg)
        self.assertEqual(inputs, [])
        self.assertEqual(adapter.get_queue_stats(self.cfg.seed_queue)["total"], 1)

    def test_file_precedes_org_and_supports_multiple_payloads(self):
        path = Path(self.cfg.run_dir) / "inputs.json"
        payloads = [{"org": "one", "repos": []}, {"org": "two", "repos": []}]
        path.write_text(json.dumps([{"payload": p} for p in payloads]))
        os.environ.update(FRB_INPUT_FILE=str(path), FRB_ORG="unused")
        adapter, inputs = seed.prepare(self.cfg)
        self.assertEqual(inputs, payloads)
        seed.publish(self.cfg, adapter, inputs)
        self.assertEqual(adapter.get_queue_stats(self.cfg.seed_queue)["pending"], 2)

    def test_no_input_is_distinct_from_empty_repo_list(self):
        with self.assertRaisesRegex(config.ConfigError, "FRB_ORG"):
            seed.prepare(self.cfg)
        os.environ["ORG_NAME"] = "fallback"
        self.assertEqual(seed.prepare(self.cfg)[1], [{"org": "fallback"}])
