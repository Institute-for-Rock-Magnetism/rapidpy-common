"""Station AF digital output masks and migration from single-channel settings."""

import logging
from functools import lru_cache


AXIAL_RELAY_MASK = 0b000011
TRANSVERSE_RELAY_MASK = 0b000101
RELAY_MASK_KEYS = ("AFAxialRelayMask", "AFTransRelayMask")
LEGACY_RELAY_KEYS = ("AFAxialRelay", "AFTransRelay", "axial_relay_bit",
                     "transverse_relay_bit", "trans_relay_bit")
RELAY_WIRING_CHANGED = (
    "AF relay wiring changed. Recover with the board rebooted and verify outputs off "
    "before clearing the pending record."
)


@lru_cache(maxsize=1)
def log_legacy_relays_ignored():
    logging.getLogger(__name__).warning(
        "Legacy AF relay channel settings are ignored because the station was rewired."
    )


def station_relay_masks(settings):
    """Read decimal INI/JSON keys or the Python settings field names."""
    if any(key in settings for key in LEGACY_RELAY_KEYS):
        log_legacy_relays_ignored()
    return (
        settings.get(RELAY_MASK_KEYS[0], settings.get("axial_relay_mask", AXIAL_RELAY_MASK)),
        settings.get(RELAY_MASK_KEYS[1], settings.get(
            "transverse_relay_mask", settings.get("trans_relay_mask", TRANSVERSE_RELAY_MASK))),
    )


def relay_migration_settings(settings):
    keys = (*RELAY_MASK_KEYS, *LEGACY_RELAY_KEYS, "axial_relay_mask",
            "transverse_relay_mask", "trans_relay_mask")
    return {key: settings[key] for key in keys if key in settings}


def valid_relay_masks(axial, transverse):
    return (type(axial) is int and type(transverse) is int
            and 1 <= axial <= 63 and 1 <= transverse <= 63 and axial != transverse)


def has_legacy_relay_profile(profile):
    return isinstance(profile, dict) and (
        any(key in profile for key in LEGACY_RELAY_KEYS)
        or any(has_legacy_relay_profile(value) for value in profile.values())
    )


def relay_mask_bits(mask):
    return "+".join(str(bit) for bit in range(6) if mask & (1 << bit)) or "none"
