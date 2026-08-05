from __future__ import annotations

from dataclasses import asdict, dataclass

from .errors import ProtocolError


@dataclass(frozen=True)
class CommandSpec:
    name: str
    section: str
    header: str
    parameter: str | None
    channel: bool
    queryable: bool = True
    writable: bool = True
    action: bool = False
    choices: tuple[str, ...] = ()
    description: str = ""
    sdg2122: bool = True
    write_style: str = "parameter"

    def as_dict(self) -> dict:
        value = asdict(self)
        value["choices"] = list(self.choices)
        return value


def _group(section: str, prefix: str, header: str, params: dict[str, tuple], description: str):
    specs = [
        CommandSpec(
            f"{prefix}.summary", section, header, None, True,
            queryable=True, writable=False, description=f"{description} snapshot",
        )
    ]
    for name, data in params.items():
        parameter, choices, desc = (data + ((), ""))[:3]
        specs.append(CommandSpec(
            f"{prefix}.{name}", section, header, parameter, True,
            choices=tuple(choices), description=desc,
        ))
    return specs


_SPECS: list[CommandSpec] = [
    CommandSpec("ieee.idn", "3.1", "*IDN", None, False, True, False, description="instrument identity"),
    CommandSpec(
        "ieee.opc", "3.1", "*OPC", None, False,
        queryable=True, writable=False, action=True,
        description="set the operation-complete bit",
    ),
    CommandSpec("ieee.reset", "3.1", "*RST", None, False, False, False, True, description="reset to defaults"),
    CommandSpec("output.summary", "3.3", "OUTP", None, True, True, False, description="output state/load/polarity"),
    CommandSpec("output.state", "3.3", "OUTP", None, True, True, True, choices=("ON", "OFF"), description="output enable", write_style="bare"),
    CommandSpec("output.load", "3.3", "OUTP", "LOAD", True, True, True, description="output load in ohms or HZ"),
    CommandSpec("output.polarity", "3.3", "OUTP", "PLRT", True, True, True, choices=("NOR", "INVT"), description="output polarity"),
]

_SPECS += _group("3.6", "wave", "BSWV", {
    "type": ("WVTP", ("SINE", "SQUARE", "RAMP", "PULSE", "NOISE", "ARB", "DC"), "basic waveform"),
    "frequency": ("FRQ", (), "frequency"),
    "period": ("PERI", (), "period"),
    "amplitude": ("AMP", (), "peak-to-peak amplitude"),
    "amplitude_vrms": ("AMPVRMS", (), "RMS amplitude"),
    "amplitude_dbm": ("AMPDBM", (), "dBm amplitude"),
    "offset": ("OFST", (), "DC offset"),
    "high": ("HLEV", (), "high level"),
    "low": ("LLEV", (), "low level"),
    "phase": ("PHSE", (), "phase in degrees"),
    "duty": ("DUTY", (), "square/pulse duty"),
    "symmetry": ("SYM", (), "ramp symmetry"),
    "width": ("WIDTH", (), "pulse width"),
    "rise": ("RISE", (), "pulse rise time"),
    "fall": ("FALL", (), "pulse fall time"),
    "delay": ("DLY", (), "pulse delay"),
    "noise_stdev": ("STDEV", (), "noise standard deviation"),
    "noise_mean": ("MEAN", (), "noise mean"),
    "noise_bandwidth_state": ("BANDSTATE", ("ON", "OFF"), "noise bandwidth limiter"),
    "noise_bandwidth": ("BANDWIDTH", (), "noise bandwidth"),
    "maximum_amplitude": ("MAX_OUTPUT_AMP", (), "maximum output amplitude limit"),
}, "basic-wave")

_SPECS += _group("3.7", "modulation", "MDWV", {
    "state": ("STATE", ("ON", "OFF"), "modulation enable"),
}, "modulation")
_SPECS += [
    CommandSpec(f"modulation.{kind.lower()}.{name}", "3.7", "MDWV", f"{kind},{param}", True,
                choices=tuple(choices), description=desc)
    for kind in ("AM", "FM", "PM", "PWM", "DSBAM")
    for name, param, choices, desc in (
        ("source", "SRC", ("INT", "EXT"), "modulation source on tested SDG2122X firmware"),
        ("shape", "MDSP", ("SINE", "SQUARE", "TRIANGLE", "UPRAMP", "DNRAMP", "NOISE", "ARB"), "internal modulation shape"),
        ("frequency", "FRQ", (), "internal modulation frequency"),
    )
]
_SPECS += [
    CommandSpec(
        f"modulation.{kind.lower()}.source", "3.7", "MDWV",
        f"{kind},SRC", True, choices=("INT", "EXT"),
        description=f"{kind} keying source",
    )
    for kind in ("ASK", "FSK", "PSK")
]
_SPECS += [
    CommandSpec(
        f"modulation.{kind.lower()}.frequency", "3.7", "MDWV",
        f"{kind},KFRQ", True,
        description=f"{kind} internal keying frequency",
    )
    for kind in ("ASK", "FSK", "PSK")
]
_SPECS += [
    CommandSpec("modulation.am.depth", "3.7", "MDWV", "AM,DEPTH", True, choices=(), description="AM depth percent"),
    CommandSpec("modulation.fm.deviation", "3.7", "MDWV", "FM,DEVI", True, description="FM deviation"),
    CommandSpec("modulation.pm.deviation", "3.7", "MDWV", "PM,DEVI", True, description="PM deviation"),
    CommandSpec("modulation.pwm.deviation", "3.7", "MDWV", "PWM,DEVI", True, description="PWM deviation"),
    CommandSpec("modulation.fsk.hop_frequency", "3.7", "MDWV", "FSK,HFRQ", True, description="FSK hop frequency"),
]

_SPECS += _group("3.8", "sweep", "SWWV", {
    "state": ("STATE", ("ON", "OFF"), "sweep enable"),
    "time": ("TIME", (), "sweep time"),
    "start": ("START", (), "start frequency"),
    "stop": ("STOP", (), "stop frequency"),
    "spacing": ("SWMD", ("LINE", "LOG"), "sweep mode on tested SDG2122X firmware"),
    "direction": ("DIR", ("UP", "DOWN"), "direction"),
    "trigger_source": ("TRSR", ("INT", "EXT", "MAN"), "trigger source"),
    "trigger_output": ("TRMD", ("ON", "OFF"), "trigger output"),
    "edge": ("EDGE", ("RISE",), "external sweep trigger edge on tested firmware"),
}, "sweep")

_SPECS += _group("3.9", "burst", "BTWV", {
    "state": ("STATE", ("ON", "OFF"), "burst enable"),
    "period": ("PRD", (), "burst period"),
    "start_phase": ("STPS", (), "carrier start phase"),
    "mode": ("GATE_NCYC", ("GATE", "NCYC"), "burst mode"),
    "trigger_source": ("TRSR", ("INT", "EXT", "MAN"), "trigger source"),
    "delay": ("DLAY", (), "trigger delay"),
    "polarity": ("PLRT", ("NEG", "POS"), "gate polarity"),
    "trigger_output": ("TRMD", ("RISE", "FALL", "OFF"), "trigger output"),
    "cycles": ("TIME", (), "cycle count or INF"),
}, "burst")

# SDG2000X sine-wave harmonic generator (programming guide HARM command).
# The configuration value is the documented comma-separated remainder:
# ORDER,HARMAMP|HARMDBC,VALUE,HARMPHASE,DEGREES.
_SPECS += [
    CommandSpec("harmonic.summary", "3.43", "HARM", None, True,
                queryable=True,writable=False,
                description="sine harmonic-generator snapshot"),
    CommandSpec("harmonic.state", "3.43", "HARM", "HARMSTATE", True,
                choices=("ON","OFF"),description="harmonic generator enable"),
    CommandSpec("harmonic.type", "3.43", "HARM", "HARMTYPE", True,
                choices=("EVEN","ODD","ALL"),description="harmonic selection type"),
    CommandSpec("harmonic.config", "3.43", "HARM", "HARMORDER", True,
                description="order, amplitude or dBc, and phase"),
]

_SPECS += [
    CommandSpec(
        "combine.state", "3.44", "CMBN", None, True,
        choices=("ON", "OFF"), description="output CH1+CH2 waveform sum",
        write_style="bare",
    ),
    CommandSpec("sweep.trigger", "3.8", "SWWV", "MTRIG", True, False, False, True, description="manual sweep trigger"),
    CommandSpec("burst.trigger", "3.9", "BTWV", "MTRIG", True, False, False, True, description="manual burst trigger"),
    CommandSpec("phase.align", "3.13", "EQPHASE", None, False, False, False, True, description="equalize both live output phases"),
    CommandSpec(
        "phase.mode", "3.45", "MODE", "STATE", False,
        choices=("PHASELOCKED", "PHASE-LOCKED", "INDEPENDENT"),
        description="dual-channel DDS phase mode", write_style="bare",
    ),
    CommandSpec("coupling.summary", "3.28", "COUP", None, False, True, False, description="coupling snapshot"),
    CommandSpec("coupling.trace", "3.28", "COUP", "TRACE", False, choices=("ON", "OFF"), description="channel tracking"),
    CommandSpec("coupling.frequency", "3.28", "COUP", "FCOUP", False, choices=("ON", "OFF"), description="frequency coupling"),
    CommandSpec("coupling.frequency_deviation", "3.28", "COUP", "FDEV", False, description="CH2 minus CH1 frequency"),
    CommandSpec("coupling.frequency_ratio", "3.28", "COUP", "FRAT", False, description="CH2 to CH1 frequency ratio"),
    CommandSpec("coupling.phase", "3.28", "COUP", "PCOUP", False, choices=("ON", "OFF"), description="phase coupling"),
    CommandSpec("coupling.phase_deviation", "3.28", "COUP", "PDEV", False, description="CH2 minus CH1 phase in degrees"),
    CommandSpec("coupling.phase_ratio", "3.28", "COUP", "PRAT", False, description="CH2 to CH1 phase ratio"),
    CommandSpec("coupling.amplitude", "3.28", "COUP", "ACOUP", False, choices=("ON", "OFF"), description="amplitude coupling"),
    CommandSpec("coupling.amplitude_deviation", "3.28", "COUP", "ADEV", False, description="CH2 minus CH1 amplitude"),
    CommandSpec("coupling.amplitude_ratio", "3.28", "COUP", "ARAT", False, description="CH2 to CH1 amplitude ratio"),
    CommandSpec("clock.summary", "3.23", "ROSC", None, False, True, False, description="reference clock snapshot"),
    CommandSpec("clock.source", "3.23", "ROSC", None, False, True, True, choices=("INT", "EXT"), description="reference clock source", write_style="bare"),
    CommandSpec("counter.summary", "3.24", "FCNT", None, False, True, False, description="frequency counter snapshot"),
    CommandSpec("counter.state", "3.24", "FCNT", "STATE", False, choices=("ON", "OFF"), description="frequency counter enable"),
    CommandSpec("counter.reference", "3.24", "FCNT", "REFQ", False, description="counter reference frequency"),
    CommandSpec("counter.trigger", "3.24", "FCNT", "TRG", False, description="counter trigger level"),
    CommandSpec("counter.coupling", "3.24", "FCNT", "MODE", False, choices=("AC", "DC"), description="counter coupling"),
    CommandSpec("counter.hfr", "3.24", "FCNT", "HFR", False, choices=("ON", "OFF"), description="counter high-frequency reject"),
    CommandSpec("arb.summary", "3.11", "ARWV", None, True, True, False, description="selected arbitrary waveform"),
    CommandSpec("arb.index", "3.11", "ARWV", "INDEX", True, description="built-in arbitrary waveform index"),
    CommandSpec("arb.name", "3.11", "ARWV", "NAME", True, description="arbitrary waveform name/path"),
    CommandSpec("arb.catalog", "3.33", "STL", None, False, True, False, description="stored waveform list"),
    CommandSpec("protection.voltage", "3.29", "VOLTPRT", None, False, True, True, choices=("ON", "OFF"), description="over-voltage protection", write_style="bare"),
]

COMMANDS = {spec.name: spec for spec in _SPECS}


def get_command(name: str) -> CommandSpec:
    try:
        return COMMANDS[name.lower()]
    except KeyError as exc:
        raise ProtocolError(f"unknown command {name!r}; run 'sdg2122 commands list'") from exc


def _prefix(spec: CommandSpec, channel: int | None) -> str:
    if spec.channel:
        if channel not in (1, 2):
            raise ProtocolError(f"{spec.name} requires --channel 1 or 2")
        return f"C{channel}:"
    if channel is not None:
        raise ProtocolError(f"{spec.name} is not channel-specific")
    return ""


def render_query(spec: CommandSpec, channel: int | None) -> str:
    if not spec.queryable:
        raise ProtocolError(f"{spec.name} is not queryable")
    return f"{_prefix(spec, channel)}{spec.header}?"


def render_write(spec: CommandSpec, value: str, channel: int | None) -> str:
    if not spec.writable:
        raise ProtocolError(f"{spec.name} is not writable")
    rendered = value.strip()
    if not rendered:
        raise ProtocolError("write value cannot be empty")
    if spec.choices:
        upper = rendered.upper()
        if upper not in spec.choices:
            raise ProtocolError(f"{spec.name} expects one of {', '.join(spec.choices)}")
        rendered = upper
    prefix = f"{_prefix(spec, channel)}{spec.header}"
    if spec.write_style == "bare" or spec.parameter is None:
        return f"{prefix} {rendered}"
    return f"{prefix} {spec.parameter},{rendered}"


def render_action(spec: CommandSpec, channel: int | None) -> str:
    if not spec.action:
        raise ProtocolError(f"{spec.name} is not an action")
    prefix = f"{_prefix(spec, channel)}{spec.header}"
    return f"{prefix} {spec.parameter}" if spec.parameter else prefix
