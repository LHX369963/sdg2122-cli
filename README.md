# SIGLENT SDG2122X CLI

`sdg2122` is a typed Linux USBTMC command-line client for the two-channel
SIGLENT SDG2122X function/arbitrary waveform generator. It is designed for
repeatable bench automation rather than ad-hoc SCPI strings.

The connected implementation target is:

```text
Siglent Technologies,SDG2122X,SDG2XCAC2R0658,2.01.01.23R8
USB f4ec:ee38
```

## Coverage

- Automatic SDG2122X discovery by USB identity or serial
- `list`, `info`, `config`, `recover`, `commands`, `get`, `set`, `action`,
  `raw`, and `batch` workflows
- 109 typed catalog entries spanning output, basic waves, modulation, sweep,
  burst, arbitrary waves, phase alignment, clock, counter, coupling, and
  protection
- High-level `output`, `harmonic-apply`, `modulate`, `sweep-config`, `burst-config`,
  `phase-align`, `counter`, and `arb` workflows
- Write/readback verification instead of assuming a successful configuration
- Local SDG2122X frequency, output-load, amplitude, and offset guardrails
- State-restoring SDG2122X-to-SDS824X HD connected acceptance tool
- Layered unattended recovery with endpoint repair, USB reconfiguration/device
  reset, optional port cycling, and a verified external-power helper contract

Firmware updates, bootloaders, option unlocking, and reflashing are deliberately
out of scope.

## Install

Linux, Python 3.10 or newer, PyUSB/libusb, and the kernel `usbtmc` driver used
for discovery are required. PyUSB is installed automatically by the package.

```bash
git clone https://github.com/LHX369963/sdg2122-cli.git
cd sdg2122-cli
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e '.[test]'
```

Install the persistent device rule once:

```bash
sudo install -m 0644 udev/99-siglent-sdg2122-usbtmc.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules
sudo udevadm trigger --subsystem-match=usb
```

Reconnect USB if the existing node does not change to group `plugdev`. Routine
generator operation must not use `sudo`.

## Start safely

The current bench wiring is SDG CH1 to SDS824 C2 and SDG CH2 to SDS824 C3. Both
scope inputs are high impedance (1 Mohm), so generator load compensation must
normally be `HZ`, not `50`.

```bash
sdg2122 list
sdg2122 --serial SDG2XCAC2R0658 info
sdg2122 --serial SDG2XCAC2R0658 config
```

Before an automated stimulus, confirm identity, wiring, both output states,
both load settings, and the receiver's safe voltage range. End every test with:

```bash
sdg2122 --serial SDG2XCAC2R0658 set output.state OFF --channel 1
sdg2122 --serial SDG2XCAC2R0658 set output.state OFF --channel 2
sdg2122 --serial SDG2XCAC2R0658 set output.load HZ --channel 1
sdg2122 --serial SDG2XCAC2R0658 set output.load HZ --channel 2
```

## Common workflows

### Basic outputs

`--enable` requires an explicit load so a forgotten 50-ohm/high-Z assumption
cannot silently double the physical voltage.

```bash
sdg2122 output --channel 1 --waveform sine \
  --frequency 1kHz --amplitude 2Vpp --offset 0V --phase 0 \
  --load HZ --enable

sdg2122 output --channel 2 --waveform square \
  --frequency 10kHz --amplitude 1Vpp --offset 0V --duty 40 \
  --load HZ --enable

sdg2122 output --channel 1 --disable
```

The command emits JSON containing every requested change and final `OUTP?` /
`BSWV?` readback. A mismatch is an error.

### Harmonic waveform in one USB session

`harmonic-apply` configures the fundamental and repeatable 2nd–9th harmonic
registers without reopening USBTMC between writes. This avoids the endpoint
instability seen when firmware `2.01.01.23R8` is driven by many short-lived
processes. `--tone` is repeatable and uses
`ORDER:AMPLITUDE_VPP:PHASE_DEGREES`.

```bash
sdg2122 harmonic-apply --channel 1 \
  --frequency 10kHz --fundamental-amplitude 1.19688Vpp \
  --offset 0V --phase 0 --load 50 \
  --tone 8:0.592631668V:0 \
  --disable
```

The transaction mutes the output first, clears unused harmonic orders, applies
the requested tones, and verifies the stable `OUTP?` and `BSWV?` snapshots.
It deliberately does not issue `HARM?`, which is unreliable on the tested
firmware. Use downstream measurement when harmonic amplitude evidence matters.
The unattended path deliberately stops at order 9. After the reset,
single-session transaction, and 10-second post-HARM quiet period were combined,
three consecutive guarded order-9 runs produced correct FPGA measurements and
clean identity/output-state recovery. A repeated order-10 run wedged the
endpoint even after a separate confirmed reset, so order 10 remains excluded.
The SDG2000X data sheet specifies a maximum harmonic order of 10, but connected
repeat testing supports only orders through 9 for this firmware. Order 10 was
not repeatable, and a guarded nonzero order-16 write wedged the endpoint even
with the output off and required a mains restart.

### Typed command catalog

```bash
sdg2122 commands audit
sdg2122 commands list --section modulation
sdg2122 commands show wave.frequency

sdg2122 get wave.frequency --channel 2 --json
sdg2122 set wave.frequency 2MHz --channel 2
sdg2122 get protection.voltage
```

Use typed catalog names before `raw`. `set` verifies the enclosing legacy
snapshot (`OUTP?`, `BSWV?`, `MDWV?`, and so on) after every write.

### Modulation, sweep, and burst

```bash
sdg2122 modulate am --channel 1 --source INT --shape SINE \
  --frequency 1kHz --depth 50 --enable
sdg2122 modulate fm --channel 1 --source INT --shape SINE \
  --frequency 1kHz --deviation 5kHz --enable
sdg2122 modulate fm --channel 1 --disable

sdg2122 sweep-config --channel 1 --start 100Hz --stop 10kHz \
  --time 1s --spacing LOG --direction UP --enable
sdg2122 sweep-config --channel 1 --disable

sdg2122 burst-config --channel 1 --mode NCYC --cycles 5 \
  --period 10ms --trigger-source INT --enable
sdg2122 burst-config --channel 1 --disable
```

Only one of modulation, sweep, and burst should be active on a channel. Disable
the previous mode before enabling another.

### Phase, counter, and arbitrary waves

```bash
# Establish equal phase, then hold a 30 degree CH2-minus-CH1 deviation.
sdg2122 set phase.mode PHASELOCKED
sdg2122 phase-align --yes
sdg2122 set coupling.phase ON
sdg2122 set coupling.phase_deviation 30
sdg2122 set coupling.phase OFF

sdg2122 counter --enable --coupling AC --hfr OFF
sdg2122 counter

sdg2122 arb list
sdg2122 arb list --user
sdg2122 arb select Cardiac --channel 1
```

Built-in arbitrary-wave selection is physically validated. User-wave USB
upload is **not supported** on the tested 2.01.01.23R8 firmware: even a
documented 8-sample command wedged the USB endpoint until a physical power
cycle. The unusable upload command was removed from the public CLI.
On tested firmware, CH2 omits built-ins M29–M31 and its write-side table is
shifted thereafter; the CLI transparently corrects M32–M196 and rejects the
three genuinely unavailable selections.

## Recovery and diagnostics

This unit rejects the USBTMC class `CLEAR` request and returns legacy-query
responses with stale USBTMC bTags. The Linux kernel correctly discards those
frames. `--backend auto` therefore selects the PyUSB/libusb backend for
`f4ec:ee38`; it validates the frame, tolerates only the observed stale-tag and
four-zero-byte defects, and repeats idempotent queries to drain the delayed
response pipeline. `--backend kernel` and `--clear-on-open` exist for diagnosis,
not routine use.

```bash
sdg2122 recover
sdg2122 recover --probe-only
sdg2122 recover --instrument-reset --yes
sudo sdg2122 recover --port-cycle
sdg2122 recover --power-cycle-helper /usr/local/sbin/cycle-sdg2122
```

`recover` now emits one machine-readable JSON report and uses this default,
settings-preserving ladder:

1. bounded `*IDN?` probes;
2. USBTMC capability/CLEAR attempt, endpoint halt clearing, and alternate
   setting reset;
3. USB configuration 0 → 1;
4. `USBDEVFS_RESET`;
5. identity verification and a fail-safe `CH1/CH2 OFF, LOAD HZ` state if any
   recovery stage succeeds.

`--instrument-reset --yes` adds a confirmed `*RST` attempt. `--port-cycle`
adds Linux's upstream-port disconnect/reconnect and normally requires a
root-owned service; it still does not remove mains power from this self-powered
instrument. `--power-cycle-helper` is the final unattended fallback. The helper
must be an absolute executable, receives the USB serial as its sole argument,
must power-cycle only the intended generator, and must return zero only after
power is restored. The CLI then waits for rediscovery, verifies `*IDN?`, and
enforces both outputs off with `HZ` load.

The tested firmware's user-wave wedge survived endpoint repair, USB
reconfiguration, device reset, logical port disconnect, and even downstream
USB VBUS removal. Consequently a remotely controlled mains outlet/relay is
required for guaranteed unattended recovery from that firmware defect. See
[`docs/unattended-recovery.md`](docs/unattended-recovery.md).

Use `raw` only when a task has no typed command:

```bash
sdg2122 raw 'C1:BSWV?' --read
sdg2122 batch commands.scpi
```

## Verify

```bash
python -m pytest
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

Run one connected group at a time and inspect its report before continuing.
The `performance` group characterizes the installed 1 Mohm path from 10 kHz
through 120 MHz, 20 mVpp through 20 Vpp at 10 kHz, and 100 kHz square-wave
edges. It is not a substitute for the datasheet's 50-ohm calibration fixture.
The runner restores the scope settings it changed, then leaves both generator
channels in a deterministic safe baseline: sine, 1 kHz, 2 Vpp, 0 V offset,
0° phase, `HZ` load, output off, with modulation/sweep/burst disabled.
Phase coupling is disabled and phase-locked mode is restored.
`parameter_matrix.py` performs the detailed command/parameter combinations.
Every case that changes an analog output also captures an SDS C2/C3 physical
observation, or records a specific reason why that parameter is not observable
on these two cables. Connected reports are written under `validation/`; see
[`docs/validation.md`](docs/validation.md) for evidence and limitations.

The repository-tracked Codex Skill is `skills/sdg2122-cli`. Install its
discovery link with:

```bash
mkdir -p "${CODEX_HOME:-$HOME/.codex}/skills"
ln -sfn "$(pwd)/skills/sdg2122-cli" \
  "${CODEX_HOME:-$HOME/.codex}/skills/sdg2122-cli"
```

Official references are retained in `docs/official/`.
