from contextlib import contextmanager
from pathlib import Path

import pytest

import sdg2122_cli.cli as cli
from sdg2122_cli.errors import ProtocolError, TransportError
from sdg2122_cli.transport import DeviceInfo


class FakeInstrument:
    def __init__(self):
        self.commands = []
        self.output = "C1:OUTP OFF,LOAD,HZ,PLRT,NOR"
        self.wave = "C1:BSWV WVTP,SINE,FRQ,1000HZ,AMP,2V,OFST,0V,PHSE,0"

    def write(self, command, **kwargs):
        self.commands.append(command)
        if command.startswith("C1:OUTP "):
            value = command.split(" ", 1)[1]
            if value in ("ON", "OFF"):
                self.output = f"C1:OUTP {value},LOAD,HZ,PLRT,NOR"
            elif value.startswith("LOAD,"):
                load = value.split(",", 1)[1]
                state = cli.parse_legacy_response(self.output)["STATE"]
                self.output = f"C1:OUTP {state},LOAD,{load},PLRT,NOR"
        return len(command)

    def query_text(self, command, **kwargs):
        self.commands.append(command)
        if command == "*IDN?":
            return "Siglent Technologies,SDG2122X,TEST,1.0"
        if command == "C1:OUTP?":
            return self.output
        if command == "C1:BSWV?":
            return self.wave
        raise AssertionError(command)


DEVICE = DeviceInfo(
    Path("/dev/usbtmc9"), "Siglent", "SDG2122X",
    "SDG2XTEST", "f4ec", "ee38",
)


def test_output_enable_requires_explicit_load():
    args = cli._build_parser().parse_args([
        "output", "--channel", "1", "--enable",
    ])
    with pytest.raises(ProtocolError, match="explicit --load"):
        cli._run_output(FakeInstrument(), args)


def test_safe_output_enable_and_readback():
    fake = FakeInstrument()
    args = cli._build_parser().parse_args([
        "output", "--channel", "1", "--load", "HZ", "--enable",
    ])
    result = cli._run_output(fake, args)
    assert result["readback"]["output"]["STATE"] == "ON"
    assert "C1:OUTP LOAD,HZ" in fake.commands
    assert "C1:OUTP ON" in fake.commands
    assert result["before"]["output"]["STATE"] == "OFF"


@pytest.mark.parametrize("args", [
    ["output", "--channel", "1", "--waveform", "sine", "--frequency", "121MHz"],
    ["output", "--channel", "1", "--waveform", "square", "--frequency", "26MHz"],
    ["output", "--channel", "1", "--amplitude", "20Vpp", "--offset", "1V", "--load", "HZ"],
    ["output", "--channel", "1", "--amplitude", "11Vpp", "--load", "50"],
])
def test_output_limits(args):
    with pytest.raises(ProtocolError):
        cli._validate_output(cli._build_parser().parse_args(args))


def test_output_uses_current_load_and_amplitude_for_holistic_limit():
    fake = FakeInstrument()
    fake.output = "C1:OUTP OFF,LOAD,50,PLRT,NOR"
    fake.wave = "C1:BSWV WVTP,SINE,FRQ,1000HZ,AMP,10V,OFST,0V,PHSE,0"
    args = cli._build_parser().parse_args([
        "output", "--channel", "1", "--offset", "1V",
    ])
    with pytest.raises(ProtocolError, match="selected-load rail"):
        cli._run_output(fake, args)


def test_output_frequency_uses_current_waveform_type():
    fake = FakeInstrument()
    fake.wave = "C1:BSWV WVTP,SQUARE,FRQ,1000HZ,AMP,2V,OFST,0V,PHSE,0"
    args = cli._build_parser().parse_args([
        "output", "--channel", "1", "--frequency", "26MHz",
    ])
    with pytest.raises(ProtocolError, match="SQUARE frequency"):
        cli._run_output(fake, args)


def test_live_mode_configuration_mutes_and_restores_output(monkeypatch):
    events = []
    fake = type("Instrument", (), {
        "query_text": lambda self, command: "C1:OUTP ON,LOAD,HZ,PLRT,NOR",
    })()

    def verified(instrument, name, value, channel):
        events.append((name, value, channel))
        return {"name": name, "value": value}

    monkeypatch.setattr(cli, "_set_verified", verified)

    def configure():
        events.append(("configure",))
        return [{"name": "configured"}]

    result = cli._configure_mode_muted(
        fake, 1, "sweep.state", configure,
    )
    assert events == [
        ("output.state", "OFF", 1),
        ("configure",),
        ("output.state", "ON", 1),
    ]
    assert len(result) == 3


def test_failed_live_mode_configuration_stays_muted(monkeypatch):
    events = []
    fake = type("Instrument", (), {
        "query_text": lambda self, command: "C1:OUTP ON,LOAD,HZ,PLRT,NOR",
    })()

    def verified(instrument, name, value, channel):
        events.append((name, value, channel))
        return {"name": name, "value": value}

    monkeypatch.setattr(cli, "_set_verified", verified)
    with pytest.raises(RuntimeError, match="configure"):
        cli._configure_mode_muted(
            fake, 1, "burst.state",
            lambda: (_ for _ in ()).throw(RuntimeError("configure")),
        )
    assert events == [
        ("output.state", "OFF", 1),
        ("burst.state", "OFF", 1),
    ]


def test_arb_sample_loader(tmp_path):
    path = tmp_path / "samples.csv"
    path.write_text("-1, -.5, 0, .5, 1, .5, 0, -.5\n")
    assert cli._load_samples(path) == [-1, -.5, 0, .5, 1, .5, 0, -.5]
    path.write_text("0 0 0 0 0 0 0 2\n")
    with pytest.raises(ProtocolError):
        cli._load_samples(path)


def test_built_in_arb_name_resolution():
    response = "STL M0, StairUp, M24, Cardiac, M25, Quake"
    assert cli._built_in_arb_index(response, "cardiac") == "24"
    assert cli._built_in_arb_index(response, "missing") is None


def test_user_arb_upload_requires_explicit_experimental_gate(tmp_path):
    samples = tmp_path / "samples.csv"
    samples.write_text("-1,-.5,0,.5,1,.5,0,-.5\n")
    args = cli._build_parser().parse_args([
        "arb", "upload", str(samples), "--name", "TEST", "--channel", "1",
        "--yes",
    ])
    with pytest.raises(ProtocolError, match="not accepted"):
        cli._run_arb(object(), args)


def test_recovery_ladder_stops_after_interface_repair(monkeypatch):
    args = cli._build_parser().parse_args([
        "--timeout", "10", "recover", "--attempts", "1",
    ])
    probes = iter((TransportError("stalled"), "Siglent,SDG2122X,S,1"))
    records = []
    monkeypatch.setattr(cli, "choose_device", lambda *a, **k: DEVICE)
    monkeypatch.setattr(
        cli, "_recovery_probe",
        lambda *a, **k: (
            (_ for _ in ()).throw(value)
            if isinstance((value := next(probes)), Exception)
            else value
        ),
    )
    monkeypatch.setattr(
        cli, "repair_libusb_interface",
        lambda *a, **k: {"method": "interface", "completed": True},
    )
    monkeypatch.setattr(cli, "_rediscover", lambda *a, **k: DEVICE)
    monkeypatch.setattr(
        cli, "_recovery_safe_off",
        lambda *a, **k: [{"command": "C1:OUTP OFF"}],
    )
    monkeypatch.setattr(
        cli, "reconfigure_usb_device",
        lambda *a, **k: pytest.fail("reconfigure should not run"),
    )
    monkeypatch.setattr(cli, "_json", records.append)
    assert cli._run_recovery(args) == 0
    assert records[0]["healthy"] is True
    assert records[0]["stages"][-1]["safe_off"]
    assert [stage["stage"] for stage in records[0]["stages"]] == [
        "probe", "interface_repair", "interface_repair_probe",
    ]


def test_recovery_reports_external_power_requirement(monkeypatch):
    args = cli._build_parser().parse_args([
        "--timeout", "10", "recover", "--attempts", "1",
    ])
    records = []
    monkeypatch.setattr(cli, "choose_device", lambda *a, **k: DEVICE)
    monkeypatch.setattr(
        cli, "_recovery_probe",
        lambda *a, **k: (_ for _ in ()).throw(TransportError("stalled")),
    )
    monkeypatch.setattr(
        cli, "repair_libusb_interface",
        lambda *a, **k: {"method": "interface", "completed": True},
    )
    monkeypatch.setattr(
        cli, "reconfigure_usb_device",
        lambda *a, **k: {"method": "reconfigure", "completed": True},
    )
    monkeypatch.setattr(
        cli, "reset_usb_device", lambda *a, **k: Path("/dev/bus/usb/001/009"),
    )
    monkeypatch.setattr(cli, "_rediscover", lambda *a, **k: DEVICE)
    monkeypatch.setattr(cli.time, "sleep", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_json", records.append)
    assert cli._run_recovery(args) == 2
    assert records[0]["healthy"] is False
    assert records[0]["power_cycle_required"] is True
    assert "power-cycle-helper" in records[0]["recommendation"]


def test_scpi_recovery_reset_requires_confirmation():
    args = cli._build_parser().parse_args([
        "recover", "--instrument-reset",
    ])
    with pytest.raises(ProtocolError, match="rerun with --yes"):
        cli._run_recovery(args)


def test_confirmed_scpi_reset_runs_even_when_initial_probe_is_healthy(monkeypatch):
    args = cli._build_parser().parse_args([
        "recover", "--attempts", "1", "--instrument-reset", "--yes",
    ])
    probes = iter((
        "Siglent,SDG2122X,S,1",
        "Siglent,SDG2122X,S,1",
    ))
    records = []
    monkeypatch.setattr(cli, "choose_device", lambda *a, **k: DEVICE)
    monkeypatch.setattr(cli, "_recovery_probe", lambda *a, **k: next(probes))
    monkeypatch.setattr(
        cli, "_send_scpi_reset",
        lambda *a, **k: {"method": "scpi_reset", "completed": True},
    )
    monkeypatch.setattr(cli, "_rediscover", lambda *a, **k: DEVICE)
    monkeypatch.setattr(
        cli, "_recovery_safe_off",
        lambda *a, **k: [{"command": "C1:OUTP OFF"}],
    )
    monkeypatch.setattr(cli.time, "sleep", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_json", records.append)
    assert cli._run_recovery(args) == 0
    stages = [stage["stage"] for stage in records[0]["stages"]]
    assert stages == ["probe", "scpi_reset", "scpi_reset_probe"]
    assert records[0]["stages"][-1]["safe_off"]


def test_power_cycle_helper_receives_serial(tmp_path):
    helper = tmp_path / "cycle"
    helper.write_text("#!/bin/sh\nprintf 'cycled:%s' \"$1\"\n")
    helper.chmod(0o700)
    args = cli._build_parser().parse_args([
        "recover", "--power-cycle-helper", str(helper),
    ])
    result = cli._run_power_cycle_helper(args, "SERIAL123")
    assert result["completed"] is True
    assert result["stdout"] == "cycled:SERIAL123"


@pytest.mark.parametrize("source, expected", [
    ("1kHz", 1000.0),
    ("2MHz", 2_000_000.0),
    ("10ms", 0.01),
    ("50us", 50e-6),
    ("20mV", 0.02),
])
def test_case_sensitive_si_quantities(source, expected):
    assert cli._base_quantity(source) == pytest.approx(expected)


def test_catalog_quantities_are_canonicalized_to_base_units():
    assert cli._canonical_value(cli.get_command("wave.frequency"), "1kHz") == "1000"
    assert cli._canonical_value(cli.get_command("burst.period"), "10ms") == "0.01"
    assert cli._canonical_value(cli.get_command("wave.amplitude"), "2Vpp") == "2"
    assert cli._canonical_value(cli.get_command("wave.type"), "sine") == "sine"
