"""iris.emitter and ``iris emitter`` against a simulated UVC camera."""

from __future__ import annotations

import argparse
import copy
import ctypes
import errno
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from iris import camera, config, emitter, hardware
from iris.cli import emitter as cli
from iris.cli.output import CommandError, Console
from iris.emitter import EmitterControl, EmitterError

MS_GUID = bytes.fromhex("dc953f0f32264e4c92c9a04782f43bc8")  # as in linux/usb/uvc.h
OTHER_GUID = bytes(range(16))

OFF, STROBE, SUBTRACT = 1, 2, 4


def interface(number: int, subclass: int = 1) -> bytes:
    return bytes([9, 4, number, 0, 1, 0x0E, subclass, 0, 0])


def unit(number: int, guid: bytes = MS_GUID, controls: bytes = b"\x20\x00", pins: int = 1) -> bytes:
    body = bytes([number]) + guid + bytes([8, pins]) + bytes(pins) + bytes([len(controls)]) + controls + b"\0"
    return bytes([len(body) + 3, 0x24, 6]) + body


def payload(*entries: tuple[int, int], size: int = 9) -> bytes:
    data = bytes([len(entries)])
    for number, flags in entries:
        data += bytes([number, flags]) + bytes(6)
    return data.ljust(size, b"\0")


class FakeFirmware:
    """The extension-unit side of a camera, enforcing the kernel's size check."""

    def __init__(self, maximum: bytes, current: bytes, default: bytes | None = None) -> None:
        self.replies = {0x83: maximum, 0x81: current, 0x87: default if default is not None else current}
        self.size = len(maximum)
        self.writes: list[bytes] = []
        self.fail: set[int] = set()
        self.unit = 4

    def ioctl(self, _fd: int, request: int, query: emitter._XuControlQuery) -> int:
        # _IOWR('u', 0x21, 16 bytes): the value the kernel compiles to on 64-bit.
        assert request == 0xC0107521, hex(request)
        if query.query in self.fail:
            raise OSError(errno.EIO, "Input/output error")
        expected = 2 if query.query == 0x85 else self.size
        if (query.unit, query.selector) != (self.unit, 6):
            raise OSError(errno.ENOENT, "No such file or directory")
        if query.size != expected:
            raise OSError(errno.ENOBUFS, "No buffer space available")
        if query.query == 0x01:
            data = ctypes.string_at(query.data, query.size)
            self.writes.append(data)
            merged = dict(emitter.decode_entries(self.replies[0x81])) if self.replies[0x81][0] else {}
            merged.update(emitter.decode_entries(data))
            self.replies[0x81] = payload(*merged.items(), size=self.size)
            return 0
        data = self.size.to_bytes(2, "little") if query.query == 0x85 else self.replies[query.query]
        ctypes.memmove(query.data, data, len(data))
        return 0

    @property
    def lit(self) -> bool:
        current = self.replies[0x81]
        return any(current[i] not in (0, OFF) for i in range(2, 1 + 8 * current[0], 8))


class EmitterCase(unittest.TestCase):
    """A fake sysfs tree plus a plain file standing in for /dev/videoN."""

    descriptors = interface(0) + unit(9) + interface(1, subclass=2) + interface(2) + unit(4)

    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        usb = root / "usb"
        (usb / "1-5:1.2").mkdir(parents=True)
        (usb / "1-5:1.2" / "bInterfaceNumber").write_text("02\n")
        (usb / "descriptors").write_bytes(self.descriptors)
        (root / "class" / "video2").mkdir(parents=True)
        (root / "class" / "video2" / "device").symlink_to(usb / "1-5:1.2")
        self.usb = usb
        self.path = str(root / "video2")
        Path(self.path).touch()
        self.firmware = FakeFirmware(payload((3, OFF | STROBE)), payload((3, OFF)))
        self.enterContext(mock.patch.object(emitter, "_SYSFS_ROOT", str(root / "class")))
        self.enterContext(mock.patch.object(emitter.fcntl, "ioctl", lambda *a: self.firmware.ioctl(*a)))

    def control(self) -> EmitterControl:
        return self.enterContext(EmitterControl(self.path))


class DescriptorTests(EmitterCase):
    def test_only_the_nodes_own_interface_is_searched(self) -> None:
        self.assertEqual([u.unit for u in emitter.extension_units(self.path)], [4])
        self.assertEqual([u.unit for u in emitter.parse_extension_units(self.descriptors, 0)], [9])

    def test_face_auth_needs_both_the_guid_and_the_control_bit(self) -> None:
        for item, expected in (
            (unit(4), True),
            (unit(4, pins=3), True),
            (unit(4, controls=b"\x20"), True),
            (unit(4, controls=b"\xdf\xff"), False),
            (unit(4, controls=b""), False),
            (unit(4, guid=OTHER_GUID), False),
        ):
            with self.subTest(item=item.hex()):
                (parsed,) = emitter.parse_extension_units(interface(2) + item, 2)
                self.assertIs(parsed.has_face_auth, expected)

    def test_corrupt_descriptors_never_raise(self) -> None:
        good = interface(2) + unit(4)
        for cut in range(len(good)):
            self.assertEqual(emitter.parse_extension_units(good[:cut], 2), [])
        for index in range(len(good)):
            for value in (0, 1, 0xFF):
                emitter.parse_extension_units(good[:index] + bytes([value]) + good[index + 1:], 2)

    def test_non_usb_camera_has_no_units(self) -> None:
        (self.usb / "descriptors").unlink()
        self.assertEqual(emitter.extension_units(self.path), [])
        self.assertEqual(emitter.extension_units("/dev/video77"), [])
        with self.assertRaisesRegex(EmitterError, "no standard infrared emitter"):
            EmitterControl(self.path)


class PayloadTests(unittest.TestCase):
    def test_matches_the_example_in_the_specification(self) -> None:
        # Section 2.2.2.6: two IR interfaces, then SET_CUR of D1 on 0x03.
        maximum = payload((0x03, 0x03), (0x0B, 0x02), size=17)
        self.assertEqual(emitter.decode_entries(maximum), ((3, 3), (11, 2)))
        self.assertEqual(emitter.encode_entries(((3, 2),), 17), b"\x01\x03\x02" + bytes(14))

    def test_malformed_payloads_are_refused(self) -> None:
        for data in (b"", bytes(9), b"\x02" + bytes(8), b"\x01\x03\x02"):
            with self.subTest(data=data.hex()), self.assertRaises(EmitterError):
                emitter.decode_entries(data)
        with self.assertRaises(EmitterError):
            emitter.encode_entries(((3, 2), (11, 2)), 9)


class ControlTests(EmitterCase):
    def test_enable_writes_the_advertised_mode_once(self) -> None:
        control = self.control()
        self.assertEqual(self.firmware.writes, [])  # opening only reads
        self.assertFalse(control.is_enabled())
        self.assertTrue(control.enable())
        self.assertEqual(self.firmware.writes, [payload((3, STROBE))])
        self.assertTrue(control.is_enabled())
        self.assertFalse(control.enable())
        self.assertEqual(len(self.firmware.writes), 1)

    def test_each_interface_gets_its_own_mode(self) -> None:
        self.firmware = FakeFirmware(
            payload((3, OFF | STROBE), (11, SUBTRACT), size=20), payload((3, OFF), (11, SUBTRACT), size=20)
        )
        self.control().enable()
        self.assertEqual(self.firmware.writes, [payload((3, STROBE), (11, SUBTRACT), size=20)])

    def test_unadvertised_settings_are_never_written(self) -> None:
        control = self.control()
        for entries in (((3, SUBTRACT),), ((3, 0),), ((3, 3),), ((3, 8),), ((5, STROBE),), ()):
            with self.subTest(entries=entries), self.assertRaises(EmitterError):
                control.write(entries)
        self.assertEqual(self.firmware.writes, [])

    def test_unusable_controls_are_refused_and_closed(self) -> None:
        before = len(os.listdir("/proc/self/fd"))
        for maximum in (payload((3, OFF)), payload(), bytes(4), bytes(1024)):
            self.firmware = FakeFirmware(maximum, maximum)
            with self.subTest(maximum=maximum[:4]), self.assertRaises(EmitterError):
                EmitterControl(self.path)
        self.assertEqual(len(os.listdir("/proc/self/fd")), before)

    def test_restore_point_falls_back_to_the_default_then_refuses(self) -> None:
        self.firmware = FakeFirmware(payload((3, OFF | STROBE)), payload(), payload((3, OFF)))
        self.assertEqual(self.control().restore_point(), ((3, OFF),))
        self.firmware = FakeFirmware(payload((3, OFF | STROBE)), payload(), payload((3, 0)))
        with self.assertRaisesRegex(EmitterError, "not changing it"):
            self.control().restore_point()

    def test_kernel_errors_become_emitter_errors(self) -> None:
        for request in (0x83, 0x85):
            self.firmware.fail = {request}
            with self.subTest(request=request), self.assertRaises(EmitterError):
                EmitterControl(self.path)


class CameraTests(EmitterCase):
    def setUp(self) -> None:
        super().setUp()
        self.capture = mock.MagicMock()
        self.capture.get.return_value = 0
        self.lit_at_open: list[bool] = []

        def open_capture(*_args: object) -> mock.MagicMock:
            self.lit_at_open.append(self.firmware.lit)
            return self.capture

        self.enterContext(mock.patch.object(camera.cv2, "VideoCapture", open_capture))

    def _open(self, enable: bool) -> None:
        cfg = config.defaults()
        cfg["camera"].update(device=self.path, enable_emitter=enable)
        with camera.Camera.from_config(cfg):
            pass

    def test_light_is_on_before_capture_starts_and_only_when_asked(self) -> None:
        self._open(False)
        self._open(True)
        self.assertEqual(self.lit_at_open, [False, True])

    def test_emitter_failure_does_not_stop_the_camera(self) -> None:
        self.firmware.fail = {0x01}
        with self.assertLogs("iris.camera", "WARNING"):
            self._open(True)
        self.assertEqual(self.lit_at_open, [False])

    def test_control_is_released_when_the_camera_cannot_open(self) -> None:
        self.capture.isOpened.return_value = False
        before = len(os.listdir("/proc/self/fd"))
        with self.assertRaises(camera.CameraOpenError):
            self._open(True)
        self.assertEqual(len(os.listdir("/proc/self/fd")), before)


class CommandTests(EmitterCase):
    def setUp(self) -> None:
        super().setUp()
        self.cfg = config.defaults()
        self.cfg["camera"]["device"] = self.path
        self.saved: list[bool] = []
        self.works = True  # whether the light really follows the control
        self.ambient = False
        self.out, self.err = io.StringIO(), io.StringIO()

        def write_config(cfg: dict, _socket: str) -> tuple[str, None]:
            self.saved.append(cfg["camera"]["enable_emitter"])
            self.cfg = cfg
            return "daemon", None

        def sample(cfg: dict, _device: str, _seconds: float) -> dict:
            self.assertFalse(cfg["camera"]["enable_emitter"])
            lit = self.ambient or (self.works and self.firmware.lit)
            return {"frames": 40, "emitter": "strobing" if lit else "not-firing"}

        for target, name, value in (
            (cli, "console", Console(self.out, self.err)),
            (cli, "require_root", lambda *_a, **_k: None),
            (cli, "load_effective_config", lambda _s: (self.cfg, "test")),
            (cli.config_mod, "load_config", lambda _p: copy.deepcopy(self.cfg)),
            (cli, "_write_config", write_config),
            (hardware, "sample_emitter", sample),
        ):
            self.enterContext(mock.patch.object(target, name, value))

    def run_action(self, action: str) -> int:
        return cli.cmd_emitter(argparse.Namespace(action=action, socket="/nonexistent"))

    def test_setup_keeps_a_light_that_works(self) -> None:
        self.assertEqual(self.run_action("setup"), 0)
        self.assertEqual(self.saved, [True])
        self.assertTrue(self.firmware.lit)

    def test_setup_undoes_a_light_that_does_not(self) -> None:
        self.works = False
        with self.assertRaisesRegex(CommandError, "undone"):
            self.run_action("setup")
        self.assertEqual(self.firmware.writes, [payload((3, STROBE)), payload((3, OFF))])
        self.assertEqual(self.saved, [])

    def test_setup_changes_nothing_when_frames_are_already_lit(self) -> None:
        self.ambient = True
        self.assertEqual(self.run_action("setup"), 0)
        self.assertEqual((self.firmware.writes, self.saved), ([], []))

    def test_interrupting_or_failing_to_save_undoes_the_change(self) -> None:
        for error in (KeyboardInterrupt(), CommandError("disk full")):
            self.firmware = FakeFirmware(payload((3, OFF | STROBE)), payload((3, OFF)))
            with self.subTest(error=error), mock.patch.object(cli, "_write_config", side_effect=error):
                with self.assertRaises(type(error)):
                    self.run_action("setup")
            self.assertFalse(self.firmware.lit)

    def test_setup_writes_nothing_it_could_not_undo(self) -> None:
        self.firmware = FakeFirmware(payload((3, OFF | STROBE)), payload())
        with self.assertRaisesRegex(CommandError, "not changing it"):
            self.run_action("setup")
        self.assertEqual(self.firmware.writes, [])

    def test_off_restores_the_cameras_default(self) -> None:
        self.run_action("setup")
        self.run_action("off")
        self.assertEqual(self.saved, [True, False])
        self.assertFalse(self.firmware.lit)

    def test_off_works_without_a_camera(self) -> None:
        self.cfg["camera"]["enable_emitter"] = True
        with mock.patch.object(cli, "resolve_configured_device", return_value=None):
            self.assertEqual(self.run_action("off"), 0)
        self.assertEqual(self.saved, [False])

    def test_status_only_reads(self) -> None:
        self.assertEqual(self.run_action("status"), 0)
        self.assertIn("emitter is off", self.out.getvalue())
        self.assertIn("emitter setup", self.out.getvalue())
        self.assertEqual(self.firmware.writes, [])

    def test_camera_without_the_control(self) -> None:
        (self.usb / "descriptors").write_bytes(interface(2) + unit(4, guid=OTHER_GUID))
        with self.assertRaisesRegex(CommandError, "no standard infrared emitter") as caught:
            self.run_action("setup")
        self.assertIn("hardware-report", caught.exception.hint)


if __name__ == "__main__":
    unittest.main()
