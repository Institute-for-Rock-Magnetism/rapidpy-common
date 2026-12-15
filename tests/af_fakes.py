"""Reviewed AF fixture; never opens hardware."""
from contextlib import contextmanager
import os
from unittest.mock import patch

from rapidpy_common.config import AfDemagConfig
from rapidpy_common.relay_wiring import RelayWiring, relay_wiring_path, save_relay_wiring


@contextmanager
def other_process(app_id):
    """Simulate a second process without launching or inspecting any station app."""
    owner = dict(pid=os.getpid() + 1, created="12345678", app_id=app_id)
    with (patch("rapidpy_common.hardware_safety.operation_owner", return_value=owner),
          patch("rapidpy_common.hardware_safety.process_creation_time", return_value=owner["created"]) as lookup):
        yield owner, lookup


@contextmanager
def confirmed_relay_wiring():
    """Confirm the test station's AF and IRM roles for one test."""
    if not os.environ.get("RAPID_STATION_DATA_DIR", "").strip():
        raise RuntimeError("Relay wiring fixtures require an isolated RAPID_STATION_DATA_DIR.")
    path = relay_wiring_path()
    try:
        previous = path.read_bytes()
    except FileNotFoundError:
        previous = None
    wiring = RelayWiring(("af_common", "axial", "transverse", "irm", "unused", "unused"))
    try:
        save_relay_wiring(wiring.confirmed_in_tester())
        yield
    finally:
        if previous is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(previous)


def configured_af(**overrides):
    values = dict(enabled=True, calibration_source="test-fixture", coil_position=-20000,
                  peak=50, axial_calibration=[[1, 100], [2, 200]],
                  transverse_calibration=[[1, 50], [2, 100]],
                  axial_drive_calibration=[[1, 1, 100], [2, 2, 200]],
                  transverse_drive_calibration=[[1.25, 1, 50], [2.5, 2, 100]],
                  axial_calibrated=True, transverse_calibrated=True,
                  axial_min_mT=1, axial_max_mT=200, transverse_min_mT=1, transverse_max_mT=100,
                  axial_frequency_hz=100, transverse_frequency_hz=200,
                  axial_ramp_max_v=10, transverse_ramp_max_v=10,
                  axial_monitor_max_v=10, transverse_monitor_max_v=4,
                  axial_ramp_up_vps=5, transverse_ramp_up_vps=5,
                  ramp_up_min_ms=500, ramp_up_max_ms=1000,
                  ramp_down_min_periods=100, ramp_down_max_periods=5000,
                  ramp_down_periods_per_v=200, hold_peak_periods=100,
                  io_rate_hz=50000)
    values.update(overrides)
    return AfDemagConfig(**values)
