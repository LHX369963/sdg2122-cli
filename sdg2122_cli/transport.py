from __future__ import annotations

import array
import fcntl
import os
import struct
import time
from dataclasses import dataclass
from pathlib import Path

from .errors import TransportError

USBTMC_IOCTL_CLEAR = 0x5B02
USBTMC_IOCTL_SET_TIMEOUT = 0x40045B0A
USBTMC_IOCTL_EOM_ENABLE = 0x40015B0B
USBDEVFS_RESET = 0x5514
SIGLENT_VENDOR_ID = "f4ec"
SDG2122_PRODUCT_ID = "ee38"


@dataclass(frozen=True)
class DeviceInfo:
    path: Path
    manufacturer: str
    product: str
    serial: str
    vendor_id: str
    product_id: str


def _read_text(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def discover_devices() -> list[DeviceInfo]:
    found: list[DeviceInfo] = []
    for node in sorted(Path("/dev").glob("usbtmc*")):
        try:
            usb = (Path("/sys/class/usbmisc") / node.name / "device").resolve().parent
        except OSError:
            continue
        vendor = _read_text(usb / "idVendor").lower()
        manufacturer = _read_text(usb / "manufacturer")
        if vendor != SIGLENT_VENDOR_ID and "siglent" not in manufacturer.lower():
            continue
        found.append(DeviceInfo(
            node, manufacturer, _read_text(usb / "product"),
            _read_text(usb / "serial"), vendor, _read_text(usb / "idProduct").lower(),
        ))
    return found


def choose_device(path: str | None = None, serial: str | None = None) -> DeviceInfo:
    devices = discover_devices()
    if path:
        requested = Path(path)
        resolved = requested.resolve() if requested.is_symlink() else requested
        matches = [d for d in devices if d.path == resolved or d.path.resolve() == resolved]
    elif serial:
        matches = [d for d in devices if d.serial == serial]
    else:
        matches = [
            d for d in devices
            if d.product_id == SDG2122_PRODUCT_ID or d.serial.upper().startswith("SDG2")
        ]
    if not matches:
        selector = f" at {path}" if path else f" with serial {serial!r}" if serial else ""
        raise TransportError(f"no SIGLENT SDG2122X USBTMC device found{selector}")
    if len(matches) > 1:
        nodes = ", ".join(str(d.path) for d in matches)
        raise TransportError(f"multiple matching generators found ({nodes}); use --device or --serial")
    return matches[0]


class LinuxUsbtmc:
    """Dependency-free, exclusively locked Linux USBTMC session."""

    def __init__(
        self,
        device: DeviceInfo,
        *,
        timeout_ms: int = 10000,
        command_delay_ms: float = 30.0,
        clear_on_open: bool = False,
        eom_enable: bool = True,
    ) -> None:
        if timeout_ms <= 0:
            raise TransportError("timeout must be positive")
        if command_delay_ms < 0:
            raise TransportError("command delay cannot be negative")
        self.device = device
        self.timeout_ms = timeout_ms
        self.command_delay_ms = command_delay_ms
        self.clear_on_open = clear_on_open
        self.eom_enable = eom_enable
        self._fd: int | None = None

    def __enter__(self) -> "LinuxUsbtmc":
        try:
            self._fd = os.open(self.device.path, os.O_RDWR)
            fcntl.flock(self._fd, fcntl.LOCK_EX)
            fcntl.ioctl(
                self._fd, USBTMC_IOCTL_SET_TIMEOUT,
                array.array("I", [self.timeout_ms]), True,
            )
            if self.eom_enable:
                fcntl.ioctl(
                    self._fd, USBTMC_IOCTL_EOM_ENABLE,
                    array.array("B", [1]), True,
                )
            if self.clear_on_open:
                self.clear()
        except OSError as exc:
            self.close()
            if exc.errno in {1, 13}:
                raise TransportError(
                    f"permission denied opening {self.device.path}; install the supplied udev rule"
                ) from exc
            raise TransportError(f"cannot initialize {self.device.path}: {exc}") from exc
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    @property
    def fd(self) -> int:
        if self._fd is None:
            raise TransportError("USBTMC session is not open")
        return self._fd

    def close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            finally:
                self._fd = None

    def clear(self) -> None:
        try:
            fcntl.ioctl(self.fd, USBTMC_IOCTL_CLEAR)
        except OSError as exc:
            raise TransportError(f"USBTMC clear failed: {exc}") from exc

    @staticmethod
    def _frame(command: str | bytes) -> bytes:
        if isinstance(command, str):
            try:
                payload = command.encode("ascii")
            except UnicodeEncodeError as exc:
                raise TransportError("instrument commands must contain ASCII only") from exc
        else:
            payload = bytes(command)
        if b"\n" in payload.rstrip(b"\r\n"):
            raise TransportError("a command cannot contain embedded newlines")
        return payload.rstrip(b"\r\n") + b"\n"

    def write(self, command: str | bytes, *, settle: bool = True) -> int:
        payload = self._frame(command)
        try:
            written = os.write(self.fd, payload)
        except OSError as exc:
            raise TransportError(f"USBTMC write failed: {exc}") from exc
        if written != len(payload):
            raise TransportError(f"short USBTMC write ({written}/{len(payload)} bytes)")
        if settle and self.command_delay_ms:
            time.sleep(self.command_delay_ms / 1000)
        return written

    def write_raw(self, payload: bytes) -> int:
        try:
            written = os.write(self.fd, payload)
        except OSError as exc:
            raise TransportError(f"USBTMC raw write failed: {exc}") from exc
        if written != len(payload):
            raise TransportError(f"short USBTMC raw write ({written}/{len(payload)} bytes)")
        return written

    def read(self, *, max_bytes: int = 32 * 1024 * 1024) -> bytes:
        if max_bytes <= 0:
            raise TransportError("read size must be positive")
        try:
            return os.read(self.fd, max_bytes)
        except OSError as exc:
            raise TransportError(f"USBTMC read failed: {exc}") from exc

    def query(
        self,
        command: str | bytes,
        *,
        max_bytes: int = 32 * 1024 * 1024,
        retries: int = 0,
        retry_delay_ms: float = 150.0,
    ) -> bytes:
        """Send one query and reject empty transfers.

        Empty Bulk-IN transfers are rejected. Callers may explicitly request a
        retry for health recovery; routine reads do not silently duplicate a
        query because stale replies are more dangerous than a visible failure.
        """
        if retries < 0:
            raise TransportError("query retries cannot be negative")
        last = "empty response"
        for attempt in range(retries + 1):
            try:
                self.write(command, settle=False)
                if self.command_delay_ms:
                    time.sleep(self.command_delay_ms / 1000)
                data = self.read(max_bytes=max_bytes)
                if data:
                    return data
                last = "empty response"
            except TransportError as exc:
                last = str(exc)
            if attempt < retries and retry_delay_ms:
                time.sleep(retry_delay_ms / 1000)
        raise TransportError(
            f"query {command!r} failed after {retries + 1} attempt(s): {last}"
        )

    def query_text(self, command: str, **kwargs) -> str:
        data = self.query(command, **kwargs)
        try:
            return data.decode("ascii").strip()
        except UnicodeDecodeError as exc:
            raise TransportError("instrument returned binary data to a text query") from exc


class LibusbUsbtmc:
    """USBTMC bulk transport for the SDG2122X firmware's broken response tags.

    Firmware 2.01.01 returns legacy-command data with the previous Bulk-IN
    request's bTag. The Linux kernel correctly rejects that response. This
    backend validates the response frame itself, deliberately ignores only the
    request/response tag mismatch, and repeats each idempotent query so the
    second reply belongs to the requested command rather than a queued prior
    query.
    """

    BULK_OUT = 0x01
    BULK_IN = 0x81
    INTERFACE = 0

    def __init__(
        self,
        device: DeviceInfo,
        *,
        timeout_ms: int = 10000,
        command_delay_ms: float = 30.0,
        clear_on_open: bool = False,
        eom_enable: bool = True,
    ) -> None:
        if timeout_ms <= 0:
            raise TransportError("timeout must be positive")
        if command_delay_ms < 0:
            raise TransportError("command delay cannot be negative")
        self.device = device
        self.timeout_ms = timeout_ms
        self.command_delay_ms = command_delay_ms
        self.clear_on_open = clear_on_open
        self.eom_enable = eom_enable
        self._usb = None
        self._usb_util = None
        self._claimed = False
        self._detached = False
        self._tag = 1
        self._synchronized = False

    def __enter__(self) -> "LibusbUsbtmc":
        try:
            import usb.core
            import usb.util
        except ImportError as exc:
            raise TransportError(
                "libusb backend requires PyUSB; reinstall the sdg2122-cli package"
            ) from exc
        candidates = usb.core.find(
            find_all=True,
            idVendor=int(self.device.vendor_id, 16),
            idProduct=int(self.device.product_id, 16),
        )
        selected = None
        try:
            for candidate in candidates or ():
                serial = usb.util.get_string(candidate, candidate.iSerialNumber) or ""
                if not self.device.serial or serial == self.device.serial:
                    selected = candidate
                    break
        except Exception as exc:
            raise TransportError(f"cannot inspect SDG2122X USB descriptors: {exc}") from exc
        if selected is None:
            raise TransportError(
                f"no libusb SDG2122X found with serial {self.device.serial!r}"
            )
        self._usb = selected
        self._usb_util = usb.util
        try:
            if selected.is_kernel_driver_active(self.INTERFACE):
                selected.detach_kernel_driver(self.INTERFACE)
                self._detached = True
            usb.util.claim_interface(selected, self.INTERFACE)
            self._claimed = True
            if self.clear_on_open:
                self.clear()
        except Exception as exc:
            self.close()
            raise TransportError(f"cannot claim SDG2122X through libusb: {exc}") from exc
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    def close(self) -> None:
        device, util = self._usb, self._usb_util
        if device is not None and util is not None:
            if self._claimed:
                try:
                    util.release_interface(device, self.INTERFACE)
                except Exception:
                    pass
            if self._detached:
                try:
                    device.attach_kernel_driver(self.INTERFACE)
                except Exception:
                    pass
            try:
                util.dispose_resources(device)
            except Exception:
                pass
        self._usb = None
        self._usb_util = None
        self._claimed = False
        self._detached = False
        self._synchronized = False

    @property
    def usb(self):
        if self._usb is None:
            raise TransportError("libusb session is not open")
        return self._usb

    def _next_tag(self) -> int:
        tag = self._tag
        self._tag = self._tag % 255 + 1
        return tag

    @staticmethod
    def _pad(payload: bytes) -> bytes:
        return payload + b"\x00" * (-len(payload) % 4)

    @staticmethod
    def _out_frame(payload: bytes, tag: int, *, eom: bool = True) -> bytes:
        header = struct.pack(
            "<BBBBIBBBB", 1, tag, 255 - tag, 0,
            len(payload), int(eom), 0, 0, 0,
        )
        return LibusbUsbtmc._pad(header + payload)

    @staticmethod
    def _request_frame(tag: int, max_bytes: int) -> bytes:
        return struct.pack(
            "<BBBBIBBBB", 2, tag, 255 - tag, 0,
            max_bytes, 0, 0, 0, 0,
        )

    @staticmethod
    def _parse_first_packet(packet: bytes) -> tuple[int, int, int]:
        if len(packet) < 12:
            raise TransportError(
                f"USBTMC response header is truncated ({len(packet)} bytes: "
                f"{packet.hex()})"
            )
        msg_id, tag, inverse, reserved, size, attributes, _, zero1, zero2 = (
            struct.unpack("<BBBBIBBBB", packet[:12])
        )
        if msg_id != 2:
            raise TransportError(f"unexpected USBTMC response message id {msg_id}")
        if inverse != 255 - tag:
            raise TransportError("USBTMC response has an invalid inverse bTag")
        if reserved or zero1 or zero2:
            raise TransportError("USBTMC response uses nonzero reserved fields")
        if not attributes & 1:
            raise TransportError("USBTMC response does not mark end-of-message")
        return tag, size, (12 + size + 3) // 4 * 4

    def _bulk_write(self, payload: bytes) -> int:
        try:
            written = int(self.usb.write(
                self.BULK_OUT, payload, timeout=self.timeout_ms,
            ))
        except Exception as exc:
            raise TransportError(f"libusb bulk write failed: {exc}") from exc
        if written != len(payload):
            raise TransportError(
                f"short libusb write ({written}/{len(payload)} bytes)"
            )
        return written

    def _read_message(self, max_bytes: int) -> bytes:
        try:
            first = b""
            for _ in range(8):
                first = bytes(self.usb.read(
                    self.BULK_IN, min(max_bytes + 12, 1024 * 1024),
                    timeout=self.timeout_ms,
                ))
                # Firmware 2.01.01 emits a four-byte all-zero packet while
                # applying some coupling parameters. It is not a USBTMC
                # response frame; the real response follows on the endpoint.
                if len(first) <= 4 and not any(first):
                    continue
                break
            _, size, padded = self._parse_first_packet(first)
            if size > max_bytes:
                raise TransportError(
                    f"USBTMC response declares {size} bytes, limit is {max_bytes}"
                )
            data = bytearray(first)
            while len(data) < padded:
                data.extend(bytes(self.usb.read(
                    self.BULK_IN, min(padded - len(data), 1024 * 1024),
                    timeout=self.timeout_ms,
                )))
        except TransportError:
            raise
        except Exception as exc:
            raise TransportError(f"libusb bulk read failed: {exc}") from exc
        return bytes(data[12:12 + size])

    def clear(self) -> None:
        try:
            status = bytes(self.usb.ctrl_transfer(
                0xA1, 5, 0, self.INTERFACE, 1, timeout=self.timeout_ms,
            ))
        except Exception as exc:
            raise TransportError(
                f"USBTMC CLEAR is rejected by this firmware: {exc}"
            ) from exc
        if not status or status[0] not in {1, 2}:
            raise TransportError(f"USBTMC CLEAR returned invalid status {status!r}")

    def write(self, command: str | bytes, *, settle: bool = True) -> int:
        payload = LinuxUsbtmc._frame(command)
        frame = self._out_frame(
            payload, self._next_tag(), eom=self.eom_enable,
        )
        self._bulk_write(frame)
        if settle and self.command_delay_ms:
            time.sleep(self.command_delay_ms / 1000)
        return len(payload)

    def write_raw(self, payload: bytes) -> int:
        data = bytes(payload)
        self._bulk_write(self._out_frame(
            data, self._next_tag(), eom=self.eom_enable,
        ))
        return len(data)

    def read(self, *, max_bytes: int = 32 * 1024 * 1024) -> bytes:
        self._bulk_write(self._request_frame(self._next_tag(), max_bytes))
        return self._read_message(max_bytes)

    def _exchange_query(self, command: str | bytes, max_bytes: int) -> bytes:
        # The first command advances the firmware's delayed response pipeline;
        # repeating the same idempotent query makes the available reply belong
        # to this query rather than to the preceding synchronization probe.
        self.write(command, settle=False)
        self.write(command, settle=False)
        if self.command_delay_ms:
            time.sleep(self.command_delay_ms / 1000)
        return self.read(max_bytes=max_bytes)

    @staticmethod
    def _is_identity(data: bytes) -> bool:
        return (
            b"SDG2122X" in data
            and (data.startswith(b"Siglent") or data.startswith(b"*IDN"))
        )

    @staticmethod
    def _response_matches(command: str | bytes, data: bytes) -> bool:
        try:
            text = data.decode("ascii").strip().upper()
            query = (
                command.decode("ascii") if isinstance(command, bytes) else command
            ).strip().upper()
        except UnicodeDecodeError:
            return True
        if query == "*IDN?":
            return LibusbUsbtmc._is_identity(data)
        if query == "*OPC?":
            return text in {"1", "*OPC 1"}
        # These legacy system queries return a bare scalar rather than echoing
        # their command header.  Keep the acceptance narrow so an unrelated
        # delayed response is still rejected by the stale-pipeline guard.
        if query == "VOLTPRT?":
            return text in {"ON", "OFF"}
        head = query.split(" ", 1)[0].rstrip("?")
        aliases = {
            "OUTPUT": "OUTP", "BASIC_WAVE": "BSWV",
            "MODULATEWAVE": "MDWV", "SWEEPWAVE": "SWWV",
            "BURSTWAVE": "BTWV", "ARBWAVE": "ARWV",
            "STORELIST": "STL", "FREQCOUNTER": "FCNT",
            "ROSCILLATOR": "ROSC",
        }
        channel = ""
        if ":" in head and head.startswith(("C1:", "C2:")):
            channel, head = head.split(":", 1)
            channel += ":"
        head = aliases.get(head, head)
        if head.startswith("WVDT"):
            return text.startswith("WVDT")
        if head.startswith("SYST:"):
            return bool(text)
        return text.startswith(channel + head)

    def _synchronize_queries(self) -> None:
        if self._synchronized:
            return
        consecutive = 0
        for _ in range(16):
            # Two identical writes cover one unmatched Bulk-IN request left by
            # the kernel backend or an interrupted prior process. The firmware
            # retains the latest response, so no distinct response is lost.
            self.write("*IDN?", settle=False)
            self.write("*IDN?", settle=False)
            if self.command_delay_ms:
                time.sleep(self.command_delay_ms / 1000)
            data = self.read(max_bytes=4096)
            consecutive = consecutive + 1 if self._is_identity(data) else 0
            if consecutive >= 2:
                self._synchronized = True
                return
        raise TransportError(
            "could not synchronize the SDG2122X delayed USBTMC response pipeline"
        )

    def query(
        self,
        command: str | bytes,
        *,
        max_bytes: int = 32 * 1024 * 1024,
        retries: int = 0,
        retry_delay_ms: float = 150.0,
    ) -> bytes:
        if retries < 0:
            raise TransportError("query retries cannot be negative")
        self._synchronize_queries()
        attempts = retries + 2
        last_error = None
        for attempt in range(attempts):
            try:
                data = self._exchange_query(command, max_bytes)
                if not data:
                    raise TransportError("USBTMC query returned an empty response")
                if self._response_matches(command, data):
                    return data
                self._synchronized = False
                self._synchronize_queries()
                raise TransportError(
                    f"stale response {data[:160]!r} for query {command!r}"
                )
            except TransportError as exc:
                last_error = exc
                if attempt + 1 < attempts and retry_delay_ms:
                    time.sleep(retry_delay_ms / 1000)
        raise TransportError(
            f"libusb query {command!r} failed: {last_error}"
        )

    def query_text(self, command: str, **kwargs) -> str:
        data = self.query(command, **kwargs)
        try:
            return data.decode("ascii").strip()
        except UnicodeDecodeError as exc:
            raise TransportError("instrument returned binary data to a text query") from exc


def reset_usb_device(device: DeviceInfo) -> Path:
    class_link = Path("/sys/class/usbmisc") / device.path.name / "device"
    try:
        usb = class_link.resolve().parent
        bus = int(_read_text(usb / "busnum"))
        number = int(_read_text(usb / "devnum"))
    except (OSError, ValueError) as exc:
        raise TransportError(f"cannot locate USB device for {device.path}") from exc
    node = Path(f"/dev/bus/usb/{bus:03d}/{number:03d}")
    try:
        fd = os.open(node, os.O_WRONLY)
        try:
            fcntl.ioctl(fd, USBDEVFS_RESET)
        finally:
            os.close(fd)
    except OSError as exc:
        if exc.errno in {1, 13}:
            raise TransportError(
                f"permission denied resetting {node}; install the supplied udev rule"
            ) from exc
        raise TransportError(f"USB device reset failed for {node}: {exc}") from exc
    return node


def _find_libusb_device(device: DeviceInfo):
    """Return the PyUSB device matching the already selected USB identity."""
    try:
        import usb.core
        import usb.util
    except ImportError as exc:
        raise TransportError(
            "USB interface recovery requires PyUSB; reinstall sdg2122-cli"
        ) from exc
    candidates = usb.core.find(
        find_all=True,
        idVendor=int(device.vendor_id, 16),
        idProduct=int(device.product_id, 16),
    )
    try:
        for candidate in candidates or ():
            serial = usb.util.get_string(
                candidate, candidate.iSerialNumber,
            ) or ""
            if not device.serial or serial == device.serial:
                return candidate, usb.util
    except Exception as exc:
        raise TransportError(
            f"cannot inspect USB device for interface recovery: {exc}"
        ) from exc
    raise TransportError(
        f"USB device {device.serial!r} disappeared during recovery"
    )


def repair_libusb_interface(
    device: DeviceInfo, *, timeout_ms: int = 2000,
) -> dict:
    """Repair endpoint state without resetting generator settings.

    The USBTMC class CLEAR request is attempted for standards compliance but
    is advisory because the tested firmware stalls it. Endpoint halts and the
    active alternate setting are reset independently, and the kernel driver is
    always reattached.
    """
    usb_device, util = _find_libusb_device(device)
    detached = False
    claimed = False
    result: dict = {"method": "interface", "serial": device.serial}
    try:
        if usb_device.is_kernel_driver_active(LibusbUsbtmc.INTERFACE):
            usb_device.detach_kernel_driver(LibusbUsbtmc.INTERFACE)
            detached = True
        util.claim_interface(usb_device, LibusbUsbtmc.INTERFACE)
        claimed = True
        try:
            capabilities = bytes(usb_device.ctrl_transfer(
                0xA1, 7, 0, LibusbUsbtmc.INTERFACE, 24,
                timeout=timeout_ms,
            ))
            result["capabilities"] = capabilities.hex()
        except Exception as exc:
            result["capabilities_error"] = str(exc)
        try:
            clear = bytes(usb_device.ctrl_transfer(
                0xA1, 5, 0, LibusbUsbtmc.INTERFACE, 1,
                timeout=timeout_ms,
            ))
            result["class_clear"] = clear.hex()
            if clear[:1] == b"\x02":
                checks = []
                for _ in range(20):
                    status = bytes(usb_device.ctrl_transfer(
                        0xA1, 6, 0, LibusbUsbtmc.INTERFACE, 2,
                        timeout=timeout_ms,
                    ))
                    checks.append(status.hex())
                    if status[:1] == b"\x01":
                        break
                    if status[:1] != b"\x02":
                        raise TransportError(
                            f"USBTMC CHECK_CLEAR returned {status!r}"
                        )
                    time.sleep(0.05)
                else:
                    raise TransportError(
                        "USBTMC CLEAR remained pending"
                    )
                result["class_clear_checks"] = checks
            elif clear[:1] != b"\x01":
                raise TransportError(
                    f"USBTMC INITIATE_CLEAR returned {clear!r}"
                )
        except Exception as exc:
            result["class_clear_error"] = str(exc)
        cleared = []
        for endpoint in (
            LibusbUsbtmc.BULK_OUT, LibusbUsbtmc.BULK_IN,
        ):
            try:
                usb_device.clear_halt(endpoint)
                cleared.append(f"0x{endpoint:02x}")
            except Exception as exc:
                result.setdefault("clear_halt_errors", []).append({
                    "endpoint": f"0x{endpoint:02x}", "error": str(exc),
                })
        result["cleared_halts"] = cleared
        try:
            usb_device.set_interface_altsetting(
                interface=LibusbUsbtmc.INTERFACE, alternate_setting=0,
            )
            result["alternate_setting"] = 0
        except Exception as exc:
            result["alternate_setting_error"] = str(exc)
    except Exception as exc:
        raise TransportError(
            f"USB interface recovery failed: {exc}"
        ) from exc
    finally:
        if claimed:
            try:
                util.release_interface(
                    usb_device, LibusbUsbtmc.INTERFACE,
                )
            except Exception:
                pass
        if detached:
            try:
                usb_device.attach_kernel_driver(
                    LibusbUsbtmc.INTERFACE,
                )
            except Exception as exc:
                result["reattach_error"] = str(exc)
        util.dispose_resources(usb_device)
    result["completed"] = True
    return result


def reconfigure_usb_device(
    device: DeviceInfo, *, timeout_ms: int = 2000,
) -> dict:
    """Unconfigure and reconfigure only this USB function.

    This is stronger than endpoint repair but weaker than a USB port or
    instrument power cycle. The self-powered generator and its output settings
    remain powered.
    """
    usb_device, util = _find_libusb_device(device)
    detached = False
    result: dict = {"method": "reconfigure", "serial": device.serial}
    try:
        if usb_device.is_kernel_driver_active(LibusbUsbtmc.INTERFACE):
            usb_device.detach_kernel_driver(LibusbUsbtmc.INTERFACE)
            detached = True
        usb_device.ctrl_transfer(
            0x00, 9, 0, 0, None, timeout=timeout_ms,
        )
        time.sleep(0.2)
        usb_device.ctrl_transfer(
            0x00, 9, 1, 0, None, timeout=timeout_ms,
        )
        result["configuration"] = 1
    except Exception as exc:
        raise TransportError(
            f"USB reconfiguration failed: {exc}"
        ) from exc
    finally:
        if detached:
            try:
                usb_device.attach_kernel_driver(
                    LibusbUsbtmc.INTERFACE,
                )
            except Exception as exc:
                result["reattach_error"] = str(exc)
        util.dispose_resources(usb_device)
    result["completed"] = True
    return result


def cycle_usb_port(
    device: DeviceInfo, *, off_seconds: float = 2.0,
) -> dict:
    """Logically disconnect and reconnect the selected upstream USB port.

    Linux exposes the stable parent-port ``disable`` attribute on recent
    kernels. Writing it normally requires root or a narrowly delegated service.
    It does not remove mains power from a self-powered generator.
    """
    if off_seconds < 0.1:
        raise TransportError("USB port off time must be at least 0.1 seconds")
    class_link = Path("/sys/class/usbmisc") / device.path.name / "device"
    try:
        usb_device = class_link.resolve().parent
        port = (usb_device / "port").resolve(strict=True)
        disable = port / "disable"
        if not disable.is_file():
            raise OSError("port disable control is unavailable")
        disable.write_text("1\n")
        time.sleep(off_seconds)
        disable.write_text("0\n")
    except PermissionError as exc:
        raise TransportError(
            "permission denied cycling the USB port; run recovery through a "
            "root-owned service or omit --port-cycle"
        ) from exc
    except OSError as exc:
        raise TransportError(f"USB port cycle failed: {exc}") from exc
    return {
        "method": "port_cycle", "port": str(port),
        "off_seconds": off_seconds, "completed": True,
    }
