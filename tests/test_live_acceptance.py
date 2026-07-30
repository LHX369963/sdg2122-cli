import csv
import importlib.util
import math
from pathlib import Path

import pytest


SPEC = importlib.util.spec_from_file_location(
    "live_acceptance",
    Path(__file__).parents[1] / "tools/live_acceptance.py",
)
live = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(live)


def test_measurement_value():
    record = {"data": {"source": "C1", "measurements": {"PKPK": 2.01}}}
    assert live.measurement_value(record) == 2.01
    with pytest.raises(RuntimeError):
        live.measurement_value({"data": {"measurements": {}}})


def _write_sine(path: Path, phase_degrees: float) -> None:
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=("index", "time_seconds", "code", "volts"),
        )
        writer.writeheader()
        for index in range(8192):
            instant = index / 8192 / 1000
            volts = math.sin(2 * math.pi * 1000 * instant + math.radians(phase_degrees))
            writer.writerow({
                "index": index, "time_seconds": instant,
                "code": 0, "volts": volts,
            })


def test_phase_difference_from_synchronized_csv(tmp_path):
    c1, c2 = tmp_path / "c1.csv", tmp_path / "c2.csv"
    _write_sine(c1, 0)
    _write_sine(c2, 90)
    # The exp(-jwt) DFT convention reports a positive phase lead.
    assert live._phase_difference(c1, c2, 1000) == pytest.approx(90, abs=0.05)
