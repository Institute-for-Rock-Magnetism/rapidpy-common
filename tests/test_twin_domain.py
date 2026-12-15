"""Geometry, models and passive ingress with entirely synthetic observations."""
from dataclasses import FrozenInstanceError, asdict, replace
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest

import sys

# Source checkout: the shared backend and sibling modules sit next to this repository.
sys.path[:0] = [str(p) for p in Path(__file__).resolve().parents[2:3]]

from rapidpy_common.config import AppConfig, read_config_backup, write_config_backup
from rapidpy_common.motor_config import build_motor_controller_config
from rapidpy_common.twin import TwinFeed, TwinStore, field_view, geometry_from_config, interpolate_axis, render_state
from rapidpy_common.twin.geometry import to_axis_units
from rapidpy_common.twin.model import (
    AlarmCode, Axis, AxisGeometry, AxisSample, AxisTrack, CalibrationFlag, CaptureReading, ChangerKind,
    ChangerReading, Channel, FieldKind, FieldPhase, FieldReading, GeometryIssue, Mode, MotionPhase, MoveIntent,
    MoveMode, PickupPoint, Provenance, Ramp, Source, SquidEvent, SquidEventKind, SquidReading, Stamp,
    StationKind, SusceptibilityReading, Unit, VacuumReading, ValueKind, WorkflowReading,
)
from rapidpy_common.twin.physics import emu_to_ampere_m2, kinematic_segment, pickup_curve
from rapidpy_common.twin.simulation import make_twin_view, simulated_endpoint, simulated_move, simulated_squid
from rapidpy_common.hardware import MotorControllerConfig


def stamp(sequence=1, t_s=10., *, kind=ValueKind.OBSERVED, source=Source.MOTOR, session="test",
          provenance=Provenance.LIVE, epoch=1):
    return Stamp(epoch, source, session, sequence, t_s, provenance, kind)


def known_geometry():
    return make_twin_view().snapshot.geometry


class GeometryTests(unittest.TestCase):
    def test_real_frame_signed_rates_offsets_and_projection_hash(self):
        config = AppConfig()
        native = config.motor_station
        native.calibration_source = "Bench measurements"
        native.controller = asdict(MotorControllerConfig(turning_motor_full_rotation=3600, turning_motor_1rps=1200,
                                                         lift_speed_normal=1_000))
        native.lift_counts_per_cm, native.lift_min_counts, native.lift_floor_counts = 100, -3500, -4000
        native.use_xy_table = True
        native.xy_home = [100, 200]
        native.xy_positions = {"1": [50, 220], "11": [90, 140]}
        config.motion.sample_bottom, config.motion.sample_top = -500, -399
        config.motion.zero_pos, config.motion.meas_pos = -800, -2600
        config.twin_display.xy_counts_per_cm = [-50, 20]
        config.twin_display.velocity_per_native = {"LIFT": .02}
        config.twin_display.acceleration_per_native = {"LIFT": .1}
        geometry = geometry_from_config(config, revision=1)
        lift, turn, x, y, chain = geometry.axes
        self.assertEqual(lift.limits_raw, (-3500., 0.))
        self.assertEqual((lift.native_velocity_to_unit_s, lift.native_accel_to_unit_s2), (.02, .1))
        self.assertEqual(geometry.lift_speed_native[1], build_motor_controller_config(config).lift_speed_normal)
        self.assertEqual(to_axis_units(-1200, lift), -12.)
        self.assertEqual(to_axis_units(4500, turn), -450.)
        self.assertEqual(turn.native_velocity_to_unit_s, .3)
        self.assertEqual(to_axis_units(50, x), 1.)
        self.assertEqual(to_axis_units(220, y), 1.)
        self.assertIsNone(chain.unit_per_count)
        self.assertEqual(geometry.changer.slots[0].xy_cm, (1., 1.))
        self.assertGreater(geometry.changer.slots[1].logical_xy[0], geometry.changer.slots[0].logical_xy[0])
        self.assertEqual(geometry.stations[1].center_z_cm, -8.)
        self.assertEqual(geometry.stations[2].center_z_cm, -26.)
        self.assertAlmostEqual(geometry.stations[0].center_z_cm, -4.595)
        self.assertEqual(config.motion.measurement_position(), -2550)
        config.general.operator_email = "private email"
        config.squid.port = "unused routing"
        self.assertEqual(geometry.settings_sha256, geometry_from_config(config, revision=2).settings_sha256)
        config.motion.meas_pos = -2500
        self.assertNotEqual(geometry.settings_sha256, geometry_from_config(config, revision=2).settings_sha256)

    def test_unknown_chain_and_invalid_profile_do_not_invent_scales(self):
        config = AppConfig()
        geometry = geometry_from_config(config, revision=1)
        self.assertEqual(geometry.changer.kind, ChangerKind.UNKNOWN)
        self.assertEqual(geometry.calibration, CalibrationFlag.UNCALIBRATED)
        self.assertIsNone(geometry.axes[1].unit_per_count)
        self.assertIsNone(geometry.stations[0].center_z_cm)
        config.motor_station.use_xy_table = False
        config.twin_display.xy_counts_per_cm = [0, 1]
        config.twin_display.mechanical = {"pickup_radius_cm": 1.2, "dewar_radius_cm": math.nan, "oops": 1.}
        config.twin_display.station_dimensions = {"AF_AXIAL": [1, 2], "IRM": [1]}
        config.twin_display.acceleration_per_native = {"LIFT": True, "n/a": 1.}
        config.twin_display.changer_pitch_cm = -2.
        geometry = geometry_from_config(config, revision=1)
        self.assertEqual(geometry.changer.kind, ChangerKind.CHAIN)
        self.assertIsNone(geometry.changer.chain_counts_per_slot)
        self.assertIsNone(geometry.mechanical.dewar_radius_cm)
        self.assertEqual(geometry.stations[2].radius_cm, 1.2)
        self.assertIn(GeometryIssue.CHAIN_REFERENCE_UNKNOWN, geometry.issues)
        self.assertIn(GeometryIssue.CHAIN_PITCH_UNKNOWN, geometry.issues)
        self.assertEqual(geometry.issues.count(GeometryIssue.PROFILE_INVALID), 1)
        self.assertEqual(geometry.issues, tuple(sorted(geometry.issues, key=lambda code: code.name)))

    def test_chain_render_requires_existing_verified_reference(self):
        config = AppConfig()
        config.motor_station.use_xy_table = False
        config.motor_station.calibration_source = "Bench"
        config.motor_station.controller = asdict(MotorControllerConfig())
        del config.motor_station.controller["sample_hole_alignment_offset"]
        geometry = geometry_from_config(config, revision=1)
        self.assertEqual(geometry.changer.slot_bounds, (1, 101))
        self.assertEqual(geometry.changer.chain_counts_per_slot, -1000.)
        store = TwinStore(geometry, Mode.LIVE)
        store.publish(AxisSample(stamp(1), Axis.CHAIN, 0., MotionPhase.STOPPED))
        self.assertIsNone(render_state(store.snapshot(), now_s=10).axes[-1].position)
        store.publish(ChangerReading(stamp(2), observed_slot=101, reference_verified=True))
        self.assertEqual(render_state(store.snapshot(), now_s=10).axes[-1].position, 101.)

    def test_optional_profile_in_settings_and_old_backup(self):
        with TemporaryDirectory() as tmp:
            file = Path(tmp) / "settings.json"
            config = AppConfig()
            config.general.operator = "Existing operator"
            config.twin_display.profile_id = "Survey"
            config.save(file)
            self.assertEqual(AppConfig.load(file).twin_display.profile_id, "Survey")
            write_config_backup(config, file)
            payload = json.loads(file.read_text(encoding="utf-8"))
            self.assertEqual(read_config_backup(file).twin_display.profile_id, "Survey")
            del payload["config"]["twin_display"]
            file.write_text(json.dumps(payload), encoding="utf-8")
            restored = read_config_backup(file)
            self.assertEqual(restored.general.operator, "Existing operator")
            self.assertEqual(restored.twin_display.profile_id, "")
            file.write_text('{"general":{"operator":"Existing operator"},"twin_display":[]}', encoding="utf-8")
            restored = AppConfig.load(file)
            self.assertEqual(restored.general.operator, "Existing operator")
            self.assertIn(GeometryIssue.PROFILE_INVALID, geometry_from_config(restored, revision=1).issues)


class MotionTests(unittest.TestCase):
    def test_trapezoid_triangle_and_live_overshoot(self):
        self.assertEqual(kinematic_segment(4., 100., 4., 1.), (2., 4.))
        self.assertEqual(kinematic_segment(-4., 100., 4., 2.), (-4., 0.))
        self.assertEqual(kinematic_segment(10., 2., 2., 2.), (3., 2.))
        self.assertEqual(kinematic_segment(10., 2., 2., 6.), (10., 0.))

        geo = AxisGeometry(Axis.LIFT, Unit.CM, unit_per_count=.01, limits_raw=(-3500., 0.))
        first = AxisSample(stamp(1, 10.), Axis.LIFT, -1000, MotionPhase.MOVING)
        second = AxisSample(stamp(2, 10.2), Axis.LIFT, -1200, MotionPhase.MOVING)
        track = AxisTrack(Axis.LIFT, first, second)
        self.assertAlmostEqual(interpolate_axis(track, geo, now_s=10.3).position, -11.)
        view = interpolate_axis(track, geo, now_s=14.)
        self.assertTrue(view.stale)
        self.assertAlmostEqual(view.position, -15.)
        self.assertEqual(view.last_readback_raw, -1200)
        intent = MoveIntent(stamp(3, 9., kind=ValueKind.REQUESTED), Axis.LIFT, "motion", -900, -1100)
        overshoot = interpolate_axis(replace(track, intent=intent), geo, now_s=10.3)
        self.assertEqual(overshoot.position, -12.)
        stopped = interpolate_axis(replace(track, last=replace(second, phase=MotionPhase.STOPPED)), geo, now_s=15.)
        self.assertEqual((stopped.position, stopped.speed, stopped.stale), (-12., 0., False))
        raw = interpolate_axis(track, replace(geo, unit_per_count=None), now_s=14.)
        self.assertIsNone(raw.position)
        self.assertEqual(raw.last_readback_raw, -1200)

    def test_simulator_endpoint_and_halt_are_authoritative(self):
        geometry = known_geometry()
        store = TwinStore(geometry, Mode.SIMULATED)
        provenance = Provenance.SIMULATED
        start = stamp(1, 10., provenance=provenance, kind=ValueKind.REQUESTED)
        store.publish(simulated_move(start, Axis.LIFT, operation_id="move", start_raw=-1000, target_raw=-2000,
                                     duration_s=1.))
        self.assertAlmostEqual(render_state(store.snapshot(), now_s=10.5).axes[0].position, -15.)
        sample = simulated_endpoint(stamp(2, 10.6, provenance=provenance), Axis.LIFT, operation_id="move",
                                    position_raw=-1570, stopped=False)
        store.publish(sample)
        self.assertAlmostEqual(render_state(store.snapshot(), now_s=10.8).axes[0].position, -17.85)
        store.publish(MoveIntent(stamp(3, 10.8, provenance=provenance, kind=ValueKind.REQUESTED),
                                 Axis.LIFT, "move", phase=MotionPhase.HALT_REQUESTED))
        view = render_state(store.snapshot(), now_s=12.)
        self.assertEqual(view.axes[0].phase, MotionPhase.HALT_REQUESTED)
        self.assertAlmostEqual(view.axes[0].position, -15.7)
        store.publish(simulated_endpoint(stamp(4, 10.9, provenance=provenance), Axis.LIFT,
                                         operation_id="move", position_raw=-1580, stopped=True))
        self.assertEqual(render_state(store.snapshot(), now_s=20.).axes[0].position, -15.8)

    def test_relative_move_and_reference_reset(self):
        store = TwinStore(known_geometry(), Mode.LIVE)
        ticker = iter((1., 2., 3., 4.))
        feed = TwinFeed(store, epoch=1, source=Source.MOTOR, source_session="m",
                        provenance=Provenance.LIVE, now=lambda: next(ticker))
        feed.emit("position:1", lambda s: AxisSample(s, Axis.TURN, -500., MotionPhase.MOVING),
                  kind=ValueKind.OBSERVED)
        feed.emit("request", lambda s: MoveIntent(s, Axis.TURN, "relative", command_raw=100.,
                                                   move_mode=MoveMode.RELATIVE), kind=ValueKind.REQUESTED)
        self.assertEqual(store.snapshot().axes[1].intent.target_raw, -400.)
        feed.emit("reference_reset", lambda s: AxisSample(s, Axis.TURN, 0., MotionPhase.STOPPED),
                  kind=ValueKind.OBSERVED)
        self.assertIsNone(store.snapshot().axes[1].intent)
        self.assertIsNone(store.snapshot().axes[1].previous)
        stranger = replace(stamp(1, 4.), kind=ValueKind.REQUESTED)
        store.publish(MoveIntent(stranger, Axis.TURN, "unrelated", command_raw=100., move_mode=MoveMode.RELATIVE))
        self.assertIsNone(store.snapshot().axes[1].intent.target_raw)


class PhysicsTests(unittest.TestCase):
    def test_af_ramp_monitor_map_spatial_attenuation_off_and_failure(self):
        geo = known_geometry()
        ramp = Ramp(8., 2., 2., .5, 1., 1., io_rate_hz=1000., mode=2, hold_periods=4, down_periods=4)
        start = FieldReading(stamp(), FieldKind.AF_AXIAL, FieldPhase.UP, "op", target_mT=5., ramp=ramp, t_started_s=10.)
        rising = field_view((start,), geo, lift_z_cm=-18., now_s=10.25)
        self.assertEqual(rising.envelope_mT, 2.5)
        self.assertAlmostEqual(rising.specimen_envelope_mT, 2.5 * 2**-1.5)
        self.assertGreater(max(v for _, v in rising.trace_mT), 0.)
        self.assertLess(min(v for _, v in rising.trace_mT), 0.)
        self.assertLessEqual(len(rising.trace_mT), 160)
        hold = field_view((start,), geo, lift_z_cm=-20., now_s=10.75)
        self.assertEqual((hold.phase, hold.envelope_mT), (FieldPhase.HOLD, 5.))
        self.assertAlmostEqual(field_view((start,), geo, lift_z_cm=None, now_s=11.25).envelope_mT, 2.5)
        transverse = replace(start, kind=FieldKind.AF_TRANSVERSE)
        self.assertEqual(field_view((transverse,), geo, lift_z_cm=None, now_s=10.75).envelope_mT, 3.)
        measured = replace(start, stamp=stamp(2, 10.7), ramp=replace(ramp, monitor_peak_v=2.))
        self.assertEqual(field_view((start, measured), geo, lift_z_cm=None, now_s=10.75).envelope_mT, 12.)
        early = replace(measured, stamp=stamp(2, 10.25))
        self.assertEqual(field_view((start, early), geo, lift_z_cm=None, now_s=10.25).envelope_mT, 5.)
        unavailable = replace(start, ramp=replace(ramp, mode=3), kind=FieldKind.ARM_BIAS)
        view = field_view((unavailable,), geo, lift_z_cm=None, now_s=10.75)
        self.assertIsNone(view.envelope_mT)
        self.assertTrue(view.trace_normalized)
        stale = field_view((start,), geo, lift_z_cm=None, now_s=13.51)
        self.assertTrue(stale.stale)
        self.assertIsNone(stale.envelope_mT)
        failed = FieldReading(stamp(2, 12.), start.kind, FieldPhase.FAULT, "op", ok=False)
        off = FieldReading(stamp(3, 12.1), start.kind, FieldPhase.OFF, "op", output_off_verified=True)
        view = field_view((start, failed, off), geo, lift_z_cm=None, now_s=13.)
        self.assertEqual((view.phase, view.model_basis), (FieldPhase.FAULT, "Off verified"))
        self.assertEqual(field_view((start, off), geo, lift_z_cm=None, now_s=13.).phase, FieldPhase.OFF)

    def test_irm_pulse_and_bias(self):
        geo = known_geometry()
        fire = FieldReading(stamp(), FieldKind.IRM, FieldPhase.FIRE, "pulse", target_mT=-5.)
        specimen = field_view((fire,), geo, lift_z_cm=-22., now_s=10.)
        self.assertIsNone(specimen.envelope_mT)
        self.assertTrue(specimen.trace_time_normalized)
        self.assertEqual(specimen.trace_mT[40], (.5, -5.))
        self.assertEqual(field_view((replace(fire, at_load=True),), geo, lift_z_cm=-22., now_s=10.).trace_mT, ())
        geo = replace(geo, mechanical=replace(geo.mechanical, irm_pulse_width_s=.01))
        specimen = field_view((fire,), geo, lift_z_cm=-22., now_s=10.005)
        self.assertAlmostEqual(specimen.specimen_envelope_mT, -5.)
        self.assertEqual(specimen.trace_mT[-1], (.01, 0.))
        bias = FieldReading(stamp(), FieldKind.ARM_BIAS, FieldPhase.HOLD, "bias", bias_mT=.05)
        view = field_view((bias,), geo, lift_z_cm=-20., now_s=10.)
        self.assertEqual(view.bias_mT, .05)
        self.assertEqual(view.specimen_envelope_mT, .05)
        self.assertEqual(view.trace_mT, ())

    def test_pickup_and_calibrated_specimen_position(self):
        points = pickup_curve((-1., 0., 1.), center_cm=0., radius_cm=2., moment_emu=(1., 0., 3.), turn_deg=90.)
        self.assertAlmostEqual(points[0][1][1], -1.)
        self.assertEqual(points[1][1], (0., 0., 3.))
        self.assertAlmostEqual(points[-1][1][1], 1.)
        self.assertEqual(pickup_curve((0.,), center_cm=0., radius_cm=0., moment_emu=(1., 2., 3.), turn_deg=0.), ())
        self.assertEqual(emu_to_ampere_m2((1., -2., 4.)), (.001, -.002, .004))
        view = make_twin_view()
        self.assertEqual(view.specimen_z_cm, -20.5)
        workflow = replace(view.snapshot.workflow, sample_height_counts=200)
        view = render_state(replace(view.snapshot, workflow=workflow), now_s=10.)
        self.assertEqual(view.specimen_z_cm, -21.)
        self.assertTrue(view.pickup_modelled)
        self.assertEqual(make_twin_view("uncalibrated").pickup_modelled, ())
        self.assertIsNone(make_twin_view("no_data").specimen_z_cm)
        self.assertEqual(make_twin_view(now_s=0.).specimen_z_cm, -20.5)
        squid = simulated_squid(stamp(), role="test", moment_emu=(1., -2., 3.), gain=(2., -4., 6.), range_factor=.5)
        self.assertEqual(squid.dvm_v, (-1., -1., -1.))


class IngressTests(unittest.TestCase):
    def setUp(self):
        self.geometry = known_geometry()
        self.store = TwinStore(self.geometry, Mode.LIVE)

    def test_order_dedupe_epoch_and_immutable_history(self):
        store = self.store
        sequence = iter((1., 2., 3.))
        feed = TwinFeed(store, epoch=1, source=Source.MOTOR, source_session="bound",
                        provenance=Provenance.LIVE, now=lambda: next(sequence))
        with feed.operation_scope(Channel.LIFT, "move") as operation:
            with feed.operation_scope(Channel.LIFT, "transport") as nested:
                self.assertEqual(nested, operation)
            with feed.operation_scope(Channel.LIFT, "child", child=True) as child:
                self.assertNotEqual(child, operation)
            for accepted in (True, False):
                self.assertEqual(feed.emit("start", lambda s: AxisSample(s, Axis.LIFT, -10.),
                                           kind=ValueKind.OBSERVED, operation_id=operation), accepted)
        old = store.snapshot()
        self.assertEqual(old.revision, 1)
        self.assertTrue(store.publish(AxisSample(stamp(1, 4., source=Source.DIAGNOSTIC), Axis.LIFT, -12.)))
        self.assertFalse(store.publish(AxisSample(stamp(3, 3., session="bound"), Axis.LIFT, -11.)))
        self.assertFalse(store.publish(AxisSample(stamp(3, 5., session="bound"), Axis.LIFT, -11.)))
        self.assertFalse(store.publish(AxisSample(stamp(4, 5., provenance=Provenance.SIMULATED), Axis.LIFT, -30.)))
        self.assertFalse(store.publish(AxisSample(stamp(4, 5., source=Source.SIMULATOR), Axis.LIFT, -30.)))
        self.assertEqual(old.axes[0].last.position_raw, -10.)
        with self.assertRaises(FrozenInstanceError):
            old.epoch = 7
        reader = store.reader
        store.update_geometry(replace(self.geometry, revision=2))
        self.assertIs(store.reader, reader)
        self.assertEqual(reader.snapshot().epoch, 2)
        self.assertFalse(feed.emit("result", lambda s: self.fail("retired feed built an event"), kind=ValueKind.OBSERVED))
        self.assertEqual(store.snapshot().epoch, 2)
        self.assertIsNone(store.snapshot().axes[0].last)
        self.assertEqual(store.snapshot().feed_errors, 0)

    def test_nonblocking_ingress_and_throwing_builder(self):
        store = self.store
        feed = TwinFeed(store, epoch=1, source=Source.MOTOR, source_session="bounded",
                        provenance=Provenance.LIVE, now=lambda: 10.)
        done, builder_called = Event(), Event()

        def producer():
            feed.emit("start", lambda _: builder_called.set(), kind=ValueKind.OBSERVED)
            done.set()

        thread = Thread(target=producer, daemon=True)
        with store._lock:
            thread.start()
            self.assertTrue(done.wait(2.))
            self.assertEqual(store.snapshot().feed_errors, 1)
        thread.join(2.)
        self.assertFalse(builder_called.is_set())

        def broken(_):
            raise RuntimeError("builder failed")

        self.assertFalse(feed.emit("result", broken, kind=ValueKind.OBSERVED))
        self.assertFalse(feed.emit("position:1", lambda s: AxisSample(s, Axis.LIFT, math.nan), kind=ValueKind.OBSERVED))
        self.assertEqual(store.snapshot().feed_errors, 3)
        self.assertEqual(store.snapshot().revision, 0)
        self.assertTrue(feed.emit("position:2", lambda s: AxisSample(s, Axis.LIFT, -100.),
                                  kind=ValueKind.OBSERVED))
        self.assertEqual(store.snapshot().axes[0].last.stamp.sequence, 3)

    def test_bounded_events_and_concurrent_reset(self):
        store = self.store
        started, done = Event(), Event()

        def producer():
            for seq in range(1, 128):
                store.publish(SquidEvent(stamp(seq, float(seq)), SquidEventKind.LATCH))
                if seq == 64:
                    started.set()
                    done.wait(2.)
        thread = Thread(target=producer, daemon=True)
        thread.start()
        try:
            self.assertTrue(started.wait(2.))
            self.assertEqual(len(store.snapshot().squid_events), 32)
            self.assertEqual(store.reset(geometry=self.geometry, mode=Mode.SIMULATED), 2)
        finally:
            done.set()
            thread.join(2.)
        self.assertFalse(thread.is_alive())
        self.assertEqual(store.snapshot().squid_events, ())
        self.assertEqual(store.snapshot().feed_errors, 0)
        for i in range(32):
            feed = TwinFeed(store, epoch=2, source=Source.SIMULATOR, source_session=str(i),
                            provenance=Provenance.SIMULATED, now=lambda: 10.)
            self.assertTrue(feed.available)
        extra = TwinFeed(store, epoch=2, source=Source.SIMULATOR, source_session="extra",
                         provenance=Provenance.SIMULATED, now=lambda: 10.)
        self.assertFalse(extra.available)

    def test_capture_raw_and_sensor_status_do_not_overwrite_validated_moment(self):
        store = self.store
        primary = SquidReading(stamp(), moment_emu=(1., 2., 3.))
        store.publish(primary)
        store.publish(SquidReading(stamp(2), dvm_v=(0., 0., 0.)))
        points = tuple(PickupPoint(-5., i / 100., (1., 2., 3.), ValueKind.OBSERVED, Provenance.LIVE)
                       for i in range(256))
        store.publish(CaptureReading(stamp(3), points))
        store.publish(CaptureReading(stamp(4), (replace(points[-1], t_s=3.),)))
        store.publish(SusceptibilityReading(stamp(5), scaled_raw=4., corrected_cgs=.003, reported_units="CGS"))
        self.assertEqual(store.snapshot().squid, primary)
        self.assertEqual(store.snapshot().squid_raw.dvm_v, (0., 0., 0.))
        self.assertEqual(store.snapshot().pickup_observed, (*points[1:], replace(points[-1], t_s=3.)))
        self.assertEqual(store.snapshot().susceptibility.corrected_cgs, .003)

    def test_display_alarms_use_existing_evidence(self):
        store = self.store
        events = (
            AxisSample(stamp(1), Axis.LIFT, -20., MotionPhase.MOVING, limit_hit=True, homed=False),
            AxisSample(stamp(2), Axis.TURN, 10., MotionPhase.FAULT),
            VacuumReading(stamp(3), connected=True, pump_on=True, valve_connected=False, pressure_mtorr=33., fault=True),
            FieldReading(stamp(4), FieldKind.AF_AXIAL, FieldPhase.FAULT, "op", ok=False, output_off_verified=False),
            SquidEvent(stamp(5), SquidEventKind.RECOVERY_STARTED),
            WorkflowReading(stamp(6), phase="error", confirmed=True),
        )
        for event in events:
            self.assertTrue(store.publish(event))
        store.record_feed_error()
        view = render_state(store.snapshot(), now_s=20.)
        self.assertEqual({a.code for a in view.alarms}, {
            AlarmCode.MOTION_LIMIT, AlarmCode.MOTION_FAULT, AlarmCode.MOTION_STALE, AlarmCode.REFERENCE_UNKNOWN,
            AlarmCode.VACUUM_FAULT, AlarmCode.PRESSURE_HIGH, AlarmCode.FIELD_FAULT, AlarmCode.FIELD_OFF_UNVERIFIED,
            AlarmCode.SQUID_RECOVERY, AlarmCode.RUN_FAILED, AlarmCode.FEED_ERROR,
        })
        self.assertIn(Channel.VACUUM, view.stale_channels)
        self.assertEqual(tuple(channel for channel, _ in view.ages_s), tuple(Channel))
        store.publish(SquidEvent(stamp(7, 11.), SquidEventKind.DISCONTINUITY))
        self.assertIn(AlarmCode.SQUID_DISCONTINUITY, {a.code for a in render_state(store.snapshot(), now_s=20.).alarms})
        store.publish(SquidEvent(stamp(8, 12.), SquidEventKind.RECOVERY_PASSED))
        self.assertNotIn(AlarmCode.SQUID_DISCONTINUITY, {a.code for a in render_state(store.snapshot(), now_s=20.).alarms})
        store.publish(VacuumReading(stamp(9, 12.), connected=True, pump_on=True))
        self.assertIsNone(render_state(store.snapshot(), now_s=12.).snapshot.vacuum.pressure_mtorr)

    def test_fault_and_operation_markers_survive_high_rate_updates(self):
        store = self.store
        field = FieldReading(stamp(), FieldKind.AF_AXIAL, FieldPhase.FAULT, "old", ok=False, detail="Ramp fault")
        self.assertTrue(store.publish(field))
        for sequence in range(2, 30):
            self.assertTrue(store.publish(FieldReading(stamp(sequence, 10. + sequence), field.kind,
                                                      FieldPhase.HOLD, "new")))
        self.assertLessEqual(len(store.snapshot().fields), 20)
        self.assertIn(field, store.snapshot().fields)
        self.assertFalse(store.publish(FieldReading(stamp(30, 40.), field.kind, FieldPhase.OFF, "old",
                                                    output_off_verified=True)))
        self.assertIn(AlarmCode.FIELD_FAULT, {row.code for row in render_state(store.snapshot(), now_s=40.).alarms})
        self.assertTrue(store.publish(FieldReading(stamp(31, 41.), field.kind, FieldPhase.OFF, "new",
                                                   output_off_verified=True, ok=True)))
        self.assertNotIn(AlarmCode.FIELD_FAULT, {row.code for row in render_state(store.snapshot(), now_s=41.).alarms})
        store.publish(SquidEvent(stamp(32, 42.), SquidEventKind.DISCONTINUITY))
        store.publish(SquidEvent(stamp(33, 43.), SquidEventKind.RECOVERY_STARTED))
        for sequence in range(34, 100):
            store.publish(SquidEvent(stamp(sequence, 43. + sequence), SquidEventKind.RANGE))
        self.assertEqual(len(store.snapshot().squid_events), 32)
        self.assertTrue({AlarmCode.SQUID_DISCONTINUITY, AlarmCode.SQUID_RECOVERY}.issubset(
            {row.code for row in render_state(store.snapshot(), now_s=200.).alarms}))
        store.publish(SquidEvent(stamp(100, 200.), SquidEventKind.RECOVERY_PASSED))
        self.assertTrue({AlarmCode.SQUID_DISCONTINUITY, AlarmCode.SQUID_RECOVERY}.isdisjoint(
            {row.code for row in render_state(store.snapshot(), now_s=210.).alarms}))
        store.publish(VacuumReading(stamp(101, 205.), connected=True, pump_on=True, pressure_mtorr=50.,
                                    pressure_telemetry_available=False))
        view = render_state(store.snapshot(), now_s=210.)
        self.assertIsNone(view.snapshot.vacuum.pressure_mtorr)
        self.assertNotIn(Channel.VACUUM, view.stale_channels)


class CaptureProjectionTests(unittest.TestCase):
    def test_uniform_bounded_selection_uses_nearest_prior_position_and_receipt_clock(self):
        from rapidpy_common.twin import capture_reading
        from rapidpy_common.squid_stream import PositionSample, SquidReadTiming, SquidStreamSample, SquidTrace

        xyz = (1., -1., 1.)
        samples = [SquidStreamSample(i, i / 10., 0., xyz, xyz, xyz, True) for i in range(131)]
        positions = [PositionSample(i / 10. - .01, -i * 10.) for i in range(131)]
        trace = SquidTrace("synthetic", SquidReadTiming(interval_s=.05),
                           started_monotonic=1000., stopped_monotonic=1013.,
                           samples=samples, positions=positions, motion={"segment": "descent"})
        kwargs = dict(lift_axis=known_geometry().axes[0], specimen_height_cm=1.,
                      squid_gain=(1., -1., 2.), range_factor=.5)
        receipt = stamp(t_s=50., source=Source.CAPTURE)
        points = capture_reading(receipt, trace, **kwargs).points
        self.assertEqual(len(points), 64)
        self.assertEqual((points[0].z_cm, points[0].t_s, points[0].moment_emu), (-.5, 37., (.5, .5, 1.)))
        self.assertEqual((points[-1].z_cm, points[-1].t_s), (-13.5, 50.))
        self.assertAlmostEqual(points[20].t_s, 37. + (20 * 130 // 63) / 10.)
        trace.positions = [PositionSample(99., 0.)]
        self.assertEqual(capture_reading(receipt, trace, **kwargs).points, ())
        trace.positions = positions
        trace.motion["segment"] = "turn"
        self.assertEqual(capture_reading(receipt, trace, **kwargs).points, ())
