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


def test_performance_group_is_exposed():
    assert "performance" in live.GROUPS


@pytest.mark.parametrize(
    ("requested", "expected"),
    ((2.5e-8, 5e-8), (8.4e-9, 1e-8), (5e-9, 5e-9), (2e-5, 2e-5)),
)
def test_scope_125_at_least(requested, expected):
    assert live._scope_125_at_least(requested) == pytest.approx(expected)
