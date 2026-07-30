from __future__ import annotations

import array
import fcntl
import os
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
