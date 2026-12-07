"""Rotation, dead boards and the rate ceiling for registry-scale board scanning."""
import json
import tempfile
import time
import unittest
from pathlib import Path

from jobFilter import board_registry as reg

ROOT = Path(__file__).resolve().parent.parent


class RegistryFileTests(unittest.TestCase):
    def test_the_vendored_registries_load(self):
        """The files tools/import_boards.py produced are what the config points at."""
        gh = reg.load_registry("setup/boards/greenhouse-us.ndjson")
        ashby = reg.load_registry("setup/boards/ashby.ndjson")
        self.assertGreater(len(gh), 5000)
        self.assertGreater(len(ashby), 3000)
        self.assertTrue(all(r["slug"] and r["name"] for r in gh[:50]))

    def test_a_missing_registry_is_not_an_error(self):
        self.assertEqual(reg.load_registry("setup/boards/nope.ndjson"), [])


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "boards.ndjson"
        self.path.write_text("".join(json.dumps({"board": f"b{i}", "name": f"B {i}"}) + "\n" for i in range(10)))
        self.state = reg.RotationState(Path(self.tmp.name) / "rotation.json")
        self.cfg = {"boards": [], "registry": str(self.path), "registry_per_scan": 4}

    def tearDown(self):
        self.tmp.cleanup()

    def slugs(self, plan):
        return [p["entry"] if isinstance(p["entry"], str) else p["entry"]["slug"] for p in plan]

    def test_consecutive_runs_cover_different_boards(self):
        first = self.slugs(reg.plan(self.cfg, "gh", self.state))
        second = self.slugs(reg.plan(self.cfg, "gh", self.state))
        third = self.slugs(reg.plan(self.cfg, "gh", self.state))
        self.assertEqual(first, ["b0", "b1", "b2", "b3"])
        self.assertEqual(second, ["b4", "b5", "b6", "b7"])
        self.assertEqual(third[:2], ["b8", "b9"])
        self.assertEqual(third[2:], ["b0", "b1"], "the cursor wraps to the start")

    def test_zero_means_the_whole_registry_every_run(self):
        self.cfg["registry_per_scan"] = 0
        self.assertEqual(len(reg.plan(self.cfg, "gh", self.state)), 10)
        self.assertEqual(len(reg.plan(self.cfg, "gh", self.state)), 10)

    def test_pinned_boards_come_first_and_are_never_rotated_out(self):
        self.cfg["boards"] = [{"name": "Anthropic", "slug": "anthropic"}, {"name": "Off", "slug": "b0", "enabled": False}]
        plan = reg.plan(self.cfg, "gh", self.state)
        self.assertTrue(plan[0]["pinned"])
        self.assertEqual(plan[0]["entry"]["slug"], "anthropic")
        self.assertNotIn("b0", self.slugs(plan)[1:], "a disabled pin is not scanned")

    def test_a_pinned_board_is_not_also_fetched_from_the_registry(self):
        self.cfg["boards"] = ["b1"]
        slugs = self.slugs(reg.plan(self.cfg, "gh", self.state))
        self.assertEqual(slugs.count("b1"), 1)

    def test_a_board_that_keeps_failing_drops_out(self):
        for _ in range(reg.DEAD_AFTER):
            self.state.record("gh", "b2", ok=False)
        self.assertNotIn("b2", self.slugs(reg.plan(self.cfg, "gh", self.state)))

    def test_a_board_that_recovers_comes_back(self):
        for _ in range(reg.DEAD_AFTER):
            self.state.record("gh", "b2", ok=False)
        self.state.record("gh", "b2", ok=True)
        self.assertFalse(self.state.is_dead("gh", "b2"))

    def test_state_survives_a_restart(self):
        reg.plan(self.cfg, "gh", self.state)
        self.state.record("gh", "b9", ok=False)
        self.state.save()
        reloaded = reg.RotationState(self.state.path)
        self.assertEqual(reloaded.cursor("gh"), 4)
        self.assertEqual(reloaded.data["gh"]["failures"]["b9"], 1)


class FetchAllTests(unittest.TestCase):
    def test_results_keep_the_input_order(self):
        out = reg.fetch_all([{"entry": i} for i in range(20)], lambda e: e["entry"] * 2,
                            concurrency=5, rate_per_second=0)
        self.assertEqual(out, [i * 2 for i in range(20)])

    def test_the_rate_ceiling_is_shared_across_threads(self):
        """Eight workers must not turn a 10/s ceiling into 80 requests a second."""
        started = time.monotonic()
        reg.fetch_all([{"entry": i} for i in range(12)], lambda e: None,
                      concurrency=8, rate_per_second=40)
        self.assertGreaterEqual(time.monotonic() - started, 11 / 40)


if __name__ == "__main__":
    unittest.main()
