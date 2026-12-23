"""Portable notification display settings and owner capability checks."""

import json
import re
from pathlib import Path

from .fleet_api import FleetManagerError
from .guided_install import require

_FIELD = re.compile(r"[a-z][a-z0-9_]{0,47}")
_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
_MAX_FILE = 16384


def _fields(value):
    return (
        isinstance(value, list)
        and len(value) <= 32
        and all(isinstance(x, str) and _FIELD.fullmatch(x) for x in value)
        and len(set(value)) == len(value)
    )


def capabilities(value):
    """Ignore unknown versions and include only advertised public metadata."""
    if (
        not isinstance(value, dict)
        or type(value.get("version")) is not int
        or value["version"] != 1
        or not _fields(value.get("fields"))
        or type(value.get("webhook_keys")) is not bool
    ):
        return None
    return {key: value[key] for key in ("version", "fields", "webhook_keys")}


def validate(value, cap=None):
    if value is None:
        return None
    require(
        isinstance(value, dict)
        and {"version", "fields"} <= value.keys() <= {"version", "fields", "webhook_keys"}
        and type(value["version"]) is int
        and value["version"] == 1
        and _fields(value["fields"]),
        "Use notification format version 1 with an array of unique optional fields.",
    )
    fields = value["fields"]
    if cap is not None:
        require(set(fields) <= set(cap["fields"]), "Choose fields supported by this destination.")
    if "webhook_keys" in value:
        aliases = value["webhook_keys"]
        require(
            (cap is None or cap["webhook_keys"])
            and isinstance(aliases, dict)
            and aliases.keys() <= set(fields)
            and all(isinstance(v, str) and _KEY.fullmatch(v) for v in aliases.values()),
            "Use webhook key names for selected fields on a supported custom webhook.",
        )
        keys = [aliases.get(field, field).lower() for field in fields]
        require(len(set(keys)) == len(keys), "Give each selected field a unique webhook key.")
    return value


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


def read(path):
    try:
        with Path(path).open(encoding="utf-8") as source:
            text = source.read(_MAX_FILE + 1)
        require(len(text) <= _MAX_FILE, "Use a notification format file of up to 16 KiB.")
        return validate(json.loads(text, object_pairs_hook=_unique_keys))
    except (OSError, ValueError) as error:
        raise FleetManagerError("Choose a readable notification format JSON file.") from error
