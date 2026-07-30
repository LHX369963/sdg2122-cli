---
name: sdg2122-cli
description: Operate, test, debug, or document the SIGLENT SDG2122X function/arbitrary waveform generator through the public sdg2122 CLI, including both outputs, basic waves, modulation, sweep, burst, arbitrary waves, phase alignment, counter, command catalog, and SDS824X HD connected validation. Use for SDG2122X hardware work, CLI changes, waveform generation, cross-instrument tests, or deployment; exclude firmware updates and option unlocking.
---

# SDG2122X CLI

## Establish context

Resolve the repository as the directory two levels above this Skill's real path.
Read `README.md` before operating the generator and `docs/validation.md` before
making coverage or physical-output claims.

Treat `*IDN?` as authoritative. The validated target is:

```text
Siglent Technologies,SDG2122X,SDG2XCAC2R0658,2.01.01
```

Expect USB `f4ec:ee38`. Host USB databases may incorrectly describe this VID:PID
as a digital storage oscilloscope; do not infer the model from that text.
`/dev/usbtmcN` changes between connections, so select connected work with
`--serial SDG2XCAC2R0658`.

## Use the public CLI

Prefer the repository's `.venv/bin/sdg2122`, otherwise use `sdg2122` from
`PATH`. Begin with:

```bash
sdg2122 list
sdg2122 --serial SDG2XCAC2R0658 info
sdg2122 --serial SDG2XCAC2R0658 config
```

Use high-level `output`, `modulate`, `sweep-config`, `burst-config`,
`phase-align`, `counter`, and `arb` commands first. Otherwise use typed `get`,
`set`, and `action` catalog entries. Inspect a specific entry with
`commands show NAME` when its semantics are unclear. Use `raw` only when no
public typed operation exists, and state the catalog gap before doing so.

Do not call transport classes, open `/dev/usbtmcN` directly, or send SCPI
through an ad-hoc Python script when the CLI provides the operation. Never
implement or invoke firmware update, bootloader, reflash, unlock, or
option-cracking behavior.

Treat every high-level command's readback as authoritative. A mismatch or empty
response is a failed configuration, not a successful stimulus.

## Enforce output safety

The fixed bench wiring is SDG CH1 → SDS824 C1 and SDG CH2 → SDS824 C2. Both
scope inputs are 1 Mohm. Use generator load `HZ`; selecting 50 ohms while
driving a high-impedance input changes the actual voltage.

Before automated stimulus:

1. Verify generator and scope identities.
2. Query both generator output states and load settings.
3. Confirm both scope inputs remain 1 Mohm, probe ratio 1X, and DC coupled unless
   the task explicitly requires another state.
4. Confirm requested amplitude plus offset is inside the receiver's range.
5. Configure waveform and load before enabling output.

`output --enable` deliberately requires an explicit `--load`. For this wiring,
use:

```bash
sdg2122 --serial SDG2XCAC2R0658 output --channel 1 \
  --waveform sine --frequency 1kHz --amplitude 2Vpp --offset 0V \
  --load HZ --enable
```

Wrap connected work in cleanup that always invokes these public commands:

```bash
sdg2122 --serial SDG2XCAC2R0658 set output.state OFF --channel 1
sdg2122 --serial SDG2XCAC2R0658 set output.state OFF --channel 2
sdg2122 --serial SDG2XCAC2R0658 set output.load HZ --channel 1
sdg2122 --serial SDG2XCAC2R0658 set output.load HZ --channel 2
```

Verify cleanup with `get output.state` and `get output.load` on both channels.
Never leave either output enabled merely to preserve a validation baseline.

Only one of modulation, sweep, and burst should be active on a channel. Disable
the previous mode before enabling the next. Treat `phase-align` as an immediate
two-channel state change and require its `--yes` confirmation.

## Validate physical output with SDS824

Use the public SDS824 CLI and follow its Skill's range-validation rules. Command
readback is not physical evidence.

For each analog channel and each stimulus change:

- Measure maximum, minimum, peak-to-peak, mean, and frequency as applicable.
- Target 2–6 vertical divisions peak-to-peak for stable periodic signals.
- Rerange and reacquire if the trace is clipped, near a screen edge, or below
  one division.
- Preserve scope scale, offset, coupling, impedance, probe ratio, and bandwidth
  limit with the result.
- Use synchronized waveform records for cross-channel phase; independent scalar
  readings do not prove phase.

Run connected acceptance one group at a time:

```bash
python tools/live_acceptance.py identity
python tools/live_acceptance.py levels
python tools/live_acceptance.py waveforms
python tools/live_acceptance.py modes
python tools/live_acceptance.py phase
python tools/live_acceptance.py arb
```

Inspect the JSON under `validation/` before proceeding. Do not claim frequency
range, flatness, phase, modulation depth/deviation, sweep endpoints, burst
timing, or arbitrary-wave fidelity beyond the retained scope evidence.

## Handle failures without losing the task

This firmware has rejected USBTMC class `CLEAR` with `EPIPE`. Normal CLI
sessions therefore do not clear on open. Do not add automatic CLEAR merely to
copy another instrument CLI.

On an empty response, timeout, write failure, response-parsing fault, readback
mismatch, or state-restoration failure:

1. Stop the stimulus workflow and report the exact failing command and impact.
2. Attempt public `sdg2122 recover`; use `recover --usb-reset` only after health
   probes fail.
3. If software recovery fails, request a physical generator power cycle. Do not
   continue issuing low-level probes to an unresponsive endpoint.
4. Reconfirm `info`, both output states, and both load settings before resuming.
5. If the failure can originate in CLI rendering, parsing, validation, or
   transport, fix the CLI and add an offline regression test before continuing.

Do not accept `raw` or a private script as the final workaround for a public CLI
fault.

## Verify and deliver changes

After code changes, run:

```bash
python -m pytest
python -m build
python -m venv validation/wheel-venv
validation/wheel-venv/bin/pip install --force-reinstall dist/*.whl
validation/wheel-venv/bin/sdg2122 commands audit
```

Run focused connected checks after software recovery and retain machine-readable
reports. Distinguish offline catalog/test coverage from connected command
readback and from physical scope evidence.

Every completed, sufficiently verified CLI, test, documentation, or Skill
change must be committed and pushed to the current branch's configured public
remote before reporting completion. Do not include unrelated changes. If push
fails, report the exact failure instead of presenting the work as fully
delivered.
