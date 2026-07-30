import array
import errno
import struct
from pathlib import Path

import pytest

from sdg2122_cli.errors import TransportError
from sdg2122_cli.transport import DeviceInfo, LibusbUsbtmc, LinuxUsbtmc
from sdg2122_cli import transport as transport_module


DEVICE = DeviceInfo(
    Path("/dev/usbtmc9"), "Siglent", "SDG2122X",
    "SDG2XTEST", "f4ec", "ee38",
)


def test_frame_rejects_non_ascii_and_embedded_newline():
    assert LinuxUsbtmc._frame("*IDN?") == b"*IDN?\n"
    with pytest.raises(TransportError):
        LinuxUsbtmc._frame("你好")
    with pytest.raises(TransportError):
        LinuxUsbtmc._frame("*IDN?\nC1:OUTP?")


def test_query_retries_empty_response(monkeypatch):
    transport = LinuxUsbtmc(DEVICE, command_delay_ms=0)
    transport._fd = 3
    writes = []
    replies = iter([b"", b"answer"])
    monkeypatch.setattr("os.write", lambda fd, data: writes.append(data) or len(data))
    monkeypatch.setattr("os.read", lambda fd, size: next(replies))
    assert transport.query("TEST?", retries=1, retry_delay_ms=0) == b"answer"
    assert writes == [b"TEST?\n", b"TEST?\n"]
    transport._fd = None


def test_query_reports_persistent_empty(monkeypatch):
    transport = LinuxUsbtmc(DEVICE, command_delay_ms=0)
    transport._fd = 3
    monkeypatch.setattr("os.write", lambda fd, data: len(data))
    monkeypatch.setattr("os.read", lambda fd, size: b"")
    with pytest.raises(TransportError, match="empty response"):
        transport.query("TEST?", retries=0)
    transport._fd = None


def test_libusb_frames_and_response_validation():
    out = LibusbUsbtmc._out_frame(b"*IDN?\n", 7)
    assert out[:4] == bytes((1, 7, 248, 0))
    assert struct.unpack("<I", out[4:8])[0] == 6
    request = LibusbUsbtmc._request_frame(8, 4096)
    assert request[:4] == bytes((2, 8, 247, 0))

    payload = b"C1:OUTP OFF\n"
    packet = struct.pack(
        "<BBBBIBBBB", 2, 9, 246, 0, len(payload), 1, 0, 0, 0,
    ) + payload
    tag, size, padded = LibusbUsbtmc._parse_first_packet(
        LibusbUsbtmc._pad(packet),
    )
    assert (tag, size, padded) == (9, len(payload), len(LibusbUsbtmc._pad(packet)))
    with pytest.raises(TransportError, match="inverse"):
        LibusbUsbtmc._parse_first_packet(
            bytes((2, 9, 0, 0)) + packet[4:],
        )


@pytest.mark.parametrize(
        ("query", "response", "matches"),
    [
        ("VOLTPRT?", b"ON\n", True),
        ("VOLTPRT?", b"C1:OUTP ON\n", False),
        ("VOLTPRT?", b"unexpected\n", False),
    ],
)
def test_libusb_bare_system_response_validation(query, response, matches):
    assert LibusbUsbtmc._response_matches(query, response) is matches


def test_libusb_query_exchange_is_duplicated(monkeypatch):
    transport = LibusbUsbtmc(DEVICE, command_delay_ms=0)
    writes = []
    monkeypatch.setattr(
        transport, "write",
        lambda command, settle=False: writes.append(command) or len(command),
    )
    monkeypatch.setattr(transport, "read", lambda **kwargs: b"C1:OUTP OFF\n")
    assert transport._exchange_query("C1:OUTP?", 4096) == b"C1:OUTP OFF\n"
    assert writes == ["C1:OUTP?", "C1:OUTP?"]


def test_libusb_skips_firmware_four_zero_byte_packet():
    payload = b"COUP TRACE,OFF\n"
    frame = LibusbUsbtmc._pad(
        struct.pack(
            "<BBBBIBBBB", 2, 3, 252, 0, len(payload), 1, 0, 0, 0,
        ) + payload
    )

    class FakeUsb:
        def __init__(self):
            self.responses = iter((b"\0\0\0\0", frame))

        def read(self, endpoint, size, timeout):
            return next(self.responses)

    transport = LibusbUsbtmc(DEVICE, command_delay_ms=0)
    transport._usb = FakeUsb()
    assert transport._read_message(4096) == payload


def test_interface_repair_reattaches_kernel_driver(monkeypatch):
    events = []

    class FakeDevice:
        def is_kernel_driver_active(self, interface):
            return True

        def detach_kernel_driver(self, interface):
            events.append(("detach", interface))

        def attach_kernel_driver(self, interface):
            events.append(("attach", interface))

        def ctrl_transfer(self, request_type, request, *args, **kwargs):
            if request == 7:
                return bytes(range(24))
            raise OSError("class clear rejected")

        def clear_halt(self, endpoint):
            events.append(("clear_halt", endpoint))

        def set_interface_altsetting(self, **kwargs):
            events.append(("alt", kwargs))

    class FakeUtil:
        @staticmethod
        def claim_interface(device, interface):
            events.append(("claim", interface))

        @staticmethod
        def release_interface(device, interface):
            events.append(("release", interface))

        @staticmethod
        def dispose_resources(device):
            events.append(("dispose",))

    monkeypatch.setattr(
        transport_module, "_find_libusb_device",
        lambda device: (FakeDevice(), FakeUtil),
    )
    result = transport_module.repair_libusb_interface(DEVICE, timeout_ms=10)
    assert result["completed"] is True
    assert result["cleared_halts"] == ["0x01", "0x81"]
    assert "class clear rejected" in result["class_clear_error"]
    assert events[0:2] == [("detach", 0), ("claim", 0)]
    assert events[-3:] == [("release", 0), ("attach", 0), ("dispose",)]


def test_usb_reconfiguration_toggles_zero_then_one(monkeypatch):
    configurations = []

    class FakeDevice:
        def is_kernel_driver_active(self, interface):
            return True

        def detach_kernel_driver(self, interface):
            pass

        def attach_kernel_driver(self, interface):
            pass

        def ctrl_transfer(self, request_type, request, value, *args, **kwargs):
            configurations.append(value)

    class FakeUtil:
        @staticmethod
        def dispose_resources(device):
            pass

    monkeypatch.setattr(
        transport_module, "_find_libusb_device",
        lambda device: (FakeDevice(), FakeUtil),
    )
    monkeypatch.setattr(transport_module.time, "sleep", lambda value: None)
    result = transport_module.reconfigure_usb_device(DEVICE, timeout_ms=10)
    assert result["completed"] is True
    assert configurations == [0, 1]


def test_interface_repair_completes_pending_class_clear(monkeypatch):
    checks = iter((b"\x02\x00", b"\x01\x00"))

    class FakeDevice:
        def is_kernel_driver_active(self, interface):
            return False

        def ctrl_transfer(self, request_type, request, *args, **kwargs):
            if request == 7:
                return bytes(24)
            if request == 5:
                return b"\x02"
            if request == 6:
                return next(checks)
            raise AssertionError(request)

        def clear_halt(self, endpoint):
            pass

        def set_interface_altsetting(self, **kwargs):
            pass

    class FakeUtil:
        claim_interface = staticmethod(lambda device, interface: None)
        release_interface = staticmethod(lambda device, interface: None)
        dispose_resources = staticmethod(lambda device: None)

    monkeypatch.setattr(
        transport_module, "_find_libusb_device",
        lambda device: (FakeDevice(), FakeUtil),
    )
    monkeypatch.setattr(transport_module.time, "sleep", lambda value: None)
    result = transport_module.repair_libusb_interface(DEVICE, timeout_ms=10)
    assert result["class_clear"] == "02"
    assert result["class_clear_checks"] == ["0200", "0100"]
