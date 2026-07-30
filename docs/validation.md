# Connected validation

## Bench

- Generator: `Siglent Technologies,SDG2122X,SDG2XCAC2R0658,2.01.01.23R8`
- Generator USB: `f4ec:ee38`
- Oscilloscope: `SDS824X HD`, serial `SDS08A0XA08269`
- Wiring: SDG CH1 → SDS C1; SDG CH2 → SDS C2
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

Seven public-CLI acceptance groups completed on 2026-07-30. Each accepted report
records successful generator cleanup and all 17 scope-state restoration
operations:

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
accepted capability and is guarded by `--experimental-usb-upload`.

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
