"""Filesystem paths for data and evidence written by RapidPy tools."""
import os
from pathlib import Path


def absolute_io_path(path: str | Path) -> Path:
    """Return an absolute path with Windows extended-length support."""
    absolute = os.path.abspath(path)
    if os.name != "nt" or absolute.startswith(("\\\\?\\", "\\\\.\\")):
        return Path(absolute)
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def station_data_directory(*parts: str) -> Path:
    """Fixed per-user RAPID station folder (never a temporary or unpack folder).

    Windows: %LOCALAPPDATA%\\RAPID\\<parts>; elsewhere $XDG_STATE_HOME/rapid/<parts>.
    RAPID_STATION_DATA_DIR overrides the root (tests, portable installs).
    The folder is created on first use.
    """
    override = os.environ.get("RAPID_STATION_DATA_DIR", "").strip()
    if override:
        root = Path(override).expanduser()
    elif os.name == "nt":
        root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "RAPID"
    else:
        root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "rapid"
    folder = root.joinpath(*parts)
    folder.mkdir(parents=True, exist_ok=True)
    return folder
