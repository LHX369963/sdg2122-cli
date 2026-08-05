import pytest

from sdg2122_cli.catalog import (
    COMMANDS, get_command, render_action, render_query, render_write,
)
from sdg2122_cli.errors import ProtocolError


def test_catalog_names_are_unique_and_broad():
    assert len(COMMANDS) >= 100
    assert len(COMMANDS) == len(set(COMMANDS))
    assert {"3.6", "3.7", "3.8", "3.9", "3.24", "3.28"} <= {
        item.section for item in COMMANDS.values()
    }


def test_render_grouped_and_bare_commands():
    assert render_query(get_command("wave.frequency"), 2) == "C2:BSWV?"
    assert render_write(get_command("wave.frequency"), "1kHz", 2) == "C2:BSWV FRQ,1kHz"
    assert render_write(get_command("output.state"), "on", 1) == "C1:OUTP ON"
    assert render_write(get_command("modulation.fm.deviation"), "2kHz", 1) == (
        "C1:MDWV FM,DEVI,2kHz"
    )
    assert render_write(get_command("modulation.ask.frequency"), "100", 1) == (
        "C1:MDWV ASK,KFRQ,100"
    )
    assert render_action(get_command("phase.align"), None) == "EQPHASE"
    assert render_action(get_command("ieee.opc"), None) == "*OPC"
    assert render_query(get_command("harmonic.summary"), 1) == "C1:HARM?"
    assert render_write(
        get_command("harmonic.config"),
        "7,HARMAMP,0.02,HARMPHASE,45",1,
    ) == "C1:HARM HARMORDER,7,HARMAMP,0.02,HARMPHASE,45"
    assert render_query(get_command("combine.state"), 1) == "C1:CMBN?"
    assert render_write(get_command("combine.state"), "ON", 1) == "C1:CMBN ON"


def test_keyed_modulation_catalog_has_only_supported_fields():
    for kind in ("ask", "fsk", "psk"):
        assert f"modulation.{kind}.shape" not in COMMANDS
        assert get_command(f"modulation.{kind}.source").choices == ("INT", "EXT")
    assert get_command("ieee.opc").writable is False
    for kind in ("am", "fm", "pm", "pwm", "dsbam"):
        assert get_command(f"modulation.{kind}.source").choices == ("INT", "EXT")
    assert get_command("sweep.spacing").choices == ("LINE", "LOG")
    assert get_command("sweep.edge").choices == ("RISE",)
    assert "sweep.center" not in COMMANDS
    assert "sweep.span" not in COMMANDS
    assert "burst.edge" not in COMMANDS
    assert "burst.count" not in COMMANDS
    assert "sweep.steps" not in COMMANDS


def test_render_validation():
    with pytest.raises(ProtocolError):
        render_query(get_command("wave.frequency"), None)
    with pytest.raises(ProtocolError):
        render_write(get_command("output.state"), "MAYBE", 1)
    with pytest.raises(ProtocolError):
        render_write(get_command("wave.summary"), "x", 1)
