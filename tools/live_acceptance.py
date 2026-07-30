#!/usr/bin/env python3
"""Guarded SDG2122X -> SDS824X HD connected acceptance runner."""

from __future__ import annotations

import argparse
import cmath
import csv
import json
import math
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SDG = ROOT / ".venv/bin/sdg2122"
SDS_ROOT = ROOT.parent / "sds824"
SDS = SDS_ROOT / ".venv/bin/sds824"
SDG_SERIAL = "SDG2XCAC2R0658"
SDS_SERIAL = "SDS08A0XA08269"
SCOPE_BY_SDG = {1: 2, 2: 3}
SCOPE_CHANNELS = tuple(SCOPE_BY_SDG.values())
GROUPS = ("identity", "levels", "waveforms", "modes", "phase", "arb", "performance")


def command(argv: list[str], *, expect_json: bool = True) -> dict:
    result = subprocess.run(argv, text=True, capture_output=True)
    record: dict = {
        "argv": argv,
        "returncode": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
    }
    if result.returncode:
        raise RuntimeError(json.dumps(record, indent=2))
    if expect_json and result.stdout.strip():
        try:
            record["data"] = json.loads(result.stdout)
        except json.JSONDecodeError:
            pass
    return record


def sdg(*args: str, expect_json: bool = True) -> dict:
    return command(
        [str(SDG), "--serial", SDG_SERIAL, *args],
        expect_json=expect_json,
    )


def sds(*args: str, expect_json: bool = True) -> dict:
    return command(
        [str(SDS), "--serial", SDS_SERIAL, *args],
        expect_json=expect_json,
    )


def stdout(record: dict) -> str:
    return record["stdout"].strip()


def scope_snapshot() -> dict:
    settings: dict = {"channels": {}}
    for channel in SCOPE_CHANNELS:
        settings["channels"][str(channel)] = {
            name: stdout(sds("get", f"channel.n.{name}", "--n", str(channel), expect_json=False))
            for name in (
                "switch", "impedance", "probe", "coupling",
                "scale", "offset", "bwlimit",
            )
        }
    settings["timebase"] = {
        name: stdout(sds("get", f"timebase.{name}", expect_json=False))
        for name in ("scale", "delay")
    }
    settings["trigger_status"] = stdout(
        sds("get", "trigger.status", expect_json=False)
    )
    return settings


def restore_scope(snapshot: dict, report: dict) -> None:
    restored = report.setdefault("scope_restore", [])
    for channel in SCOPE_CHANNELS:
        values = snapshot["channels"][str(channel)]
        # Restore range-affecting values before visibility.
        for name in ("impedance", "coupling", "scale", "offset", "bwlimit"):
            restored.append(sds(
                "set", f"channel.n.{name}", values[name], "--n", str(channel),
            ))
        probe = values["probe"]
        restored.append(sds(
            "set", "channel.n.probe", "VALue", probe, "--n", str(channel),
        ))
        restored.append(sds(
            "set", "channel.n.switch", values["switch"], "--n", str(channel),
        ))
    for name in ("scale", "delay"):
        restored.append(sds("set", f"timebase.{name}", snapshot["timebase"][name]))
    action = "trigger.stop" if "STOP" in snapshot["trigger_status"].upper() else "trigger.run"
    restored.append(sds("action", action))


def cleanup_generator(report: dict) -> None:
    """Leave a deterministic safe baseline, never an energized historical state."""
    errors = []
    for args in (
        ("set", "coupling.phase", "OFF"),
        ("set", "phase.mode", "PHASELOCKED"),
    ):
        try:
            report["cleanup"].append(sdg(*args))
        except Exception as exc:
            errors.append(str(exc))
    for channel in (1, 2):
        for args in (
            ("set", "output.state", "OFF", "--channel", str(channel)),
            ("set", "modulation.state", "OFF", "--channel", str(channel)),
            ("set", "sweep.state", "OFF", "--channel", str(channel)),
            ("set", "burst.state", "OFF", "--channel", str(channel)),
            (
                "output", "--channel", str(channel), "--waveform", "sine",
                "--frequency", "1kHz", "--amplitude", "2Vpp", "--offset", "0V",
                "--phase", "0", "--load", "HZ", "--disable",
            ),
        ):
            try:
                report["cleanup"].append(sdg(*args))
            except Exception as exc:
                errors.append(str(exc))
    if errors:
        report["cleanup_errors"] = errors
        raise RuntimeError("generator cleanup failed: " + "; ".join(errors))


def prepare_scope(report: dict, *, scale: str = "0.5", timebase: str = "0.0002") -> None:
    report["scope_before_config"] = sds("config")
    report["steps"].append(sds("set", "timebase.scale", timebase))
    report["steps"].append(sds("set", "timebase.delay", "0"))
    for channel in SCOPE_CHANNELS:
        report["steps"].append(sds(
            "set", "channel.n.switch", "ON", "--n", str(channel),
        ))
        report["steps"].append(sds(
            "set", "channel.n.impedance", "ONEMeg", "--n", str(channel),
        ))
        report["steps"].append(sds(
            "set", "channel.n.probe", "DEFault", "--n", str(channel),
        ))
        report["steps"].append(sds(
            "set", "channel.n.coupling", "DC", "--n", str(channel),
        ))
        report["steps"].append(sds(
            "set", "channel.n.bwlimit", "FULL", "--n", str(channel),
        ))
        report["steps"].append(sds(
            "set", "channel.n.scale", scale, "--n", str(channel),
        ))
        report["steps"].append(sds(
            "set", "channel.n.offset", "0", "--n", str(channel),
        ))


def measurement_value(record: dict) -> float:
    data = record.get("data")
    if not isinstance(data, dict):
        raise RuntimeError(f"measurement did not return JSON: {record}")
    measurements = data.get("measurements")
    value = (
        next(iter(measurements.values()))
        if isinstance(measurements, dict) and len(measurements) == 1
        else None
    )
    if not isinstance(value, (int, float)):
        raise RuntimeError(f"measurement has no numeric value: {record}")
    return float(value)


def measure_channel(report: dict, channel: int, *, scale: float = 0.5) -> dict:
    source = f"C{SCOPE_BY_SDG[channel]}"
    values = {
        metric: sds("measure", metric, "--source", source, "--json")
        for metric in ("freq", "pkpk", "max", "min", "mean", "rms")
    }
    pkpk = measurement_value(values["pkpk"])
    divisions = pkpk / scale
    values["range_check"] = {
        "scale_v_per_div": scale,
        "peak_to_peak_divisions": divisions,
        "valid": 2.0 <= divisions <= 6.0,
    }
    if not 2.0 <= divisions <= 6.0:
        raise RuntimeError(
            f"{source} occupies {divisions:.3g} divisions at {scale:g} V/div; "
            "rerange and reacquire"
        )
    report["measurements"].setdefault(
        f"SDG_C{channel}_SDS_{source}", []
    ).append(values)
    return values


def basic_output(channel: int, waveform: str, **values: str) -> tuple[str, ...]:
    args = [
        "output", "--channel", str(channel), "--waveform", waveform,
        "--frequency", values.get("frequency", "1kHz"),
        "--amplitude", values.get("amplitude", "2Vpp"),
        "--offset", values.get("offset", "0V"),
        "--load", "HZ", "--enable",
    ]
    for option in ("phase", "duty", "symmetry", "width", "rise", "fall"):
        if option in values:
            args.extend(("--" + option.replace("_", "-"), values[option]))
    return tuple(args)


def identity(report: dict) -> None:
    report["steps"].append(sdg("info"))
    report["generator_config"] = sdg("config")
    report["steps"].append(sds("info"))
    report["scope_config"] = sds("config")


def levels(report: dict) -> None:
    prepare_scope(report)
    for channel in (1, 2):
        report["steps"].append(sdg(*basic_output(
            channel, "sine", frequency="1kHz", amplitude="2Vpp",
            offset="0V", phase="0",
        )))
    time.sleep(0.5)
    for channel in (1, 2):
        measure_channel(report, channel)


def waveforms(report: dict) -> None:
    prepare_scope(report)
    cases = (
        ("sine", {}),
        ("square", {"duty": "40"}),
        ("ramp", {"symmetry": "35"}),
        ("pulse", {"width": "250us", "rise": "50ns", "fall": "50ns"}),
    )
    for waveform, options in cases:
        case = {"waveform": waveform, "channels": {}}
        report.setdefault("cases", []).append(case)
        for channel in (1, 2):
            case["channels"][f"C{channel}"] = sdg(
                *basic_output(channel, waveform, **options)
            )
        time.sleep(0.35)
        for channel in (1, 2):
            case["channels"][f"C{channel}"]["measurements"] = measure_channel(
                report, channel,
            )


def modes(report: dict) -> None:
    prepare_scope(report)
    report["steps"].append(sdg(*basic_output(1, "sine", frequency="10kHz")))
    report["steps"].append(sdg(
        "modulate", "am", "--channel", "1", "--source", "INT",
        "--shape", "SINE", "--frequency", "1kHz", "--depth", "50", "--enable",
    ))
    time.sleep(0.5)
    report["am"] = measure_channel(report, 1)
    report["steps"].append(sdg(
        "modulate", "am", "--channel", "1", "--disable",
    ))
    report["steps"].append(sdg(
        "modulate", "fm", "--channel", "1", "--source", "INT",
        "--shape", "SINE", "--frequency", "1kHz",
        "--deviation", "2kHz", "--enable",
    ))
    time.sleep(0.5)
    report["fm"] = measure_channel(report, 1)
    report["steps"].append(sdg(
        "modulate", "fm", "--channel", "1", "--disable",
    ))
    report["steps"].append(sdg(
        "sweep-config", "--channel", "1", "--start", "5kHz",
        "--stop", "15kHz", "--time", "1s", "--spacing", "LINE",
        "--direction", "UP", "--trigger-source", "INT", "--enable",
    ))
    time.sleep(0.5)
    report["sweep_screenshot"] = str(ROOT / "validation/modes-sweep.png")
    report["steps"].append(sds("screenshot", report["sweep_screenshot"]))
    report["steps"].append(sdg("sweep-config", "--channel", "1", "--disable"))
    report["steps"].append(sdg(
        "burst-config", "--channel", "1", "--mode", "NCYC", "--cycles", "5",
        "--period", "10ms", "--trigger-source", "INT", "--enable",
    ))
    time.sleep(0.5)
    report["burst_screenshot"] = str(ROOT / "validation/modes-burst.png")
    report["steps"].append(sds("screenshot", report["burst_screenshot"]))


def _phasor(path: Path, frequency: float) -> complex:
    samples: list[tuple[float, float]] = []
    with path.open(newline="") as handle:
        for row in csv.DictReader(handle):
            samples.append((float(row["time_seconds"]), float(row["volts"])))
    if len(samples) < 100:
        raise RuntimeError(f"{path} has too few samples")
    # Least-squares fit y = a*cos(wt) + b*sin(wt) + dc. A raw DFT over a
    # non-integer number of periods biases phase through spectral leakage.
    rows = [
        (math.cos(2 * math.pi * frequency * instant),
         math.sin(2 * math.pi * frequency * instant), 1.0, value)
        for instant, value in samples
    ]
    matrix = [[0.0] * 4 for _ in range(3)]
    for cosine, sine, dc, value in rows:
        basis = (cosine, sine, dc)
        for i in range(3):
            for j in range(3):
                matrix[i][j] += basis[i] * basis[j]
            matrix[i][3] += basis[i] * value
    for column in range(3):
        pivot = max(range(column, 3), key=lambda row: abs(matrix[row][column]))
        matrix[column], matrix[pivot] = matrix[pivot], matrix[column]
        divisor = matrix[column][column]
        if abs(divisor) < 1e-12:
            raise RuntimeError(f"{path} phase fit is singular")
        matrix[column] = [value / divisor for value in matrix[column]]
        for row in range(3):
            if row == column:
                continue
            factor = matrix[row][column]
            matrix[row] = [
                matrix[row][item] - factor * matrix[column][item]
                for item in range(4)
            ]
    cosine_coefficient, sine_coefficient = matrix[0][3], matrix[1][3]
    return complex(cosine_coefficient, -sine_coefficient)


def _phase_difference(c1: Path, c2: Path, frequency: float) -> float:
    angle = math.degrees(cmath.phase(_phasor(c2, frequency) / _phasor(c1, frequency)))
    return (angle + 180.0) % 360.0 - 180.0


def phase(report: dict) -> None:
    prepare_scope(report, timebase="0.0002")
    report["steps"].append(sdg("set", "phase.mode", "PHASELOCKED"))
    report["steps"].append(sdg("set", "coupling.phase", "OFF"))
    report["steps"].append(sdg(*basic_output(1, "sine", phase="0")))
    report["steps"].append(sdg(*basic_output(2, "sine", phase="0")))
    report["steps"].append(sdg("phase-align", "--yes"))
    report["steps"].append(sdg("set", "coupling.phase", "ON"))
    report["steps"].append(sdg("set", "coupling.phase_deviation", "0"))
    for requested in (0, 30, 90, 180):
        report["steps"].append(sdg(
            "set", "coupling.phase_deviation", str(requested),
        ))
        time.sleep(0.3)
        report["steps"].append(sds("action", "trigger.stop"))
        paths = [
            ROOT / "validation" / (
                f"phase-{requested}-sdg-c{channel}-"
                f"sds-c{SCOPE_BY_SDG[channel]}.csv"
            )
            for channel in (1, 2)
        ]
        try:
            for channel, path in enumerate(paths, 1):
                report["steps"].append(sds(
                    "waveform", str(path),
                    "--source", f"C{SCOPE_BY_SDG[channel]}",
                    "--points", "8192", "--interval", "100", "--width", "WORD",
                ))
        finally:
            report["steps"].append(sds("action", "trigger.run"))
        measured = _phase_difference(paths[0], paths[1], 1000.0)
        error = (measured - requested + 180.0) % 360.0 - 180.0
        report.setdefault("phase_cases", []).append({
            "requested_degrees": requested,
            "measured_degrees": measured,
            "error_degrees": error,
            "waveforms": [str(path) for path in paths],
        })
        if abs(error) > 3.0:
            raise RuntimeError(
                f"relative phase {requested} deg measured {measured:.3f} deg "
                f"(error {error:.3f} deg; limit 3 deg)"
            )


def arb(report: dict) -> None:
    # Two 100 Hz periods must fit on screen so transient built-in waves are
    # not under-reported from a narrow random acquisition window.
    prepare_scope(report, timebase="0.002")
    for channel in (1, 2):
        report["steps"].append(sdg(
            "arb", "select", "Cardiac", "--channel", str(channel),
        ))
        report["steps"].append(sdg(*basic_output(
            channel, "arb", frequency="100Hz", amplitude="2Vpp",
        )))
    time.sleep(0.5)
    report["screenshot"] = str(ROOT / "validation/arb-cardiac.png")
    report["steps"].append(sds("screenshot", report["screenshot"]))
    for channel in (1, 2):
        measure_channel(report, channel)


def _configure_scope_axes(report: dict, *, scale: float, timebase: float) -> None:
    report["steps"].append(sds("set", "timebase.scale", f"{timebase:.12g}"))
    for channel in SCOPE_CHANNELS:
        report["steps"].append(sds(
            "set", "channel.n.scale", f"{scale:.12g}", "--n", str(channel),
        ))
        report["steps"].append(sds(
            "set", "channel.n.offset", "0", "--n", str(channel),
        ))
    time.sleep(0.25)


def _scope_125_at_least(value: float) -> float:
    """Round upward to an oscilloscope 1-2-5 scale value."""
    exponent = math.floor(math.log10(value))
    decade = 10.0 ** exponent
    normalized = value / decade
    for step in (1.0, 2.0, 5.0, 10.0):
        if normalized <= step * (1 + 1e-12):
            return step * decade
    raise AssertionError("unreachable")


def _performance_measurement(channel: int, scale: float) -> dict:
    source = f"C{SCOPE_BY_SDG[channel]}"
    records = {
        metric: sds("measure", metric, "--source", source, "--json")
        for metric in ("freq", "pkpk", "rms")
    }
    values = {
        metric: measurement_value(record)
        for metric, record in records.items()
    }
    divisions = values["pkpk"] / scale
    if not 2.0 <= divisions <= 6.0:
        raise RuntimeError(
            f"SDG C{channel}/SDS {source} occupies {divisions:.3g} divisions "
            f"at {scale:g} V/div"
        )
    return {
        "channel": f"SDG_C{channel}_SDS_{source}",
        "scale_v_per_div": scale,
        "peak_to_peak_divisions": divisions,
        "values": values,
        "records": records,
    }


def performance(report: dict) -> None:
    """High-impedance bench characterization, not a 50-ohm calibration."""
    prepare_scope(report, scale="0.5", timebase="0.00005")
    report["conditions"] = {
        "wiring": "SDG C1/C2 directly to SDS C2/C3",
        "scope_input": "1 Mohm, 1x, DC, full bandwidth",
        "generator_load_setting": "HZ",
        "warmup_or_calibration_verified": False,
        "interpretation": (
            "Connected bench characterization. Datasheet flatness and edge "
            "specifications use a 50-ohm load, so these results are not a "
            "traceable manufacturer-specification calibration."
        ),
    }

    flatness_cases = []
    for frequency in (
        10_000, 100_000, 1_000_000, 10_000_000, 20_000_000,
        40_000_000, 60_000_000, 80_000_000, 100_000_000, 120_000_000,
    ):
        for channel in (1, 2):
            report["steps"].append(sdg(*basic_output(
                channel, "sine", frequency=f"{frequency}Hz",
                amplitude="2.5Vpp", offset="0V", phase="0",
            )))
        # Five periods across the ten-division display.
        _configure_scope_axes(
            report, scale=0.5,
            timebase=_scope_125_at_least(max(0.5 / frequency, 2e-9)),
        )
        case = {
            "requested_frequency_hz": frequency,
            "requested_amplitude_vpp": 2.5,
            "channels": [
                _performance_measurement(channel, 0.5)
                for channel in (1, 2)
            ],
        }
        flatness_cases.append(case)

    baselines = {
        item["channel"]: item["values"]["pkpk"]
        for item in flatness_cases[0]["channels"]
    }
    report["frequency_flatness"] = flatness_cases
    flatness_diagnostics = report.setdefault("diagnostics", [])
    for case in flatness_cases:
        requested_frequency = case["requested_frequency_hz"]
        for item in case["channels"]:
            values = item["values"]
            item["flatness_db_relative_10khz"] = 20 * math.log10(
                values["pkpk"] / baselines[item["channel"]]
            )
            item["frequency_error_percent"] = (
                (values["freq"] - requested_frequency)
                / requested_frequency * 100
            )
            if abs(item["flatness_db_relative_10khz"]) > 0.8:
                flatness_diagnostics.append({
                    "kind": "high_z_flatness_over_0_8_db",
                    "channel": item["channel"],
                    "frequency_hz": requested_frequency,
                    "measured_db": item["flatness_db_relative_10khz"],
                    "interpretation": (
                        "Diagnostic only: the manufacturer's flatness limit "
                        "is specified into 50 ohms, not this 1 Mohm fixture."
                    ),
                })
            if abs(item["frequency_error_percent"]) > 0.5:
                raise RuntimeError(
                    f"{item['channel']} scope frequency error exceeds 0.5% at "
                    f"{requested_frequency:g} Hz"
                )
        tracking = 20 * math.log10(
            case["channels"][1]["values"]["pkpk"]
            / case["channels"][0]["values"]["pkpk"]
        )
        case["c2_to_c1_tracking_db"] = tracking
        if abs(tracking) > 0.3:
            flatness_diagnostics.append({
                "kind": "channel_tracking_over_0_3_db",
                "frequency_hz": requested_frequency,
                "measured_db": tracking,
            })

    amplitude_cases = []
    for amplitude, scale in (
        (0.02, 0.005), (0.1, 0.02), (0.5, 0.1),
        (2.0, 0.5), (10.0, 2.0), (20.0, 5.0),
    ):
        for channel in (1, 2):
            report["steps"].append(sdg(*basic_output(
                channel, "sine", frequency="10kHz",
                amplitude=f"{amplitude}Vpp", offset="0V", phase="0",
            )))
        _configure_scope_axes(report, scale=scale, timebase=0.00005)
        case = {
            "requested_frequency_hz": 10_000,
            "requested_amplitude_vpp": amplitude,
            "channels": [
                _performance_measurement(channel, scale)
                for channel in (1, 2)
            ],
        }
        for item in case["channels"]:
            error = item["values"]["pkpk"] - amplitude
            item["amplitude_error_vpp"] = error
            item["amplitude_error_percent"] = error / amplitude * 100
            # Includes oscilloscope/cable uncertainty; this is deliberately
            # wider than the generator-only 10 kHz datasheet specification.
            if abs(error) > max(0.04 * amplitude, 0.003):
                raise RuntimeError(
                    f"{item['channel']} system amplitude error exceeds bench "
                    f"limit at {amplitude:g} Vpp"
                )
        amplitude_cases.append(case)
    report["amplitude_linearity"] = amplitude_cases

    for channel in (1, 2):
        report["steps"].append(sdg(*basic_output(
            channel, "square", frequency="100kHz",
            amplitude="1Vpp", offset="0V", phase="0", duty="50",
        )))
    # Keep at least one full 100 kHz period on screen. The scope's scalar
    # edge detector returns "****" for an isolated transition.
    _configure_scope_axes(report, scale=0.2, timebase=1e-6)
    edge_cases = []
    for channel in (1, 2):
        measurements = {
            metric: sds(
                "measure", metric,
                "--source", f"C{SCOPE_BY_SDG[channel]}", "--json",
            )
            for metric in ("pkpk", "rise", "fall")
        }
        values = {
            metric: measurement_value(record)
            for metric, record in measurements.items()
        }
        divisions = values["pkpk"] / 0.2
        if not 2 <= divisions <= 6:
            raise RuntimeError(f"C{channel} square edge is improperly ranged")
        edge_cases.append({
            "channel": f"SDG_C{channel}_SDS_C{SCOPE_BY_SDG[channel]}",
            "scale_v_per_div": 0.2,
            "timebase_s_per_div": 1e-6,
            "values": values,
            "records": measurements,
            "note": "High-impedance indicative result; datasheet uses 50 ohms.",
        })
        if max(values["rise"], values["fall"]) > 25e-9:
            raise RuntimeError(
                f"C{channel} high-Z square edge exceeds 25 ns diagnostic limit"
            )
    report["square_edges"] = edge_cases


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("group", choices=GROUPS)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = {
        "group": args.group,
        "started": datetime.now().astimezone().isoformat(),
        "steps": [], "measurements": {}, "cleanup": [], "passed": False,
    }
    failure: Exception | None = None
    scope_before = None
    try:
        # Capture scope state before any group can modify it.
        scope_before = scope_snapshot()
        report["scope_before"] = scope_before
        globals()[args.group](report)
        report["passed"] = True
    except Exception as exc:
        failure = exc
        report["error"] = str(exc)
    finally:
        try:
            cleanup_generator(report)
        except Exception as exc:
            failure = failure or exc
            report["passed"] = False
        if scope_before is not None:
            try:
                restore_scope(scope_before, report)
            except Exception as exc:
                report["scope_restore_error"] = str(exc)
                failure = failure or exc
                report["passed"] = False
        report["finished"] = datetime.now().astimezone().isoformat()
        output = args.output or ROOT / "validation" / f"{args.group}.json"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, indent=2) + "\n")
        print(output)
    if failure:
        print(f"acceptance failed: {failure}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
