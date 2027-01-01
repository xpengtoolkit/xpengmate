import csv
import io
import tempfile
import unittest
import zipfile
from pathlib import Path

from export_parser import parse_files, parse_zip


class OrderedExportTests(unittest.TestCase):
    def test_clock_fits_destination_calendar_at_integer_and_fractional_precision(self):
        from export_parser import _ticks, _seconds
        for value in ("-62135596801","253402300800","999999999999.01"):
            with self.subTest(value=value),self.assertRaisesRegex(ValueError,"UTC calendar"):
                _ticks(value)
        for value in ("-62135596800","253402300799","0"):
            self.assertEqual(_seconds(_ticks(value)),int(value))

    def archive(self, path, times, speed="36"):
        with zipfile.ZipFile(path, "w") as archive:
            data = io.StringIO()
            writer = csv.writer(data)
            writer.writerow(("timer", "vin", "esp_vehspd", "cdcu_totalodometer"))
            for t in times:
                writer.writerow((t, "SYNTHETIC", speed, 105))
            archive.writestr("driving_operation_di.csv", data.getvalue())
            archive.writestr("driving_power_energy_di.csv",
                "timer,vin,bms_battvolt,bms_battcurr\n" +
                "".join(f"{t},SYNTHETIC,400,10\n" for t in times))

    def test_shuffled_overlapping_archives_equal_unique_timeline(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = [str(Path(tmp) / (n + ".zip")) for n in "ab"]
            times = [f"1700000{i:03}.100" for i in range(76)]
            self.archive(a, times[40::-1] + [times[0]])
            self.archive(b, times[75:33:-1])
            for paths in ([a, b], [b, a], [b, a, a]):
                data = parse_files(paths)
                self.assertEqual(len(data.drives), 1)
                drive = data.drives[0]
                self.assertEqual(drive.start, 1700000000.1)
                self.assertEqual(drive.duration_seconds, 75)
                self.assertEqual(drive.distance_km, 0.75)
                self.assertEqual(drive.energy_kwh, 0.08)

    def test_duplicate_and_subsecond_timers_are_distinct(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "a.zip")
            self.archive(path, ["1700000001.9", "1700000001.10", "1700000001.100"])
            data = parse_zip(path)
            self.assertEqual((data.samples, data.timer_start, data.timer_end),
                             (2, 1700000001.1, 1700000001.9))

    def test_order_cannot_choose_conflicting_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = [str(Path(tmp) / (n + ".zip")) for n in "ab"]
            self.archive(a, ["1000.10"])
            self.archive(b, ["1000.1"], speed="37")
            for paths in ([a, b], [b, a]):
                reports = []
                result = parse_files(paths, report_conflict=reports.append)
                self.assertEqual(result.conflicts, {"speed": 1})
                self.assertEqual(reports[0]["field"], "speed")
                self.assertEqual(len(reports[0]["observations"]), 2)
                self.assertEqual([r[-1] for r in reports[0]["observations"]], [36, 37])

    def test_conflicting_current_marks_drive_partial_without_losing_distance(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = [str(Path(tmp) / (n + ".zip")) for n in "ab"]
            self.archive(a, [str(1000+t) for t in range(76)])
            with zipfile.ZipFile(b, "w") as z:
                z.writestr("driving_power_energy_di.csv","timer,vin,bms_battcurr\n1020,SYNTHETIC,15\n")
            data = parse_files([b, a])
            self.assertEqual((len(data.drives), data.drives[0].distance_km), (1,.75))
            self.assertEqual(data.drives[0].conflicts, {"amp":1})
            self.assertEqual(data.drives[0].energy_seconds, 74)

    def test_blank_nonfinite_unrepresentable_clocks_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            for timer in ("", "NaN", "1700000000.0000001", "1e40000"):
                p = str(Path(tmp) / "a.zip")
                self.archive(p, [timer])
                with self.subTest(timer=timer), self.assertRaises(ValueError):
                    parse_files([p])
