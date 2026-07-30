# Unattended recovery

`sdg2122 recover` is a bounded recovery state machine intended for supervisors,
systemd services, and other unattended automation. It prints exactly one JSON
report and exits `0` only after authoritative identity is available. If a
recovery action was required, success also requires verified `CH1` and `CH2`
output-off state with `HZ` load.

## Recovery ladder

The default command preserves generator settings while trying:

1. one or more `*IDN?` health probes;
2. USBTMC capability/CLEAR, bulk endpoint halt, and alternate-setting repair;
3. USB configuration 0→1;
4. a device-scoped `USBDEVFS_RESET`;
5. rediscovery by USB serial after every topology-changing action.

Useful options:

```bash
# No mutation; suitable for a monitoring health check.
sdg2122 --serial SDG2XCAC2R0658 recover --probe-only

# Add SCPI reset. This discards generator settings and is confirmation-gated.
sdg2122 --serial SDG2XCAC2R0658 recover --instrument-reset --yes

# Add a Linux upstream-port disconnect/reconnect. Usually run by a narrowly
# privileged service, not by a routine instrument process.
sdg2122 --serial SDG2XCAC2R0658 recover --port-cycle

# Final fallback for a self-powered instrument.
sdg2122 --serial SDG2XCAC2R0658 recover \
  --power-cycle-helper /usr/local/sbin/cycle-sdg2122 \
  --power-cycle-timeout 120 --wait-seconds 30
```

## External-power helper contract

The helper:

- must be an absolute executable path;
- receives the selected USB serial as its only argument;
- must map that serial to one dedicated outlet—never a shared bench strip;
- must turn mains off, wait long enough for discharge, restore mains, and exit
  zero only when the action completed;
- must keep credentials and outlet mapping outside this repository;
- must not print credentials or other secrets to stdout/stderr because bounded
  helper output is retained in the recovery report;
- should be owned by root and not writable by the automation account.

The CLI does not invoke a shell and does not interpolate the serial. After a
zero helper exit it independently waits for USB rediscovery, checks `*IDN?`,
and verifies the safe output state. A helper exit of zero is therefore not
itself accepted as recovery.

Example supervisor policy:

1. run `recover --probe-only`;
2. on exit `2`, run full `recover --power-cycle-helper ...`;
3. resume the workload only on exit `0` and JSON `"healthy": true`;
4. alert and keep the workload stopped on any other result.

## Tested limitation

Firmware `2.01.01.23R8` can wedge its bulk USBTMC service during a documented
user-wave upload. Its control endpoint remains responsive, but class abort and
CLEAR are rejected. Endpoint repair, configuration reset, USB device reset,
logical port cycling, and USB VBUS cycling all failed to restore bulk traffic.
Because the SDG2122X is self-powered, a dedicated mains controller is the only
verified architectural path to fully unattended recovery from that fault.
