#!/usr/bin/env python3
"""Guarded SDG2122X -> SDS824X HD connected acceptance runner."""

from __future__ import annotations

import argparse
import json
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


def command(argv: list[str], *, parse_json: bool = True) -> dict | str:
    result = subprocess.run(argv, text=True, capture_output=True)
    record = {
        "argv": argv, "returncode": result.returncode,
        "stdout": result.stdout, "stderr": result.stderr,
    }
    if result.returncode:
        raise RuntimeError(json.dumps(record, indent=2))
    if not parse_json:
        return record
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return record


def sdg(*args: str):
    return command([str(SDG), "--serial", SDG_SERIAL, *args])


def sds(*args: str):
    return command([str(SDS), "--serial", SDS_SERIAL, *args])


def cleanup(report: dict) -> None:
    errors = []
    for channel in (1, 2):
        for args in (
            ("set", "output.state", "OFF", "--channel", str(channel)),
            ("set", "output.load", "HZ", "--channel", str(channel)),
        ):
            try:
                report["cleanup"].append(sdg(*args))
            except Exception as exc:
                errors.append(str(exc))
    if errors:
        report["cleanup_errors"] = errors
        raise RuntimeError("cleanup failed: " + "; ".join(errors))


def prepare_scope(report: dict) -> None:
    report["scope_before"] = sds("config")
    for channel in (1, 2):
        report["steps"].append(sds("set", "channel.n.switch", "ON", "--n", str(channel)))
        report["steps"].append(sds("set", "channel.n.impedance", "ONEMeg", "--n", str(channel)))
        report["steps"].append(sds("set", "channel.n.probe", "1", "--n", str(channel)))
        report["steps"].append(sds("set", "channel.n.coupling", "DC", "--n", str(channel)))
        report["steps"].append(sds("set", "channel.n.scale", "0.5", "--n", str(channel)))
        report["steps"].append(sds("set", "channel.n.offset", "0", "--n", str(channel)))


def identity(report: dict) -> None:
    report["steps"].append(sdg("info"))
    report["steps"].append(sdg("config"))
    report["steps"].append(sds("info"))


def levels(report: dict) -> None:
    prepare_scope(report)
    for channel in (1, 2):
        report["steps"].append(sdg(
            "output", "--channel", str(channel), "--waveform", "sine",
            "--frequency", "1kHz", "--amplitude", "2Vpp", "--offset", "0V",
            "--phase", "0", "--load", "HZ", "--enable",
        ))
    time.sleep(0.5)
    for channel in (1, 2):
        source = f"C{channel}"
        measured = {
            metric: sds("measure", metric, "--source", source, "--json")
            for metric in ("freq", "pkpk", "max", "min", "mean")
        }
        report["measurements"][source] = measured


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("group", choices=("identity", "levels"))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = {
        "group": args.group,
        "started": datetime.now().astimezone().isoformat(),
        "steps": [], "measurements": {}, "cleanup": [], "passed": False,
    }
    failure = None
    try:
        globals()[args.group](report)
        report["passed"] = True
    except Exception as exc:
        failure = exc
        report["error"] = str(exc)
    finally:
        try:
            cleanup(report)
        except Exception as exc:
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
