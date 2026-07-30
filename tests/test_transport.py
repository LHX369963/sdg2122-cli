import array
import errno
from pathlib import Path

import pytest

from sdg2122_cli.errors import TransportError
from sdg2122_cli.transport import DeviceInfo, LinuxUsbtmc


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
