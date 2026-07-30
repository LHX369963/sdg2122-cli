# Connected validation

## Bench

- Generator: `Siglent Technologies,SDG2122X,SDG2XCAC2R0658,2.01.01`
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

The USB descriptor and authoritative identity were observed on 2026-07-30.
During early transport diagnosis, this firmware rejected USBTMC `CLEAR` with
`EPIPE`. After subsequent low-level protocol experiments the USB command
endpoint stopped responding; USB authorization toggles and bus resets did not
restore it. A physical generator power cycle is required before analog
acceptance resumes.

No waveform accuracy, bandwidth, flatness, phase, modulation, sweep, burst, or
arbitrary-waveform claim is accepted yet. Machine-readable reports will be
added here only after the public CLI completes each test and restores a safe
final state.

## Acceptance groups

1. `identity`: identity, output state, load, basic-wave snapshot, and cleanup.
2. `levels`: safe 1 kHz sine on both channels, physical frequency/amplitude/
   offset measurement, and output-off baseline.
3. `waveforms`: sine, square, ramp, pulse, and selected built-in arbitrary wave.
4. `modes`: AM, FM, sweep, and N-cycle burst behavior.
5. `phase`: synchronized two-channel 0°, 30°, 90°, and 180° records.
6. `arb`: built-in arbitrary-wave selection and two-channel physical output.

Run only one group at a time and inspect its JSON before continuing.
