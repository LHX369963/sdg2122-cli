class Sdg2122Error(Exception):
    """Base class for expected command-line failures."""


class TransportError(Sdg2122Error):
    """USBTMC discovery or I/O failure."""


class ProtocolError(Sdg2122Error):
    """Invalid command, value, or instrument response."""
