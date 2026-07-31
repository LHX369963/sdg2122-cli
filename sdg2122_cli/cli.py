from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Sequence

from .catalog import (
    COMMANDS, get_command, render_action, render_query, render_write,
)
from .errors import ProtocolError, Sdg2122Error
from .parsing import (
    normalize_state, parse_legacy_response, parse_quantity, response_value,
)
from .transport import (
    LibusbUsbtmc, LinuxUsbtmc, choose_device, cycle_usb_port,
    discover_devices, reconfigure_usb_device, repair_libusb_interface,
    reset_usb_device,
)

SERIAL = "SDG2XCAC2R0658"
DESTRUCTIVE_ACTIONS = {"ieee.reset"}
FREQUENCY_LIMITS = {
    "SINE": 120e6, "SQUARE": 25e6, "RAMP": 1e6,
    "PULSE": 25e6, "ARB": 20e6,
}
SI_PREFIXES = {
    "": 1.0,
    "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9,
    "m": 1e-3, "u": 1e-6, "U": 1e-6,
    "n": 1e-9, "N": 1e-9, "p": 1e-12, "P": 1e-12,
}
NEGATIVE_QUANTITY_OPTIONS = {
    "--offset", "--phase", "--start-phase", "--trigger",
    "--deviation", "--depth",
}
NEGATIVE_POSITIONAL_SENTINEL = "__SDG2122_NEGATIVE__"
POST_HARM_QUIET_SECONDS = 10.0
HARM_CLEAR_SETTLE_SECONDS = 10.0
HARM_TONE_CREATE_SETTLE_SECONDS = 10.0
HARM_PHASE_SETTLE_SECONDS = 2.0


def _add_connection(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--device", help="USBTMC node (automatic SDG2122X selection by default)")
    parser.add_argument("--serial", help="select the USB descriptor serial")
    parser.add_argument("--timeout", type=int, default=10000, help="USBTMC timeout in milliseconds")
    parser.add_argument("--command-delay", type=float, default=30.0, help="delay after commands in milliseconds")
    parser.add_argument("--clear-on-open", action="store_true", help="issue USBTMC CLEAR (off by default: tested firmware rejects it)")
    parser.add_argument("--no-eom", action="store_true", help="do not enable USBTMC EOM handling")
    parser.add_argument(
        "--backend", choices=("auto", "libusb", "kernel"), default="auto",
        help="transport backend (auto selects libusb for the tested SDG2122X firmware)",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sdg2122",
        description="Guarded SIGLENT SDG2122X USBTMC CLI",
    )
    _add_connection(parser)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="list attached SIGLENT USBTMC instruments")
    sub.add_parser("info", help="query authoritative identity and USB selection")
    sub.add_parser("config", help="query a practical two-channel snapshot")
    recover = sub.add_parser(
        "recover",
        help="run layered unattended USB/SCPI recovery",
    )
    recover.add_argument("--attempts", type=int, default=3)
    recover.add_argument(
        "--probe-only", action="store_true",
        help="probe health without changing USB state",
    )
    recover.add_argument(
        "--instrument-reset", action="store_true",
        help="also attempt confirmed SCPI *RST before USB resets",
    )
    recover.add_argument(
        "--yes", action="store_true",
        help="confirm that --instrument-reset may discard generator settings",
    )
    recover.add_argument(
        "--usb-reset", action="store_true",
        help=argparse.SUPPRESS,
    )
    recover.add_argument(
        "--port-cycle", action="store_true",
        help="also disconnect/reconnect the Linux USB port (usually needs root)",
    )
    recover.add_argument(
        "--port-off-seconds", type=float, default=2.0,
    )
    recover.add_argument(
        "--power-cycle-helper", type=Path,
        help="absolute executable called with the USB serial as final fallback",
    )
    recover.add_argument(
        "--power-cycle-timeout", type=float, default=120.0,
    )
    recover.add_argument(
        "--wait-seconds", type=float, default=15.0,
        help="maximum rediscovery wait after a port/external power cycle",
    )

    commands = sub.add_parser("commands", help="inspect the typed programming-guide catalog")
    csub = commands.add_subparsers(dest="commands_command", required=True)
    clist = csub.add_parser("list")
    clist.add_argument("--section", help="section or name/description filter")
    clist.add_argument("--queryable", action="store_true")
    clist.add_argument("--writable", action="store_true")
    cshow = csub.add_parser("show")
    cshow.add_argument("name")
    csub.add_parser("audit", help="summarize catalog coverage")

    get = sub.add_parser("get", help="query a catalog command")
    get.add_argument("name")
    get.add_argument("--channel", type=int, choices=(1, 2))
    get.add_argument("--json", action="store_true")

    setp = sub.add_parser("set", help="write a catalog command and verify readback")
    setp.add_argument("name")
    setp.add_argument("value")
    setp.add_argument("--channel", type=int, choices=(1, 2))
    setp.add_argument("--no-verify", action="store_true")

    action = sub.add_parser("action", help="execute a catalog action")
    action.add_argument("name")
    action.add_argument("--channel", type=int, choices=(1, 2))
    action.add_argument("--yes", action="store_true")

    raw = sub.add_parser("raw", help="send one arbitrary command")
    raw.add_argument("instrument_command")
    raw.add_argument("--read", action="store_true")
    raw.add_argument("--max-bytes", type=int, default=32 * 1024 * 1024)
    raw.add_argument("--output", type=Path)

    batch = sub.add_parser("batch", help="execute command lines from a file or '-'")
    batch.add_argument("file")

    output = sub.add_parser("output", help="configure and verify one output channel")
    output.add_argument("--channel", type=int, required=True, choices=(1, 2))
    output.add_argument("--waveform", choices=("sine", "square", "ramp", "pulse", "noise", "arb", "dc"))
    output.add_argument("--frequency")
    output.add_argument("--amplitude")
    output.add_argument("--offset")
    output.add_argument("--phase")
    output.add_argument("--duty")
    output.add_argument("--symmetry")
    output.add_argument("--width")
    output.add_argument("--rise")
    output.add_argument("--fall")
    output.add_argument("--load", default=None, help="HZ or 50..100000 ohms")
    output.add_argument("--polarity", choices=("NOR", "INVT"))
    state = output.add_mutually_exclusive_group()
    state.add_argument("--enable", action="store_true")
    state.add_argument("--disable", action="store_true")

    harmonic = sub.add_parser(
        "harmonic-apply",
        help="atomically configure one sine plus verified 2nd..16th harmonics",
    )
    harmonic.add_argument("--channel", type=int, required=True, choices=(1, 2))
    harmonic.add_argument("--frequency", required=True)
    harmonic.add_argument("--fundamental-amplitude", required=True)
    harmonic.add_argument("--offset", default="0V")
    harmonic.add_argument("--phase", default="0")
    harmonic.add_argument("--load", required=True, help="HZ or 50..100000 ohms")
    harmonic.add_argument(
        "--tone", action="append", default=[], metavar="ORDER:AMPLITUDE:PHASE",
        help="repeat for each harmonic; amplitude is Vpp and phase is degrees",
    )
    hstate = harmonic.add_mutually_exclusive_group(required=True)
    hstate.add_argument("--enable", action="store_true")
    hstate.add_argument("--disable", action="store_true")
    harmonic.add_argument(
        "--hold-seconds", type=float,
        help="with --enable, keep output on in this USB session, then turn it off",
    )

    mod = sub.add_parser("modulate", help="configure AM/FM/PM/PWM/ASK/FSK/PSK/DSBAM")
    mod.add_argument("type", choices=("am", "fm", "pm", "pwm", "ask", "fsk", "psk", "dsbam"))
    mod.add_argument("--channel", type=int, required=True, choices=(1, 2))
    mod.add_argument("--source", choices=("INT", "EXT"), default="INT")
    mod.add_argument("--shape", choices=("SINE", "SQUARE", "TRIANGLE", "UPRAMP", "DNRAMP", "NOISE", "ARB"))
    mod.add_argument("--frequency")
    mod.add_argument("--depth")
    mod.add_argument("--deviation")
    mod.add_argument("--hop-frequency")
    mstate = mod.add_mutually_exclusive_group(required=True)
    mstate.add_argument("--enable", action="store_true")
    mstate.add_argument("--disable", action="store_true")

    sweep = sub.add_parser("sweep-config", help="configure frequency sweep")
    sweep.add_argument("--channel", type=int, required=True, choices=(1, 2))
    sweep.add_argument("--start")
    sweep.add_argument("--stop")
    sweep.add_argument("--time")
    sweep.add_argument("--spacing", choices=("LINE", "LOG"))
    sweep.add_argument("--direction", choices=("UP", "DOWN"))
    sweep.add_argument("--trigger-source", choices=("INT", "EXT", "MAN"))
    swstate = sweep.add_mutually_exclusive_group(required=True)
    swstate.add_argument("--enable", action="store_true")
    swstate.add_argument("--disable", action="store_true")

    burst = sub.add_parser("burst-config", help="configure N-cycle or gated burst")
    burst.add_argument("--channel", type=int, required=True, choices=(1, 2))
    burst.add_argument("--mode", choices=("NCYC", "GATE"))
    burst.add_argument("--cycles")
    burst.add_argument("--period")
    burst.add_argument("--start-phase")
    burst.add_argument("--delay")
    burst.add_argument("--trigger-source", choices=("INT", "EXT", "MAN"))
    bstate = burst.add_mutually_exclusive_group(required=True)
    bstate.add_argument("--enable", action="store_true")
    bstate.add_argument("--disable", action="store_true")

    phase = sub.add_parser(
        "phase-align",
        help="equalize the live phases of both outputs",
    )
    phase.add_argument("--yes", action="store_true", help="confirm immediate phase change")

    counter = sub.add_parser("counter", help="configure or read the frequency counter")
    counter.add_argument("--enable", action="store_true")
    counter.add_argument("--disable", action="store_true")
    counter.add_argument("--reference")
    counter.add_argument("--trigger")
    counter.add_argument("--coupling", choices=("AC", "DC"))
    counter.add_argument("--hfr", choices=("ON", "OFF"))

    arb = sub.add_parser("arb", help="select, list, or upload arbitrary waveforms")
    asub = arb.add_subparsers(dest="arb_command", required=True)
    alist = asub.add_parser("list")
    alist.add_argument("--user", action="store_true")
    aselect = asub.add_parser("select")
    aselect.add_argument("name")
    aselect.add_argument("--channel", type=int, required=True, choices=(1, 2))
    return parser


@contextmanager
def _session(args):
    device = choose_device(args.device, args.serial)
    backend = args.backend
    transport = (
        LibusbUsbtmc
        if backend == "libusb" or (backend == "auto" and device.product_id == "ee38")
        else LinuxUsbtmc
    )
    with transport(
        device,
        timeout_ms=args.timeout,
        command_delay_ms=args.command_delay,
        clear_on_open=args.clear_on_open,
        eom_enable=not args.no_eom,
    ) as instrument:
        yield instrument


def _json(value) -> None:
    print(json.dumps(value, indent=2, sort_keys=True))


def _query_snapshot(instrument: LinuxUsbtmc) -> dict:
    snapshot: dict = {"identity": instrument.query_text("*IDN?"), "channels": {}}
    for channel in (1, 2):
        snapshot["channels"][f"C{channel}"] = {
            "output": parse_legacy_response(instrument.query_text(f"C{channel}:OUTP?")),
            "wave": parse_legacy_response(instrument.query_text(f"C{channel}:BSWV?")),
            "modulation": parse_legacy_response(instrument.query_text(f"C{channel}:MDWV?")),
            "sweep": parse_legacy_response(instrument.query_text(f"C{channel}:SWWV?")),
            "burst": parse_legacy_response(instrument.query_text(f"C{channel}:BTWV?")),
        }
    snapshot["clock"] = parse_legacy_response(instrument.query_text("ROSC?"))
    snapshot["phase_mode"] = parse_legacy_response(instrument.query_text("MODE?"))
    snapshot["counter"] = parse_legacy_response(instrument.query_text("FCNT?"))
    return snapshot


def _equivalent(expected: str, actual: str) -> bool:
    if expected.strip().upper() == actual.strip().upper():
        return True
    try:
        a, b = _base_quantity(expected), _base_quantity(actual)
        return math.isclose(a, b, rel_tol=2e-6, abs_tol=1e-12)
    except ProtocolError:
        return False


def _base_quantity(text: str) -> float:
    q = parse_quantity(text)
    unit = q.unit
    unit_upper = unit.upper()
    aliases = (
        "VRMS", "VPP", "V", "HZ", "S", "%", "OHM",
        "DBM", "DBC", "PPM",
    )
    suffix = next((item for item in aliases if unit_upper.endswith(item)), "")
    prefix = unit[:-len(suffix)] if suffix else unit
    if prefix not in SI_PREFIXES:
        raise ProtocolError(f"unsupported SI prefix/unit in {text!r}")
    return q.value * SI_PREFIXES[prefix]


def _canonical_value(spec, value: str) -> str:
    """Render quantities as base-unit NR3 values.

    The tested firmware silently interpreted mixed-case suffixes such as
    ``1kHz`` as ``1 Hz``. Catalog enums and nonnumeric values are preserved;
    numeric quantities are sent without a suffix so the programming guide's
    documented default unit applies.
    """
    if spec.name == "phase.mode" and value.strip().upper() == "PHASELOCKED":
        return "PHASE-LOCKED"
    if spec.choices:
        return value
    try:
        number = _base_quantity(value)
    except ProtocolError:
        return value
    if not math.isfinite(number):
        raise ProtocolError(f"{spec.name} requires a finite numeric value")
    if number == 0:
        number = 0.0
    return f"{number:.15g}"


def _extract_spec_value(spec, response: str) -> str:
    if spec.name == "output.state":
        return parse_legacy_response(response)["STATE"]
    if spec.name == "clock.source":
        parsed = parse_legacy_response(response)
        for key in ("arg0", "SOURCE", "SRC"):
            if key in parsed:
                return parsed[key]
    if spec.parameter is None:
        parsed = parse_legacy_response(response)
        if "arg0" in parsed:
            return parsed["arg0"]
        return response
    # Nested grouped parameters use the final field in readback maps.
    parsed = parse_legacy_response(response)
    nested = spec.parameter.replace(",", ".").upper()
    if nested in parsed:
        return parsed[nested]
    return response_value(response, spec.parameter.split(",")[-1])


def _query_retry_known_stale(instrument: LinuxUsbtmc, command: str) -> str:
    last: Sdg2122Error | None = None
    for _ in range(4):
        try:
            return instrument.query_text(command)
        except Sdg2122Error as exc:
            if "stale response" not in str(exc):
                raise
            last = exc
    assert last is not None
    raise last


def _set_verified(instrument: LinuxUsbtmc, name: str, value: str, channel: int | None) -> dict:
    spec = get_command(name)
    canonical = _canonical_value(spec, value)
    wire_value = (
        _arb_wire_index(canonical, channel)
        if spec.name == "arb.index" else canonical
    )
    rendered = render_write(spec, wire_value, channel)
    instrument.write(rendered)
    response = _query_retry_known_stale(
        instrument, render_query(spec, channel)
    )
    if spec.name == "harmonic.config":
        actual, equivalent = _harmonic_config_readback(value, response)
    else:
        actual = _extract_spec_value(spec, response)
        equivalent = _equivalent(value, actual)
    if not equivalent:
        raise ProtocolError(
            f"{name} readback mismatch: requested {value!r}, got {actual!r}; response={response!r}"
        )
    return {
        "command": rendered, "requested": value, "canonical": canonical,
        "actual": actual, "response": response,
    }


def _arb_wire_index(value: str, channel: int | None) -> str:
    """Map catalog indices around the channel-2 firmware table defect."""
    try:
        index = int(value)
    except ValueError as exc:
        raise ProtocolError("arb.index must be an integer") from exc
    if not 1 <= index <= 196:
        raise ProtocolError("arb.index must be 1..196")
    if channel == 2:
        if 29 <= index <= 31:
            raise ProtocolError(
                f"built-in arbitrary waveform M{index} is unavailable on "
                "channel 2 of the tested firmware"
            )
        if index >= 32:
            # C2's write-side table omits M29..M31, but ARWV? reports the
            # global STL catalog index. Subtract three only on the wire.
            return str(index - 3)
    return str(index)


def _harmonic_config_readback(requested: str, response: str) -> tuple[str, bool]:
    fields = [item.strip() for item in requested.split(",")]
    if len(fields) not in {3, 5}:
        raise ProtocolError(
            "harmonic.config expects ORDER,HARMAMP|HARMDBC,VALUE"
            "[,HARMPHASE,DEGREES]"
        )
    unit = fields[1].upper()
    if unit not in {"HARMAMP", "HARMDBC"}:
        raise ProtocolError("harmonic.config unit must be HARMAMP or HARMDBC")
    if len(fields) == 5 and fields[3].upper() != "HARMPHASE":
        raise ProtocolError("harmonic.config fourth field must be HARMPHASE")
    parsed = parse_legacy_response(response)
    required = ("HARMORDER", unit)
    if any(name not in parsed for name in required):
        return response, False
    equivalent = (
        _equivalent(fields[0], parsed["HARMORDER"])
        and _equivalent(fields[2], parsed[unit])
    )
    rendered = f"{parsed['HARMORDER']},{unit},{parsed[unit]}"
    if len(fields) == 5:
        if "HARMPHASE" not in parsed:
            return response, False
        equivalent = equivalent and _equivalent(
            fields[4], parsed["HARMPHASE"],
        )
        rendered += f",HARMPHASE,{parsed['HARMPHASE']}"
    return rendered, equivalent


def _validate_output(args) -> None:
    return _validate_output_against_state(args, {}, {})


def _validate_output_against_state(
    args, output_state: dict[str, str], wave_state: dict[str, str],
) -> None:
    wave = (
        args.waveform.upper() if args.waveform
        else wave_state.get("WVTP", "").upper()
    )
    frequency = args.frequency or wave_state.get("FRQ")
    if frequency and wave not in {"NOISE", "DC", ""}:
        hz = _base_quantity(frequency)
        limit = FREQUENCY_LIMITS.get(wave)
        if hz < 1e-6 or (limit and hz > limit):
            raise ProtocolError(
                f"{wave} frequency must be 1 uHz..{limit:g} Hz"
            )
    supplied = {
        "frequency": args.frequency, "amplitude": args.amplitude,
        "offset": args.offset, "phase": args.phase, "duty": args.duty,
        "symmetry": args.symmetry, "width": args.width,
        "rise": args.rise, "fall": args.fall,
    }
    allowed = {
        "SINE": {"frequency", "amplitude", "offset", "phase"},
        "SQUARE": {"frequency", "amplitude", "offset", "phase", "duty"},
        "RAMP": {"frequency", "amplitude", "offset", "phase", "symmetry"},
        "PULSE": {
            "frequency", "amplitude", "offset", "duty",
            "width", "rise", "fall",
        },
        "ARB": {"frequency", "amplitude", "offset", "phase"},
        "NOISE": set(),
        "DC": {"offset"},
    }
    invalid = sorted(
        name for name, value in supplied.items()
        if value is not None and wave in allowed and name not in allowed[wave]
    )
    if invalid:
        raise ProtocolError(
            f"{wave} does not support: {', '.join(invalid)}"
        )

    load = (args.load or output_state.get("LOAD", "")).upper()
    if load in {"HIGHZ", "INF", "INFINITY"}:
        load = "HZ"
    if load and load != "HZ":
        ohms = _base_quantity(load)
        if not 50 <= ohms <= 100000:
            raise ProtocolError("load must be HZ or 50..100000 ohms")
    high_z = load in {"", "HZ"}

    amplitude = args.amplitude or wave_state.get("AMP")
    offset = args.offset or wave_state.get("OFST")
    if wave == "DC":
        amplitude = None
    vpp = _base_quantity(amplitude) if amplitude else 0.0
    offset_v = _base_quantity(offset) if offset else 0.0
    maximum = 20.0 if high_z else 10.0
    minimum = 0.002 if high_z else 0.001
    if amplitude and not minimum <= vpp <= maximum:
        raise ProtocolError(
            f"amplitude must be {minimum:g}..{maximum:g} Vpp for the selected load"
        )
    rail = 10.0 if high_z else 5.0
    excursion = abs(offset_v) + vpp / 2
    if excursion > rail + 1e-12:
        raise ProtocolError(
            f"offset plus half amplitude is {excursion:g} V, exceeding the "
            f"{rail:g} V selected-load rail"
        )

    for label, value in (
        ("phase", args.phase), ("duty", args.duty), ("symmetry", args.symmetry),
    ):
        if value is None:
            continue
        number = _base_quantity(value)
        upper = 360.0 if label == "phase" else 100.0
        if not 0 <= number <= upper:
            raise ProtocolError(f"{label} must be 0..{upper:g}")
    if args.duty is not None and frequency and wave in {"SQUARE", "PULSE"}:
        hz = _base_quantity(frequency)
        minimum_duty = min(50.0, 16.3e-9 * hz * 100)
        duty = _base_quantity(args.duty)
        if not minimum_duty <= duty <= 100 - minimum_duty:
            raise ProtocolError(
                f"{wave} duty at {hz:g} Hz must be "
                f"{minimum_duty:.9g}..{100 - minimum_duty:.9g} percent"
            )
    for label, value in (
        ("width", args.width), ("rise", args.rise), ("fall", args.fall),
    ):
        if value is None:
            continue
        seconds = _base_quantity(value)
        minimum = 16.3e-9 if label == "width" else 8.4e-9
        if not minimum <= seconds <= 22.4:
            raise ProtocolError(
                f"{label} must be {minimum:g}..22.4 seconds"
            )


def _run_output(instrument: LinuxUsbtmc, args) -> dict:
    channel = args.channel
    original_output_response = instrument.query_text(f"C{channel}:OUTP?")
    original_wave_response = instrument.query_text(f"C{channel}:BSWV?")
    original_output = parse_legacy_response(original_output_response)
    original_wave = parse_legacy_response(original_wave_response)
    _validate_output_against_state(args, original_output, original_wave)
    changes = []
    # OUTP LOAD changes the SDG's amplitude readback convention immediately:
    # switching HZ -> 50 halves the displayed BSWV AMP while preserving the
    # physical open-circuit voltage.  Apply the requested load before writing
    # amplitude/offset so the final BSWV value is expressed in the requested
    # load convention rather than being silently rescaled afterwards.
    pairs = (
        ("output.load", "HZ" if args.load and args.load.upper() in {"HIGHZ", "INF", "INFINITY"} else args.load),
        ("wave.type", args.waveform.upper() if args.waveform else None),
        ("wave.frequency", args.frequency),
        ("wave.amplitude", args.amplitude),
        ("wave.offset", args.offset),
        ("wave.phase", args.phase),
        ("wave.duty", args.duty),
        ("wave.symmetry", args.symmetry),
        ("output.polarity", args.polarity),
    )
    for name, value in pairs:
        if value is not None:
            changes.append(_set_verified(instrument, name, value, channel))
    if any(value is not None for value in (args.width, args.rise, args.fall)):
        effective_wave = parse_legacy_response(
            instrument.query_text(f"C{channel}:BSWV?")
        )
        for name, value in _pulse_timing_order(args, effective_wave):
            if value is not None:
                changes.append(_set_verified(instrument, name, value, channel))
    if args.disable:
        changes.append(_set_verified(instrument, "output.state", "OFF", channel))
    elif args.enable:
        if args.load is None:
            raise ProtocolError("--enable requires an explicit --load (normally HZ for a 1 Mohm scope)")
        changes.append(_set_verified(instrument, "output.state", "ON", channel))
    return {
        "channel": channel,
        "before": {"output": original_output, "wave": original_wave},
        "changes": changes,
        "readback": {
            "output": parse_legacy_response(instrument.query_text(f"C{channel}:OUTP?")),
            "wave": parse_legacy_response(instrument.query_text(f"C{channel}:BSWV?")),
        },
    }


def _parse_harmonic_tones(values: Sequence[str]) -> list[dict]:
    tones: list[dict] = []
    orders: set[int] = set()
    for text in values:
        fields = text.split(":")
        if len(fields) != 3:
            raise ProtocolError(
                "--tone must be ORDER:AMPLITUDE:PHASE, for example 8:0.6V:0"
            )
        try:
            order = int(fields[0])
        except ValueError as exc:
            raise ProtocolError("harmonic order must be an integer") from exc
        if not 2 <= order <= 16:
            raise ProtocolError(
                "harmonic order must be 2..16 for repeatable unattended use"
            )
        if order in orders:
            raise ProtocolError(f"duplicate harmonic order {order}")
        amplitude = _base_quantity(fields[1])
        phase = _base_quantity(fields[2])
        if not math.isfinite(amplitude) or amplitude <= 0:
            raise ProtocolError("harmonic amplitude must be finite and positive")
        if not math.isfinite(phase) or not 0 <= phase <= 360:
            raise ProtocolError("harmonic phase must be 0..360 degrees")
        if not phase.is_integer():
            raise ProtocolError(
                "harmonic phase must use the SDG2000X integer-degree grid"
            )
        orders.add(order)
        tones.append({
            "order": order,
            "amplitude_vpp": amplitude,
            "phase_deg": phase,
        })
    return sorted(tones, key=lambda item: item["order"])


def _run_harmonic_apply(instrument: LinuxUsbtmc, args) -> dict:
    """Apply a complete harmonic waveform in one USBTMC session."""
    tones = _parse_harmonic_tones(args.tone)
    if args.hold_seconds is not None:
        if not args.enable:
            raise ProtocolError("--hold-seconds requires --enable")
        if (
            not math.isfinite(args.hold_seconds)
            or args.hold_seconds < POST_HARM_QUIET_SECONDS
        ):
            raise ProtocolError(
                f"--hold-seconds must be at least "
                f"{POST_HARM_QUIET_SECONDS:g} seconds"
            )
    output_args = argparse.Namespace(
        waveform="sine", frequency=args.frequency,
        amplitude=args.fundamental_amplitude, offset=args.offset,
        phase=args.phase, duty=None, symmetry=None, width=None,
        rise=None, fall=None, load=args.load, polarity=None,
    )
    _validate_output(output_args)
    load = "HZ" if args.load.upper() in {"HIGHZ", "INF", "INFINITY"} else args.load
    fundamental_vpp = _base_quantity(args.fundamental_amplitude)
    offset_v = _base_quantity(args.offset)
    rail = 10.0 if load.upper() == "HZ" else 5.0
    worst_peak = abs(offset_v) + fundamental_vpp / 2
    worst_peak += sum(tone["amplitude_vpp"] / 2 for tone in tones)
    if worst_peak > rail + 1e-12:
        raise ProtocolError(
            f"sum of component peaks plus offset is {worst_peak:g} V, "
            f"exceeding the {rail:g} V selected-load rail"
        )

    channel = args.channel
    writes: list[str] = []

    def write(command: str, *, harmonic: bool = False) -> None:
        instrument.write(command)
        writes.append(command)
        if harmonic:
            # The tested firmware needs breathing room between HARM writes,
            # but does not tolerate a HARM? query after each one.
            time.sleep(0.12)

    # Mute first. Any partial failure therefore leaves the output off.  Do not
    # combine multiple BSWV fields in one write: connected diagnosis showed
    # that this old firmware accepts that write but wedges on the next query.
    for name, value in (
        ("output.state", "OFF"),
        ("output.load", load),
        # Build the harmonic table from a zero-phase reference. On 39R7,
        # creating a lower-order entry while the fundamental already has a
        # nonzero phase can be acknowledged yet leave that entry absent.
        ("wave.phase", "0"),
        ("wave.type", "SINE"),
        ("wave.frequency", args.frequency),
        ("wave.amplitude", args.fundamental_amplitude),
        ("wave.offset", args.offset),
    ):
        spec = get_command(name)
        command = render_write(
            spec, _canonical_value(spec, value), channel
        )
        write(command)

    # Verify the complete stable base/output state once before entering HARM
    # mode. The old path queried after every scalar write and then queried the
    # same snapshots again here, adding several seconds without more evidence.
    # Connected diagnosis showed that querying OUTP? after the complete HARM
    # transaction can wedge this firmware even though the same query is sound
    # here.
    output_response = instrument.query_text(f"C{channel}:OUTP?")
    wave_response = instrument.query_text(f"C{channel}:BSWV?")
    output = parse_legacy_response(output_response)
    wave = parse_legacy_response(wave_response)
    expected = {
        "STATE": "OFF",
        "LOAD": load,
        "WVTP": "SINE",
        "FRQ": args.frequency,
        "AMP": args.fundamental_amplitude,
        "OFST": args.offset,
        "PHSE": "0",
    }
    actual = {
        "STATE": output.get("STATE", ""),
        "LOAD": output.get("LOAD", ""),
        "WVTP": wave.get("WVTP", ""),
        "FRQ": wave.get("FRQ", ""),
        "AMP": wave.get("AMP", ""),
        "OFST": wave.get("OFST", ""),
        "PHSE": wave.get("PHSE", ""),
    }
    mismatches = {
        key: {"requested": value, "actual": actual[key]}
        for key, value in expected.items()
        if not _equivalent(value, actual[key])
    }
    if mismatches:
        raise ProtocolError(
            f"harmonic-apply base/output readback mismatch: {mismatches}"
        )

    def harmonic_write(name: str, value: str) -> None:
        spec = get_command(name)
        write(
            render_write(spec, _canonical_value(spec, value), channel),
            harmonic=True,
        )

    harmonic_write("harmonic.state", "OFF")
    harmonic_write("harmonic.type", "ALL")
    for order in range(2, 17):
        harmonic_write(
            "harmonic.config",
            f"{order},HARMAMP,0,HARMPHASE,0",
        )
    # Clearing through order 16 starts a firmware table-commit blackout.
    # Writes for a lower target order sent immediately afterwards can be
    # acknowledged yet discarded (physically leaving only the fundamental).
    # Clearing the complete 2..16 table has a measured ~10 s blackout. Early
    # queries do not shorten it and can queue a duplicate delayed response, so
    # use one fixed clear barrier and do not poll during it. Prove identity
    # only after the full barrier; that query is also the firmware handshake
    # needed before the first target entry is accepted.
    time.sleep(HARM_CLEAR_SETTLE_SECONDS)
    clear_identity = instrument.query_text("*IDN?")
    if "SDG2122X" not in clear_identity:
        raise ProtocolError(
            f"unexpected identity after HARM clear settle: {clear_identity!r}"
        )
    tone_identities = []
    for tone in tones:
        harmonic_write(
            "harmonic.config",
            f"{tone['order']},HARMAMP,{tone['amplitude_vpp']:.15g},"
            "HARMPHASE,0",
        )
        # Creating a nonzero entry is another full table rebuild. A shorter
        # wait was acknowledged but physically produced only the fundamental.
        time.sleep(HARM_TONE_CREATE_SETTLE_SECONDS)
        tone_identity = instrument.query_text("*IDN?")
        if "SDG2122X" not in tone_identity:
            raise ProtocolError(
                f"unexpected identity after harmonic order "
                f"{tone['order']} settle: {tone_identity!r}"
            )
        tone_identities.append(tone_identity)
    phase_identities = []
    for tone in tones:
        if tone["phase_deg"] == 0:
            continue
        harmonic_write(
            "harmonic.config",
            f"{tone['order']},HARMAMP,{tone['amplitude_vpp']:.15g},"
            f"HARMPHASE,{tone['phase_deg']:.15g}",
        )
        # Updating an entry that already exists commits much faster than
        # creating it. Connected scope validation passed with this 2 s stage.
        time.sleep(HARM_PHASE_SETTLE_SECONDS)
        phase_identity = instrument.query_text("*IDN?")
        if "SDG2122X" not in phase_identity:
            raise ProtocolError(
                f"unexpected identity after harmonic order "
                f"{tone['order']} phase settle: {phase_identity!r}"
            )
        phase_identities.append(phase_identity)
    phase_spec = get_command("wave.phase")
    phase_command = render_write(
        phase_spec, _canonical_value(phase_spec, args.phase), channel
    )
    write(phase_command)
    phase_response = _query_retry_known_stale(
        instrument, f"C{channel}:BSWV?"
    )
    wave = parse_legacy_response(phase_response)
    if not _equivalent(args.phase, wave.get("PHSE", "")):
        # 39R7 can discard the first base-phase write even after the final
        # tone's identity handshake. The BSWV read above completes that last
        # transition, so retry the write once immediately rather than adding
        # another unconditional delay to every successful transaction.
        write(phase_command)
        phase_response = _query_retry_known_stale(
            instrument, f"C{channel}:BSWV?"
        )
        wave = parse_legacy_response(phase_response)
    if not _equivalent(args.phase, wave.get("PHSE", "")):
        raise ProtocolError(
            f"wave.phase readback mismatch: requested {args.phase!r}, "
            f"got {wave.get('PHSE', '')!r}; response={phase_response!r}"
        )
    identity = instrument.query_text("*IDN?")
    if "SDG2122X" not in identity:
        raise ProtocolError(
            f"unexpected identity after HARM stages: {identity!r}"
        )
    if args.enable:
        # Arm harmonic synthesis while the analog output is muted, then turn
        # the output on. Each table write above has already completed its
        # blackout and passed an identity probe.
        harmonic_write("harmonic.state", "ON")
        write(render_write(get_command("output.state"), "ON", channel))
        if args.hold_seconds is not None:
            time.sleep(args.hold_seconds)
            write(render_write(get_command("output.state"), "OFF", channel))
            harmonic_write("harmonic.state", "OFF")
        identity = instrument.query_text("*IDN?")
        if "SDG2122X" not in identity:
            raise ProtocolError(
                f"unexpected identity after HARM settle: {identity!r}"
            )
        if args.hold_seconds is not None:
            final_output = parse_legacy_response(
                instrument.query_text(f"C{channel}:OUTP?")
            )
            if final_output.get("STATE") != "OFF":
                raise ProtocolError(
                    "output did not read back OFF after harmonic hold"
                )
    else:
        # The final target write has already passed its recovery probe.
        pass
    return {
        "channel": channel,
        "writes": writes,
        "tones": tones,
        "readback": {"output": output, "wave": wave},
        "requested_final_output_state": (
            "OFF_AFTER_HOLD" if args.hold_seconds is not None
            else "ON" if args.enable else "OFF"
        ),
        "post_harmonic_readback": (
            "skipped: tested firmware can wedge on queries after HARM writes"
        ),
        "post_harmonic_identity": identity,
        "post_clear_identity": clear_identity,
        "post_tone_identities": tone_identities,
        "post_phase_identities": phase_identities,
    }


def _pulse_timing_order(args, wave_state: dict[str, str]) -> tuple[tuple[str, str | None], ...]:
    """Order coupled pulse fields without normalization against stale state."""
    width_first = False
    if args.width is not None and wave_state.get("WIDTH"):
        width_first = (
            _base_quantity(args.width)
            > _base_quantity(wave_state["WIDTH"])
        )
    edges = (("wave.rise", args.rise), ("wave.fall", args.fall))
    width = (("wave.width", args.width),)
    return width + edges if width_first else edges + width


def _set_many(instrument, channel: int | None, pairs: Sequence[tuple[str, str | None]]) -> list[dict]:
    return [
        _set_verified(instrument, name, value, channel)
        for name, value in pairs if name is not None and value is not None
    ]


def _configure_mode_muted(
    instrument, channel: int, state_name: str, configure,
) -> list[dict]:
    """Configure a live mode without exposing transitional parameters."""
    output = parse_legacy_response(instrument.query_text(f"C{channel}:OUTP?"))
    was_enabled = output.get("STATE") == "ON"
    changes: list[dict] = []
    if was_enabled:
        changes.append(_set_verified(
            instrument, "output.state", "OFF", channel,
        ))
    try:
        changes.extend(configure())
    except Exception:
        try:
            _set_verified(instrument, state_name, "OFF", channel)
        except Exception:
            pass
        # Deliberately leave the output muted after any partial configuration.
        raise
    if was_enabled:
        changes.append(_set_verified(
            instrument, "output.state", "ON", channel,
        ))
    return changes


def _run_modulation(instrument, args) -> dict:
    channel, mode = args.channel, args.type.upper()
    if not args.disable:
        _validate_modulation(
            args,
            parse_legacy_response(instrument.query_text(f"C{channel}:BSWV?")),
        )
    if args.disable:
        changes = [_set_verified(instrument, "modulation.state", "OFF", channel)]
    else:
        def configure():
            # The guide requires modulation to be active before accessing its
            # type-specific fields.
            instrument.write(f"C{channel}:MDWV {mode}")
            configured = [{"command": f"C{channel}:MDWV {mode}"}]
            configured.append(_set_verified(
                instrument, "modulation.state", "ON", channel,
            ))
            configured.extend(_set_many(instrument, channel, [
                (f"modulation.{mode.lower()}.source", args.source),
                (f"modulation.{mode.lower()}.shape", args.shape),
                (f"modulation.{mode.lower()}.frequency", args.frequency),
                ("modulation.am.depth" if mode == "AM" else
                 "modulation.fm.deviation" if mode == "FM" else
                 "modulation.pm.deviation" if mode == "PM" else
                 "modulation.pwm.deviation" if mode == "PWM" else None, args.depth or args.deviation),
                ("modulation.fsk.hop_frequency" if mode == "FSK" else None, args.hop_frequency),
            ]))
            return configured
        changes = _configure_mode_muted(
            instrument, channel, "modulation.state", configure,
        )
    return {"channel": channel, "type": mode, "changes": changes,
            "readback": parse_legacy_response(instrument.query_text(f"C{channel}:MDWV?"))}


def _validate_modulation(args, wave_state: dict[str, str]) -> None:
    mode = args.type.upper()
    carrier = wave_state.get("WVTP", "").upper()
    allowed_carriers = {
        "AM": {"SINE", "SQUARE", "RAMP", "ARB"},
        "FM": {"SINE", "SQUARE", "RAMP", "ARB"},
        "PM": {"SINE", "SQUARE", "RAMP", "ARB"},
        "DSBAM": {"SINE", "SQUARE", "RAMP", "ARB"},
        "ASK": {"SINE", "SQUARE", "RAMP", "ARB"},
        "FSK": {"SINE", "SQUARE", "RAMP", "ARB"},
        "PSK": {"SINE", "SQUARE", "RAMP", "ARB"},
        "PWM": {"PULSE"},
    }
    if carrier not in allowed_carriers[mode]:
        raise ProtocolError(
            f"{mode} does not support the current {carrier or 'unknown'} carrier"
        )
    keyed = mode in {"ASK", "FSK", "PSK"}
    if args.source not in {"INT", "EXT"}:
        raise ProtocolError(
            f"{mode} source must be INT or EXT on the tested SDG2122X firmware"
        )
    if keyed and args.shape is not None:
        raise ProtocolError(f"{mode} uses fixed square keying and has no --shape")
    if args.source != "INT" and (args.shape is not None or args.frequency is not None):
        raise ProtocolError(
            "--shape and --frequency require --source INT"
        )
    if args.shape == "NOISE" and args.frequency is not None:
        raise ProtocolError("NOISE modulation shape has no frequency parameter")
    if args.frequency is not None:
        frequency = _base_quantity(args.frequency)
        if not 1e-3 <= frequency <= 1e6:
            raise ProtocolError("modulation frequency must be 1 mHz..1 MHz")
        if mode == "FM" and wave_state.get("FRQ"):
            carrier_frequency = _base_quantity(wave_state["FRQ"])
            if frequency > carrier_frequency:
                raise ProtocolError(
                    "FM modulation frequency cannot exceed the carrier frequency"
                )
    special = {
        "AM": ("depth",),
        "FM": ("deviation",),
        "PM": ("deviation",),
        "PWM": ("deviation",),
        "FSK": ("hop_frequency",),
    }.get(mode, ())
    supplied = {
        "depth": args.depth,
        "deviation": args.deviation,
        "hop_frequency": args.hop_frequency,
    }
    invalid = sorted(
        name for name, value in supplied.items()
        if value is not None and name not in special
    )
    if invalid:
        raise ProtocolError(
            f"{mode} does not support: {', '.join(name.replace('_', '-') for name in invalid)}"
        )
    if args.depth is not None and not 0 <= _base_quantity(args.depth) <= 120:
        raise ProtocolError("AM depth must be 0..120 percent")
    if mode == "PM" and args.deviation is not None:
        if not 0 <= _base_quantity(args.deviation) <= 360:
            raise ProtocolError("PM deviation must be 0..360 degrees")
    if mode in {"FM", "PWM"} and args.deviation is not None:
        if _base_quantity(args.deviation) < 0:
            raise ProtocolError(f"{mode} deviation cannot be negative")
    if args.hop_frequency is not None:
        hop = _base_quantity(args.hop_frequency)
        limit = FREQUENCY_LIMITS.get(carrier)
        if hop < 1e-3 or (limit is not None and hop > limit):
            raise ProtocolError(
                f"FSK hop frequency must be 1 mHz..{limit:g} Hz"
            )


def _run_sweep(instrument, args) -> dict:
    if not args.disable:
        _validate_sweep(
            args,
            parse_legacy_response(instrument.query_text(
                f"C{args.channel}:BSWV?"
            )),
        )
    pairs = [
        ("sweep.start", args.start), ("sweep.stop", args.stop),
        ("sweep.time", args.time), ("sweep.spacing", args.spacing),
        ("sweep.direction", args.direction), ("sweep.trigger_source", args.trigger_source),
    ]
    if args.disable:
        changes = [_set_verified(
            instrument, "sweep.state", "OFF", args.channel,
        )]
    else:
        def configure():
            configured = [_set_verified(
                instrument, "sweep.state", "ON", args.channel,
            )]
            configured.extend(_set_many(instrument, args.channel, pairs))
            return configured
        changes = _configure_mode_muted(
            instrument, args.channel, "sweep.state", configure,
        )
    return {"changes": changes, "readback": parse_legacy_response(instrument.query_text(f"C{args.channel}:SWWV?"))}


def _run_burst(instrument, args) -> dict:
    if not args.disable:
        _validate_burst(args)
    pairs = [
        # Period/delay fields are contextual. Establish mode and trigger
        # source before writing their dependent values.
        ("burst.mode", args.mode),
        ("burst.trigger_source", args.trigger_source),
        ("burst.cycles", args.cycles),
        ("burst.period", args.period), ("burst.start_phase", args.start_phase),
        ("burst.delay", args.delay),
    ]
    if args.disable:
        changes = [_set_verified(
            instrument, "burst.state", "OFF", args.channel,
        )]
    else:
        def configure():
            configured = [_set_verified(
                instrument, "burst.state", "ON", args.channel,
            )]
            configured.extend(_set_many(instrument, args.channel, pairs))
            return configured
        changes = _configure_mode_muted(
            instrument, args.channel, "burst.state", configure,
        )
    return {"changes": changes, "readback": parse_legacy_response(instrument.query_text(f"C{args.channel}:BTWV?"))}


def _validate_sweep(args, wave_state: dict[str, str]) -> None:
    carrier = wave_state.get("WVTP", "").upper()
    if carrier not in {"SINE", "SQUARE", "RAMP", "ARB"}:
        raise ProtocolError(
            f"sweep does not support the current {carrier or 'unknown'} carrier"
        )
    limit = FREQUENCY_LIMITS.get(carrier)
    endpoints = []
    for label, value in (("start", args.start), ("stop", args.stop)):
        if value is None:
            endpoints.append(None)
            continue
        frequency = _base_quantity(value)
        if frequency < 1e-6 or (limit is not None and frequency > limit):
            raise ProtocolError(
                f"sweep {label} must be 1 uHz..{limit:g} Hz"
            )
        endpoints.append(frequency)
    if all(value is not None for value in endpoints):
        if endpoints[0] >= endpoints[1]:
            raise ProtocolError("sweep start must be below stop")
    if args.time is not None:
        seconds = _base_quantity(args.time)
        if not 1e-3 <= seconds <= 500:
            raise ProtocolError("sweep time must be 1 ms..500 seconds")


def _validate_burst(args) -> None:
    if args.mode == "GATE" and any(
        value is not None for value in (args.cycles, args.period, args.delay)
    ):
        raise ProtocolError(
            "GATE mode does not accept --cycles, --period, or --delay"
        )
    if args.cycles is not None and args.cycles.upper() != "INF":
        try:
            cycles = int(args.cycles)
        except ValueError as exc:
            raise ProtocolError("burst cycles must be integer 1..1000000 or INF") from exc
        if not 1 <= cycles <= 1_000_000:
            raise ProtocolError("burst cycles must be integer 1..1000000 or INF")
    if args.period is not None:
        period = _base_quantity(args.period)
        if not 1e-6 <= period <= 1000:
            raise ProtocolError("burst period must be 1 us..1000 seconds")
    if args.start_phase is not None:
        phase = _base_quantity(args.start_phase)
        if not -360 <= phase <= 360:
            raise ProtocolError("burst start phase must be -360..360 degrees")
    if args.delay is not None:
        delay = _base_quantity(args.delay)
        if not 544e-9 <= delay <= 1:
            raise ProtocolError(
                "burst delay must be 544 ns..1 second on tested firmware"
            )


def _built_in_arb_index(response: str, requested: str) -> str | None:
    """Resolve a case-insensitive built-in waveform name from an STL reply."""
    for index, name in re.findall(
        r"(?:^|,)\s*M(\d+)\s*,\s*([^,]+)", response.removeprefix("STL"),
    ):
        if name.strip().casefold() == requested.strip().casefold():
            return index
    return None


def _run_arb(instrument, args):
    if args.arb_command == "list":
        command = "STL? USER" if args.user else "STL? BUILDIN"
        return {"command": command, "response": instrument.query_text(command, max_bytes=16 * 1024 * 1024)}
    if args.arb_command == "select":
        if args.name.isdigit():
            return _set_verified(instrument, "arb.index", args.name, args.channel)
        catalog = instrument.query_text("STL? BUILDIN", max_bytes=16 * 1024 * 1024)
        index = _built_in_arb_index(catalog, args.name)
        if index is not None:
            result = _set_verified(instrument, "arb.index", index, args.channel)
            result["name"] = args.name
            result["built_in"] = True
            return result
        return _set_verified(instrument, "arb.name", args.name, args.channel)
    raise ProtocolError(f"unsupported arbitrary-wave operation {args.arb_command!r}")


def _run_batch(instrument, lines) -> None:
    for line_number, line in enumerate(lines, 1):
        command = line.strip()
        if not command or command.startswith("#"):
            continue
        try:
            if "?" in command.split(" ", 1)[0]:
                print(instrument.query_text(command))
            else:
                instrument.write(command)
        except Sdg2122Error as exc:
            raise ProtocolError(f"batch line {line_number}: {exc}") from exc


def _transport_for(device, backend: str):
    return (
        LibusbUsbtmc
        if backend == "libusb" or (
            backend == "auto" and device.product_id == "ee38"
        )
        else LinuxUsbtmc
    )


def _recovery_probe(args, device) -> str:
    transport = _transport_for(device, args.backend)
    with transport(
        device, timeout_ms=args.timeout,
        command_delay_ms=args.command_delay,
        clear_on_open=False, eom_enable=not args.no_eom,
    ) as instrument:
        return instrument.query_text("*IDN?", retries=0)


def _recovery_safe_off(args, device) -> list[dict]:
    """Put both connected outputs in the bench's deterministic safe state."""
    transport = _transport_for(device, args.backend)
    changes = []
    with transport(
        device, timeout_ms=args.timeout,
        command_delay_ms=args.command_delay,
        clear_on_open=False, eom_enable=not args.no_eom,
    ) as instrument:
        for channel in (1, 2):
            changes.append(_set_verified(
                instrument, "output.state", "OFF", channel,
            ))
            changes.append(_set_verified(
                instrument, "output.load", "HZ", channel,
            ))
    return changes


def _send_scpi_reset(args, device) -> dict:
    transport = _transport_for(device, args.backend)
    with transport(
        device, timeout_ms=args.timeout,
        command_delay_ms=args.command_delay,
        clear_on_open=False, eom_enable=not args.no_eom,
    ) as instrument:
        # Mute first when the command path is partly alive; *RST follows only
        # after both OFF writes were accepted by the transport.
        instrument.write("C1:OUTP OFF")
        instrument.write("C2:OUTP OFF")
        instrument.write("*RST")
    return {"method": "scpi_reset", "completed": True}


def _rediscover(
    args, timeout_seconds: float, serial: str | None = None,
):
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    last_error = None
    selected_serial = serial or args.serial
    selected_path = None if selected_serial else args.device
    while True:
        try:
            return choose_device(selected_path, selected_serial)
        except Sdg2122Error as exc:
            last_error = exc
        if time.monotonic() >= deadline:
            raise ProtocolError(
                f"device did not reappear before timeout: {last_error}"
            )
        time.sleep(0.25)


def _run_power_cycle_helper(args, serial: str) -> dict:
    helper = args.power_cycle_helper
    if helper is None:
        raise ProtocolError("no power-cycle helper configured")
    if not helper.is_absolute():
        raise ProtocolError("--power-cycle-helper must be an absolute path")
    if not helper.is_file() or not os.access(helper, os.X_OK):
        raise ProtocolError(
            f"power-cycle helper is not executable: {helper}"
        )
    try:
        completed = subprocess.run(
            [str(helper), serial],
            text=True, capture_output=True, check=False,
            timeout=args.power_cycle_timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProtocolError(
            f"power-cycle helper timed out after {args.power_cycle_timeout:g}s"
        ) from exc
    except OSError as exc:
        raise ProtocolError(
            f"cannot execute power-cycle helper {helper}: {exc}"
        ) from exc
    result = {
        "method": "power_cycle_helper",
        "helper": str(helper), "returncode": completed.returncode,
        "stdout": completed.stdout[-4096:],
        "stderr": completed.stderr[-4096:],
    }
    if completed.returncode:
        raise ProtocolError(
            f"power-cycle helper failed with exit {completed.returncode}: "
            f"{completed.stderr.strip()}"
        )
    result["completed"] = True
    return result


def _run_recovery(args) -> int:
    if args.attempts < 1:
        raise ProtocolError("--attempts must be at least 1")
    if args.wait_seconds < 0:
        raise ProtocolError("--wait-seconds cannot be negative")
    if args.power_cycle_timeout <= 0:
        raise ProtocolError("--power-cycle-timeout must be positive")
    if args.instrument_reset and not args.yes:
        raise ProtocolError(
            "--instrument-reset discards generator settings; rerun with --yes"
        )
    if args.probe_only and args.instrument_reset:
        raise ProtocolError(
            "--probe-only cannot be combined with --instrument-reset"
        )
    device = choose_device(args.device, args.serial)
    report: dict = {
        "healthy": False, "serial": device.serial,
        "initial_path": str(device.path), "stages": [],
    }

    def probe(
        label: str, attempts: int = 1, *, safe_off: bool = False,
    ) -> str | None:
        nonlocal device
        for attempt in range(1, attempts + 1):
            try:
                identity = _recovery_probe(args, device)
                stage = {
                    "stage": label, "attempt": attempt,
                    "healthy": True, "identity": identity,
                }
                if safe_off:
                    stage["safe_off"] = _recovery_safe_off(args, device)
                report["stages"].append(stage)
                report["healthy"] = True
                report["identity"] = identity
                return identity
            except Sdg2122Error as exc:
                report["stages"].append({
                    "stage": label, "attempt": attempt,
                    "healthy": False, "error": str(exc),
                })
        return None

    initially_healthy = probe("probe", args.attempts)
    if initially_healthy and not args.instrument_reset:
        _json(report)
        return 0
    if initially_healthy:
        # An explicitly requested *RST must be followed by fresh health and
        # safe-output verification; the pre-reset identity is only evidence.
        report["healthy"] = False
        report.pop("identity", None)
    if args.probe_only:
        report["recovery_attempted"] = False
        report["recommendation"] = "run full recover to attempt repair"
        _json(report)
        return 2

    if args.instrument_reset:
        try:
            result = _send_scpi_reset(args, device)
            report["stages"].append({"stage": "scpi_reset", **result})
        except Sdg2122Error as exc:
            report["stages"].append({
                "stage": "scpi_reset", "completed": False,
                "error": str(exc),
            })
        time.sleep(3.0)
        try:
            device = _rediscover(args, 3.0, device.serial)
            if probe("scpi_reset_probe", safe_off=True):
                report["final_path"] = str(device.path)
                _json(report)
                return 0
        except Sdg2122Error as exc:
            report["stages"].append({
                "stage": "scpi_reset_rediscover",
                "healthy": False, "error": str(exc),
            })

    for label, operation in (
        ("interface_repair", lambda: repair_libusb_interface(
            device, timeout_ms=min(args.timeout, 3000),
        )),
        ("reconfigure", lambda: reconfigure_usb_device(
            device, timeout_ms=min(args.timeout, 3000),
        )),
        ("usb_device_reset", lambda: {
            "method": "usb_device_reset",
            "node": str(reset_usb_device(device)),
            "completed": True,
        }),
    ):
        try:
            result = operation()
            report["stages"].append({"stage": label, **result})
        except Sdg2122Error as exc:
            report["stages"].append({
                "stage": label, "completed": False, "error": str(exc),
            })
        time.sleep(1.0 if label != "usb_device_reset" else 2.0)
        try:
            device = _rediscover(args, 3.0, device.serial)
        except Sdg2122Error as exc:
            report["stages"].append({
                "stage": f"{label}_rediscover",
                "healthy": False, "error": str(exc),
            })
            continue
        if probe(f"{label}_probe", safe_off=True):
            report["final_path"] = str(device.path)
            _json(report)
            return 0

    if args.port_cycle:
        try:
            result = cycle_usb_port(
                device, off_seconds=args.port_off_seconds,
            )
            report["stages"].append({"stage": "port_cycle", **result})
            device = _rediscover(
                args, args.wait_seconds, device.serial,
            )
            if probe("port_cycle_probe", safe_off=True):
                report["final_path"] = str(device.path)
                _json(report)
                return 0
        except Sdg2122Error as exc:
            report["stages"].append({
                "stage": "port_cycle", "completed": False,
                "error": str(exc),
            })

    if args.power_cycle_helper is not None:
        try:
            result = _run_power_cycle_helper(args, device.serial)
            report["stages"].append({
                "stage": "power_cycle_helper", **result,
            })
            device = _rediscover(
                args, args.wait_seconds, device.serial,
            )
            if probe("power_cycle_probe", safe_off=True):
                report["final_path"] = str(device.path)
                _json(report)
                return 0
        except Sdg2122Error as exc:
            report["stages"].append({
                "stage": "power_cycle_helper",
                "completed": False, "error": str(exc),
            })

    report["power_cycle_required"] = args.power_cycle_helper is None
    report["recommendation"] = (
        "configure --power-cycle-helper for fully unattended recovery"
        if args.power_cycle_helper is None
        else "external power helper ran but SCPI health did not recover"
    )
    _json(report)
    return 2


def run(args) -> int:
    if args.command == "list":
        _json([asdict(device) | {"path": str(device.path)} for device in discover_devices()])
        return 0
    if args.command == "commands":
        if args.commands_command == "show":
            _json(get_command(args.name).as_dict())
        elif args.commands_command == "audit":
            _json({
                "entries": len(COMMANDS),
                "queryable": sum(s.queryable for s in COMMANDS.values()),
                "writable": sum(s.writable for s in COMMANDS.values()),
                "actions": sum(s.action for s in COMMANDS.values()),
                "sdg2122_compatible": sum(s.sdg2122 for s in COMMANDS.values()),
                "sections": sorted({s.section for s in COMMANDS.values()}),
            })
        else:
            specs = list(COMMANDS.values())
            if args.section:
                needle = args.section.lower()
                specs = [s for s in specs if needle in f"{s.section} {s.name} {s.description}".lower()]
            if args.queryable:
                specs = [s for s in specs if s.queryable]
            if args.writable:
                specs = [s for s in specs if s.writable]
            _json([s.as_dict() for s in specs])
        return 0
    if args.command == "recover":
        return _run_recovery(args)

    with _session(args) as instrument:
        if args.command == "info":
            device = instrument.device
            _json({"identity": instrument.query_text("*IDN?"), "usb": asdict(device) | {"path": str(device.path)}})
        elif args.command == "config":
            _json(_query_snapshot(instrument))
        elif args.command == "get":
            spec = get_command(args.name)
            response = instrument.query_text(render_query(spec, args.channel))
            value = _extract_spec_value(spec, response)
            if args.json:
                _json({"name": spec.name, "value": value, "response": response})
            else:
                print(value)
        elif args.command == "set":
            result = _set_verified(instrument, args.name, args.value, args.channel) if not args.no_verify else {
                "command": render_write(
                    get_command(args.name),
                    _canonical_value(get_command(args.name), args.value),
                    args.channel,
                ),
                "verified": False,
            }
            if args.no_verify:
                instrument.write(result["command"])
            _json(result)
        elif args.command == "action":
            spec = get_command(args.name)
            if spec.name in DESTRUCTIVE_ACTIONS and not args.yes:
                raise ProtocolError(f"{spec.name} requires --yes")
            command = render_action(spec, args.channel)
            instrument.write(command)
            _json({"command": command})
        elif args.command == "raw":
            if args.read:
                data = instrument.query(args.instrument_command, max_bytes=args.max_bytes)
                if args.output:
                    args.output.write_bytes(data)
                    _json({"output": str(args.output), "bytes": len(data)})
                else:
                    sys.stdout.buffer.write(data)
                    if not data.endswith(b"\n"):
                        sys.stdout.buffer.write(b"\n")
            else:
                instrument.write(args.instrument_command)
        elif args.command == "batch":
            if args.file == "-":
                _run_batch(instrument, sys.stdin)
            else:
                with Path(args.file).open() as handle:
                    _run_batch(instrument, handle)
        elif args.command == "output":
            _json(_run_output(instrument, args))
        elif args.command == "harmonic-apply":
            _json(_run_harmonic_apply(instrument, args))
        elif args.command == "modulate":
            _json(_run_modulation(instrument, args))
        elif args.command == "sweep-config":
            _json(_run_sweep(instrument, args))
        elif args.command == "burst-config":
            _json(_run_burst(instrument, args))
        elif args.command == "phase-align":
            if not args.yes:
                raise ProtocolError(
                    "phase-align reconfigures both live channels immediately; "
                    "rerun with --yes"
                )
            instrument.write("EQPHASE")
            _json({"command": "EQPHASE"})
        elif args.command == "counter":
            if args.trigger is not None:
                trigger = _base_quantity(args.trigger)
                if not -2.5 <= trigger <= 1.5:
                    raise ProtocolError(
                        "counter trigger must be -2.5..1.5 V on tested firmware"
                    )
            changes = _set_many(instrument, None, [
                ("counter.reference", args.reference), ("counter.trigger", args.trigger),
                ("counter.coupling", args.coupling), ("counter.hfr", args.hfr),
                ("counter.state", "ON" if args.enable else "OFF" if args.disable else None),
            ])
            _json({"changes": changes, "readback": parse_legacy_response(instrument.query_text("FCNT?"))})
        elif args.command == "arb":
            _json(_run_arb(instrument, args))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    try:
        incoming = list(sys.argv[1:] if argv is None else argv)
        normalized = _normalize_negative_quantity_args(incoming)
        parsed = parser.parse_args(normalized)
        if (
            getattr(parsed, "command", None) == "set"
            and parsed.value.startswith(NEGATIVE_POSITIONAL_SENTINEL)
        ):
            parsed.value = "-" + parsed.value.removeprefix(
                NEGATIVE_POSITIONAL_SENTINEL
            )
        return run(parsed)
    except (Sdg2122Error, OSError) as exc:
        print(f"sdg2122: error: {exc}", file=sys.stderr)
        return 2


def _normalize_negative_quantity_args(argv: list[str]) -> list[str]:
    """Let suffixed negative quantities follow argparse options.

    Argparse accepts ``-9`` as a numeric-looking value but mistakes ``-9V`` for
    another option. Joining only known quantity options as ``--offset=-9V``
    preserves ordinary option parsing and makes documented unit syntax work.
    """
    normalized: list[str] = []
    try:
        set_index = argv.index("set")
    except ValueError:
        set_index = -1
    set_value_index = set_index + 2 if set_index >= 0 else -1
    index = 0
    while index < len(argv):
        item = argv[index]
        if (
            index == set_value_index
            and re.fullmatch(
                r"-\d+(?:\.\d*)?(?:[eE][+-]?\d+)?[A-Za-z%]*", item,
            )
        ):
            normalized.append(NEGATIVE_POSITIONAL_SENTINEL + item[1:])
            index += 1
            continue
        if (
            item in NEGATIVE_QUANTITY_OPTIONS
            and index + 1 < len(argv)
            and re.fullmatch(
                r"-\d+(?:\.\d*)?(?:[eE][+-]?\d+)?[A-Za-z%]*",
                argv[index + 1],
            )
        ):
            normalized.append(f"{item}={argv[index + 1]}")
            index += 2
            continue
        normalized.append(item)
        index += 1
    return normalized


if __name__ == "__main__":
    raise SystemExit(main())
