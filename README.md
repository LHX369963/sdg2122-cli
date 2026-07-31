# SIGLENT SDG2122X CLI

`sdg2122` is a typed Linux USBTMC command-line client for the two-channel
SIGLENT SDG2122X function/arbitrary waveform generator. It is designed for
repeatable bench automation rather than ad-hoc SCPI strings.

The connected implementation target is:

```text
Siglent Technologies,SDG2122X,SDG2XCAC2R0658,2.01.01.39R7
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

Version 0.6.4 applies `--load` before amplitude and offset.  This ordering is
required because changing the SDG between `HZ` and `50` immediately rescales
its displayed `BSWV AMP` convention by two.  Applying load last could therefore
turn a requested 150 mVpp final setting into a 75 mVpp readback even though the
individual amplitude write had initially verified.

### Harmonic waveform in one USB session

`harmonic-apply` configures the fundamental and repeatable 2nd–16th harmonic
registers without reopening USBTMC between writes. This avoids the endpoint
instability seen when legacy firmware `2.01.01.23R8` is driven by many short-lived
processes. `--tone` is repeatable and uses
`ORDER:AMPLITUDE_VPP:PHASE_DEGREES`.
For SDG2000X, harmonic phase is an integer-degree value. Firmware 39R7 accepts
fractional `HARMPHASE` text without an error but physically emits only the
fundamental, so the CLI rejects fractional harmonic phase.

```bash
sdg2122 harmonic-apply --channel 1 \
  --frequency 10kHz --fundamental-amplitude 1.19688Vpp \
  --offset 0V --phase 0 --load 50 \
  --tone 8:0.592631668V:0 \
  --disable
```

The transaction mutes the output first, clears unused harmonic orders, applies
the requested tones, and verifies the stable `OUTP?` and `BSWV?` snapshots.
It waits for and probes recovery after clearing the 2–16 table before writing
the requested lower orders; 39R7 otherwise acknowledges those writes but can
discard them, leaving only the fundamental.
Every nonzero tone write is likewise settled and identity-probed before the
next tone is sent.
The table is built from a zero fundamental-phase reference. Each requested
tone is first created at zero phase, its integer-degree phase is then applied,
and the requested fundamental phase is applied last. Physical validation
showed that shortening the full-table clear or initial tone-creation barriers
silently loses the harmonic, so those remain 10 seconds. Version 0.6.3 instead
removes redundant per-scalar queries and reset, and shortens only the
already-existing tone's phase-update barrier to the measured-safe 2 seconds.
It avoids early query polling, which can queue stale replies.
For `--enable`, it waits for the configuration blackout to finish, proves
identity, arms `HARMSTATE`, and only then asserts `OUTP`. Firmware 39R7 accepts
an immediate or reversed enable sequence but leaves the physical BNC muted.
It deliberately does not issue `HARM?`, which is unreliable on the tested
firmware. Use downstream measurement when harmonic amplitude evidence matters.
Firmware `2.01.01.39R7` is connected-tested with arbitrary fundamental/tone
phases and order 16, including a timed live-output cycle and clean identity
recovery. The transaction clears registers 2–16 before applying requested
tones. Legacy `2.01.01.23R8` was limited to order 9: order 10 was not repeatable
and a nonzero order-16 write could wedge USB. Do not transfer that legacy limit
to the validated `39R7` target.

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
upload is **not supported**. On 2.01.01.23R8, even the programming guide's
minimum 8-point command wedged the USB endpoint until a physical power cycle.
The exact PG02_E05C command was retested on 2.01.01.39R7 through the native
libusb transport, the kernel USBTMC path, and the official open-source
PyVISA-py stack. The endpoint recovered on 39R7, but the upload was silently
discarded: `STL? USER` remained empty and `ARWV NAME,wave1` still read back
the prior built-in `StairUp`. The unusable upload command remains absent from
the public CLI.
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
