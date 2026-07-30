import pytest

from sdg2122_cli.errors import ProtocolError
from sdg2122_cli.parsing import (
    normalize_state, parse_legacy_response, parse_quantity, response_value,
)


def test_parse_output_response():
    parsed = parse_legacy_response("C1:OUTP ON,LOAD,HZ,PLRT,NOR")
    assert parsed == {
        "raw": "C1:OUTP ON,LOAD,HZ,PLRT,NOR",
        "channel": "C1", "command": "OUTP",
        "STATE": "ON", "LOAD": "HZ", "PLRT": "NOR",
    }


def test_parse_compact_basic_wave_response():
    parsed = parse_legacy_response(
        "C1:BSWVWVTP,SINE,FRQ,1000HZ,AMP,2V,OFST,0V,PHSE,90"
    )
    assert parsed["command"] == "BSWV"
    assert parsed["WVTP"] == "SINE"
    assert parsed["FRQ"] == "1000HZ"
    assert parsed["AMP"] == "2V"
    assert response_value(parsed["raw"], "PHSE") == "90"


def test_parse_modulation_namespaces():
    parsed = parse_legacy_response(
        "C1:MDWVFM,STATE,ON,SRC,INT,FRQ,1000HZ,DEVI,2000HZ,"
        "CARR,WVTP,SINE,FRQ,10000HZ,AMP,2V"
    )
    assert parsed["TYPE"] == "FM"
    assert parsed["FM.STATE"] == "ON"
    assert parsed["FM.DEVI"] == "2000HZ"
    assert parsed["CARR.FRQ"] == "10000HZ"


def test_parse_reference_clock_source():
    parsed = parse_legacy_response("ROSC INT,10MOUT,OFF")
    assert parsed["SOURCE"] == "INT"
    assert parsed["10MOUT"] == "OFF"


def test_parse_phase_mode_hyphenated_firmware_response():
    parsed = parse_legacy_response("MODE PHASE-LOCKED")
    assert parsed["command"] == "MODE"
    assert parsed["STATE"] == "PHASELOCKED"


@pytest.mark.parametrize("source, expected", [
    ("on", "ON"), ("false", "OFF"), ("1", "ON"), ("0", "OFF"),
])
def test_normalize_state(source, expected):
    assert normalize_state(source) == expected


def test_quantity_and_invalid_state():
    assert parse_quantity("-2.5e-3V").value == -0.0025
    with pytest.raises(ProtocolError):
        normalize_state("maybe")
