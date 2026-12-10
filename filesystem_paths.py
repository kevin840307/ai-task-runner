"""Cross-platform filesystem paths for file I/O."""
from __future__ import annotations

import os
from pathlib import Path


def windows_extended_path(path: Path | str) -> Path:
    value = Path(path)
    if os.name != "nt" or not value.is_absolute():
        return value
    text = str(value)
    if text.startswith("\\\\?\\"):
        return value
    if text.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + text[2:])
    return Path("\\\\?\\" + text)


def io_path(path: Path | str) -> Path:
    value = Path(path)
    if os.name != "nt":
        return value
    text = str(value)
    if text.startswith("\\\\?\\") or not value.is_absolute() or len(text) < 240:
        return value
    return windows_extended_path(value)
