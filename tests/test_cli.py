from contextlib import contextmanager

import pytest

import sdg2122_cli.cli as cli
from sdg2122_cli.errors import ProtocolError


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


def test_arb_sample_loader(tmp_path):
    path = tmp_path / "samples.csv"
    path.write_text("-1, -.5, 0, .5, 1, .5, 0, -.5\n")
    assert cli._load_samples(path) == [-1, -.5, 0, .5, 1, .5, 0, -.5]
    path.write_text("0 0 0 0 0 0 0 2\n")
    with pytest.raises(ProtocolError):
        cli._load_samples(path)
