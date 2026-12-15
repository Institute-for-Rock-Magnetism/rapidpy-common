"""Encoder-only contract tests. No sockets or GUI."""
from dataclasses import replace
import json
import math
import unittest

import sys
from pathlib import Path

# Source checkout: the shared backend and sibling modules sit next to this repository.
sys.path[:0] = [str(p) for p in Path(__file__).resolve().parents[2:3]]

from rapidpy_common.twin.companion_payload import MAX_TWIN_BYTES, MAX_UINT, encode_twin
from rapidpy_common.twin.model import (
    Alarm, AlarmCode, Axis, ChangerKind, Channel, FieldKind, FieldPhase, FieldReading, GeometryIssue,
    MotionPhase, Provenance, Severity, StationKind, ValueKind,
)
from rapidpy_common.twin.simulation import make_twin_view


def compact(value):
    return json.dumps(value, separators=(",", ":"), allow_nan=False).encode("utf-8")


class TwinCompanionPayloadTests(unittest.TestCase):
    def test_full_geometry_and_fixed_order_from_live_fixture(self):
        view = make_twin_view()
        message = encode_twin(view)
        self.assertEqual(set(message), {
            "schema", "epoch", "geometry_revision", "mode", "geometry", "axes", "fields",
            "alarms", "workflow", "changer", "vacuum",
        })
        self.assertEqual((message["schema"], message["epoch"], message["geometry_revision"], message["mode"]),
                         (1, 1, 1, "LIVE"))
        geometry = message["geometry"]
        self.assertEqual(geometry["travel_cm"], [-35., 0.])
        self.assertEqual(geometry["tray_layout"], "DEFAULT_10X10")
        self.assertEqual((geometry["changer_kind"], geometry["slot_min"], geometry["slot_max"], geometry["load_slot"]),
                         ("TRAY", 1, 100, 46))
        self.assertEqual([st["station"] for st in geometry["stations"]], [e.name for e in StationKind])
        self.assertEqual(geometry["stations"][0]["center_z_cm"], -5.)
        self.assertEqual([axis["axis"] for axis in message["axes"]], [e.name for e in Axis])
        self.assertEqual([axis["unit"] for axis in message["axes"]], ["CM", "DEG", "CM", "CM", "SLOT"])
        self.assertEqual(message["axes"][0], {
            "axis": "LIFT", "position": -20., "target": -30., "unit": "CM", "age_s": .25,
            "stale": False, "phase": "MOVING", "provenance": "LIVE", "kind": "OBSERVED",
        })
        self.assertEqual(message["axes"][1]["position"], 90.)
        self.assertEqual([field["field"] for field in message["fields"]], [e.name for e in FieldKind])
        self.assertEqual(message["fields"][0]["kind"], "MODELLED")
        self.assertEqual(message["fields"][0]["envelope_mT"], 5.)
        self.assertEqual(message["workflow"]["specimen_z_cm"], view.specimen_z_cm)
        self.assertEqual(message["workflow"]["step_index"], 1)
        self.assertEqual(message["changer"]["observed_slot"], 46)
        self.assertEqual(message["vacuum"]["pressure_mtorr"], 5.)
        self.assertEqual(json.loads(compact(message)), message)
        for excluded_key in (b"trace_mT", b"last_readback_raw", b"xy_cm", b"settings_sha256", b"moment_emu"):
            self.assertNotIn(excluded_key, compact(message))

    def test_null_and_stale_values_preserve_required_keys(self):
        empty = encode_twin(make_twin_view("no_data"))
        self.assertIsNone(empty["workflow"])
        self.assertIsNone(empty["changer"])
        self.assertIsNone(empty["vacuum"])
        for axis in empty["axes"]:
            self.assertEqual(axis["provenance"], "NO_DATA")
            self.assertEqual(axis["phase"], "UNKNOWN")
            self.assertFalse(axis["stale"])
            for key in ("position", "target", "age_s", "kind"):
                self.assertIsNone(axis[key])
        for field in empty["fields"]:
            self.assertEqual(field["provenance"], "NO_DATA")
            self.assertFalse(field["stale"])
            for key in ("requested_mT", "envelope_mT", "specimen_envelope_mT", "age_s", "kind",
                        "output_off_verified", "at_load"):
                self.assertIsNone(field[key])
        stale = encode_twin(make_twin_view("stale"))
        self.assertTrue(stale["axes"][0]["stale"])
        self.assertFalse(stale["axes"][1]["stale"])
        self.assertTrue(stale["fields"][0]["stale"])
        self.assertTrue(stale["vacuum"]["stale"])
        sim = encode_twin(make_twin_view("simulated"))
        self.assertEqual(sim["mode"], "SIMULATED")
        self.assertEqual(sim["fields"][0]["provenance"], "SIMULATED")

    def test_uncalibrated_geometry_and_tray_layout(self):
        view = make_twin_view("uncalibrated")
        message = encode_twin(view)
        self.assertEqual(message["geometry"]["calibration"], "UNCALIBRATED")
        self.assertIsNone(message["geometry"]["travel_cm"])
        self.assertIsNone(message["workflow"]["specimen_z_cm"])
        self.assertIsNone(message["axes"][0]["position"])
        self.assertEqual(message["axes"][0]["provenance"], "LIVE")
        geometry = view.snapshot.geometry
        issues = (GeometryIssue.LIFT_SCALE_UNKNOWN, GeometryIssue.PROFILE_INVALID, GeometryIssue.LIFT_SCALE_UNKNOWN)
        for kind, layout, bounds in ((ChangerKind.CHAIN, "CHAIN", (1, 30)),
                                     (ChangerKind.TRAY, "UNKNOWN", None),
                                     (ChangerKind.UNKNOWN, "UNKNOWN", None)):
            changer = replace(geometry.changer, kind=kind, slot_bounds=bounds, slots=(), default_tray_layout=False)
            updated = replace(view, snapshot=replace(view.snapshot, geometry=replace(geometry, changer=changer, issues=issues)))
            encoded = encode_twin(updated)["geometry"]
            self.assertEqual(encoded["tray_layout"], layout)
            self.assertEqual((encoded["slot_min"], encoded["slot_max"]), bounds or (None, None))
            self.assertEqual(encoded["issues"], ["LIFT_SCALE_UNKNOWN", "PROFILE_INVALID"])

    def test_request_and_proof_kind_normalized_numbers_and_strings(self):
        view = make_twin_view()
        requested = replace(view.axes[0], position=None, target=-1.23456789, kind=ValueKind.OBSERVED,
                            phase=MotionPhase.REQUESTED)
        rotating = replace(view.axes[1], position=-450., target=math.inf, age_s=.123456789)
        missing = replace(view.axes[2], position=123., stale=True, age_s=6., kind=ValueKind.MODELLED)
        field_status = replace(view.fields[0], phase=FieldPhase.OFF, envelope_mT=None, specimen_envelope_mT=None,
                               requested_mT=None)
        observation = view.snapshot.fields[0]
        proof = FieldReading(replace(observation.stamp, sequence=200), FieldKind.AF_AXIAL, FieldPhase.OFF,
                             observation.operation_id, output_off_verified=True)
        workflow = replace(view.snapshot.workflow, sample_id="α" * 90 + "\n", label="one\n\ud800 two",
                           step_index=0, step_count=MAX_UINT + 1, cup=True)
        vacuum = replace(view.snapshot.vacuum, pressure_mtorr=math.nan, connected=None)
        snapshot = replace(view.snapshot, fields=(proof,), workflow=workflow, vacuum=vacuum)
        result = encode_twin(replace(view, snapshot=snapshot, axes=(requested, rotating, missing, *view.axes[3:]),
                                     fields=(field_status, *view.fields[1:]), specimen_z_cm=-1.23456789))
        self.assertEqual((result["axes"][0]["target"], result["axes"][0]["kind"]), (-1.234568, "REQUESTED"))
        self.assertEqual(result["axes"][1]["position"], -450.)
        self.assertEqual(result["axes"][1]["age_s"], .123457)
        self.assertIsNone(result["axes"][1]["target"])
        self.assertIsNone(result["axes"][2]["position"])
        self.assertFalse(result["axes"][2]["stale"])
        self.assertEqual(result["fields"][0]["kind"], "OBSERVED")
        self.assertIs(result["fields"][0]["output_off_verified"], True)
        self.assertEqual(result["workflow"]["sample_id"], "α" * 80)
        self.assertEqual(result["workflow"]["label"], "one two")
        self.assertEqual(result["workflow"]["specimen_z_cm"], -1.234568)
        for key in ("step_index", "step_count", "cup"):
            self.assertIsNone(result["workflow"][key])
        self.assertIsNone(result["vacuum"]["pressure_mtorr"])
        self.assertIsNone(result["vacuum"]["connected"])
        self.assertIs(result["vacuum"]["pump_on"], True)

    def test_bound_on_full_and_state_only_json_and_oversize_rejection(self):
        view = make_twin_view()
        alarms = tuple(Alarm(Severity.WARNING, AlarmCode.FIELD_OFF_UNVERIFIED, channel, "x" * 110, 1.)
                       for channel in Channel)
        workflow = replace(view.snapshot.workflow, phase="x" * 80, label="x" * 80, sample_id="x" * 80)
        changer = replace(view.snapshot.changer, transfer_phase="x" * 80)
        geometry = view.snapshot.geometry
        mechanical = replace(geometry.mechanical, profile_id="x" * 80)
        snapshot = replace(view.snapshot, geometry=replace(geometry, mechanical=mechanical),
                           workflow=workflow, changer=changer)
        full = encode_twin(replace(view, snapshot=snapshot, alarms=alarms))
        self.assertLessEqual(len(compact(full)), MAX_TWIN_BYTES)
        state_only = {key: value for key, value in full.items() if key != "geometry"}
        self.assertLess(len(compact(state_only)), len(compact(full)))
        self.assertEqual(len(full["alarms"]), 6)
        self.assertEqual(full["alarms"][0]["message"], "x" * 96)
        self.assertEqual([alarm["channel"] for alarm in full["alarms"]], [channel.name for channel in list(Channel)[:6]])
        emoji_alarms = tuple(replace(alarm, message="😀" * 96) for alarm in alarms)
        self.assertIsNone(encode_twin(replace(view, snapshot=snapshot, alarms=emoji_alarms)))

    def test_invalid_enums_and_required_values_return_null(self):
        view = make_twin_view()
        self.assertIsNone(encode_twin(None))
        self.assertIsNone(encode_twin(replace(view, axes=())))
        self.assertIsNone(encode_twin(replace(view, snapshot=replace(view.snapshot, epoch=-1))))
        self.assertIsNone(encode_twin(replace(view, snapshot=replace(view.snapshot, epoch=True))))
        self.assertIsNone(encode_twin(replace(view, snapshot=replace(view.snapshot, mode="LIVE"))))
        corrupted = replace(view.axes[0], provenance="future")
        self.assertIsNone(encode_twin(replace(view, axes=(corrupted, *view.axes[1:]))))
        self.assertEqual(encode_twin(replace(view, snapshot=replace(view.snapshot, epoch=MAX_UINT)))["epoch"], MAX_UINT)
