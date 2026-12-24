"""Turning on the infrared emitter through its documented UVC control.

Windows Hello cameras commonly power up with their IR light off and wait for
the host to ask for it.  Microsoft's UVC 1.5 extensions specify how to ask: an
extension unit, identified by GUID, whose *Face Authentication* control says
which streaming interfaces can illuminate and lets the host switch that on.
https://learn.microsoft.com/windows-hardware/drivers/stream/uvc-extensions-1-5
(section 2.2.2.6).

**Only that control is ever written.**  Extension units also carry vendor
controls that are undocumented by design, and guessing at those can leave a
camera misconfigured.  So:

* the unit is found by GUID in the USB descriptors, never by trying numbers;
* only modes the camera itself advertises in ``GET_MAX`` are requested;
* a reply that does not parse exactly as specified means "unsupported".

The setting is volatile -- the camera forgets it on power loss -- which is why
:class:`iris.camera.Camera` re-applies it on each open instead of once at boot.

This module deliberately does not import OpenCV, and nothing here raises
anything but :class:`EmitterError`.
"""

from __future__ import annotations

import ctypes
import fcntl
import os
import uuid
from dataclasses import dataclass
from typing import Final

_SYSFS_ROOT: str = "/sys/class/video4linux"

#: MS_CAMERA_CONTROL_XU, in the little-endian byte order USB descriptors use.
_MS_XU_GUID: Final[uuid.UUID] = uuid.UUID("0f3f95dc-2632-4c4e-92c9-a04782f43bc8")
_FACE_AUTH_SELECTOR: Final[int] = 0x06

# Flags in a Face Authentication entry.  D1 and D2 are mutually exclusive.
_DISABLED: Final[int] = 1 << 0
_ALTERNATING: Final[int] = 1 << 1  # the light strobes: on for every other frame
_SUBTRACTED: Final[int] = 1 << 2   # the camera subtracts ambient light itself
_ILLUMINATED: Final[int] = _ALTERNATING | _SUBTRACTED

# USB descriptor constants (USB 2.0 table 9-5, UVC 1.5 appendix A).
_DT_INTERFACE: Final[int] = 0x04
_DT_CS_INTERFACE: Final[int] = 0x24
_VC_EXTENSION_UNIT: Final[int] = 0x06
_CLASS_VIDEO: Final[int] = 0x0E
_SUBCLASS_VIDEOCONTROL: Final[int] = 0x01

# UVC request codes (UVC 1.5 appendix A.8).
_SET_CUR: Final[int] = 0x01
_GET_CUR: Final[int] = 0x81
_GET_MAX: Final[int] = 0x83
_GET_LEN: Final[int] = 0x85
_GET_DEF: Final[int] = 0x87

_ENTRY_SIZE: Final[int] = 8
#: Nothing real comes close; bounds the buffer a confused firmware can request.
_MAX_PAYLOAD: Final[int] = 1 + 32 * _ENTRY_SIZE

#: ``(streaming interface number, mode flags)`` pairs.
Entries = tuple[tuple[int, int], ...]


class EmitterError(Exception):
    """The emitter control is missing, malformed or refused a request."""


class _XuControlQuery(ctypes.Structure):
    """``struct uvc_xu_control_query`` from ``linux/uvcvideo.h``."""

    _fields_ = [
        ("unit", ctypes.c_uint8),
        ("selector", ctypes.c_uint8),
        ("query", ctypes.c_uint8),
        ("size", ctypes.c_uint16),
        ("data", ctypes.c_void_p),
    ]


#: ``_IOWR('u', 0x21, struct uvc_xu_control_query)``
_UVCIOC_CTRL_QUERY: Final[int] = (3 << 30) | (ctypes.sizeof(_XuControlQuery) << 16) | (ord("u") << 8) | 0x21


# --------------------------------------------------------------------------
# finding the control
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class ExtensionUnit:
    """One UVC extension unit, as declared in the USB descriptors."""

    unit: int
    guid: uuid.UUID
    controls: int  #: bitmap; bit N set means selector N+1 exists

    @property
    def has_face_auth(self) -> bool:
        return self.guid == _MS_XU_GUID and bool(self.controls >> (_FACE_AUTH_SELECTOR - 1) & 1)


def parse_extension_units(descriptors: bytes, interface: int) -> list[ExtensionUnit]:
    """Extension units of VideoControl *interface* in raw USB *descriptors*.

    Limited to one interface because laptops often put the color and infrared
    cameras in a single USB device, each with its own units and unit numbers.
    """
    units: list[ExtensionUnit] = []
    inside = False
    offset = 0
    while offset + 2 <= len(descriptors):
        length = descriptors[offset]
        item = descriptors[offset:offset + length]
        if length < 2 or len(item) < length:
            break  # corrupt or truncated: nothing after this can be trusted
        offset += length

        if item[1] == _DT_INTERFACE and length >= 9:
            inside = (item[2], item[5], item[6]) == (interface, _CLASS_VIDEO, _SUBCLASS_VIDEOCONTROL)
        elif inside and item[1] == _DT_CS_INTERFACE and length >= 24 and item[2] == _VC_EXTENSION_UNIT:
            # bUnitID(3) guid(4..19) bNumControls bNrInPins baSourceID[n] bControlSize bmControls[]
            size_at = 22 + item[21]
            if size_at >= length:
                continue
            bitmap = item[size_at + 1:size_at + 1 + item[size_at]]
            units.append(ExtensionUnit(
                unit=item[3],
                guid=uuid.UUID(bytes_le=item[4:20]),
                controls=int.from_bytes(bitmap, "little"),
            ))
    return units


def extension_units(path: str) -> list[ExtensionUnit]:
    """Extension units behind ``/dev/videoN``; empty if it is not a USB camera."""
    node = os.path.basename(os.path.realpath(path))
    interface_dir = os.path.realpath(os.path.join(_SYSFS_ROOT, node, "device"))
    try:
        with open(os.path.join(interface_dir, "bInterfaceNumber"), encoding="ascii") as fh:
            interface = int(fh.read().strip(), 16)
        with open(os.path.join(os.path.dirname(interface_dir), "descriptors"), "rb") as fh:
            descriptors = fh.read()
    except (OSError, ValueError):
        return []
    return parse_extension_units(descriptors, interface)


# --------------------------------------------------------------------------
# the control
# --------------------------------------------------------------------------

def decode_entries(payload: bytes) -> Entries:
    """Parse a Face Authentication payload, or raise if it is not one."""
    count = payload[0] if payload else 0
    if count == 0 or 1 + count * _ENTRY_SIZE > len(payload):
        raise EmitterError(f"malformed face authentication payload: {payload.hex(' ') or 'empty'}")
    entries = []
    for start in range(1, 1 + count * _ENTRY_SIZE, _ENTRY_SIZE):
        flags = int.from_bytes(payload[start + 1:start + _ENTRY_SIZE], "little")
        entries.append((payload[start], flags))
    return tuple(entries)


def encode_entries(entries: Entries, size: int) -> bytes:
    """Build a payload of exactly *size* bytes, the length the kernel insists on."""
    payload = bytes([len(entries)]) + b"".join(
        bytes([interface]) + flags.to_bytes(_ENTRY_SIZE - 1, "little") for interface, flags in entries
    )
    if len(payload) > size:
        raise EmitterError(f"{len(entries)} entries do not fit the control's {size} bytes")
    return payload.ljust(size, b"\0")


def _valid_setting(entries: Entries, supported: Entries) -> bool:
    """True if *entries* picks exactly one advertised mode for every interface."""
    allowed = dict(supported)
    return dict(entries).keys() == allowed.keys() and all(
        flags in (_DISABLED, _ALTERNATING, _SUBTRACTED) and flags & (allowed[interface] | _DISABLED)
        for interface, flags in entries
    )


class EmitterControl:
    """The Face Authentication control of one camera.  Opening it only reads.

    Use as a context manager.  Holding it open also keeps the camera from
    suspending, so a setting made here is still in force when capture starts.
    """

    def __init__(self, path: str) -> None:
        unit = next((u.unit for u in extension_units(path) if u.has_face_auth), None)
        if unit is None:
            raise EmitterError(f"{path} has no standard infrared emitter control")
        self.path = path
        self.unit: int = unit
        try:
            self._fd = os.open(path, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError as exc:
            raise EmitterError(f"cannot open {path}: {exc.strerror}") from exc
        try:
            self._size = int.from_bytes(self._query(_GET_LEN, bytes(2)), "little")
            if not 1 + _ENTRY_SIZE <= self._size <= _MAX_PAYLOAD:
                raise EmitterError(f"{path}: implausible emitter control length {self._size}")
            self.supported = self._read(_GET_MAX)
            if not all(flags & _ILLUMINATED for _interface, flags in self.supported):
                raise EmitterError(f"{path}: the emitter control offers no illuminated mode")
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        fd, self._fd = self._fd, -1
        if fd >= 0:
            os.close(fd)

    def __enter__(self) -> "EmitterControl":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # -- requests ----------------------------------------------------------

    def _query(self, request: int, data: bytes) -> bytes:
        buffer = ctypes.create_string_buffer(data, len(data))
        query = _XuControlQuery(
            self.unit, _FACE_AUTH_SELECTOR, request, len(data), ctypes.addressof(buffer)
        )
        try:
            fcntl.ioctl(self._fd, _UVCIOC_CTRL_QUERY, query)
        except OSError as exc:
            raise EmitterError(f"{self.path}: emitter request 0x{request:02x} failed: {exc.strerror}") from exc
        return buffer.raw

    def _read(self, request: int) -> Entries:
        return decode_entries(self._query(request, bytes(self._size)))

    # -- state -------------------------------------------------------------

    @property
    def target(self) -> Entries:
        """The illuminated setting: the one such mode each interface offers."""
        return tuple(
            (interface, _ALTERNATING if flags & _ALTERNATING else _SUBTRACTED)
            for interface, flags in self.supported
        )

    def current(self) -> Entries:
        return self._read(_GET_CUR)

    def default(self) -> Entries:
        return self._read(_GET_DEF)

    def restore_point(self) -> Entries:
        """A setting that is safe to write back later, read before any change.

        Prefers the present setting; some firmware reports it badly, in which
        case the camera's own default will do.  Raising here is what guarantees
        that nothing is changed unless it can be undone.
        """
        for read in (self.current, self.default):
            try:
                entries = read()
            except EmitterError:
                continue
            if _valid_setting(entries, self.supported):
                return entries
        raise EmitterError(f"{self.path}: cannot read the emitter's present setting, so not changing it")

    def is_enabled(self) -> bool:
        return dict(self.current()) == dict(self.target)

    def write(self, entries: Entries) -> None:
        """Set *entries*: advertised modes, or "disabled" to undo one."""
        if not _valid_setting(entries, self.supported):
            raise EmitterError(f"{self.path}: refusing an unadvertised emitter setting {entries}")
        self._query(_SET_CUR, encode_entries(entries, self._size))

    def enable(self) -> bool:
        """Ask for illumination.  Returns ``False`` if it was already on."""
        try:
            if self.is_enabled():
                return False
        except EmitterError:
            pass  # unreadable state: writing the advertised mode is still safe
        self.write(self.target)
        return True


__all__ = [
    "EmitterControl",
    "EmitterError",
    "ExtensionUnit",
    "decode_entries",
    "encode_entries",
    "extension_units",
    "parse_extension_units",
]
