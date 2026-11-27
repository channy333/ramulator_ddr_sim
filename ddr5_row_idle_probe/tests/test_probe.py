"""Hand-calculated trace checks; no Ramulator/gem5 installation required."""
import contextlib
import csv
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

SPEC = importlib.util.spec_from_file_location("row_idle_analyze", Path(__file__).resolve().parents[1] / "analyze.py")
probe_module = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = probe_module
SPEC.loader.exec_module(probe_module)

HEADER = "clock,command,Channel,Rank,BankGroup,Bank,Row,Column,type,source\n"
TIMING = {"tCK_ps": 416, "nRAS": 77, "nRCD": 34, "nRTP": 18, "nCWL": 32,
          "nBL": 8, "nWR": 72, "nRP": 34, "nRFC": 708, "nRFCsb": 312}
DELAYS = {key: int(key in {"ACT", "RD", "WR", "RDA", "WRA"}) for key in probe_module.COMMANDS}


def command(t, name, bg=0, ba=0, row=7, column=0, req_type=None):
    """t is internal start, not CSV issue clock: fixture inversion is independent."""
    if name in {"PREab", "REFab"}:
        bg, ba, row, column = -1, -1, -1, -1
    if name in {"PREsb", "REFsb"}:
        bg, row, column = -1, -1, -1
    if req_type is None:
        req_type = -1 if name in {"PREab", "PREsb", "REFab", "REFsb"} else 0
    clock = t + 1 - DELAYS[name]
    return f"{clock},{name},0,0,{bg},{ba},{row},{column},{req_type},0\n"


class TraceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="row_idle_test_")
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def fixture(self, commands, mode="allbank", begin=0, end=1000, directory=None):
        directory = directory or self.root / "input"
        directory.mkdir(parents=True)
        meta = {"schema_version": 1, "trace_scope": "startup_to_workend", "completed": True,
                "clock_origin": 1, "first_memory_tick_ps": 0, "gem5_tick_ps": 1,
                "org": {"rank": 1, "bankgroup": 8, "bank": 4, "row": 65536, "column": 1024},
                "timing": TIMING, "command_delays": DELAYS, "refresh": mode, "cpu": "test"}
        (directory / "energy_run.json").write_text(json.dumps(meta))
        (directory / "roi.json").write_text(json.dumps({"begin_tick": begin * 416, "end_tick": end * 416}))
        (directory / "commands.csv.ch0").write_text(HEADER + "".join(commands))
        return directory

    def analyze(self, commands, **kwargs):
        directory = self.fixture(commands, **kwargs)
        return probe_module.run(directory, self.root / "output")[0]

    def events(self):
        with (self.root / "output" / "row_intervals.csv").open() as handle:
            return list(csv.DictReader(handle))

    def test_last_access_not_first_access(self):
        report = self.analyze([command(1, "ACT"), command(35, "RD"), command(100, "RD"),
                               command(200, "PREab"), command(234, "REFab")])
        self.assertEqual(report["refresh_tail"]["roi_tail"]["sum_cycles"], 100)
        self.assertEqual(report["refresh_tail"]["eligible_tail"]["sum_cycles"], 82)
        self.assertEqual(report["cohorts"]["refresh_ab"]["episodes"], 1)
        self.assertEqual(report["counts"]["refresh_target_bank_operations"], 32)
        self.assertEqual(self.events()[0]["last_access_cycle"], "100")

    def test_tRAS_dominates_first_read(self):
        report = self.analyze([command(1, "ACT"), command(35, "RD"), command(100, "PREab"), command(134, "REFab")])
        self.assertEqual(report["refresh_tail"]["roi_tail"]["sum_cycles"], 65)
        self.assertEqual(report["refresh_tail"]["eligible_tail"]["sum_cycles"], 22)

    def test_prior_write_guard_survives_later_read(self):
        report = self.analyze([command(1, "ACT"), command(40, "WR"), command(110, "RD"),
                               command(200, "PREab"), command(234, "REFab")])
        # WR@40 + WL32 + BL8 + WR72 = 152; RD@110 + RTP18 = 128.
        self.assertEqual(report["refresh_tail"]["roi_tail"]["sum_cycles"], 90)
        self.assertEqual(report["refresh_tail"]["eligible_tail"]["sum_cycles"], 48)

    def test_warmup_state_and_left_roi_clipping(self):
        report = self.analyze([command(1, "ACT"), command(35, "RD"), command(200, "PREab"), command(234, "REFab")], begin=150)
        self.assertEqual(report["counts"]["warmup_commands"], 2)
        self.assertEqual(report["refresh_tail"]["full_tail"]["sum_cycles"], 165)
        self.assertEqual(report["refresh_tail"]["roi_tail"]["sum_cycles"], 50)
        self.assertEqual(report["refresh_tail"]["eligible_tail"]["sum_cycles"], 50)
        self.assertEqual(report["observed_open_bank_cycles"], 50)
        self.assertEqual(report["cohorts"]["refresh_ab"]["left_clipped"], 1)

    def test_roi_boundaries_round_up(self):
        directory = self.fixture([command(1, "ACT"), command(35, "RD"), command(200, "PREab"), command(234, "REFab")])
        (directory / "roi.json").write_text(json.dumps({"begin_tick": 150 * 416 + 1, "end_tick": 300 * 416 + 1}))
        report = probe_module.run(directory, self.root / "output")[0]
        self.assertEqual((report["begin_cycle"], report["end_cycle"]), (151, 301))
        self.assertEqual(report["roi_boundary_rounding_ps"], {"begin": 415, "end": 415})
        self.assertEqual(report["refresh_tail"]["eligible_tail"]["sum_cycles"], 49)

    def test_refsb_targets_eight_banks(self):
        commands = [command(i * 10 + 1, "ACT", bg=i, ba=2) for i in range(8)]
        commands += [command(200 + i * 12, "RD", bg=i, ba=2) for i in range(8)]
        commands += [command(400, "PREsb", ba=2), command(434, "REFsb", ba=2)]
        report = self.analyze(commands, mode="refsb")
        self.assertEqual(report["cohorts"]["refresh_sb"]["episodes"], 8)
        self.assertEqual(report["counts"]["refresh_target_bank_operations"], 8)
        self.assertEqual({(row["bankgroup"], row["bank"]) for row in self.events()}, {(str(i), "2") for i in range(8)})
        expected = sum(400 - (200 + i * 12 + 18) for i in range(8))
        self.assertEqual(report["refresh_tail"]["eligible_tail"]["sum_cycles"], expected)

    def test_already_precharged_bank_not_refresh_closure(self):
        report = self.analyze([command(1, "ACT"), command(35, "RD"), command(200, "PREpb"),
                               command(216, "PREab"), command(250, "REFab")])
        self.assertEqual(report["cohorts"]["other_precharge"]["episodes"], 1)
        self.assertEqual(report["refresh_tail"]["roi_tail"]["samples"], 0)

    def test_redundant_samebank_pre_does_not_replace_cause(self):
        report = self.analyze([command(1, "ACT", ba=2), command(35, "RD", ba=2),
                               command(200, "PREsb", ba=2), command(210, "PREsb", ba=2),
                               command(234, "REFsb", ba=2)], mode="refsb")
        self.assertEqual(report["cohorts"]["refresh_sb"]["episodes"], 1)
        self.assertEqual(self.events()[0]["close_cycle"], "200")

    def test_non_cmd_scoped_pre_not_claimed_as_refresh(self):
        report = self.analyze([command(1, "ACT"), command(35, "RD"), command(200, "PREab", req_type=0), command(234, "REFab")])
        self.assertEqual(report["cohorts"]["other_precharge"]["episodes"], 1)
        self.assertEqual(report["refresh_tail"]["roi_tail"]["samples"], 0)

    def test_pre_without_following_ref_is_unmatched(self):
        report = self.analyze([command(1, "ACT"), command(35, "RD"), command(200, "PREab")])
        self.assertEqual(report["cohorts"]["unmatched_scoped_precharge"]["episodes"], 1)
        self.assertEqual(report["refresh_tail"]["roi_tail"]["samples"], 0)

    def test_reopen_before_ref_invalidates_attribution(self):
        report = self.analyze([command(1, "ACT"), command(35, "RD"), command(200, "PREab"),
                               command(234, "ACT", row=8), command(268, "RD", row=8),
                               command(400, "PREab"), command(434, "REFab")])
        self.assertEqual(report["cohorts"]["unmatched_scoped_precharge"]["episodes"], 1)
        self.assertEqual(report["cohorts"]["refresh_ab"]["episodes"], 1)

    def test_pre_at_end_is_not_roi_refresh_closure(self):
        report = self.analyze([command(1, "ACT"), command(35, "RD"), command(200, "PREab"), command(234, "REFab")], end=200)
        self.assertEqual(report["cohorts"]["roi_end_open"]["episodes"], 1)
        self.assertEqual(report["refresh_tail"]["roi_tail"]["samples"], 0)
        self.assertEqual(report["observed_open_bank_cycles"], 199)

    def test_ref_at_end_does_not_confirm_pending_pre(self):
        report = self.analyze([command(1, "ACT"), command(35, "RD"), command(200, "PREab"), command(234, "REFab")], end=234)
        self.assertEqual(report["cohorts"]["unmatched_scoped_precharge"]["episodes"], 1)

    def test_closed_in_warmup_not_counted(self):
        report = self.analyze([command(1, "ACT"), command(35, "RD"), command(200, "PREab"), command(234, "REFab")], begin=220)
        self.assertEqual(report["cohorts"]["refresh_ab"]["episodes"], 0)
        self.assertEqual(report["observed_open_bank_cycles"], 0)

    def test_no_access_episode_is_separate(self):
        report = self.analyze([command(1, "ACT"), command(100, "PREab"), command(134, "REFab")])
        self.assertEqual(report["cohorts"]["refresh_ab"]["without_rdwr"], 1)
        self.assertEqual(report["refresh_tail"]["roi_tail"]["samples"], 0)
        self.assertEqual(self.events()[0]["roi_tail_cycles"], "")

    def test_no_refresh_mode_is_not_missing_data(self):
        report = self.analyze([command(1, "ACT"), command(35, "RD")], mode="off")
        self.assertEqual(report["refresh_tail"]["roi_tail"]["samples"], 0)
        self.assertIsNone(report["refresh_tail"]["eligible_tail"]["mean_ns"])
        self.assertEqual(report["cohorts"]["roi_end_open"]["with_rdwr"], 1)

    def test_auto_precharge_not_refresh_attributed(self):
        report = self.analyze([command(1, "ACT"), command(35, "RDA"), command(200, "REFab")])
        self.assertEqual(report["cohorts"]["auto_precharge"]["episodes"], 1)
        self.assertEqual(self.events()[0]["close_cycle"], "78")
        self.assertEqual(report["observed_open_bank_cycles"], 77)
        self.assertEqual(report["refresh_tail"]["roi_tail"]["samples"], 0)

    def test_write_auto_precharge_respects_recovery(self):
        report = self.analyze([command(1, "ACT"), command(40, "WRA"), command(200, "REFab")])
        self.assertEqual(self.events()[0]["close_cycle"], "152")
        self.assertEqual(report["observed_open_bank_cycles"], 151)

    def test_timeout_is_since_last_access_then_timing_guard(self):
        directory = self.fixture([command(1, "ACT"), command(35, "RD"), command(100, "PREab"), command(134, "REFab")])
        report = probe_module.run(directory, self.root / "output", thresholds_ns=(0, 20, 50))[0]
        entries = report["timeout_screen"]
        self.assertEqual([row["timeout_cycles"] for row in entries], [0, 49, 121])
        self.assertEqual([row["opportunity_bank_cycles"] for row in entries], [22, 16, 0])

    def test_bank_time_normalization_is_not_elapsed_time(self):
        commands = [command(i * 10 + 1, "ACT", bg=i, ba=2) for i in range(8)]
        commands += [command(100 + i * 12, "RD", bg=i, ba=2) for i in range(8)]
        commands += [command(900, "PREsb", ba=2), command(934, "REFsb", ba=2)]
        report = self.analyze(commands, mode="refsb", end=1500)
        summed = sum(900 - (100 + 12 * i + 18) for i in range(8))
        self.assertGreater(summed, 1500)
        self.assertAlmostEqual(report["refresh_tail_average_equivalent_banks"], summed / 1500)
        self.assertAlmostEqual(report["refresh_tail_bank_capacity_percent"], 100 * summed / (32 * 1500))

    def test_exact_quantile_distribution(self):
        d = probe_module.Distribution()
        for value in [0, 1, 1, 3, 20]:
            d.add(value)
        r = d.report(416)
        self.assertEqual(r["p50_ns"], .416)
        self.assertEqual(r["p95_ns"], 8.32)
        self.assertEqual(r["sum_cycles"], 25)

    def test_failures_leave_no_partial_output(self):
        directory = self.fixture([command(35, "RD")])
        with self.assertRaisesRegex(ValueError, "without an available open row"):
            probe_module.run(directory, self.root / "output")
        self.assertFalse((self.root / "output").exists())

    def test_existing_results_not_overwritten(self):
        directory = self.fixture([])
        output = self.root / "output"
        output.mkdir()
        (output / "keep.txt").write_text("keep")
        with self.assertRaisesRegex(ValueError, "not empty"):
            probe_module.run(directory, output)
        self.assertEqual((output / "keep.txt").read_text(), "keep")

    def test_allow_empty_output_directory(self):
        directory = self.fixture([])
        output = self.root / "output"
        output.mkdir()
        probe_module.run(directory, output)
        self.assertTrue((output / "summary.txt").is_file())

    def test_output_no_events_option(self):
        directory = self.fixture([])
        probe_module.run(directory, self.root / "output", events=False)
        self.assertFalse((self.root / "output" / "row_intervals.csv").exists())
        self.assertTrue((self.root / "output" / "report.json").is_file())

    def test_group_comparison_and_recorded_modes(self):
        group = self.root / "group"
        for mode in ("allbank", "off", "refsb"):
            self.fixture([], mode=mode, directory=group / mode)
        probe_module.run(group, self.root / "output", group=True)
        with (self.root / "output" / "comparison.csv").open() as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual([row["refresh"] for row in rows], ["allbank", "off", "refsb"])
        self.assertTrue(all(row["mean_eligible_tail_ns"] == "" for row in rows))

    def test_group_missing_policy_is_atomic(self):
        group = self.root / "group"
        self.fixture([], directory=group / "allbank")
        with self.assertRaisesRegex(ValueError, "Missing"):
            probe_module.run(group, self.root / "output", group=True)
        self.assertFalse((self.root / "output").exists())

    def test_group_mode_mismatch_is_atomic(self):
        group = self.root / "group"
        for mode in ("allbank", "off", "refsb"):
            self.fixture([], mode="off", directory=group / mode)
        with self.assertRaisesRegex(ValueError, "disagrees"):
            probe_module.run(group, self.root / "output", group=True)
        self.assertFalse((self.root / "output").exists())

    def test_bad_commands_and_coordinates_are_rejected(self):
        cases = [
            ([command(1, "ACT"), command(35, "RD", row=8)], "row/column mismatch"),
            ([command(1, "ACT"), command(35, "RD"), command(50, "PREab")], "timing recovery"),
            ([command(1, "ACT"), command(35, "RD"), command(80, "REFab")], "still open"),
            ([command(1, "ACT"), command(35, "RD"), command(200, "PREpb"), command(210, "ACT")], "recovery"),
            ([command(50, "REFab"), command(60, "PREab")], "recovery"),
            ([command(1, "ACT"), command(1, "ACT")], "ACT on an open"),
            ([command(1, "ACT"), command(20, "RD")], "tRCD"),
            ([command(50, "REFsb")], "refresh mode"),
            ([command(1, "ACT", bg=8)], "BankGroup"),
            ([command(1, "ACT", ba=4)], "Bank address"),
            (["2,RFMab,0,0,-1,-1,-1,-1,-1,-1\n"], "Unsupported command"),
            ([command(100, "ACT"), command(80, "ACT", bg=1)], "not sorted"),
        ]
        for i, (commands, message) in enumerate(cases):
            with self.subTest(i=i):
                directory = self.fixture(commands, directory=self.root / f"input_{i}")
                with self.assertRaisesRegex(ValueError, message):
                    probe_module.run(directory, self.root / f"output_{i}")

    def test_bad_metadata_is_rejected(self):
        for i, (key, value, message) in enumerate([
            ("completed", False, "incomplete"), ("trace_scope", "roi_only", "full startup"),
            ("clock_origin", 0, "clock origin"), ("gem5_tick_ps", 1000, "tick unit"),
            ("command_delays", None, "delays"), ("refresh", "mixed", "fixed"),
        ]):
            with self.subTest(key=key):
                directory = self.fixture([], directory=self.root / f"input_{i}")
                path = directory / "energy_run.json"
                meta = json.loads(path.read_text())
                meta[key] = value
                path.write_text(json.dumps(meta))
                with self.assertRaisesRegex(ValueError, message):
                    probe_module.run(directory, self.root / f"output_{i}")

    def test_missing_delay_is_not_silently_zero(self):
        directory = self.fixture([command(1, "ACT")])
        path = directory / "energy_run.json"
        meta = json.loads(path.read_text())
        del meta["command_delays"]["ACT"]
        path.write_text(json.dumps(meta))
        with self.assertRaisesRegex(ValueError, "Missing metadata delay"):
            probe_module.run(directory, self.root / "output")

    def test_nonfinite_timeout_rejected(self):
        for value in ("nan", "inf", "-1", "", "1,nan"):
            with self.subTest(value=value), self.assertRaises(Exception):
                probe_module.threshold_argument(value)


if __name__ == "__main__":
    unittest.main()
