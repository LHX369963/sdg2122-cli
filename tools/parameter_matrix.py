#!/usr/bin/env python3
"""State-restoring public-CLI parameter matrices for the SDG2122X bench."""
from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SDG = ROOT / ".venv/bin/sdg2122"
SDS = ROOT.parent / "sds824/.venv/bin/sds824"
SDG_SERIAL = "SDG2XCAC2R0658"
SDS_SERIAL = "SDS08A0XA08269"
SCOPE_MAP = {1: 2, 2: 3}
GROUPS = ("wave", "modulation", "sweep-burst", "system-arb", "invalid", "physical")


def invoke(binary: Path, serial: str, args: list[str], timeout: float = 30) -> dict:
    completed = subprocess.run(
        [str(binary), "--serial", serial, *args],
        text=True, capture_output=True, timeout=timeout,
    )
    result = {
        "argv": [str(binary), "--serial", serial, *args],
        "returncode": completed.returncode,
        "stdout": completed.stdout,
        "stderr": completed.stderr,
    }
    try:
        result["data"] = json.loads(completed.stdout)
    except json.JSONDecodeError:
        pass
    return result


def sdg(*args: str, timeout: float = 30) -> dict:
    return invoke(SDG, SDG_SERIAL, list(args), timeout)


def sds(*args: str, timeout: float = 30) -> dict:
    return invoke(SDS, SDS_SERIAL, list(args), timeout)


class Matrix:
    def __init__(self, group: str):
        catalog = sdg("commands", "list")
        if catalog["returncode"]:
            raise RuntimeError(catalog["stderr"])
        self.report = {
            "group": group,
            "started": datetime.now().astimezone().isoformat(),
            "instrument": None,
            "scope": None,
            "wiring": {"SDG_C1": "SDS_C2", "SDG_C2": "SDS_C3"},
            "catalog": catalog["data"],
            "cases": [],
            "physical_observations": [],
            "skips": [],
            "cleanup": [],
            "complete": False,
        }
        self.covered: set[str] = set()
        self.count_since_probe = 0
        self.scope_before = scope_snapshot()
        self.report["scope_before"] = self.scope_before

    def case(
        self, name: str, args: list[str], *,
        expected: bool = True, covers: tuple[str, ...] = (),
        timeout: float = 30,
    ) -> dict:
        started = time.monotonic()
        result = sdg(*args, timeout=timeout)
        record = {
            "name": name,
            "expected_success": expected,
            "accepted": result["returncode"] == 0,
            "elapsed_ms": round((time.monotonic() - started) * 1000, 3),
            "covers": list(covers),
            "result": result,
        }
        self.report["cases"].append(record)
        self.count_since_probe += 1
        if record["accepted"] != expected:
            raise RuntimeError(
                f"{name}: expected success={expected}, rc={result['returncode']}, "
                f"stderr={result['stderr'].strip()!r}"
            )
        if expected:
            self.covered.update(covers)
        if self.count_since_probe >= 25:
            self.health()
        return record

    def health(self) -> None:
        probe = sdg("info")
        self.report.setdefault("health_probes", []).append(probe)
        self.count_since_probe = 0
        if probe["returncode"]:
            raise RuntimeError(f"health probe failed: {probe['stderr']}")

    def skip(self, names: tuple[str, ...], reason: str) -> None:
        self.report["skips"].append({"commands": list(names), "reason": reason})

    def observe(
        self, generator_channel: int, waveform: str, *,
        frequency_hz: float | None,
        expected_vpp: float | None,
        expected_mean: float = 0.0,
        reason: str = "",
        scope_preconfigured: bool = False,
    ) -> None:
        record = observe_scope(
            generator_channel, waveform,
            frequency_hz=frequency_hz,
            expected_vpp=expected_vpp,
            expected_mean=expected_mean,
            reason=reason,
            scope_preconfigured=scope_preconfigured,
        )
        self.report["physical_observations"].append(record)
        if not record["complete"]:
            raise RuntimeError(
                f"physical observation failed for SDG C{generator_channel}: "
                f"{record.get('error')}"
            )

    def finish(self) -> None:
        names = {item["name"] for item in self.report["catalog"]}
        skipped = {
            name for record in self.report["skips"] for name in record["commands"]
        }
        self.report["coverage"] = {
            "catalog_entries": len(names),
            "covered": sorted(self.covered),
            "covered_count": len(self.covered),
            "skipped": sorted(skipped),
            "unclassified": sorted(names - self.covered - skipped),
        }
        self.report["complete"] = True


def require(record: dict, what: str) -> dict:
    if record["returncode"]:
        raise RuntimeError(f"{what}: {record['stderr'].strip()}")
    return record


def cleanup_generator(matrix: Matrix) -> None:
    commands = [
        ["set", "coupling.trace", "OFF"],
        ["set", "coupling.frequency", "OFF"],
        ["set", "coupling.phase", "OFF"],
        ["set", "coupling.amplitude", "OFF"],
        ["set", "phase.mode", "PHASELOCKED"],
        ["counter", "--disable"],
    ]
    for channel in (1, 2):
        commands.extend([
            ["set", "output.state", "OFF", "--channel", str(channel)],
            ["set", "harmonic.state", "OFF", "--channel", str(channel)],
            ["modulate", "am", "--channel", str(channel), "--disable"],
            ["sweep-config", "--channel", str(channel), "--disable"],
            ["burst-config", "--channel", str(channel), "--disable"],
            [
                "output", "--channel", str(channel), "--waveform", "sine",
                "--frequency", "1kHz", "--amplitude", "2Vpp",
                "--offset", "0V", "--phase", "0", "--load", "HZ",
                "--polarity", "NOR", "--disable",
            ],
        ])
    failed = []
    for args in commands:
        result = sdg(*args)
        matrix.report["cleanup"].append(result)
        if result["returncode"]:
            failed.append((args, result["stderr"].strip()))
    if failed:
        # Long ARB sweeps can exhaust the firmware's delayed query pipeline.
        # Use the public unattended recovery ladder, then repeat only the
        # idempotent cleanup operations whose verified readback failed.
        recovery = sdg("recover", timeout=60)
        matrix.report.setdefault("cleanup_recovery", []).append(recovery)
        retry_failures = []
        if recovery["returncode"] == 0:
            for args, _ in failed:
                result = sdg(*args)
                matrix.report["cleanup"].append(result)
                if result["returncode"]:
                    retry_failures.append(result["stderr"].strip())
        else:
            retry_failures.append(recovery["stderr"].strip())
        if retry_failures:
            raise RuntimeError(
                "generator cleanup failed after recovery: "
                + "; ".join(retry_failures)
            )


def set_case(
    matrix: Matrix, channel: int | None, name: str, value: str,
    *, verify: bool = True,
) -> None:
    args = ["set", name, value]
    if channel is not None:
        args.extend(["--channel", str(channel)])
    if not verify:
        args.append("--no-verify")
    matrix.case(
        f"{name}[{channel or '-'}]={value}", args, covers=(name,),
    )


def output(
    matrix: Matrix, channel: int, waveform: str, *,
    observe: bool = True, **values: str,
) -> None:
    args = ["output", "--channel", str(channel), "--waveform", waveform]
    for name, value in values.items():
        args.append("--" + name.replace("_", "-"))
        if value != "":
            args.append(value)
    matrix.case(
        f"C{channel} {waveform} " + " ".join(f"{k}={v}" for k, v in values.items()),
        args,
        covers=("wave.type", "wave.summary"),
    )
    if not observe:
        return
    frequency = quantity(values["frequency"]) if "frequency" in values else None
    amplitude = quantity(values["amplitude"]) if "amplitude" in values else None
    mean = quantity(values.get("offset", "0"))
    if waveform == "dc":
        amplitude = None
    if waveform == "arb":
        # AMP is the arbitrary waveform's programmed full-scale range; many
        # built-ins intentionally use only part of that normalized range.
        amplitude = None
    if waveform == "noise":
        frequency = None
    if frequency is not None and frequency < 1:
        matrix.report["physical_observations"].append({
            "generator_channel": f"C{channel}",
            "scope_channel": f"C{SCOPE_MAP[channel]}",
            "waveform": waveform,
            "complete": True,
            "observable": False,
            "reason": (
                f"{frequency:g} Hz requires an impractical acquisition window; "
                "register legality only."
            ),
        })
        return
    matrix.observe(
        channel, waveform, frequency_hz=frequency,
        expected_vpp=amplitude, expected_mean=mean,
        reason="task-level output parameter case",
    )


def wave_matrix(matrix: Matrix) -> None:
    for channel in (1, 2):
        output(
            matrix, channel, "sine", frequency="1kHz", amplitude="1Vpp",
            offset="0V", phase="0", load="HZ", disable="",
        )
        matrix.covered.update(("output.summary", "output.state"))
        for load in ("HZ", "50", "75", "1kOhm", "100kOhm"):
            set_case(matrix, channel, "output.load", load)
            matrix.observe(
                channel, "sine", frequency_hz=1000,
                expected_vpp=1.0,
                reason=(
                    f"changing load compensation to {load} preserves the "
                    "existing physical output while rescaling readback"
                ),
            )
        set_case(matrix, channel, "output.load", "HZ")
        for polarity in ("NOR", "INVT"):
            set_case(matrix, channel, "output.polarity", polarity)
            matrix.observe(
                channel, "sine", frequency_hz=1000, expected_vpp=1.0,
                reason=f"polarity {polarity}; scalar amplitude/frequency check",
            )
        set_case(matrix, channel, "output.polarity", "NOR")

        for frequency in ("1uHz", "1Hz", "1kHz", "1MHz", "20MHz", "120MHz"):
            output(
                matrix, channel, "sine", frequency=frequency,
                amplitude="1Vpp", offset="0V", phase="0",
            )
            matrix.covered.add("wave.frequency")
        for amplitude in ("2mVpp", "20mVpp", "1Vpp", "10Vpp", "20Vpp"):
            output(
                matrix, channel, "sine", frequency="1kHz",
                amplitude=amplitude, offset="0V",
            )
            matrix.covered.add("wave.amplitude")
        for offset in ("-9V", "0V", "9V"):
            output(
                matrix, channel, "sine", frequency="1kHz",
                amplitude="2Vpp", offset=offset,
            )
            matrix.covered.add("wave.offset")
        for phase in ("0", "90", "180", "360"):
            output(
                matrix, channel, "sine", frequency="1kHz",
                amplitude="1Vpp", offset="0V", phase=phase,
            )
            matrix.covered.add("wave.phase")

        for frequency in ("1uHz", "1kHz", "1MHz", "25MHz"):
            output(
                matrix, channel, "square", frequency=frequency,
                amplitude="1Vpp", offset="0V", duty="50",
            )
        for duty in ("0.00163", "10", "50", "90", "99.99837"):
            output(
                matrix, channel, "square", frequency="1kHz",
                amplitude="1Vpp", offset="0V", duty=duty,
            )
            matrix.covered.add("wave.duty")

        for frequency in ("1uHz", "1kHz", "1MHz"):
            output(
                matrix, channel, "ramp", frequency=frequency,
                amplitude="1Vpp", offset="0V", symmetry="50",
            )
        for symmetry in ("0", "25", "50", "100"):
            output(
                matrix, channel, "ramp", frequency="1kHz",
                amplitude="1Vpp", offset="0V", symmetry=symmetry,
            )
            matrix.covered.add("wave.symmetry")

        for values in (
            {"frequency": "1kHz", "width": "500us", "rise": "10ns", "fall": "10ns"},
            {"frequency": "1MHz", "width": "500ns", "rise": "10ns", "fall": "10ns"},
            {"frequency": "25MHz", "width": "16.3ns", "rise": "8.4ns", "fall": "8.4ns"},
        ):
            output(
                matrix, channel, "pulse", amplitude="1Vpp",
                offset="0V", **values,
            )
            matrix.covered.update(("wave.width", "wave.rise", "wave.fall"))
        set_case(matrix, channel, "wave.delay", "0")

        output(matrix, channel, "noise")
        for value in ("0.1V", "0.5V"):
            set_case(matrix, channel, "wave.noise_stdev", value)
            matrix.observe(
                channel, "noise", frequency_hz=None, expected_vpp=None,
                reason=f"noise standard deviation {value}",
            )
        for value in ("-0.5V", "0V", "0.5V"):
            set_case(matrix, channel, "wave.noise_mean", value)
            matrix.observe(
                channel, "noise", frequency_hz=None, expected_vpp=None,
                expected_mean=quantity(value),
                reason=f"noise mean {value}",
            )
        set_case(matrix, channel, "wave.noise_mean", "0V")
        for state in ("ON", "OFF"):
            set_case(matrix, channel, "wave.noise_bandwidth_state", state)
            matrix.observe(
                channel, "noise", frequency_hz=None, expected_vpp=None,
                reason=f"noise bandwidth limiter {state}",
            )
        set_case(matrix, channel, "wave.noise_bandwidth_state", "ON")
        for value in ("20MHz", "60MHz", "120MHz"):
            set_case(matrix, channel, "wave.noise_bandwidth", value)
            matrix.observe(
                channel, "noise", frequency_hz=None, expected_vpp=None,
                reason=f"noise bandwidth setting {value}; RMS/time evidence",
            )
        set_case(matrix, channel, "wave.noise_bandwidth_state", "OFF")

        for offset in ("-10V", "0V", "10V"):
            output(matrix, channel, "dc", offset=offset)
        matrix.case(
            f"C{channel} select Cardiac",
            ["arb", "select", "Cardiac", "--channel", str(channel)],
            covers=("arb.index", "arb.summary"),
        )
        output(
            matrix, channel, "arb", frequency="100Hz",
            amplitude="1Vpp", offset="0V", phase="0",
        )

        output(
            matrix, channel, "sine", frequency="1kHz", amplitude="2Vpp",
            offset="0V",
        )
        for period in ("1s", "1ms", "1us"):
            set_case(matrix, channel, "wave.period", period)
            matrix.observe(
                channel, "sine", frequency_hz=1 / quantity(period),
                expected_vpp=2.0, reason=f"period setting {period}",
            )
        set_case(matrix, channel, "wave.amplitude_vrms", "0.707Vrms")
        matrix.observe(
            channel, "sine", frequency_hz=1e6, expected_vpp=2.0,
            reason="Vrms amplitude unit",
        )
        set_case(matrix, channel, "wave.high", "1V")
        matrix.observe(
            channel, "sine", frequency_hz=1e6, expected_vpp=2.0,
            reason="high-level setting",
        )
        set_case(matrix, channel, "wave.low", "-1V")
        matrix.observe(
            channel, "sine", frequency_hz=1e6, expected_vpp=2.0,
            reason="low-level setting",
        )
        set_case(matrix, channel, "output.load", "50")
        set_case(matrix, channel, "wave.amplitude_dbm", "0dBm")
        matrix.observe(
            channel, "sine", frequency_hz=1e6,
            expected_vpp=2 * math.sqrt(2) * math.sqrt(0.001 * 50) * 2,
            reason="0 dBm into 50-ohm setting observed by 1 Mohm scope",
        )
        set_case(matrix, channel, "output.load", "HZ")
        # The firmware does not include MAX_OUTPUT_AMP in BSWV? readback.
        set_case(
            matrix, channel, "wave.maximum_amplitude", "20V",
            verify=False,
        )


def modulation_args(
    mode: str, channel: int, source: str, **values: str,
) -> list[str]:
    args = [
        "modulate", mode, "--channel", str(channel),
        "--source", source, "--enable",
    ]
    for name, value in values.items():
        args.extend(["--" + name.replace("_", "-"), value])
    return args


def modulation_matrix(matrix: Matrix) -> None:
    shapes = ("SINE", "SQUARE", "TRIANGLE", "UPRAMP", "DNRAMP", "NOISE", "ARB")
    def run(
        channel: int, name: str, args: list[str],
        covers: tuple[str, ...],
    ) -> None:
        matrix.case(name, args, covers=covers)
        time_reference = 100_000.0
        if "--frequency" in args:
            modulation_frequency = quantity(
                args[args.index("--frequency") + 1]
            )
            if modulation_frequency >= 1:
                time_reference = min(time_reference, modulation_frequency)
        matrix.observe(
            channel, "modulated", frequency_hz=time_reference,
            expected_vpp=None,
            reason=f"physical modulation observation: {name}",
        )

    for channel in (1, 2):
        output(
            matrix, channel, "sine", frequency="100kHz",
            amplitude="1Vpp", offset="0V", load="HZ", disable="",
        )
        for mode in ("am", "fm", "pm", "dsbam"):
            for source in ("INT", "EXT"):
                run(
                    channel,
                    f"C{channel} {mode} source={source}",
                    modulation_args(
                        mode, channel, source,
                        **(
                            {"shape": "SINE", "frequency": "1kHz"}
                            if source == "INT" else {}
                        ),
                    ),
                    (f"modulation.{mode}.source", "modulation.state", "modulation.summary"),
                )
            for shape in shapes:
                run(
                    channel,
                    f"C{channel} {mode} shape={shape}",
                    modulation_args(
                        mode, channel, "INT",
                        shape=shape,
                        **({} if shape == "NOISE" else {"frequency": "1kHz"}),
                    ),
                    (f"modulation.{mode}.shape",),
                )
            frequencies = (
                ("1mHz", "1Hz", "1kHz", "100kHz")
                if mode == "fm" else
                ("1mHz", "1Hz", "1kHz", "1MHz")
            )
            for frequency in frequencies:
                run(
                    channel,
                    f"C{channel} {mode} frequency={frequency}",
                    modulation_args(
                        mode, channel, "INT",
                        shape="SINE", frequency=frequency,
                    ),
                    (f"modulation.{mode}.frequency",),
                )
            if mode == "fm":
                matrix.case(
                    f"C{channel} FM off before high-carrier endpoint",
                    ["modulate", "fm", "--channel", str(channel), "--disable"],
                )
                output(
                    matrix, channel, "sine", frequency="10MHz",
                    amplitude="1Vpp", offset="0V",
                )
                run(
                    channel, f"C{channel} fm frequency=1MHz at 10MHz carrier",
                    modulation_args(
                        "fm", channel, "INT",
                        shape="SINE", frequency="1MHz",
                    ),
                    ("modulation.fm.frequency",),
                )
                matrix.case(
                    f"C{channel} FM off after high-carrier endpoint",
                    ["modulate", "fm", "--channel", str(channel), "--disable"],
                )
                output(
                    matrix, channel, "sine", frequency="100kHz",
                    amplitude="1Vpp", offset="0V",
                )
        for depth in ("0", "50", "120"):
            run(
                channel,
                f"C{channel} AM depth={depth}",
                modulation_args(
                    "am", channel, "INT", frequency="1kHz", depth=depth,
                    shape="SINE",
                ),
                ("modulation.am.depth",),
            )
        for deviation in ("0Hz", "1kHz", "50kHz"):
            run(
                channel,
                f"C{channel} FM deviation={deviation}",
                modulation_args(
                    "fm", channel, "INT",
                    shape="SINE", frequency="1kHz", deviation=deviation,
                ),
                ("modulation.fm.deviation",),
            )
        for deviation in ("0", "90", "360"):
            run(
                channel,
                f"C{channel} PM deviation={deviation}",
                modulation_args(
                    "pm", channel, "INT",
                    shape="SINE", frequency="1kHz", deviation=deviation,
                ),
                ("modulation.pm.deviation",),
            )

        output(
            matrix, channel, "pulse", frequency="100kHz",
            amplitude="1Vpp", offset="0V", width="5us",
            rise="10ns", fall="10ns",
        )
        for shape in shapes:
            run(
                channel,
                f"C{channel} PWM shape={shape}",
                    modulation_args(
                        "pwm", channel, "INT",
                        shape=shape,
                        **({} if shape == "NOISE" else {"frequency": "1kHz"}),
                ),
                ("modulation.pwm.shape", "modulation.pwm.source"),
            )
        for frequency in ("1mHz", "1Hz", "1kHz", "1MHz"):
            run(
                channel,
                    f"C{channel} PWM frequency={frequency}",
                    modulation_args(
                        "pwm", channel, "INT",
                        shape="SINE", frequency=frequency,
                    ),
                ("modulation.pwm.frequency",),
            )
        for deviation in ("10ns", "100ns", "1us"):
            run(
                channel,
                f"C{channel} PWM deviation={deviation}",
                modulation_args(
                    "pwm", channel, "INT",
                    shape="SINE", frequency="1kHz", deviation=deviation,
                ),
                ("modulation.pwm.deviation",),
            )

        output(
            matrix, channel, "sine", frequency="100kHz",
            amplitude="1Vpp", offset="0V",
        )
        for mode in ("ask", "fsk", "psk"):
            for source in ("INT", "EXT"):
                run(
                    channel,
                    f"C{channel} {mode} source={source}",
                    modulation_args(
                        mode, channel, source,
                        **({"frequency": "1kHz"} if source == "INT" else {}),
                    ),
                    (f"modulation.{mode}.source",),
                )
            for frequency in ("1mHz", "1Hz", "1kHz", "1MHz"):
                run(
                    channel,
                    f"C{channel} {mode} key frequency={frequency}",
                    modulation_args(mode, channel, "INT", frequency=frequency),
                    (f"modulation.{mode}.frequency",),
                )
        for hop in ("1mHz", "100kHz", "120MHz"):
            run(
                channel,
                f"C{channel} FSK hop={hop}",
                modulation_args(
                    "fsk", channel, "INT",
                    frequency="1kHz", hop_frequency=hop,
                ),
                ("modulation.fsk.hop_frequency",),
            )
        matrix.case(
            f"C{channel} modulation off",
            ["modulate", "am", "--channel", str(channel), "--disable"],
            covers=("modulation.state",),
        )


def sweep_burst_matrix(matrix: Matrix) -> None:
    def observe(
        channel: int, waveform: str, reason: str,
        time_reference: float = 1000,
    ) -> None:
        matrix.observe(
            channel, waveform, frequency_hz=time_reference,
            expected_vpp=None, reason=reason,
        )

    def not_on_scope(channel: int, reason: str) -> None:
        matrix.report["physical_observations"].append({
            "generator_channel": f"C{channel}",
            "scope_channel": f"C{SCOPE_MAP[channel]}",
            "complete": True, "observable": False, "reason": reason,
        })

    for channel in (1, 2):
        output(
            matrix, channel, "sine", frequency="100kHz",
            amplitude="1Vpp", offset="0V", load="HZ", disable="",
        )
        for spacing in ("LINE", "LOG"):
            args = [
                "sweep-config", "--channel", str(channel),
                "--start", "1kHz", "--stop", "1MHz", "--time", "1s",
                "--spacing", spacing, "--direction", "UP",
                "--trigger-source", "INT", "--enable",
            ]
            matrix.case(
                f"C{channel} sweep spacing={spacing}", args,
                covers=(
                    "sweep.state", "sweep.start", "sweep.stop", "sweep.time",
                    "sweep.spacing", "sweep.direction", "sweep.trigger_source",
                    "sweep.summary",
                ),
            )
            observe(
                channel, "sweep",
                f"physical sweep spacing={spacing}", time_reference=1,
            )
        for direction in ("UP", "DOWN"):
            set_case(matrix, channel, "sweep.direction", direction)
            observe(channel, "sweep", f"physical sweep direction={direction}")
        for source in ("INT", "EXT", "MAN"):
            set_case(matrix, channel, "sweep.trigger_source", source)
            observe(channel, "sweep", f"physical sweep trigger source={source}")
        for state in ("ON", "OFF"):
            set_case(matrix, channel, "sweep.trigger_output", state)
            not_on_scope(
                channel,
                f"sweep trigger-output {state} is on the rear auxiliary "
                "connector, not SDS C2/C3",
            )
        set_case(matrix, channel, "sweep.trigger_source", "EXT")
        for edge in ("RISE",):
            set_case(matrix, channel, "sweep.edge", edge)
            not_on_scope(
                channel,
                f"sweep external/manual trigger edge {edge} needs a wired "
                "trigger stimulus",
            )
        set_case(matrix, channel, "sweep.trigger_source", "MAN")
        matrix.case(
            f"C{channel} manual sweep trigger",
            ["action", "sweep.trigger", "--channel", str(channel)],
            covers=("sweep.trigger",),
        )
        observe(channel, "sweep", "physical output after manual sweep trigger")
        matrix.case(
            f"C{channel} sweep off",
            ["sweep-config", "--channel", str(channel), "--disable"],
            covers=("sweep.state",),
        )
        output(
            matrix, channel, "sine", frequency="100kHz",
            amplitude="1Vpp", offset="0V",
        )

        for mode in ("NCYC", "GATE"):
            args = [
                "burst-config", "--channel", str(channel), "--mode", mode,
                "--trigger-source", "INT", "--enable",
            ]
            if mode == "NCYC":
                args.extend(["--cycles", "5", "--period", "10ms"])
            matrix.case(
                f"C{channel} burst mode={mode}", args,
                covers=(
                    "burst.state", "burst.mode", "burst.cycles",
                    "burst.period", "burst.trigger_source", "burst.summary",
                ),
            )
            observe(
                channel, "burst", f"physical burst mode={mode}",
                time_reference=1,
            )
        matrix.case(
            f"C{channel} burst NCYC context",
            [
                "burst-config", "--channel", str(channel), "--mode", "NCYC",
                "--cycles", "1", "--period", "1s",
                "--trigger-source", "INT", "--enable",
            ],
        )
        for phase in ("-360", "0", "180", "360"):
            set_case(matrix, channel, "burst.start_phase", phase)
            observe(channel, "burst", f"physical burst start phase={phase}")
        for delay in ("544ns", "1us", "1ms", "1s"):
            set_case(matrix, channel, "burst.delay", delay)
            observe(channel, "burst", f"physical burst delay={delay}")
        for cycles in ("1", "2", "1000000", "INF"):
            set_case(matrix, channel, "burst.cycles", cycles)
            observe(channel, "burst", f"physical burst cycles={cycles}")
        set_case(matrix, channel, "burst.cycles", "1")
        for source in ("INT", "EXT", "MAN"):
            set_case(matrix, channel, "burst.trigger_source", source)
            observe(channel, "burst", f"physical burst trigger source={source}")
        set_case(matrix, channel, "burst.mode", "GATE")
        for polarity in ("NEG", "POS"):
            set_case(matrix, channel, "burst.polarity", polarity)
            observe(channel, "burst", f"physical gated polarity={polarity}")
        set_case(matrix, channel, "burst.mode", "NCYC")
        for value in ("RISE", "FALL", "OFF"):
            set_case(matrix, channel, "burst.trigger_output", value)
            not_on_scope(
                channel,
                f"burst trigger-output {value} is not wired to SDS C2/C3",
            )
        set_case(matrix, channel, "burst.trigger_source", "EXT")
        set_case(matrix, channel, "burst.trigger_source", "MAN")
        matrix.case(
            f"C{channel} manual burst trigger",
            ["action", "burst.trigger", "--channel", str(channel)],
            covers=("burst.trigger",),
        )
        observe(channel, "burst", "physical output after manual burst trigger")
        matrix.case(
            f"C{channel} burst off",
            ["burst-config", "--channel", str(channel), "--disable"],
            covers=("burst.state",),
        )


def system_arb_matrix(matrix: Matrix) -> None:
    def current(channel: int, reason: str, waveform_override: str | None = None) -> None:
        config = require(sdg("config"), "generator config for observation")["data"]
        wave = config["channels"][f"C{channel}"]["wave"]
        waveform = waveform_override or wave.get("WVTP", "SINE").lower()
        frequency = (
            quantity(wave["FRQ"])
            if "FRQ" in wave and waveform not in {"noise", "dc"} else None
        )
        amplitude = (
            quantity(wave["AMP"])
            if "AMP" in wave and waveform not in {"noise", "dc", "harmonic"}
            else None
        )
        mean = quantity(wave.get("OFST", "0V"))
        matrix.observe(
            channel, waveform, frequency_hz=frequency,
            expected_vpp=amplitude, expected_mean=mean, reason=reason,
        )

    def observe_both(reason: str) -> None:
        for channel in (1, 2):
            current(channel, f"{reason}; C{channel}")

    def observe_trace_on(reason: str) -> None:
        config = require(sdg("config"), "trace config")["data"]
        observations = []
        try:
            require(
                sdg("set", "output.state", "ON", "--channel", "1"),
                "enable linked outputs through C1",
            )
            for channel, scope_channel in SCOPE_MAP.items():
                wave = config["channels"][f"C{channel}"]["wave"]
                frequency = quantity(wave["FRQ"])
                amplitude = quantity(wave["AMP"])
                scale = configure_observation_scope(
                    scope_channel, frequency_hz=frequency,
                    expected_vpp=amplitude,
                    expected_mean=quantity(wave.get("OFST", "0V")),
                )
                time.sleep(0.45)
                measured = require(
                    sds(
                        "measure", "all", "--source",
                        f"C{scope_channel}", "--json",
                    ),
                    f"trace SDS C{scope_channel}",
                )
                values = measured["data"]["measurements"]
                if not isinstance(values.get("pkpk"), (int, float)):
                    raise RuntimeError(f"trace C{scope_channel} has no pkpk")
                observations.append({
                    "generator_channel": f"C{channel}",
                    "scope_channel": f"C{scope_channel}",
                    "scale_v_per_div": scale,
                    "values": {
                        key: values[key] for key in
                        ("freq", "pkpk", "max", "min", "mean", "rms")
                    },
                    "record": measured,
                })
        finally:
            off = sdg("set", "output.state", "OFF", "--channel", "1")
            if off["returncode"]:
                raise RuntimeError(off["stderr"])
        matrix.report["physical_observations"].append({
            "complete": True, "observable": True,
            "reason": reason, "linked_channels": observations,
        })

    for channel, frequency in ((1, "2MHz"), (2, "2MHz")):
        output(
            matrix, channel, "sine", frequency=frequency,
            amplitude="2Vpp", offset="0V", phase="0",
            load="HZ", disable="",
        )
    matrix.case("identity", ["get", "ieee.idn", "--json"], covers=("ieee.idn",))
    matrix.case("operation complete query", ["get", "ieee.opc", "--json"], covers=("ieee.opc",))
    matrix.case("operation complete action", ["action", "ieee.opc"], covers=("ieee.opc",))
    matrix.skip(("ieee.reset",), "Destructive reset is validated offline and in recover; not repeated in a state matrix.")
    matrix.case("generator config", ["config"])

    for name in (
        "coupling.trace", "coupling.frequency", "coupling.phase",
        "coupling.amplitude",
    ):
        for value in ("ON", "OFF"):
            set_case(matrix, None, name, value)
            if name == "coupling.trace" and value == "ON":
                observe_trace_on("physical coupling.trace=ON")
            else:
                observe_both(f"physical {name}={value}")
    for name, values in (
        ("coupling.frequency_deviation", ("-1MHz", "0Hz", "1MHz")),
        ("coupling.frequency_ratio", ("0.1", "1", "10")),
        ("coupling.phase_deviation", ("-360", "0", "180", "360")),
        ("coupling.phase_ratio", ("0.1", "1", "10")),
        ("coupling.amplitude_deviation", ("-1V", "0V", "1V")),
        ("coupling.amplitude_ratio", ("0.1", "1", "10")),
    ):
        # Activate the matching coupling family before its numeric child.
        parent = (
            "coupling.frequency" if ".frequency_" in name else
            "coupling.phase" if ".phase_" in name else
            "coupling.amplitude"
        )
        set_case(matrix, None, parent, "ON")
        for value in values:
            set_case(matrix, None, name, value)
            observe_both(f"physical {name}={value}")
        set_case(matrix, None, parent, "OFF")
    matrix.covered.add("coupling.summary")
    for mode in ("PHASELOCKED", "INDEPENDENT"):
        set_case(matrix, None, "phase.mode", mode)
        observe_both(f"physical phase mode={mode}")
    matrix.case(
        "phase align while outputs muted", ["phase-align", "--yes"],
        covers=("phase.align",),
    )
    observe_both("physical output after phase align")

    set_case(matrix, None, "clock.source", "INT")
    observe_both("physical frequency with internal reference clock")
    matrix.covered.add("clock.summary")
    matrix.skip(
        ("clock.source",),
        "EXT value intentionally omitted because no external 10 MHz reference is connected; INT is tested.",
    )
    matrix.case(
        "counter on for contextual fields",
        ["counter", "--enable"], covers=("counter.state",),
    )
    for coupling in ("AC", "DC"):
        matrix.case(
            f"counter coupling={coupling}",
            ["counter", "--coupling", coupling],
            covers=("counter.coupling", "counter.summary"),
        )
        matrix.report["physical_observations"].append({
            "complete": True, "observable": False,
            "reason": "counter input is not connected to SDS C2/C3",
            "parameter": f"counter.coupling={coupling}",
        })
    for state in ("ON", "OFF"):
        matrix.case(
            f"counter HFR={state}", ["counter", "--hfr", state],
            covers=("counter.hfr",),
        )
        matrix.report["physical_observations"].append({
            "complete": True, "observable": False,
            "reason": "counter input is not connected to SDS C2/C3",
            "parameter": f"counter.hfr={state}",
        })
    for reference in ("10MHz", "100MHz"):
        matrix.case(
            f"counter reference={reference}",
            ["counter", "--reference", reference],
            covers=("counter.reference",),
        )
        matrix.report["physical_observations"].append({
            "complete": True, "observable": False,
            "reason": "counter input is not connected to SDS C2/C3",
            "parameter": f"counter.reference={reference}",
        })
    for trigger in ("-2.5V", "0V", "1.5V"):
        matrix.case(
            f"counter trigger={trigger}",
            ["counter", "--trigger", trigger],
            covers=("counter.trigger",),
        )
        matrix.report["physical_observations"].append({
            "complete": True, "observable": False,
            "reason": "counter input is not connected to SDS C2/C3",
            "parameter": f"counter.trigger={trigger}",
        })
    matrix.case("counter on", ["counter", "--enable"], covers=("counter.state",))
    matrix.case("counter off", ["counter", "--disable"], covers=("counter.state",))

    set_case(matrix, None, "protection.voltage", "ON")
    matrix.skip(
        ("protection.voltage",),
        "OFF is intentionally omitted because protection must remain enabled; ON is tested.",
    )
    matrix.report["physical_observations"].append({
        "complete": True, "observable": False,
        "reason": (
            "protection remains enabled; deliberately creating an "
            "overload is outside this safe matrix"
        ),
        "parameter": "protection.voltage=ON",
    })

    for channel in (1, 2):
        output(
            matrix, channel, "sine", frequency="1kHz",
            amplitude="1Vpp", offset="0V", phase="0",
        )
        set_case(matrix, channel, "harmonic.state", "ON")
        for harmonic_type in ("EVEN", "ODD", "ALL"):
            set_case(matrix, channel, "harmonic.type", harmonic_type)
            current(
                channel, f"physical harmonic type={harmonic_type}",
                waveform_override="harmonic",
            )
        for config in (
            "2,HARMDBC,-6,HARMPHASE,0",
            "3,HARMDBC,-20,HARMPHASE,90",
            "10,HARMAMP,0.1,HARMPHASE,180",
        ):
            set_case(matrix, channel, "harmonic.config", config)
            current(
                channel, f"physical harmonic config={config}",
                waveform_override="harmonic",
            )
        set_case(matrix, channel, "harmonic.state", "OFF")
        matrix.covered.add("harmonic.summary")

    builtins = matrix.case(
        "built-in arbitrary catalog", ["arb", "list"],
        covers=("arb.catalog",),
        timeout=60,
    )
    matrix.case("user arbitrary catalog", ["arb", "list", "--user"], timeout=60)
    response = builtins["result"].get("data", {}).get("response", "")
    indices = sorted({int(value) for value in re.findall(r"(?:^|,)\s*M(\d+)\s*,", response)})
    if not indices:
        raise RuntimeError("built-in arbitrary catalog contained no indices")
    matrix.report["built_in_arb_indices"] = indices
    for channel in (1, 2):
        output(
            matrix, channel, "arb", frequency="1kHz",
            amplitude="1Vpp", offset="0V", phase="0",
        )
        configure_observation_scope(
            SCOPE_MAP[channel], frequency_hz=1000,
            expected_vpp=1.0, expected_mean=0.0,
        )
        for index in indices:
            unavailable = channel == 2 and 29 <= index <= 31
            matrix.case(
                f"C{channel} built-in arb M{index}",
                ["arb", "select", str(index), "--channel", str(channel)],
                covers=("arb.index", "arb.summary"),
                expected=not unavailable,
            )
            if unavailable:
                matrix.report["physical_observations"].append({
                    "generator_channel": "C2",
                    "scope_channel": "C3",
                    "waveform": "arb",
                    "complete": True,
                    "observable": False,
                    "reason": (
                        f"built-in M{index} is absent from the tested "
                        "firmware's channel-2 selection table"
                    ),
                })
                continue
            matrix.observe(
                channel, "arb", frequency_hz=1000,
                expected_vpp=None,
                reason=f"physical built-in arbitrary waveform M{index}",
                scope_preconfigured=True,
            )
    matrix.skip(
        ("arb.name",),
        "User-wave NAME selection is not tested because firmware upload is unsupported and no known user wave exists.",
    )


def invalid_matrix(matrix: Matrix) -> None:
    invalid = [
        ("sine duty", ["output", "--channel", "1", "--waveform", "sine", "--duty", "50"]),
        ("square symmetry", ["output", "--channel", "1", "--waveform", "square", "--symmetry", "50"]),
        ("ramp width", ["output", "--channel", "1", "--waveform", "ramp", "--width", "1us"]),
        ("pulse phase", ["output", "--channel", "1", "--waveform", "pulse", "--phase", "90"]),
        ("noise frequency", ["output", "--channel", "1", "--waveform", "noise", "--frequency", "1kHz"]),
        ("dc amplitude", ["output", "--channel", "1", "--waveform", "dc", "--amplitude", "1Vpp"]),
        ("sine over frequency", ["output", "--channel", "1", "--waveform", "sine", "--frequency", "120000001Hz"]),
        ("square over frequency", ["output", "--channel", "1", "--waveform", "square", "--frequency", "25000001Hz"]),
        ("ramp over frequency", ["output", "--channel", "1", "--waveform", "ramp", "--frequency", "1000001Hz"]),
        ("high-Z low amplitude", ["output", "--channel", "1", "--amplitude", "1mVpp", "--load", "HZ"]),
        ("high-Z high amplitude", ["output", "--channel", "1", "--amplitude", "20.001Vpp", "--load", "HZ"]),
        ("50-ohm high amplitude", ["output", "--channel", "1", "--amplitude", "10.001Vpp", "--load", "50"]),
        ("rail excursion", ["output", "--channel", "1", "--amplitude", "20Vpp", "--offset", "1V", "--load", "HZ"]),
        ("bad phase", ["output", "--channel", "1", "--waveform", "sine", "--phase", "361"]),
        ("frequency-dependent duty low", ["output", "--channel", "1", "--waveform", "square", "--frequency", "1kHz", "--duty", "0.001"]),
        ("frequency-dependent duty high", ["output", "--channel", "1", "--waveform", "square", "--frequency", "25MHz", "--duty", "40"]),
        ("short pulse width", ["output", "--channel", "1", "--waveform", "pulse", "--width", "16.2ns"]),
        ("short pulse edge", ["output", "--channel", "1", "--waveform", "pulse", "--rise", "8.3ns"]),
        ("ASK shape", modulation_args("ask", 1, "INT", shape="SINE")),
        ("FSK channel source", modulation_args("fsk", 1, "CH1")),
        ("AM channel source", modulation_args("am", 1, "CH2")),
        ("PSK deviation", modulation_args("psk", 1, "INT", deviation="90")),
        ("AM depth over", modulation_args("am", 1, "INT", depth="120.001")),
        ("PM deviation over", modulation_args("pm", 1, "INT", deviation="360.001")),
        ("modulation frequency low", modulation_args("am", 1, "INT", frequency="0.999mHz")),
        ("modulation frequency high", modulation_args("am", 1, "INT", frequency="1.000001MHz")),
        ("noise modulation frequency", modulation_args("am", 1, "INT", shape="NOISE", frequency="1kHz")),
        ("FSK hop below minimum", modulation_args("fsk", 1, "INT", frequency="1kHz", hop_frequency="1uHz")),
        ("unsupported step sweep", ["sweep-config", "--channel", "1", "--spacing", "STEP", "--enable"]),
        ("unsupported falling sweep edge", ["set", "sweep.edge", "FALL", "--channel", "1"]),
        ("unsupported sweep center", ["set", "sweep.center", "500kHz", "--channel", "1"]),
        ("unsupported sweep span", ["set", "sweep.span", "500kHz", "--channel", "1"]),
        ("burst delay below firmware minimum", ["burst-config", "--channel", "1", "--mode", "NCYC", "--delay", "543ns", "--enable"]),
        ("burst delay above firmware maximum", ["burst-config", "--channel", "1", "--mode", "NCYC", "--delay", "1.001s", "--enable"]),
        ("unverifiable burst trigger edge", ["set", "burst.edge", "RISE", "--channel", "1"]),
        ("unverifiable burst count", ["set", "burst.count", "1", "--channel", "1"]),
        ("counter trigger above firmware maximum", ["counter", "--trigger", "1.5001V"]),
        ("channel-2 absent built-in M29", ["arb", "select", "29", "--channel", "2"]),
        ("built-in index above catalog", ["arb", "select", "197", "--channel", "1"]),
        ("reset unconfirmed", ["action", "ieee.reset"]),
        ("OPC is not writable", ["set", "ieee.opc", "1"]),
        ("noise stdev over installed limit", ["set", "wave.noise_stdev", "1V", "--channel", "1"]),
    ]
    for name, args in invalid:
        matrix.case(name, args, expected=False)
    matrix.skip(
        tuple(item["name"] for item in matrix.report["catalog"]),
        "This group tests rejection paths; positive catalog coverage is recorded by the other groups.",
    )


def quantity(text: str) -> float:
    match = re.fullmatch(
        r"\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)"
        r"\s*([pnumkKMG]?)(?:[Hh][Zz]|[Vv](?:pp|rms)?|[Ss]|%|[Oo]hm)?\s*",
        text,
    )
    if not match:
        raise RuntimeError(f"cannot parse matrix quantity {text!r}")
    multipliers = {
        "": 1.0, "p": 1e-12, "n": 1e-9, "u": 1e-6,
        "m": 1e-3, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9,
    }
    return float(match.group(1)) * multipliers[match.group(2)]


def scope_125_at_least(value: float) -> float:
    exponent = math.floor(math.log10(value))
    decade = 10.0 ** exponent
    normalized = value / decade
    for step in (1.0, 2.0, 5.0, 10.0):
        if normalized <= step * (1 + 1e-12):
            return step * decade
    raise AssertionError("unreachable")


def scope_scale_for(vpp: float) -> float:
    return min(10.0, max(0.0005, scope_125_at_least(max(vpp, 0.002) / 5)))


def configure_observation_scope(
    scope_channel: int, *,
    frequency_hz: float | None,
    expected_vpp: float | None,
    expected_mean: float,
) -> float:
    scale = scope_scale_for(expected_vpp if expected_vpp is not None else 2.0)
    timebase = (
        scope_125_at_least(max(0.5 / frequency_hz, 2e-9))
        if frequency_hz is not None else 0.0001
    )
    require(sds("set", "timebase.scale", f"{timebase:.12g}"), "scope timebase")
    require(sds("set", "timebase.delay", "0"), "scope delay")
    for name, value in (
        ("switch", "ON"), ("impedance", "ONEMeg"),
        ("coupling", "DC"), ("bwlimit", "FULL"),
    ):
        require(
            sds("set", f"channel.n.{name}", value, "--n", str(scope_channel)),
            f"scope C{scope_channel} {name}",
        )
    require(
        sds(
            "set", "channel.n.probe", "DEFault", "--n", str(scope_channel),
        ),
        f"scope C{scope_channel} probe",
    )
    require(
        sds(
            "set", "channel.n.scale", f"{scale:.12g}",
            "--n", str(scope_channel),
        ),
        f"scope C{scope_channel} scale",
    )
    # On this SDS firmware OFST is the display displacement, opposite to the
    # input voltage placed at center (for example, -9 V input uses +9 V OFST).
    require(
        sds(
            "set", "channel.n.offset", f"{-expected_mean:.12g}",
            "--n", str(scope_channel),
        ),
        f"scope C{scope_channel} offset",
    )
    # Trigger level validation depends on the source channel's offset/range,
    # therefore configure it only after the vertical axis is in place.
    require(sds("set", "trigger.type", "EDGE"), "scope trigger type")
    require(sds("set", "trigger.mode", "AUTO"), "scope trigger mode")
    require(
        sds("set", "trigger.edge.source", f"C{scope_channel}"),
        f"scope trigger source C{scope_channel}",
    )
    require(
        sds("set", "trigger.edge.level", f"{expected_mean:.12g}"),
        "scope trigger level",
    )
    return scale


def observe_scope(
    generator_channel: int, waveform: str, *,
    frequency_hz: float | None,
    expected_vpp: float | None,
    expected_mean: float,
    reason: str,
    scope_preconfigured: bool = False,
) -> dict:
    scope_channel = SCOPE_MAP[generator_channel]
    record = {
        "generator_channel": f"C{generator_channel}",
        "scope_channel": f"C{scope_channel}",
        "waveform": waveform,
        "expected_frequency_hz": frequency_hz,
        "expected_vpp": expected_vpp,
        "expected_mean_v": expected_mean,
        "reason": reason,
        "observable": True,
        "complete": False,
        "commands": [],
    }
    try:
        if scope_preconfigured:
            # The built-in ARB sweep keeps input/timebase/trigger settings.
            # Reset only scale because a low-level predecessor may rerange it.
            scale = scope_scale_for(1.0)
            require(
                sds(
                    "set", "channel.n.scale", f"{scale:.12g}",
                    "--n", str(scope_channel),
                ),
                f"scope C{scope_channel} scale",
            )
        else:
            scale = configure_observation_scope(
                scope_channel, frequency_hz=frequency_hz,
                expected_vpp=expected_vpp, expected_mean=expected_mean,
            )
        baseline_vpp = None
        if expected_vpp is not None and expected_vpp <= 0.01:
            time.sleep(0.25)
            baseline_record = require(
                sds(
                    "measure", "pkpk", "--source",
                    f"C{scope_channel}", "--json",
                ),
                f"SDS C{scope_channel} baseline pkpk",
            )
            baseline_vpp = measurement_value(baseline_record)
            record["same_range_output_off_baseline"] = baseline_record
            record["baseline_vpp"] = baseline_vpp
        on = sdg(
            "set", "output.state", "ON",
            "--channel", str(generator_channel),
        )
        record["commands"].append(on)
        require(on, f"enable SDG C{generator_channel}")
        settle = (
            0.45 if frequency_hz is None
            else min(8.0, max(0.45, 6.0 / frequency_hz))
        )
        time.sleep(settle)
        nonscalar_frequency_waveforms = {
            "arb", "modulated", "sweep", "burst", "harmonic",
        }
        metrics = (
            ("mean", "pkpk", "max", "min", "rms", "stdev")
            if waveform in {"noise", "dc"} else
            ("pkpk", "max", "min", "mean", "rms")
            if waveform in nonscalar_frequency_waveforms else
            ("freq", "pkpk", "max", "min", "mean", "rms")
        )
        if waveform in {"square", "pulse"}:
            metrics += ("duty", "rise", "fall")
        all_record = require(
            sds(
                "measure", "all", "--source",
                f"C{scope_channel}", "--json",
            ),
            f"SDS C{scope_channel} all measurements",
        )
        all_values = all_record.get("data", {}).get("measurements", {})
        values = {
            metric: float(all_values[metric])
            for metric in metrics
            if isinstance(all_values.get(metric), (int, float))
        }
        missing = [metric for metric in metrics if metric not in values]
        if missing:
            raise RuntimeError(
                f"SDS C{scope_channel} has no numeric "
                f"{', '.join(missing)} measurement"
            )
        records = {"all": all_record}
        if waveform != "dc":
            divisions = values["pkpk"] / scale
            if not 2 <= divisions <= 6:
                scale = scope_scale_for(values["pkpk"])
                require(
                    sds(
                        "set", "channel.n.scale", f"{scale:.12g}",
                        "--n", str(scope_channel),
                    ),
                    f"rerange SDS C{scope_channel}",
                )
                time.sleep(0.3)
                all_record = require(
                    sds(
                        "measure", "all", "--source",
                        f"C{scope_channel}", "--json",
                    ),
                    f"reranged SDS C{scope_channel} all measurements",
                )
                all_values = all_record.get("data", {}).get("measurements", {})
                values = {
                    metric: float(all_values[metric])
                    for metric in metrics
                    if isinstance(all_values.get(metric), (int, float))
                }
                missing = [metric for metric in metrics if metric not in values]
                if missing:
                    raise RuntimeError(
                        f"reranged SDS C{scope_channel} has no numeric "
                        f"{', '.join(missing)} measurement"
                    )
                records = {"all": all_record}
                divisions = values["pkpk"] / scale
            if not 2 <= divisions <= 6:
                record["range_valid"] = False
                record["range_interpretation"] = (
                    "Time-varying/externally driven mode changed level between "
                    "the ranging and verification acquisitions."
                )
                if waveform not in nonscalar_frequency_waveforms:
                    raise RuntimeError(
                        f"SDS C{scope_channel} occupies {divisions:g} divisions "
                        f"at {scale:g} V/div"
                    )
            else:
                record["range_valid"] = True
            record["peak_to_peak_divisions"] = divisions
        resolution_limited = (
            expected_vpp is not None
            and baseline_vpp is not None
            and expected_vpp < 3 * max(baseline_vpp, 1e-12)
        )
        record["resolution_limited"] = resolution_limited
        if (
            frequency_hz is not None
            and waveform not in nonscalar_frequency_waveforms
        ):
            frequency_tolerance = 0.05 if resolution_limited else 0.01
            if abs(values["freq"] / frequency_hz - 1) > frequency_tolerance:
                raise RuntimeError(
                    f"frequency {values['freq']:g} differs from "
                    f"{frequency_hz:g} Hz by more than "
                    f"{frequency_tolerance:.0%}"
                )
        elif (
            waveform in nonscalar_frequency_waveforms
            and frequency_hz is not None
        ):
            record["frequency_interpretation"] = (
                "Scalar frequency can follow feature crossings for this "
                "complex/time-varying waveform; it is not used as physical "
                "frequency evidence."
            )
        if expected_vpp is not None:
            tolerance = 0.35 if (frequency_hz or 0) > 40e6 else 0.15
            if (
                not resolution_limited
                and abs(values["pkpk"] / expected_vpp - 1) > tolerance
            ):
                raise RuntimeError(
                    f"amplitude {values['pkpk']:g} differs from "
                    f"{expected_vpp:g} Vpp by more than {tolerance:.0%}"
                )
        if waveform == "dc":
            tolerance_v = max(0.02, abs(expected_mean) * 0.03)
            if abs(values["mean"] - expected_mean) > tolerance_v:
                raise RuntimeError(
                    f"DC mean {values['mean']:g} differs from "
                    f"{expected_mean:g} V"
                )
        if waveform == "noise":
            tolerance_v = max(0.075, abs(expected_mean) * 0.15)
            if abs(values["mean"] - expected_mean) > tolerance_v:
                raise RuntimeError(
                    f"noise mean {values['mean']:g} differs from "
                    f"{expected_mean:g} V"
                )
        record.update({
            "scale_v_per_div": scale,
            "values": values,
            "records": records,
            "complete": True,
        })
    except Exception as exc:
        record["error"] = str(exc)
    finally:
        off = sdg(
            "set", "output.state", "OFF",
            "--channel", str(generator_channel),
        )
        record["commands"].append(off)
        if off["returncode"]:
            record["complete"] = False
            record["error"] = (
                record.get("error", "") + "; output-off failed: "
                + off["stderr"].strip()
            ).strip("; ")
    return record


def scope_snapshot() -> dict:
    snapshot = {"channels": {}, "timebase": {}, "trigger": {}}
    for scope_channel in SCOPE_MAP.values():
        snapshot["channels"][str(scope_channel)] = {
            name: require(
                sds(
                    "get", f"channel.n.{name}", "--n", str(scope_channel),
                ),
                f"scope C{scope_channel} {name}",
            )["stdout"].strip()
            for name in (
                "switch", "impedance", "probe", "coupling",
                "scale", "offset", "bwlimit",
            )
        }
    for name in ("scale", "delay"):
        snapshot["timebase"][name] = require(
            sds("get", f"timebase.{name}"), f"scope timebase {name}",
        )["stdout"].strip()
    snapshot["trigger_status"] = require(
        sds("get", "trigger.status"), "scope trigger status",
    )["stdout"].strip()
    for name in ("type", "mode", "edge.source", "edge.level"):
        snapshot["trigger"][name] = require(
            sds("get", f"trigger.{name}"), f"scope trigger {name}",
        )["stdout"].strip()
    return snapshot


def restore_scope(snapshot: dict, report: dict) -> None:
    restored = report.setdefault("scope_restore", [])
    for channel_text, values in snapshot["channels"].items():
        for name in ("impedance", "coupling", "scale", "offset", "bwlimit"):
            restored.append(require(
                sds(
                    "set", f"channel.n.{name}", values[name],
                    "--n", channel_text,
                ),
                f"restore C{channel_text} {name}",
            ))
        restored.append(require(
            sds(
                "set", "channel.n.probe", "VALue", values["probe"],
                "--n", channel_text,
            ),
            f"restore C{channel_text} probe",
        ))
        restored.append(require(
            sds(
                "set", "channel.n.switch", values["switch"],
                "--n", channel_text,
            ),
            f"restore C{channel_text} switch",
        ))
    for name, value in snapshot["timebase"].items():
        restored.append(require(
            sds("set", f"timebase.{name}", value),
            f"restore timebase {name}",
        ))
    restored.append(require(
        sds("set", "trigger.type", snapshot["trigger"]["type"]),
        "restore trigger type",
    ))
    restored.append(require(
        sds("set", "trigger.mode", snapshot["trigger"]["mode"]),
        "restore trigger mode",
    ))
    if snapshot["trigger"]["type"].strip().upper() == "EDGE":
        restored.append(require(
            sds(
                "set", "trigger.edge.source",
                snapshot["trigger"]["edge.source"],
            ),
            "restore trigger edge source",
        ))
        restored.append(require(
            sds(
                "set", "trigger.edge.level",
                snapshot["trigger"]["edge.level"],
            ),
            "restore trigger edge level",
        ))
    action = "trigger.stop" if "STOP" in snapshot["trigger_status"].upper() else "trigger.run"
    restored.append(require(sds("action", action), f"restore {action}"))


def measurement_value(record: dict) -> float:
    measurements = record.get("data", {}).get("measurements", {})
    if len(measurements) != 1:
        raise RuntimeError(f"invalid measurement: {record}")
    value = next(iter(measurements.values()))
    if not isinstance(value, (int, float)):
        raise RuntimeError(f"nonnumeric measurement: {record}")
    return float(value)


def physical_matrix(matrix: Matrix) -> None:
    snapshot = scope_snapshot()
    matrix.report["scope_before"] = snapshot
    try:
        # Two periods of the slower 1 kHz channel must fit on screen for the
        # SDS scalar frequency detector; one period can return "****".
        require(sds("set", "timebase.scale", "0.0002"), "scope timebase")
        require(sds("set", "timebase.delay", "0"), "scope delay")
        for generator_channel, scope_channel in SCOPE_MAP.items():
            for name, value in (
                ("switch", "ON"), ("impedance", "ONEMeg"),
                ("coupling", "DC"), ("bwlimit", "FULL"),
                ("offset", "0"),
            ):
                require(
                    sds(
                        "set", f"channel.n.{name}", value,
                        "--n", str(scope_channel),
                    ),
                    f"scope C{scope_channel} {name}",
                )
            require(
                sds(
                    "set", "channel.n.probe", "DEFault",
                    "--n", str(scope_channel),
                ),
                f"scope C{scope_channel} probe",
            )
            scale = "0.2" if generator_channel == 1 else "0.5"
            require(
                sds(
                    "set", "channel.n.scale", scale,
                    "--n", str(scope_channel),
                ),
                f"scope C{scope_channel} scale",
            )
        stimuli = {
            1: {"frequency": "1kHz", "amplitude": "1Vpp", "scope_scale": 0.2},
            2: {"frequency": "2kHz", "amplitude": "1.2Vpp", "scope_scale": 0.5},
        }
        for channel, values in stimuli.items():
            matrix.case(
                f"C{channel} physical output on",
                [
                    "output", "--channel", str(channel), "--waveform", "sine",
                    "--frequency", values["frequency"],
                    "--amplitude", values["amplitude"], "--offset", "0V",
                    "--phase", "0", "--load", "HZ", "--enable",
                ],
                covers=("output.state", "output.load", "wave.frequency", "wave.amplitude"),
            )
        time.sleep(0.5)
        measurements = []
        for generator_channel, scope_channel in SCOPE_MAP.items():
            require(sds("set", "trigger.type", "EDGE"), "physical trigger type")
            require(sds("set", "trigger.mode", "AUTO"), "physical trigger mode")
            require(
                sds("set", "trigger.edge.source", f"C{scope_channel}"),
                f"physical trigger C{scope_channel}",
            )
            require(sds("set", "trigger.edge.level", "0"), "physical trigger level")
            time.sleep(0.25)
            records = {
                metric: require(
                    sds(
                        "measure", metric, "--source",
                        f"C{scope_channel}", "--json",
                    ),
                    f"C{scope_channel} {metric}",
                )
                for metric in ("freq", "pkpk", "max", "min", "mean", "rms")
            }
            values = {
                metric: measurement_value(record)
                for metric, record in records.items()
            }
            divisions = values["pkpk"] / stimuli[generator_channel]["scope_scale"]
            if not 2 <= divisions <= 6:
                raise RuntimeError(
                    f"SDS C{scope_channel} occupies {divisions:g} divisions"
                )
            expected_frequency = 1000 * generator_channel
            expected_amplitude = 1.0 if generator_channel == 1 else 1.2
            if abs(values["freq"] / expected_frequency - 1) > 0.01:
                raise RuntimeError(
                    f"SDG C{generator_channel}->SDS C{scope_channel} frequency mismatch"
                )
            if abs(values["pkpk"] / expected_amplitude - 1) > 0.05:
                raise RuntimeError(
                    f"SDG C{generator_channel}->SDS C{scope_channel} amplitude mismatch"
                )
            measurements.append({
                "generator_channel": f"C{generator_channel}",
                "scope_channel": f"C{scope_channel}",
                "scale_v_per_div": stimuli[generator_channel]["scope_scale"],
                "peak_to_peak_divisions": divisions,
                "values": values,
                "records": records,
            })
        matrix.report["physical_measurements"] = measurements
    finally:
        for channel in (1, 2):
            matrix.report["cleanup"].append(sdg(
                "set", "output.state", "OFF", "--channel", str(channel),
            ))
        restore_scope(snapshot, matrix.report)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("group", choices=GROUPS)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output_path = args.output or ROOT / "validation" / f"matrix-{args.group}.json"
    matrix = Matrix(args.group)
    failure: Exception | None = None
    try:
        cleanup_generator(matrix)
        identity = require(sdg("info"), "SDG identity")
        scope = require(sds("info"), "SDS identity")
        matrix.report["instrument"] = identity["data"]
        matrix.report["scope"] = scope["data"]
        globals()[args.group.replace("-", "_") + "_matrix"](matrix)
        matrix.health()
        matrix.finish()
    except Exception as exc:
        failure = exc
        matrix.report["error"] = str(exc)
    finally:
        try:
            cleanup_generator(matrix)
        except Exception as exc:
            matrix.report["cleanup_error"] = str(exc)
            failure = failure or exc
        try:
            restore_scope(matrix.scope_before, matrix.report)
        except Exception as exc:
            matrix.report["scope_restore_error"] = str(exc)
            failure = failure or exc
        matrix.report["finished"] = datetime.now().astimezone().isoformat()
        matrix.report["summary"] = {
            "cases": len(matrix.report["cases"]),
            "accepted": sum(item["accepted"] for item in matrix.report["cases"]),
            "expected_rejections": sum(
                not item["expected_success"] and not item["accepted"]
                for item in matrix.report["cases"]
            ),
            "complete": matrix.report["complete"],
        }
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(matrix.report, indent=2) + "\n")
        print(json.dumps(matrix.report["summary"], indent=2))
        print(output_path)
    if failure:
        print(f"matrix failed: {failure}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
