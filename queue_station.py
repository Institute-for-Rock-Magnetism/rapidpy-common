"""Accepted station geometry for blank-holder and specimen transfer planning.

This module performs no hardware I/O. Queue workers must obtain fresh position
readbacks and persist their transfer stage before commanding motion.
"""
from dataclasses import dataclass
import math

XY_REACH_STEPS = .1
XY_CUP_STEPS = .2  # Which cup the table is at. Cups are over two steps apart.


def _integer(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be an integer.")
    if isinstance(value, int):
        return value
    if not math.isfinite(value) or int(value) != value:
        raise ValueError(f"{name} must be an integer.")
    return int(value)


@dataclass(frozen=True)
class QueueStationGeometry:
    calibration_source: str
    use_xy_table: bool
    slot_min: int
    slot_max: int
    hole_slot: int
    one_step: float
    xy_positions: tuple = ()
    xy_home: tuple = ()

    def __post_init__(self):
        if not isinstance(self.calibration_source, str) or not self.calibration_source.strip():
            raise ValueError("Accepted station calibration is required for queue transfers.")
        if type(self.use_xy_table) is not bool:
            raise ValueError("The station table mode must be explicit.")
        for name in ("slot_min", "slot_max", "hole_slot"):
            object.__setattr__(self, name, _integer(getattr(self, name), name))
        if self.slot_min < 1 or self.slot_max < self.slot_min or self.hole_slot < 1:
            raise ValueError("Invalid station slot range or empty-hole calibration.")
        if (isinstance(self.one_step, bool) or not isinstance(self.one_step, (int, float))
                or not math.isfinite(self.one_step) or self.one_step == 0):
            raise ValueError("Finite nonzero changer counts per slot are required.")
        if self.use_xy_table:
            if not self.slot_min <= self.hole_slot <= self.slot_max:
                raise ValueError("The XY empty hole must be within the accepted slot range.")
        elif self.slot_min != 1:
            # VB6 wraps using SlotMax, not SlotMax - SlotMin + 1. Do not silently
            # reinterpret an unsupported chain origin as a different station.
            raise ValueError("Legacy chain geometry requires SlotMin = 1.")
        elif self.hole_slot > self.slot_max:
            raise ValueError("The chain has no calibrated empty holes.")
        elif self.slot_max > 32767:
            raise ValueError("Chain slot labels must fit the legacy signed 16-bit slot range.")
        positions = []
        for entry in self.xy_positions:
            if not isinstance(entry, (tuple, list)) or len(entry) != 3:
                raise ValueError('XY slots require a slot and two controller coordinates.')
            slot, x, y = (_integer(value, 'XY coordinate') for value in entry)
            if not self.slot_min <= slot <= self.slot_max or any(not -(2**31) <= value < 2**31 for value in (x, y)):
                raise ValueError('XY coordinates exceed the accepted station/controller range.')
            positions.append((slot, x, y))
        if len({entry[0] for entry in positions}) != len(positions):
            raise ValueError('Duplicate XY slot calibration.')
        object.__setattr__(self, 'xy_positions', tuple(sorted(positions)))
        home = tuple(_integer(value, 'XY home') for value in self.xy_home)
        if home and (len(home) != 2 or any(not -(2**31) <= value < 2**31 for value in home)):
            raise ValueError('XY home requires two signed controller counts.')
        object.__setattr__(self, 'xy_home', home)

    @classmethod
    def from_config(cls, config, *, use_xy_table):
        from rapidpy_common.motor_config import build_motor_controller_config
        if not config.motor_station.calibration_source:
            raise ValueError("Accepted station calibration is required for queue transfers.")
        controller = build_motor_controller_config(config)
        station = config.motor_station
        if type(station.use_xy_table) is not bool or station.use_xy_table is not use_xy_table:
            raise ValueError('Queue table mode differs from the imported station.')
        coordinates = []
        if use_xy_table:
            if not station.xy_positions or not isinstance(station.xy_home, (list, tuple)) or len(station.xy_home) != 2:
                raise ValueError('Accepted XY home and per-slot coordinates are required.')
            for value in station.xy_home:
                if not -(2**31) <= _integer(value, 'XY home') < 2**31:
                    raise ValueError('Invalid XY home controller counts.')
            for key, values in station.xy_positions.items():
                if not isinstance(key, str) or not key.isdecimal() or str(int(key)) != key:
                    raise ValueError('XY slot keys must be canonical positive integers.')
                if not isinstance(values, (list, tuple)) or len(values) != 2:
                    raise ValueError('XY slots require both controller coordinates.')
                coordinates.append((int(key), *values))
        return cls(config.motor_station.calibration_source, use_xy_table,
                   controller.slot_min, controller.slot_max,
                   config.motor_station.hole_slot, controller.one_step, tuple(coordinates),
                   tuple(station.xy_home) if use_xy_table else ())

    def is_empty(self, slot):
        slot = _integer(slot, "slot")
        if not self.slot_min <= slot <= self.slot_max:
            return False
        return slot == self.hole_slot if self.use_xy_table else slot % self.hole_slot == 0

    def specimen_slot(self, slot):
        slot = _integer(slot, "specimen slot")
        if not self.slot_min <= slot <= self.slot_max or self.is_empty(slot):
            raise ValueError("A specimen must occupy a registered nonempty slot.")
        return slot

    def nearest_empty(self, current_slot):
        current_slot = _integer(current_slot, "current slot")
        if not self.slot_min <= current_slot <= self.slot_max:
            raise ValueError("Current changer position is outside the accepted station range.")
        if self.use_xy_table:
            return self.hole_slot
        # The adjacent holes and the two wrap endpoints cover both directions.
        # Keep the search bounded even for a very large imported slot range.
        lower = current_slot // self.hole_slot * self.hole_slot
        candidates = {self.hole_slot, self.slot_max // self.hole_slot * self.hole_slot}
        candidates.update(slot for slot in (lower, lower + self.hole_slot)
                          if self.slot_min <= slot <= self.slot_max)
        return min(candidates, key=lambda slot: (
            min((slot - current_slot) % self.slot_max, (current_slot - slot) % self.slot_max),
            (slot - current_slot) % self.slot_max))

    def resolve_holder(self, marker, *, current_slot):
        marker = _integer(marker, "holder marker")
        if marker == 0:
            return self.nearest_empty(current_slot)
        if not self.is_empty(marker):
            raise ValueError("Holder measurement requires a calibrated empty hole.")
        return marker

    def slot_from_counts(self, counts, *, alignment_offset=0):
        if self.use_xy_table:
            raise ValueError('XY slot verification requires both calibrated axis readbacks.')
        counts = _integer(counts, "changer position")
        if not -(2 ** 31) <= counts < 2 ** 31:
            raise ValueError("Changer readback exceeds signed 32-bit controller limits.")
        return self._aligned_chain_slot(counts, alignment_offset)

    def xy_target(self, slot):
        slot = _integer(slot, 'XY slot')
        if not self.use_xy_table:
            raise ValueError('A chain station has no XY slot targets.')
        for candidate, x, y in self.xy_positions:
            if candidate == slot:
                return x, y
        raise ValueError('The requested XY slot has no accepted coordinate pair.')

    def xy_reach(self):
        """Counts within which X and Y count as at a hole: 10% of OneStep.

        About 100 counts or 1.3 mm, as XYZ Control uses. Short moves settle about
        40 counts off on the station. VB6 retries above 2% but never rejects a
        landing (its check compares unset variables)."""
        return abs(self.one_step) * XY_REACH_STEPS

    def xy_cup_reach(self):
        """Counts within which a stopped table is identified as at a cup."""
        return abs(self.one_step) * XY_CUP_STEPS

    def slot_from_xy_counts(self, x, y):
        """The one cup within 20% of OneStep, about 200 counts, in both X and Y.

        On 31 Dec 2026 normal moves landed up to 58 counts off. VB6 accepts 1,000."""
        if not self.use_xy_table:
            raise ValueError('A chain station requires its chain position readback.')
        x, y = _integer(x, 'X readback'), _integer(y, 'Y readback')
        if any(not -(2**31) <= value < 2**31 for value in (x, y)):
            raise ValueError('XY readback exceeds signed 32-bit controller limits.')
        reach = self.xy_cup_reach()
        matches = [slot for slot, target_x, target_y in self.xy_positions
                   if abs(x - target_x) <= reach and abs(y - target_y) <= reach]
        if len(matches) != 1:
            raise ValueError('XY readback must identify exactly one calibrated slot.')
        return matches[0]

    def verify_empty_xy_readback(self, target, x, y):
        if not self.is_empty(target):
            raise ValueError('XY target is not the calibrated empty hole.')
        self.xy_target(target)
        actual = self.slot_from_xy_counts(x, y)
        if actual != target:
            raise ValueError('XY readbacks do not match the requested empty hole.')
        return actual

    def verify_empty_readback(self, target, counts):
        target = _integer(target, "empty-hole target")
        if not self.is_empty(target):
            raise ValueError("Motion target is not a calibrated empty hole.")
        actual = self.slot_from_counts(counts)
        if actual != target:
            raise ValueError("Changer readback does not match the requested empty hole.")
        return actual

    def chain_reference_counts(self, slot, alignment_offset):
        """Controller coordinates for an operator-identified physical chain slot."""
        return self._chain_target_counts(self._chain_slot_position(slot, alignment_offset))

    def _chain_slot_position(self, slot, alignment_offset):
        slot = _integer(slot, 'chain slot')
        if self.use_xy_table or not self.slot_min <= slot <= self.slot_max:
            raise ValueError('A registered chain slot is required.')
        counts = (slot % self.slot_max) * self.one_step
        if not self.is_empty(slot):
            counts += alignment_offset * self.one_step
        return counts

    @staticmethod
    def _chain_target_counts(counts):
        # Relabel uses the opposite count as a controller parameter.
        if not math.isfinite(counts) or not -2**31 < math.floor(counts) < 2**31:
            raise ValueError('Chain target exceeds the signed controller count range.')
        return math.floor(counts)

    def chain_target(self, slot, current_position, alignment_offset):
        """Seek the closest equivalent position on the calibrated chain loop."""
        target = self._chain_slot_position(slot, alignment_offset)
        current_position = _integer(current_position, 'chain position')
        self._chain_target_counts(current_position)
        loop = abs(self.slot_max * self.one_step)
        if not math.isfinite(loop):
            raise ValueError('Chain travel exceeds the controller count range.')
        travel = math.fmod(target - current_position, loop)
        if abs(travel) > loop / 2:
            travel -= math.copysign(loop, travel)
        return self._chain_target_counts(current_position + travel)

    def _aligned_chain_slot(self, counts, alignment_offset):
        nominal = counts / self.one_step
        if not math.isfinite(nominal):
            raise ValueError('Changer calibration cannot resolve this readback.')
        candidates = []
        for shift, expect_empty in ((0, True), (alignment_offset, False)):
            unshifted = (nominal - shift) % self.slot_max
            nearest = round(unshifted)
            slot = nearest % self.slot_max or self.slot_max
            if abs(unshifted - nearest) <= .02 and self.is_empty(slot) is expect_empty:
                candidates.append(slot)
        if len(candidates) != 1:
            raise ValueError('Chain readback must identify exactly one calibrated slot.')
        return candidates[0]

    def slot_from_positions(self, positions, *, alignment_offset=0):
        if self.use_xy_table:
            return self.slot_from_xy_counts(positions['changer_x'], positions['changer_y'])
        return self.slot_from_counts(positions['changer_x'], alignment_offset=alignment_offset)
