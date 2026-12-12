"""The station's six ADwin relay outputs and operator confirmation."""

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .af_relay_settings import (
    AXIAL_RELAY_MASK, TRANSVERSE_RELAY_MASK, relay_migration_settings, station_relay_masks, valid_relay_masks,
)
from .paths import station_data_directory


ROLE_LABELS = {
    "af_common": "AF common (both coils)",
    "axial": "Axial AF",
    "transverse": "Transverse AF",
    "irm": "IRM relay",
    "unused": "Unused",
    "unknown": "Not sure",
}
CONFIRM_WIRING_MESSAGE = "Relay wiring not confirmed - run Relay Wiring Setup in the ADwin tester"


@dataclass(frozen=True)
class RelayWiring:
    roles: tuple[str, ...] = ("af_common", "axial", "transverse", "unused", "unused", "unused")
    confirmed_by: str = ""
    confirmed_utc: str = ""
    source: str = "migration"
    version: int = 1

    def __post_init__(self):
        if not isinstance(self.roles, (tuple, list)) or len(self.roles) != 6:
            raise ValueError("Assign one role to each of the six bits (0 through 5).")
        object.__setattr__(self, "roles", tuple(self.roles))
        if any(not isinstance(role, str) or role not in ROLE_LABELS for role in self.roles):
            raise ValueError("The wiring contains an unknown relay role.")
        if not self.coil_specific("axial") or not self.coil_specific("transverse"):
            raise ValueError("Assign at least one bit to Axial AF and one to Transverse AF.")
        if self.axial_mask == self.transverse_mask or self.irm_mask & self.af_mask:
            raise ValueError("Axial and transverse must differ, and IRM must use separate bits.")
        if type(self.version) is not int or self.version != 1:
            raise ValueError("Relay wiring version is unsupported.")
        if any(not isinstance(value, str) for value in (self.confirmed_by, self.confirmed_utc, self.source)):
            raise ValueError("Relay wiring confirmation details must be text.")
        if self.confirmed_utc:
            self.require_known_roles()
            try:
                timestamp = datetime.fromisoformat(self.confirmed_utc)
                if timestamp.utcoffset() != timezone.utc.utcoffset(None) or self.source != "tester":
                    raise ValueError
            except ValueError as exc:
                raise ValueError("Relay wiring needs a valid UTC confirmation from the ADwin tester.") from exc

    def coil_specific(self, role):
        return sum(1 << bit for bit, assigned in enumerate(self.roles) if assigned == role)

    @property
    def axial_mask(self):
        return self.coil_specific("axial") | self.coil_specific("af_common")

    @property
    def transverse_mask(self):
        return self.coil_specific("transverse") | self.coil_specific("af_common")

    @property
    def af_mask(self):
        return self.axial_mask | self.transverse_mask

    @property
    def irm_mask(self):
        return self.coil_specific("irm")

    @property
    def confirmed(self):
        return bool(self.confirmed_utc)

    def confirmed_in_tester(self, name=""):
        return replace(self, confirmed_by=name.strip(), confirmed_utc=datetime.now(timezone.utc).isoformat(),
                       source="tester")

    def require_known_roles(self):
        bits = ", ".join(str(bit) for bit, role in enumerate(self.roles) if role == "unknown")
        if bits:
            raise ValueError(f"Re-test the unknown relay outputs (bits {bits}) before confirming wiring.")

    def to_dict(self):
        return dict(asdict(self), roles=list(self.roles))

    @classmethod
    def from_masks(cls, axial=AXIAL_RELAY_MASK, transverse=TRANSVERSE_RELAY_MASK):
        if not valid_relay_masks(axial, transverse):
            raise ValueError("Legacy relay masks must be distinct output words in 1 through 63.")
        masks = (("af_common", axial & transverse), ("axial", axial & ~transverse),
                 ("transverse", transverse & ~axial))
        return cls(tuple(next((role for role, mask in masks if mask & (1 << bit)), "unused")
                         for bit in range(6)))


def relay_wiring_path():
    return station_data_directory("station") / "relay_wiring.json"


def _legacy_settings(legacy):
    migration = relay_migration_settings(legacy or {})
    masks = {"AFAxialRelayMask", "AFTransRelayMask", "axial_relay_mask", "transverse_relay_mask", "trans_relay_mask"}
    if migration.keys() & masks:
        return migration
    # A tester with no old presets can still offer the main app's legacy words.
    main = Path(os.environ.get("RAPID_CONFIG") or Path.home() / ".rapid" / "config.json").expanduser()
    paths = [(main, "af_demag")]
    if not os.environ.get("RAPID_STATION_DATA_DIR"):
        paths.extend((Path.home() / name, None) for name in (".rapidpy_af_backend.json", ".rapidpy_adwin_comms.json"))
    for path, section in paths:
        try:
            settings = json.loads(path.read_text(encoding="utf-8"))
            settings = settings.get(section, {}) if section else settings
            candidate = relay_migration_settings(settings)
        except (OSError, ValueError, TypeError, AttributeError):
            continue
        if candidate.keys() & masks:
            return candidate
    return migration


def load_relay_wiring(legacy=None):
    """Read shared wiring, or propose a migration without saving or confirming it."""
    try:
        payload = json.loads(relay_wiring_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        masks = station_relay_masks(_legacy_settings(legacy))
        try:
            return RelayWiring.from_masks(*(int(mask) if isinstance(mask, str) else mask for mask in masks))
        except ValueError as exc:
            raise ValueError(f"Invalid legacy relay wiring. {exc}") from exc
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError(f"Cannot read {relay_wiring_path()}: {exc}") from exc
    try:
        if not isinstance(payload, dict) or "roles" not in payload:
            raise ValueError("Station relay wiring is missing its six output roles.")
        return RelayWiring(**payload)
    except TypeError as exc:
        raise ValueError("Station relay wiring must contain six roles and valid confirmation details.") from exc


def require_confirmed_wiring(wiring):
    if not isinstance(wiring, RelayWiring) or not wiring.confirmed:
        raise ValueError(CONFIRM_WIRING_MESSAGE)


def save_relay_wiring(wiring):
    path = relay_wiring_path()
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                prefix=f".{path.name}.", suffix=".tmp", delete=False) as stream:
            temporary = stream.name
            json.dump(wiring.to_dict(), stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None and os.path.exists(temporary):
            os.unlink(temporary)


def preserve_relay_migration(legacy):
    """Keep a legacy proposal before its original settings are written without masks."""
    if not legacy or relay_wiring_path().exists():
        return
    wiring = load_relay_wiring(legacy)
    if wiring == RelayWiring():
        return
    from .hardware_safety import HardwareSafetyError, HardwareSafetyStore, default_safety_path
    store = HardwareSafetyStore(default_safety_path())
    with store.operation_lease():
        if relay_wiring_path().exists():
            return
        if store.pending() is not None:
            raise HardwareSafetyError("Recover the pending operation before migrating relay settings.")
        save_relay_wiring(wiring)
