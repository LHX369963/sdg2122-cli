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

    mod = sub.add_parser("modulate", help="configure AM/FM/PM/PWM/ASK/FSK/PSK/DSBAM")
    mod.add_argument("type", choices=("am", "fm", "pm", "pwm", "ask", "fsk", "psk", "dsbam"))
    mod.add_argument("--channel", type=int, required=True, choices=(1, 2))
    mod.add_argument("--source", choices=("INT", "EXT", "CH1", "CH2"), default="INT")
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
    sweep.add_argument("--spacing", choices=("LINE", "LOG", "STEP"))
    sweep.add_argument("--direction", choices=("UP", "DOWN"))
    sweep.add_argument("--trigger-source", choices=("INT", "EXT", "MAN"))
    sweep.add_argument("--steps")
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
    aupload = asub.add_parser("upload")
    aupload.add_argument("file", type=Path, help="text/CSV normalized samples in [-1,1]")
    aupload.add_argument("--name", required=True)
    aupload.add_argument("--channel", type=int, required=True, choices=(1, 2))
    aupload.add_argument("--frequency")
    aupload.add_argument("--amplitude")
    aupload.add_argument("--offset")
    aupload.add_argument("--phase", default="0")
    aupload.add_argument("--select", action="store_true")
    aupload.add_argument("--yes", action="store_true", help="confirm nonvolatile waveform upload")
    aupload.add_argument(
        "--experimental-usb-upload", action="store_true",
        help="acknowledge that firmware 2.01.01.23R8 can wedge its USB endpoint",
    )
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
    aliases = ("VRMS", "VPP", "V", "HZ", "S", "%", "OHM", "DBM", "PPM")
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


def _set_verified(instrument: LinuxUsbtmc, name: str, value: str, channel: int | None) -> dict:
    spec = get_command(name)
    canonical = _canonical_value(spec, value)
    rendered = render_write(spec, canonical, channel)
    instrument.write(rendered)
    response = instrument.query_text(render_query(spec, channel))
    actual = _extract_spec_value(spec, response)
    if not _equivalent(value, actual):
        raise ProtocolError(
            f"{name} readback mismatch: requested {value!r}, got {actual!r}; response={response!r}"
        )
    return {
        "command": rendered, "requested": value, "canonical": canonical,
        "actual": actual, "response": response,
    }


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


def _run_output(instrument: LinuxUsbtmc, args) -> dict:
    channel = args.channel
    original_output_response = instrument.query_text(f"C{channel}:OUTP?")
    original_wave_response = instrument.query_text(f"C{channel}:BSWV?")
    original_output = parse_legacy_response(original_output_response)
    original_wave = parse_legacy_response(original_wave_response)
    _validate_output_against_state(args, original_output, original_wave)
    changes = []
    pairs = (
        ("wave.type", args.waveform.upper() if args.waveform else None),
        ("wave.frequency", args.frequency),
        ("wave.amplitude", args.amplitude),
        ("wave.offset", args.offset),
        ("wave.phase", args.phase),
        ("wave.duty", args.duty),
        ("wave.symmetry", args.symmetry),
        ("wave.width", args.width),
        ("wave.rise", args.rise),
        ("wave.fall", args.fall),
        ("output.load", "HZ" if args.load and args.load.upper() in {"HIGHZ", "INF", "INFINITY"} else args.load),
        ("output.polarity", args.polarity),
    )
    for name, value in pairs:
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


def _run_sweep(instrument, args) -> dict:
    pairs = [
        ("sweep.start", args.start), ("sweep.stop", args.stop),
        ("sweep.time", args.time), ("sweep.spacing", args.spacing),
        ("sweep.direction", args.direction), ("sweep.trigger_source", args.trigger_source),
        ("sweep.steps", args.steps),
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
    pairs = [
        ("burst.mode", args.mode), ("burst.cycles", args.cycles),
        ("burst.period", args.period), ("burst.start_phase", args.start_phase),
        ("burst.delay", args.delay), ("burst.trigger_source", args.trigger_source),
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


def _load_samples(path: Path) -> list[float]:
    values: list[float] = []
    for line_no, line in enumerate(path.read_text().splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        for item in re.split(r"[,;\s]+", line):
            try:
                value = float(item)
            except ValueError as exc:
                raise ProtocolError(f"{path}:{line_no}: invalid sample {item!r}") from exc
            if not math.isfinite(value) or not -1 <= value <= 1:
                raise ProtocolError(f"{path}:{line_no}: sample {value!r} is outside [-1,1]")
            values.append(value)
    if not 8 <= len(values) <= 8_000_000:
        raise ProtocolError("SDG2122X arbitrary waveforms require 8..8,000,000 samples")
    return values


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
    if not args.yes:
        raise ProtocolError("arb upload writes instrument storage; rerun with --yes")
    if not args.experimental_usb_upload:
        raise ProtocolError(
            "user-wave upload is not accepted on firmware 2.01.01.23R8 because "
            "the tested command wedged its USB endpoint; rerun only for "
            "diagnosis with --experimental-usb-upload"
        )
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", args.name):
        raise ProtocolError("waveform name must contain 1..32 safe ASCII filename characters")
    samples = _load_samples(args.file)
    unsigned = [max(0, min(65535, round((value + 1.0) * 32767.5))) for value in samples]
    payload = "".join(f"{value:04x}" for value in unsigned)
    fields = [f'WVNM,"{args.name}"']
    for key, value in (("FREQ", args.frequency), ("AMPL", args.amplitude),
                       ("OFST", args.offset), ("PHASE", args.phase)):
        if value is not None:
            fields.append(f"{key},{_base_quantity(value):.15g}")
    fields.append(f"WAVEDATA,b'0x{payload}'")
    command = f"C{args.channel}:WVDT " + ",".join(fields)
    instrument.write(command)
    result = {"samples": len(samples), "name": args.name, "channel": args.channel}
    if args.select:
        result["selection"] = _set_verified(instrument, "arb.name", args.name, args.channel)
    return result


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
        return run(parser.parse_args(argv))
    except (Sdg2122Error, OSError) as exc:
        print(f"sdg2122: error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
