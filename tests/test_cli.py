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


def test_output_applies_load_before_amplitude_to_preserve_final_convention():
    class LoadSensitiveFake(FakeInstrument):
        def __init__(self):
            super().__init__()
            self.output = "C1:OUTP OFF,LOAD,HZ,PLRT,NOR"
            self.displayed_vpp = 0.15
            self.physical_open_vpp = 0.15
            self._update_wave()

        def _update_wave(self):
            self.wave = (
                "C1:BSWV WVTP,SINE,FRQ,1000HZ,"
                f"AMP,{self.displayed_vpp:g}V,OFST,0V,PHSE,0"
            )

        def write(self, command, **kwargs):
            if command.startswith("C1:OUTP LOAD,"):
                load = command.rsplit(",", 1)[1]
                self.displayed_vpp = (
                    self.physical_open_vpp / 2 if load == "50"
                    else self.physical_open_vpp
                )
                result = super().write(command, **kwargs)
                self._update_wave()
                return result
            if command.startswith("C1:BSWV AMP,"):
                self.commands.append(command)
                self.displayed_vpp = float(command.rsplit(",", 1)[1])
                load = cli.parse_legacy_response(self.output)["LOAD"]
                self.physical_open_vpp = self.displayed_vpp * (
                    2 if load == "50" else 1
                )
                self._update_wave()
                return len(command)
            return super().write(command, **kwargs)

    fake = LoadSensitiveFake()
    args = cli._build_parser().parse_args([
        "output", "--channel", "1", "--amplitude", "150mVpp",
        "--load", "50", "--enable",
    ])
    result = cli._run_output(fake, args)
    load_index = fake.commands.index("C1:OUTP LOAD,50")
    amplitude_index = fake.commands.index("C1:BSWV AMP,0.15")
    assert load_index < amplitude_index
    assert result["readback"]["wave"]["AMP"] == "0.15V"
    assert fake.physical_open_vpp == pytest.approx(0.30)


def test_verified_set_retries_one_explicit_stale_response():
    class OneStale(FakeInstrument):
        stale = True

        def query_text(self, command, **kwargs):
            if command == "C1:OUTP?" and self.stale:
                self.stale = False
                raise cli.Sdg2122Error(
                    "stale response b'IDN' for query 'C1:OUTP?'"
                )
            return super().query_text(command, **kwargs)

    result = cli._set_verified(OneStale(), "output.state", "OFF", 1)
    assert result["actual"] == "OFF"


@pytest.mark.parametrize("args", [
    ["output", "--channel", "1", "--waveform", "sine", "--frequency", "121MHz"],
    ["output", "--channel", "1", "--waveform", "square", "--frequency", "26MHz"],
    ["output", "--channel", "1", "--amplitude", "20Vpp", "--offset", "1V", "--load", "HZ"],
    ["output", "--channel", "1", "--amplitude", "11Vpp", "--load", "50"],
    ["output", "--channel", "1", "--waveform", "square", "--frequency", "1kHz", "--duty", "0.001"],
    ["output", "--channel", "1", "--waveform", "square", "--frequency", "25MHz", "--duty", "40"],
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


def test_built_in_arb_name_resolution():
    response = "STL M0, StairUp, M24, Cardiac, M25, Quake"
    assert cli._built_in_arb_index(response, "cardiac") == "24"
    assert cli._built_in_arb_index(response, "missing") is None


def test_channel_two_arb_index_firmware_mapping():
    assert cli._arb_wire_index("28", 2) == "28"
    assert cli._arb_wire_index("32", 2) == "29"
    assert cli._arb_wire_index("196", 2) == "193"
    assert cli._arb_wire_index("32", 1) == "32"
    with pytest.raises(ProtocolError, match="unavailable"):
        cli._arb_wire_index("29", 2)
    with pytest.raises(ProtocolError, match="1..196"):
        cli._arb_wire_index("197", 1)


def test_user_arb_upload_is_not_exposed():
    with pytest.raises(SystemExit):
        cli._build_parser().parse_args(["arb", "upload"])


@pytest.mark.parametrize(
    ("waveform", "option"),
    (
        ("sine", ("--duty", "50")),
        ("square", ("--symmetry", "50")),
        ("ramp", ("--width", "1us")),
        ("pulse", ("--phase", "90")),
        ("noise", ("--frequency", "1kHz")),
        ("dc", ("--amplitude", "1Vpp")),
    ),
)
def test_output_rejects_inapplicable_waveform_parameters(waveform, option):
    args = cli._build_parser().parse_args([
        "output", "--channel", "1", "--waveform", waveform, *option,
    ])
    with pytest.raises(ProtocolError, match="does not support"):
        cli._validate_output(args)


def test_negative_quantity_option_normalization():
    assert cli._normalize_negative_quantity_args([
        "output", "--offset", "-9V", "--phase", "-90",
    ]) == [
        "output", "--offset=-9V", "--phase=-90",
    ]
    assert cli._normalize_negative_quantity_args([
        "--serial", "S", "set", "wave.noise_mean", "-1V", "--channel", "1",
    ])[4] == cli.NEGATIVE_POSITIONAL_SENTINEL + "1V"


def test_pulse_timing_order_widens_before_slower_edges_and_narrows_after():
    parser = cli._build_parser()
    widen = parser.parse_args([
        "output", "--channel", "1", "--waveform", "pulse",
        "--width", "500us", "--rise", "10ns", "--fall", "10ns",
    ])
    assert cli._pulse_timing_order(widen, {"WIDTH": "16.3ns"})[0][0] == "wave.width"
    narrow = parser.parse_args([
        "output", "--channel", "1", "--waveform", "pulse",
        "--width", "16.3ns", "--rise", "8.4ns", "--fall", "8.4ns",
    ])
    assert cli._pulse_timing_order(narrow, {"WIDTH": "500us"})[-1][0] == "wave.width"


@pytest.mark.parametrize(
    ("mode", "extra", "carrier"),
    (
        ("ask", ("--shape", "SINE"), "SINE"),
        ("psk", ("--deviation", "90"), "SINE"),
        ("am", ("--depth", "121"), "SINE"),
        ("pm", ("--deviation", "361"), "SINE"),
        ("pwm", (), "SINE"),
        ("am", ("--shape", "NOISE", "--frequency", "1kHz"), "SINE"),
        ("fsk", ("--hop-frequency", "1uHz"), "SINE"),
    ),
)
def test_modulation_rejects_illegal_contexts(mode, extra, carrier):
    args = cli._build_parser().parse_args([
        "modulate", mode, "--channel", "1", "--enable", *extra,
    ])
    with pytest.raises(ProtocolError):
        cli._validate_modulation(args, {"WVTP": carrier})


def test_modulation_channel_source_is_not_exposed():
    with pytest.raises(SystemExit):
        cli._build_parser().parse_args([
            "modulate", "am", "--channel", "1",
            "--source", "CH2", "--enable",
        ])


def test_fm_modulation_frequency_cannot_exceed_carrier():
    args = cli._build_parser().parse_args([
        "modulate", "fm", "--channel", "1",
        "--frequency", "2kHz", "--enable",
    ])
    with pytest.raises(ProtocolError, match="carrier frequency"):
        cli._validate_modulation(
            args, {"WVTP": "SINE", "FRQ": "1kHz"},
        )


@pytest.mark.parametrize(
    "extra",
    (
        ("--time", "0.999ms"),
        ("--start", "2kHz", "--stop", "1kHz"),
    ),
)
def test_sweep_context_limits(extra):
    args = cli._build_parser().parse_args([
        "sweep-config", "--channel", "1", "--enable", *extra,
    ])
    with pytest.raises(ProtocolError):
        cli._validate_sweep(
            args, {"WVTP": "SINE", "FRQ": "1kHz"},
        )


@pytest.mark.parametrize(
    "extra",
    (
        ("--mode", "NCYC", "--delay", "543ns"),
        ("--mode", "NCYC", "--cycles", "1000001"),
        ("--mode", "GATE", "--cycles", "2"),
    ),
)
def test_burst_context_limits(extra):
    args = cli._build_parser().parse_args([
        "burst-config", "--channel", "1", "--enable", *extra,
    ])
    with pytest.raises(ProtocolError):
        cli._validate_burst(args)


def test_harmonic_composite_readback():
    actual, matches = cli._harmonic_config_readback(
        "2,HARMDBC,-6,HARMPHASE,90",
        "C1:HARM HARMSTATE,ON,HARMTYPE,ALL,HARMORDER,2,"
        "HARMAMP,1V,HARMDBC,-6dBc,HARMPHASE,90",
    )
    assert matches
    assert actual == "2,HARMDBC,-6dBc,HARMPHASE,90"


def test_harmonic_apply_uses_one_transaction_without_harmonic_queries(monkeypatch):
    class HarmonicInstrument(FakeInstrument):
        harmonic_state = "OFF"

        def write(self, command, **kwargs):
            super().write(command, **kwargs)
            if command.startswith("C1:BSWV "):
                parameter, value = command.split(" ", 1)[1].split(",", 1)
                wave = cli.parse_legacy_response(self.wave)
                wave[parameter] = value
                self.wave = "C1:BSWV " + ",".join(
                    item
                    for key in ("WVTP", "FRQ", "AMP", "OFST", "PHSE")
                    for item in (key, wave[key])
                )
            if command == "C1:HARM HARMSTATE,ON":
                self.harmonic_state = "ON"
            return len(command)

        def query_text(self, command, **kwargs):
            if command == "C1:HARM?":
                self.commands.append(command)
                return (
                    f"C1:HARM HARMSTATE,{self.harmonic_state},HARMTYPE,ALL,"
                    "HARMORDER,8,HARMAMP,0.592631668V,HARMDBC,-6dBc,"
                    "HARMPHASE,12"
                )
            return super().query_text(command, **kwargs)

    monkeypatch.setattr(cli.time, "sleep", lambda _: None)
    fake = HarmonicInstrument()
    args = cli._build_parser().parse_args([
        "harmonic-apply", "--channel", "1",
        "--frequency", "10kHz",
        "--fundamental-amplitude", "1.19688Vpp",
        "--offset", "0V", "--phase", "0",
        "--load", "50",
        "--tone", "8:0.592631668V:12",
        "--tone", "7:0.297429098V:270",
        "--disable",
    ])
    result = cli._run_harmonic_apply(fake, args)
    assert result["readback"]["output"]["STATE"] == "OFF"
    assert result["readback"]["output"]["LOAD"] == "50"
    assert result["readback"]["wave"]["FRQ"] == "10000"
    assert [tone["order"] for tone in result["tones"]] == [7, 8]
    assert sum(command.endswith("?") for command in fake.commands) == 9
    assert result["post_clear_identity"].startswith("Siglent Technologies")
    assert len(result["post_tone_identities"]) == 2
    assert len(result["post_phase_identities"]) == 2
    assert result["post_harmonic_identity"].startswith("Siglent Technologies")
    assert not any("HARM?" in command for command in fake.commands)
    assert not any(
        command.startswith("C1:BSWV WVTP,SINE,FRQ,")
        for command in fake.commands
    )
    assert any(
        "HARMORDER,8,HARMAMP,0.592631668,HARMPHASE,12" in command
        for command in fake.commands
    )
    assert any(
        "HARMORDER,9,HARMAMP,0,HARMPHASE,0" in command
        for command in fake.commands
    )
    assert any(
        "HARMORDER,16,HARMAMP,0,HARMPHASE,0" in command
        for command in fake.commands
    )


@pytest.mark.parametrize("tone", [
    "1:0.1V:0", "17:0.1V:0", "32:0.1V:0", "2:0V:0",
    "2:0.1V:361", "2:0.1V:12.5", "bad",
])
def test_harmonic_apply_rejects_invalid_tones(tone):
    with pytest.raises(ProtocolError):
        cli._parse_harmonic_tones([tone])


def test_harmonic_apply_accepts_order_16():
    assert cli._parse_harmonic_tones(["16:0.1V:45"]) == [{
        "order": 16,
        "amplitude_vpp": 0.1,
        "phase_deg": 45.0,
    }]


def test_harmonic_apply_arms_harmonics_before_enabling_output(monkeypatch):
    sleeps = []
    monkeypatch.setattr(cli.time, "sleep", sleeps.append)
    fake = FakeInstrument()
    args = cli._build_parser().parse_args([
        "harmonic-apply", "--channel", "1",
        "--frequency", "1kHz", "--fundamental-amplitude", "2Vpp",
        "--phase", "0", "--load", "HZ",
        "--tone", "16:0.06Vpp:211",
        "--enable", "--hold-seconds", "10",
    ])
    cli._run_harmonic_apply(fake, args)
    harmonic_on = fake.commands.index("C1:HARM HARMSTATE,ON")
    output_on = fake.commands.index("C1:OUTP ON")
    assert harmonic_on < output_on
    # Clear, target creation, and requested hold each require 10 s; changing
    # the phase of an existing target uses the shorter measured barrier.
    assert sleeps.count(cli.POST_HARM_QUIET_SECONDS) == 3
    assert sleeps.count(cli.HARM_PHASE_SETTLE_SECONDS) == 1
    settled_identity = fake.commands.index("*IDN?")
    assert settled_identity < harmonic_on


def test_harmonic_hold_requires_blackout_recovery_time():
    args = cli._build_parser().parse_args([
        "harmonic-apply", "--channel", "1",
        "--frequency", "10kHz", "--fundamental-amplitude", "1Vpp",
        "--load", "50", "--enable", "--hold-seconds", "9.9",
    ])
    with pytest.raises(ProtocolError, match="at least 10"):
        cli._run_harmonic_apply(FakeInstrument(), args)


def test_phase_locked_alias_uses_firmware_spelling():
    assert cli._canonical_value(
        cli.get_command("phase.mode"), "PHASELOCKED",
    ) == "PHASE-LOCKED"


def test_counter_trigger_firmware_limit(monkeypatch):
    args = cli._build_parser().parse_args([
        "counter", "--trigger", "1.5001V",
    ])
    fake = object()
    monkeypatch.setattr(cli, "_session", lambda *a, **k: None)
    # The guard is exercised through run's counter branch with a minimal
    # context manager instrument.
    class Session:
        def __enter__(self):
            return fake
        def __exit__(self, *exc):
            return False
    monkeypatch.setattr(cli, "_session", lambda args: Session())
    with pytest.raises(ProtocolError, match="counter trigger"):
        cli.run(args)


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
