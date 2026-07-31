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
Siglent Technologies,SDG2122X,SDG2XCAC2R0658,2.01.01.39R7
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

The fixed bench wiring is SDG CH1 → SDS824 C2 and SDG CH2 → SDS824 C3. Both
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
the previous mode before enabling the next. `phase-align` immediately equalizes
the live channel phases; require its `--yes` confirmation.

For harmonic output, use the single-session `harmonic-apply` workflow and keep
orders within 2–16. Firmware 2.01.01.39R7 passed arbitrary-phase writes and an
order-16 timed live-output cycle with identity recovery. The command clears
orders 2–16, waits for the configuration blackout, proves identity, arms
harmonics, and asserts `OUTP` last. Do not reverse or collapse that order:
39R7 accepts the writes but physically mutes the BNC. Legacy 2.01.01.23R8 was
only repeatable through order 9 and could
wedge on nonzero order 16; confirm the authoritative identity before relying
on the expanded range.
Use integer-degree harmonic phases. Fractional `HARMPHASE` is syntactically
accepted by 39R7 but was physically observed to suppress every configured
harmonic while leaving the fundamental.
The clear-table recovery probe before target-tone writes is also required:
immediately rewriting a lower order after clearing through order 16 may be
acknowledged but discarded.
Settle and prove identity after every nonzero tone before writing another;
back-to-back target tones can otherwise be acknowledged while neither appears
at the physical output.
Build the table from zero fundamental phase, create every requested tone at
zero phase, apply its requested integer-degree phase only after the entry
exists, and apply the requested fundamental phase last. The final waveform
retains all requested phases. On 39R7, keep 10-second barriers after the
full-table clear and each initial nonzero tone creation; shorter waits were
acknowledged but physically produced only the fundamental. A phase-only update
of an existing entry passed with 2 seconds. Do not poll identity during a
blackout: early queries can queue delayed stale responses.

For a controlled relative phase, use `phase.mode PHASELOCKED`, establish the
zero reference with `phase-align`, enable `coupling.phase`, then set
`coupling.phase_deviation`. Disable phase coupling during cleanup. Do not treat
independent scalar measurements as phase evidence.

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
python tools/live_acceptance.py performance
python tools/parameter_matrix.py wave
python tools/parameter_matrix.py modulation
python tools/parameter_matrix.py sweep-burst
python tools/parameter_matrix.py system-arb
python tools/parameter_matrix.py invalid
python tools/parameter_matrix.py physical
```

Inspect the JSON under `validation/` before proceeding. Do not claim frequency
range, flatness, phase, modulation depth/deviation, sweep endpoints, burst
timing, or arbitrary-wave fidelity beyond the retained scope evidence.
Treat `performance` as characterization of the installed 1 Mohm path. The
datasheet flatness and edge limits use 50 ohms, so high-impedance roll-off
cannot establish generator-only compliance.

## Handle failures without losing the task

This firmware has rejected USBTMC class `CLEAR` with `EPIPE`. Normal CLI
sessions therefore do not clear on open. Do not add automatic CLEAR merely to
copy another instrument CLI.

Legacy firmware 2.01.01.23R8 returns stale bTags, a delayed query response, and
occasionally a four-byte all-zero packet. Keep the default `--backend auto`,
which selects the tested libusb workaround. The kernel backend is diagnostic.
User arbitrary-wave upload is not accepted. The documented minimum upload
wedged firmware 23R8 and required a physical power cycle. On 39R7, exact
PG02_E05C retries through libusb, kernel USBTMC, and PyVISA-py no longer caused
a permanent wedge, but were silently discarded and left the USER catalog
empty. Its unusable public command remains removed; built-in arbitrary waves
remain supported and physically validated.
On tested firmware C2 omits built-ins M29–M31 and shifts its write-side index
table thereafter. Trust the public CLI's correction for M32–M196 and its
explicit rejection of M29–M31; do not compensate indices in caller code.

On an empty response, timeout, write failure, response-parsing fault, readback
mismatch, or state-restoration failure:

1. Stop the stimulus workflow and report the exact failing command and impact.
2. Run public `sdg2122 recover`. It automatically tries interface repair, USB
   reconfiguration, and device reset, then verifies identity and forces both
   outputs off at `HZ` if recovery succeeds.
3. Use `recover --instrument-reset --yes` only when discarding generator
   settings is acceptable. Use `--port-cycle` only through a narrowly
   privileged recovery service.
4. For unattended service, configure an absolute `--power-cycle-helper` that
   controls only this generator's mains outlet. The tested upload wedge cannot
   be recovered by removing USB VBUS from this self-powered unit.
5. Reconfirm `info`, both output states, and both load settings before resuming.
6. If the failure can originate in CLI rendering, parsing, validation, or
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
