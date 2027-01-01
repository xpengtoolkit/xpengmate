from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
import os
import unittest
from uuid import uuid4

import psycopg

from import_history import Store, validate_session_curves
from xpeng_api import build_curve

START = datetime(2025, 1, 1)

def session(curve, **kw):
    return dict({"started_at": START.isoformat(),
                 "ended_at": (START + timedelta(seconds=300)).isoformat(),
                 "curve": curve}, **kw)

class CurveShapeTest(unittest.TestCase):
    def test_legacy_arrays_must_align_and_have_finite_ordered_in_window_offsets(self):
        for curve in ({"t": [0, 9], "volt": [400]}, {"t": [0, 0]}, {"t": [2, 1]},
                      {"t": [-0.1]}, {"t": [float("nan")]}, {"t": [300.000001]},
                      {"t": [0], "amp": [float("inf")]}, {"t": [0], "input_kw": ["bad"]}):
            with self.subTest(curve=curve), self.assertRaises(ValueError):
                validate_session_curves([session(curve)])
        validate_session_curves([session({"t": [0, 300], "amp": [-0.0, None]})])

    def test_invalid_api_sample_is_not_silently_removed(self):
        for samples in ([{"t_seconds": 0}, {"t_seconds": None}], [{"t_seconds":1},{}],
                        [{"t_seconds": 1, "pack_amp_a": "NaN"}], ["invalid"]):
            with self.subTest(samples=samples), self.assertRaises(ValueError):
                build_curve({"samples": samples})
        self.assertEqual(build_curve({"samples": [{"t_seconds": 0, "pack_amp_a": -0.1}]})["amp"], [-0.1])

@unittest.skipUnless(os.getenv("XPENGMATE_TEST_DSN"), "disposable PostgreSQL required")
class ReportedTotalsTest(unittest.TestCase):
    def test_reported_totals_not_invented_from_decimated_curve(self):
        dsn = os.environ["XPENGMATE_TEST_DSN"]
        vin = "SYNTH-" + uuid4().hex[:9].upper()
        store = Store(dsn, vin, 80)
        self.addCleanup(store.close)
        with store.conn.cursor() as cur:
            cur.execute("SELECT current_database(),current_user,inet_server_addr(),current_setting('listen_addresses')")
            self.assertEqual(cur.fetchone(), ("xpengmate_campaign_test", "agent", None, ""))
        store.prepare()
        for n, (pack, wall) in enumerate(((0.8, 1.0), (None, 1.0), (0, 0))):
            t0 = START + timedelta(days=n)
            # Nominal 12 kW at the port for 300s, independent reported pack=0.8. A missing
            # pack/port observation and a reversed current cannot be filled by integration.
            curve = {"t": list(range(301)), "input_kw": [12]*301, "soc": [30]*301,
                     "volt": [400]*301, "amp": [-24]*301}
            curve["volt"][80] = None
            curve["input_kw"][150] = None
            curve["amp"][275] = 4
            curve["amp"][276] = None
            rec = session(curve, started_at=t0.isoformat(), ended_at=(t0+timedelta(seconds=300)).isoformat(),
                          energy_dc_kwh=pack, energy_input_kwh=wall)
            before = deepcopy(rec["curve"])
            validate_session_curves([rec])
            created = store.insert_charging_processes([rec], [], [])
            self.assertEqual(store.insert_charge_samples(created), 0)
            self.assertEqual(rec["curve"], before)
            pk = created[0][1]
            with psycopg.connect(dsn) as reader:
                self.assertEqual(reader.execute("SELECT charge_energy_added,charge_energy_used FROM charging_processes WHERE id=%s", (pk,)).fetchone(),
                                 tuple(Decimal(str(x)) if x is not None else None for x in (pack,wall)))
                self.assertEqual(reader.execute("SELECT count(*) FROM charges WHERE charging_process_id=%s", (pk,)).fetchone()[0], 0)
                raw = reader.execute("SELECT source,samples FROM xpengmate_evconduit_curve WHERE charging_process_id=%s", (pk,)).fetchone()
                self.assertEqual(raw, ("supabase", before))
            self.assertEqual(store.insert_charge_samples(created), 0)
            rec["curve"]["amp"][0] = 99
            with self.assertRaisesRegex(ValueError, "conflicting"):
                store.insert_charge_samples(created)
            store.conn.rollback()
            rec["curve"] = before
            with self.assertRaisesRegex(ValueError, "conflicting"):
                store.insert_charge_samples(created, source="api")
            store.conn.rollback()
            with self.assertRaisesRegex(ValueError, "not an owned"):
                store.insert_charge_samples([(rec, -1)])
            store.conn.rollback()
            with psycopg.connect(dsn) as reader:
                self.assertEqual(reader.execute("SELECT samples FROM xpengmate_evconduit_curve WHERE charging_process_id=%s", (pk,)).fetchone()[0], before)

class IdentityTest(unittest.TestCase):
    def test_sources_must_match_id_vehicle_and_session_clocks(self):
        from api_import import attach_curves
        s=session(None, id=2, vin="TEST")
        raw={"id":2,"vin":"TEST","samples":[{"t_seconds":0,"power_kw":12}]}
        for bad in [dict(raw, id=3), dict(raw, vin="OTHER"), dict(raw, ended_at=START.isoformat())]:
            with self.assertRaises(ValueError):
                attach_curves([s], [bad])
        attach_curves([s], [raw, raw])
        with self.assertRaisesRegex(ValueError, "conflicting"):
            attach_curves([s], [dict(raw, samples=[{"t_seconds":0,"power_kw":0}])])

@unittest.skipUnless(os.getenv("XPENGMATE_TEST_DSN"), "disposable PostgreSQL required")
class RawCurveAtomicityTest(unittest.TestCase):
    def test_raw_storage_error_rolls_back_new_session_and_source_link(self):
        store = Store(os.environ["XPENGMATE_TEST_DSN"], "SYNTH-"+uuid4().hex[:8], 80)
        self.addCleanup(store.close)
        self.assertEqual(store.conn.execute("SELECT current_database(),current_user,inet_server_addr(),current_setting('listen_addresses')").fetchone(),
                         ("xpengmate_campaign_test", "agent", None, ""))
        store.prepare()
        row = session({"t": [0, 300], "input_kw": [12, None], "amp": [None, -8]})
        with self.assertRaisesRegex(ValueError, "unknown charge curve source"):
            store.insert_charging_processes([row], [], [], curve_source="unknown")
        store.conn.rollback()
        with psycopg.connect(os.environ["XPENGMATE_TEST_DSN"]) as reader:
            self.assertEqual(reader.execute("SELECT count(*) FROM charging_processes WHERE car_id=%s",(store.car_id,)).fetchone()[0], 0)
            self.assertEqual(reader.execute("SELECT count(*) FROM xpengmate_import WHERE source_key LIKE %s",(store.vin+":%",)).fetchone()[0], 0)
