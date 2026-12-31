from __future__ import annotations

import unittest
from unittest import mock

import sys
from pathlib import Path

# Source checkout: the shared backend and sibling modules sit next to this repository.
sys.path[:0] = [str(p) for p in Path(__file__).resolve().parents[2:3]]

from rapidpy_common.hardware import HardwareError, MotorAxisConfig, MotorSerialClient, MoveResult


class _FakeSerial:
    def __init__(self, replies: list[bytes]) -> None:
        self.is_open = True
        self.dtr = False
        self.rts = False
        self.replies = list(replies)
        self.writes: list[bytes] = []

    def write(self, payload: bytes) -> None:
        self.writes.append(bytes(payload))

    def flush(self) -> None:
        return None

    def read_until(self, terminator: bytes) -> bytes:
        self.terminator = terminator
        return self.replies.pop(0) if self.replies else b""


class MotorTransportEvidenceTests(unittest.TestCase):
    def _client(self, replies: list[bytes]):
        events: list[tuple[str, str, str]] = []
        client = MotorSerialClient(
            trace=lambda direction, payload, detail: events.append(
                (direction, payload, detail)
            )
        )
        serial = _FakeSerial(replies)
        client._serial = serial
        client._port = "COM3"
        return client, serial, events

    @mock.patch("rapidpy_common.hardware.time.sleep", return_value=None)
    def test_motion_rejects_nak_and_an_unanswered_move_that_did_not_start(self, _sleep):
        axis = MotorAxisConfig("UpDown", 3, 16)
        ack = b"@16 ACK 0000\r"
        for raw in (b"! 10 0086 0004\r", b"", b" \r"):
            with self.subTest(raw=raw):
                still = [b"# 10 000C 0000 0000\r"] * 8
                client, serial, events = self._client([ack, ack, raw, *still])
                with self.assertRaises(HardwareError) as caught:
                    client.move_motor(axis, 195000, 1000, stop_enable=-1, stop_condition=1)
                message = str(caught.exception)
                self.assertIn("UpDown", message)
                self.assertIn("@16 134 195000 96637 1000 -1 1", message)
                self.assertIn("! 10 0086 0004" if raw.startswith(b"!") else "no reply", message)
                if not raw.strip():
                    self.assertIn(repr(raw), message)
                self.assertEqual(len([line for line in serial.writes if b" 134 " in line]), 1)
                if raw.startswith(b"!"):
                    self.assertEqual(len(serial.writes), 3)
                    self.assertEqual(events[-1][1], raw.decode())

    @mock.patch("rapidpy_common.hardware.time.sleep", return_value=None)
    def test_missing_or_damaged_read_replies_are_asked_for_again(self, _sleep):
        axis = MotorAxisConfig("UpDown", 3, 16)
        for bad in (b"", b"# 10 000C", b" \r"):
            client, serial, _ = self._client([bad, bad, b"# 10 000C 0000 0009\r"])
            self.assertEqual(client.read_position(axis), 9)
            self.assertEqual(serial.writes, [b"@16 12 1\r\n"] * 3)
        client, serial, _ = self._client([b"", b"* 10\r"])
        self.assertEqual(client.stop(axis), "* 10")

    @mock.patch("rapidpy_common.hardware.time.sleep", return_value=None)
    def test_silent_motor_still_fails_after_five_reads(self, _sleep):
        client, serial, _ = self._client([])
        with self.assertRaisesRegex(HardwareError, "no reply"):
            client.read_internal_status(MotorAxisConfig("UpDown", 3, 16))
        self.assertEqual(len(serial.writes), 5)

    @mock.patch("rapidpy_common.hardware.time.sleep", return_value=None)
    def test_refused_reads_are_not_repeated(self, _sleep):
        client, serial, _ = self._client([b"! 10 000C 0004\r"])
        with self.assertRaises(HardwareError):
            client.read_position(MotorAxisConfig("UpDown", 3, 16))
        self.assertEqual(len(serial.writes), 1)

    @mock.patch("rapidpy_common.hardware.time.sleep", return_value=None)
    def test_unanswered_move_that_started_goes_on(self, _sleep):
        ack, moved = b"@16 ACK 0000\r", b"# 10 000C 0000 0064\r"
        for relative in (False, True):
            client, serial, _ = self._client([ack, ack, b"", moved, moved])
            result = client.move_motor(MotorAxisConfig("UpDown", 3, 16), 100, 1000, wait_for_stop=False,
                                       relative_mode=relative)
            self.assertEqual(result.final_position, 100)
            self.assertEqual(len([line for line in serial.writes if b" 13" in line]), 1)

    @mock.patch("rapidpy_common.hardware.time.sleep", return_value=None)
    def test_unanswered_move_that_did_not_start_is_sent_again_only_to_a_fixed_position(self, _sleep):
        ack, still = b"@16 ACK 0000\r", [b"# 10 000C 0000 0000\r"] * 8
        axis = MotorAxisConfig("UpDown", 3, 16)
        client, serial, _ = self._client([ack, ack, b"", *still, ack, b"# 10 000C 0000 0064\r"])
        self.assertEqual(client.move_motor(axis, 100, 1000, wait_for_stop=False).final_position, 100)
        self.assertEqual(len([line for line in serial.writes if b" 134 " in line]), 2)
        client, serial, _ = self._client([ack, ack, b"", *still])
        with self.assertRaisesRegex(HardwareError, "no reply"):
            client.move_motor(axis, 100, 1000, wait_for_stop=False, relative_mode=True)
        self.assertEqual(len([line for line in serial.writes if b" 135 " in line]), 1)

    def test_relative_move_refusal_preserves_nak_and_never_waits(self):
        client, serial, _ = self._client([b"# 10 0000 F000\r", b"ACK\r", b"! 10 0087 0002\r"])
        with self.assertRaisesRegex(HardwareError, r"ChangerY.*@16 135 -300 483184 1000 -2 0.*! 10 0087 0002"):
            client.move_motor(MotorAxisConfig("ChangerY", 4, 16), -300, 1000,
                              stop_enable=-2, relative_mode=True)
        self.assertEqual(len(serial.writes), 3)

    def test_nak_code_cannot_become_a_switch_or_torque_value(self):
        client, _, _ = self._client([b"! 10 0014 0010\r", b"! 10 000C 0004\r"])
        axis = MotorAxisConfig("UpDown", 3, 16)
        with self.assertRaisesRegex(HardwareError, "NAK"):
            client.check_internal_status(axis, 4)
        with self.assertRaisesRegex(HardwareError, "NAK"):
            client.read_registers(axis, (9,))

    def test_poll_or_clear_nak_prevents_move(self):
        for replies in ([b"! 10 0000 0001\r"], [b"# 10 0000 1234\r", b"! 10 0001 0004\r"]):
            client, serial, _ = self._client(replies)
            with self.assertRaisesRegex(HardwareError, "NAK"):
                client.move_motor(MotorAxisConfig("X", 1, 16), -1000, 1000, relative_mode=True)
            self.assertEqual(len(serial.writes), len(replies))

    def test_stop_halt_and_zero_log_replies_without_changing_behavior(self):
        axis = MotorAxisConfig("X", 1, 16)
        nak = b"! 10 0000 0004\r"
        client, serial, _ = self._client([nak, nak, nak, b"# 10 000C 0000 0001\r"])
        with self.assertLogs("rapidpy_common.hardware", "DEBUG") as log:
            self.assertEqual(client.stop(axis), nak.decode().strip())
            self.assertEqual(client.halt(axis), nak.decode().strip())
            self.assertIsNone(client.zero_target_pos(axis))
        self.assertEqual(sum("! 10 0000 0004" in item for item in log.output), 3)
        self.assertEqual(serial.writes, [b"@16 3 0\r\n", b"@16 2\r\n", b"@16 145\r\n", b"@16 12 1\r\n"])

    def test_driver_enable_and_immediate_stop_frames(self):
        axis = MotorAxisConfig("X", 1, 16)
        client, serial, _ = self._client([b"* 10\r", b"* 10\r", b"* 10\r", b"* 10\r"])
        client.enable_driver(axis)
        self.assertEqual(client.stop_immediately(axis), "* 10")
        self.assertEqual(client.cancel_stop(axis), "* 10")
        # TTP before EMD so the servo holds in place. The base cancel stop stays HLT.
        self.assertEqual(serial.writes, [b"@16 146\r\n", b"@16 227\r\n", b"@16 3 -1\r\n", b"@16 2\r\n"])

    def test_driver_enable_refusal_is_reported(self):
        client, _, _ = self._client([b"! 10 0092 0004\r"])
        with self.assertRaisesRegex(HardwareError, r"@16 146.*NAK"):
            client.enable_driver(MotorAxisConfig("X", 1, 16))

    def _home_client(self, hit):
        start = b"# 10 000C 0000 0009\r"
        released = b"# 10 0014 0000\r"
        switch = b"# 10 0014 0010\r" if hit else released
        ack = b"@16 ACK 0000\r"
        tail = [switch, start, ack, start] if hit else [b"# 10 0000 A502\r", b"# 10 0014 0040\r"]
        client, serial, _ = self._client([
            released, start, ack, ack, b"# 10 0086\r",
            start, start, start, b"# 10 000C 0000 0000\r", ack, start, switch, *tail,
        ])
        client.config.meas_pos = -97500
        return client, serial

    @mock.patch("rapidpy_common.hardware.time.sleep", return_value=None)
    def test_stalled_lift_reports_move_reply_and_both_words_without_retry(self, _sleep):
        client, serial = self._home_client(hit=False)
        with self.assertRaises(HardwareError) as caught:
            client.home_to_top(MotorAxisConfig("UpDown", 3, 16))
        self.assertEqual(str(caught.exception),
                         "Lift did not move (start 9, end 9). Motor replied # 10 0086; "
                         "polling status 0xA502; internal status 0x0040.")
        self.assertEqual(serial.writes[-2:], [b"@16 0\r\n", b"@16 20\r\n"])
        self.assertEqual(sum(b" 134 " in command for command in serial.writes), 1)
        self.assertNotIn(b"@16 145\r\n", serial.writes)

    @mock.patch("rapidpy_common.hardware.time.sleep", return_value=None)
    def test_short_lift_travel_with_switch_preserves_successful_wire_sequence(self, _sleep):
        client, serial = self._home_client(hit=True)
        self.assertTrue(client.home_to_top(MotorAxisConfig("UpDown", 3, 16)).success)
        self.assertEqual([line.decode().strip() for line in serial.writes], [
            "@16 20", "@16 12 1", "@16 0", "@16 1 65535", "@16 134 195000 96637 4000000 -1 1",
            "@16 12 1", "@16 12 1", "@16 12 1", "@16 12 7", "@16 3 0", "@16 12 1",
            "@16 20", "@16 20", "@16 12 1", "@16 145", "@16 12 1",
        ])

    def test_stalled_slow_retry_keeps_first_read_failure_and_second_word(self):
        client, serial, _ = self._client([b"! 10 0000 0004\r", b"@16 ACK 0040\r"])
        client.check_internal_status = mock.Mock(return_value=0)
        client.read_position = mock.Mock(return_value=0)
        client.move_motor = mock.Mock(side_effect=[
            MoveResult(100, 20, True, "ACK"), MoveResult(100, 39, True, "# 10 0086")])
        with self.assertRaisesRegex(HardwareError, r"start 20, end 39.*# 10 0086.*unavailable.*! 10.*0x0040"):
            client.home_to_top(MotorAxisConfig("UpDown", 3, 16))
        self.assertEqual(len(serial.writes), 2)

    def test_query_records_exact_command_and_cr_terminated_reply(self) -> None:
        client, serial, events = self._client([b"@1 ACK 0000\r"])

        reply = client.query_ascii("@1 0")

        self.assertEqual(reply, "@1 ACK 0000")
        self.assertEqual(serial.writes, [b"@1 0\r\n"])
        self.assertEqual(
            [(direction, payload) for direction, payload, _detail in events],
            [("TX", "@1 0\r\n"), ("RX", "@1 ACK 0000\r")],
        )
        self.assertIn("@1 0", events[-1][2])

    def test_unterminated_partial_reply_fails_closed_and_records_error(self) -> None:
        client, _serial, events = self._client([b"@1 ACK 0000"])

        with self.assertRaisesRegex(HardwareError, "without CR terminator"):
            client.query_ascii("@1 0")

        self.assertEqual([event[0] for event in events], ["TX", "ERROR"])
        self.assertEqual(events[-1][1], "@1 ACK 0000")
        self.assertIn("@1 0", events[-1][2])

    def test_non_ascii_reply_fails_closed_and_records_error(self) -> None:
        client, _serial, events = self._client([b"@1 ACK \xff\r"])

        with self.assertRaisesRegex(HardwareError, "not valid ASCII"):
            client.query_ascii("@1 0")

        self.assertEqual([event[0] for event in events], ["TX", "ERROR"])
        self.assertIn("not valid ASCII", events[-1][2])

    def test_parse_failure_is_recorded_after_the_raw_reply(self) -> None:
        client, _serial, events = self._client([b"malformed\r"])
        axis = MotorAxisConfig("ChangerX", 1, 1)

        with self.assertRaisesRegex(HardwareError, "not a position ACK"):
            client.read_position(axis)

        self.assertEqual([event[0] for event in events], ["TX", "RX", "ERROR"])
        self.assertEqual(events[1][1], "malformed\r")
        self.assertIn("position parse failed", events[-1][2])

    def test_connect_setup_failure_closes_partially_open_port(self) -> None:
        events: list[tuple[str, str, str]] = []

        class _SetupFailSerial:
            def __init__(self, **kwargs) -> None:
                self.kwargs = kwargs
                self.is_open = True
                self.closed = False
                self.dtr = False
                self.rts = False

            def reset_input_buffer(self) -> None:
                return None

            def reset_output_buffer(self) -> None:
                return None

            def write(self, payload: bytes) -> None:
                del payload
                raise OSError("write unavailable")

            def close(self) -> None:
                self.closed = True
                self.is_open = False

        created: list[_SetupFailSerial] = []

        def _serial_factory(**kwargs):
            serial = _SetupFailSerial(**kwargs)
            created.append(serial)
            return serial

        client = MotorSerialClient(
            trace=lambda direction, payload, detail: events.append(
                (direction, payload, detail)
            )
        )
        with mock.patch("rapidpy_common.hardware.serial.Serial", _serial_factory):
            with self.assertRaisesRegex(OSError, "write unavailable"):
                client.connect("COM3", 9600)

        self.assertTrue(created[0].closed)
        self.assertIsNone(client._serial)
        self.assertFalse(client.is_connected)
        self.assertEqual([event[0] for event in events], ["ERROR", "ERROR"])
        self.assertIn("motor setup", events[-1][2])


if __name__ == "__main__":
    unittest.main()
