from __future__ import annotations

import csv
import re
from dataclasses import dataclass

from .errors import ProtocolError

NUMBER_UNIT = re.compile(
    r"^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?)\s*([A-Za-z%]*)\s*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Quantity:
    value: float
    unit: str


def parse_quantity(text: str) -> Quantity:
    match = NUMBER_UNIT.fullmatch(text)
    if not match:
        raise ProtocolError(f"not a numeric quantity: {text!r}")
    return Quantity(float(match.group(1)), match.group(2))


def normalize_state(value: str) -> str:
    states = {"1": "ON", "0": "OFF", "TRUE": "ON", "FALSE": "OFF", "ON": "ON", "OFF": "OFF"}
    try:
        return states[value.strip().upper()]
    except KeyError as exc:
        raise ProtocolError("state must be ON/OFF, true/false, or 1/0") from exc


def csv_tokens(text: str) -> list[str]:
    return [item.strip() for item in next(csv.reader([text], skipinitialspace=True))]


def parse_legacy_response(response: str) -> dict[str, str]:
    """Parse SIGLENT's comma-separated legacy response into a useful map."""
    text = response.strip()
    if not text:
        raise ProtocolError("instrument returned an empty response")
    result: dict[str, str] = {"raw": text}
    channel_match = re.match(r"^(C[12]):", text, re.IGNORECASE)
    if channel_match:
        result["channel"] = channel_match.group(1).upper()
        text = text[channel_match.end():]
    known_headers = (
        "NOISE_ADD", "VOLTSTAT", "VOLTPRT", "CURRPRT", "BSWV", "MDWV",
        "SWWV", "BTWV", "ARWV", "OUTP", "SYNC", "COUP", "ROSC", "FCNT",
        "STL", "WVDT", "EQPHASE", "MODE",
    )
    upper = text.upper()
    header = next((item for item in known_headers if upper.startswith(item)), None)
    if header:
        result["command"] = header
        text = text[len(header):].lstrip(" ,")
    else:
        prefix = re.match(r"^([A-Z_*]+)\s*", text, re.IGNORECASE)
        if prefix:
            result["command"] = prefix.group(1).upper()
            text = text[prefix.end():].lstrip(" ,")
    tokens = csv_tokens(text) if text else []
    if not tokens:
        return result
    if result.get("command") in {"OUTP", "OUTPUT"} and tokens[0].upper() in {"ON", "OFF"}:
        result["STATE"] = tokens.pop(0).upper()
    if result.get("command") == "ROSC" and tokens[0].upper() in {"INT", "EXT"}:
        result["SOURCE"] = tokens.pop(0).upper()
    if result.get("command") == "MODE" and tokens[0].upper() in {
        "PHASELOCKED", "PHASE-LOCKED", "INDEPENDENT",
    }:
        result["STATE"] = tokens.pop(0).upper().replace("-", "")
    if not tokens:
        return result
    # MDWV responses can concatenate the modulation type to the command header.
    first = tokens[0].upper()
    for mode in ("DSBAM", "PWM", "AM", "FM", "PM", "ASK", "FSK", "PSK"):
        if first == mode:
            result["TYPE"] = mode
            tokens = tokens[1:]
            break
    namespace = result.get("TYPE", "")
    known_markers = {"CARR", "AM", "FM", "PM", "PWM", "ASK", "FSK", "PSK", "DSBAM"}
    i = 0
    while i < len(tokens):
        key = tokens[i].strip().upper()
        if key in known_markers and i + 1 < len(tokens):
            # In MDWV the modulation type is a namespace, while CARR always is.
            namespace = key
            i += 1
            continue
        if i + 1 < len(tokens):
            full = f"{namespace}.{key}" if namespace else key
            result[full] = tokens[i + 1].strip()
            i += 2
        else:
            result[f"arg{i}"] = tokens[i].strip()
            i += 1
    return result


def response_value(response: str, parameter: str | None) -> str:
    if parameter is None:
        return response.strip()
    parsed = parse_legacy_response(response)
    target = parameter.upper()
    if target in parsed:
        return parsed[target]
    suffixes = [value for key, value in parsed.items() if key.endswith("." + target)]
    if len(suffixes) == 1:
        return suffixes[0]
    raise ProtocolError(f"response has no unambiguous {parameter} field: {response!r}")
