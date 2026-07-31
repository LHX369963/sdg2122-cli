# Connected validation

## Bench

- Generator: `Siglent Technologies,SDG2122X,SDG2XCAC2R0658,2.01.01.23R8`
- Generator USB: `f4ec:ee38`
- Oscilloscope: `SDS824X HD`, serial `SDS08A0XA08269`
- Current wiring: SDG CH1 → SDS C2; SDG CH2 → SDS C3
- Receiver inputs: 1 Mohm; generator load compensation must be `HZ`

## Evidence policy

Command readback proves only register state. Physical output claims require
SDS824 measurements with valid per-channel vertical range. For a periodic
waveform, use 2–6 vertical divisions peak-to-peak. Repeat a clipped capture at a
coarser scale and an under-ranged capture at a finer scale. Use synchronized
waveform records, not independent scalar measurements, for channel phase.

The connected runner captures and restores scope channel/range/timebase/run
state. In `finally`, it leaves both generator channels at a deterministic safe
baseline: sine, 1 kHz, 2 Vpp, 0 V offset, 0° phase, `HZ` load, output off, with
modulation/sweep/burst disabled. Any cleanup or scope-restoration failure makes
the run failed.

## Current status

Seven earlier public-CLI acceptance groups completed on 2026-07-30 using the
then-current SDS C1/C2 wiring. Each accepted report records successful
generator cleanup and all 17 scope-state restoration operations:

- [`identity.json`](../validation/identity.json): identity, two-channel state,
  1 Mohm receiver configuration, and safe baseline.
- [`levels.json`](../validation/levels.json): both 1 kHz / 2 Vpp sine outputs
  measured about 2.02 Vpp and 1.000 kHz at 0.5 V/div.
- [`waveforms.json`](../validation/waveforms.json): sine, square, ramp, and
  pulse passed on both channels at about 2.02–2.09 Vpp.
- [`modes.json`](../validation/modes.json): AM and FM physical range changes;
  sweep and N-cycle burst screenshots are
  [`modes-sweep.png`](../validation/modes-sweep.png) and
  [`modes-burst.png`](../validation/modes-burst.png).
- [`phase.json`](../validation/phase.json): synchronized records measured
  0.003°, 30.021°, 89.999°, and 179.974° for requested 0°, 30°, 90°, and 180°.
- [`arb.json`](../validation/arb.json): built-in Cardiac output measured about
  1.76 Vpp on both channels; see
  [`arb-cardiac.png`](../validation/arb-cardiac.png).
- [`performance.json`](../validation/performance.json): both channels completed
  a 10 kHz–120 MHz high-impedance sine sweep, a 20 mVpp–20 Vpp amplitude
  matrix at 10 kHz, and a 100 kHz square-edge check. Channel tracking stayed
  within 0.28 dB. At 100 MHz the installed 1 Mohm path read -1.85/-2.07 dB
  relative to 10 kHz, and at 120 MHz it read -1.63/-1.89 dB. The measured
  100 kHz rise/fall times were 8.94–9.06 ns.

The high-frequency roll-off is a result for the complete generator/cable/
oscilloscope 1 Mohm path. The datasheet's ±0.3/±0.4 dB flatness and 9 ns edge
conditions specify a 50-ohm load, so this setup cannot isolate generator-only
datasheet compliance. These results also do not establish traceable ppm
frequency accuracy, modulation accuracy, sweep endpoint accuracy, or general
arbitrary-wave fidelity.

The firmware rejects USBTMC `CLEAR`, uses a stale response bTag and delayed
query pipeline, and sometimes emits a four-byte all-zero packet. The default
libusb backend contains narrowly scoped workarounds for those observed defects.

After the accepted groups, a separate documented minimum-size user-wave upload
test wedged the USB endpoint. USB device reset and authorization cycling did not
recover it; a physical generator power cycle is required. The outputs had
already been left off at the accepted safe baseline. User-wave upload is not an
accepted capability; its unusable public command has been removed.

The upload was repeated after updating to `2.01.01.39R7`, using the current
PG02_E05C section 3.32/5.1.5 minimum eight-point, little-endian 16-bit payload.
Native libusb, kernel USBTMC, and PyVISA-py USB writes were tried with both EOM
termination variants. Unlike 23R8, 39R7 did not remain hard-wedged: the native
paths recovered automatically, while PyVISA-py left the kernel driver detached
and a normal sysfs rebind restored it. However, every upload was discarded.
`STL? USER` returned `STL WVNM`, selecting `wave1` read back the previous
`StairUp` built-in, and a `WVDT? USER,wave1` query timed out. The final identity
was healthy and both outputs were restored off. Consolidated evidence is
[`arb-user-upload-fw39r7-20260731.json`](../validation/arb-user-upload-fw39r7-20260731.json).

Further unattended-recovery work established the exact boundary. The control
endpoint remained alive and returned USBTMC capabilities, but this firmware
rejected USBTMC abort/CLEAR requests with `EPIPE`. Clearing both bulk endpoint
halts, resetting alternate setting 0, toggling configuration 0→1,
`USBDEVFS_RESET`, a Linux port disconnect/reconnect, and removal/restoration of
all downstream hub USB VBUS did not restore bulk transfers. The generator is
self-powered, so USB VBUS removal is not a processor power cycle.

Version 0.3.0 retains all those non-mains methods in the structured `recover`
ladder because they can recover ordinary host/endpoint faults. For this deepest
firmware wedge, guaranteed unattended service requires a dedicated remotely
controlled mains outlet through `--power-cycle-helper`. The public CLI's
machine-readable failed-ladder evidence is
[`recovery-wedge.json`](../validation/recovery-wedge.json). A same-state SDS824
check after the recovery experiments measured only 15.6 mVpp on C1 and
14.6 mVpp on C2, restored all 17 scope settings, and is retained as
[`recovery-safety.json`](../validation/recovery-safety.json).

## Detailed parameter matrix on current wiring

The 2026-07-30 matrix campaign used the current SDG C1/C2 → SDS C2/C3 wiring.
It did not treat generator readback as physical proof:

- [`matrix-wave.json`](../validation/matrix-wave.json): 156 accepted cases and
  136 SDS observations.
- [`matrix-modulation.json`](../validation/matrix-modulation.json): 210
  accepted cases and 204 SDS observations.
- [`matrix-sweep-burst.json`](../validation/matrix-sweep-burst.json): 92
  accepted cases and 72 SDS observations.
- [`matrix-system-arb.json`](../validation/matrix-system-arb.json): 473
  accepted cases, three expected C2 arbitrary-wave rejections, and 481 SDS
  observations. All 196 catalogued built-ins were selected and observed on C1;
  C2 exposes all except M29–M31 and needs a firmware-specific index correction
  from M32 onward.
- [`matrix-invalid.json`](../validation/matrix-invalid.json): all 42 invalid or
  unavailable combinations were rejected.
- [`matrix-physical.json`](../validation/matrix-physical.json): independently
  confirmed SDG C1 → SDS C2 and SDG C2 → SDS C3.

Across the current 109-entry catalog, 107 entries were exercised. `ieee.reset`
was deliberately skipped as destructive, while `arb.name` was skipped because
there is no known user wave and upload is unsafe. Cases that affect the counter
input, external trigger/reference pins, or protection trip state retain an
explicit “not observable on these two cables” record rather than an SDS claim.
Very slow 1 µHz cases likewise record that the practical acquisition window is
insufficient. The two 2 mV cases include output-off same-range baselines and are
marked resolution-limited.

The synchronized current-wiring phase run is
[`phase-c2-c3.json`](../validation/phase-c2-c3.json). It measured -0.019°,
29.986°, 89.998°, and 179.997° for requested 0°, 30°, 90°, and 180°, using the
retained paired CSV waveform records.

The matrix corrected `KFRQ` spelling for ASK/FSK/PSK, `PHASE-LOCKED` rendering,
negative-unit parsing, pulse write ordering, harmonic readback, and C2
arbitrary-wave indexing. It removed commands that this firmware ignored or
could not read back reliably: sweep center/span/steps, burst edge/count,
current-protection/status, keyed modulation shape, and user-wave upload.

## Firmware 39R7 order-16 physical regression

On 2026-07-31, SDS824 C1 distinguished a command/readback success from the
physical output. Sending `OUTP ON` before `HARMSTATE ON`, or enabling both
immediately after the harmonic-register writes, left the BNC muted at the
connected circuit's 177 mV idle bias (4.6 mVpp noise). Waiting for the
post-configuration blackout, proving `*IDN?`, then sending `HARMSTATE ON`
followed by `OUTP ON` produced the requested 20 kHz fundamental plus visible
16th harmonic at arbitrary phases 37° and 211°. The connected path measured
131.6 mVpp and the command cleaned up to `OUTP OFF`, `HZ`.

Version 0.6.1 makes that proven ordering part of `harmonic-apply --enable` and
adds an offline command-order regression test. The synchronized SDS screenshot,
measurement JSON, and waveform CSV are retained in the contest validation
directory as `sdg16_fixed_cli_final_*_fw39r7_20260731`.

Follow-up random-group testing found two additional silent-acceptance cases.
The SDG2000X-specific programming guide defines harmonic phase as an integer;
fractional `HARMPHASE` writes were accepted but produced only the fundamental.
More importantly, building a lower-order table entry with nonzero phases, or
issuing another nonzero entry during the preceding table rebuild, could also
discard acknowledged tones. Version 0.6.2 therefore clears and settles the
table from a zero fundamental-phase reference, creates and identity-probes
each tone at zero phase, applies the requested integer harmonic phases only
after those entries exist, and then applies the fundamental phase.

The final real TUI `N → A → Space` run generated 129.5 kHz at 228° plus its
259 kHz second harmonic at 152°, with CH1 load read back as 50 ohms. SDS824
waveform fitting measured 116.14 mVpp and 100.45 mVpp respectively versus
113.74 mVpp and 97.59 mVpp commanded. Evidence is retained under
`contest/validation/gbench_random_tui_verified_20260731/`.

Timing characterization found two distinct cases. Full-table clear and initial
nonzero tone creation still need their 10-second barriers: shortening either
was acknowledged but SDS fitting measured only the fundamental. Updating the
phase of an entry that already exists passed with a 2-second barrier.
Version 0.6.3 also verifies the seven scalar base writes with one combined
OUTP/BSWV snapshot and removes gbench's redundant reset. A deterministic
random apply completed in 26.73 seconds; SDS fitting then measured the
155.5 kHz fundamental at 137.28 mVpp and its 466.5 kHz third harmonic at
87.85 mVpp. Evidence is under
`contest/validation/gbench_fast_staged_physical_20260731/`.

Version 0.6.4 corrects the basic `output` workflow when a command changes both
load convention and amplitude.  A connected HZ→50 transition followed by a
150 mVpp request now finishes with `BSWV AMP,0.15V`; SDS C1 measured
300.83 mVpp at the high-impedance tee, as expected for the selected 50-ohm
display convention.  The retained evidence is
`contest/ad9233_adc模块/validation/display_frequency_spectrum_20260731/`
`sdg_fixed_load_order*.json`.

## Acceptance groups

1. `identity`: identity, output state, load, basic-wave snapshot, and cleanup.
2. `levels`: safe 1 kHz sine on both channels, physical frequency/amplitude/
   offset measurement, and output-off baseline.
3. `waveforms`: sine, square, ramp, pulse, and selected built-in arbitrary wave.
4. `modes`: AM, FM, sweep, and N-cycle burst behavior.
5. `phase`: synchronized two-channel 0°, 30°, 90°, and 180° records.
6. `arb`: built-in arbitrary-wave selection and two-channel physical output.
7. `performance`: high-impedance amplitude/frequency characterization and
   square-edge diagnostics on both installed paths.

Run only one group at a time and inspect its JSON before continuing.
