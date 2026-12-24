"""``iris emitter``: switch on an infrared light that stays dark."""

from __future__ import annotations

import argparse
from typing import Any

from iris import config as config_mod
from iris.emitter import EmitterControl, EmitterError

from iris.cli.common import require_root
from iris.cli.config_cmd import _write_config
from iris.cli.constants import EXIT_OK, PROG
from iris.cli.output import CommandError, console
from iris.cli.settings import load_effective_config, resolve_configured_device

_SAMPLE_SECONDS = 3.0

_REPORT_HINT = (
    f"run  {PROG} hardware-report  and open a hardware issue; a tool that tries "
    "vendor-specific controls, such as linux-enable-ir-emitter, may help meanwhile"
)


def cmd_emitter(args: argparse.Namespace) -> int:
    if args.action != "status":
        require_root(
            f"emitter {args.action}", subject="the camera configuration"
        )
    cfg, _source = load_effective_config(args.socket)
    device = resolve_configured_device(cfg["camera"]["device"])
    if args.action == "off":  # must work even with the camera gone
        return _off(args.socket, device)
    if device is None:
        raise CommandError(
            "no infrared camera was found", hint=f"run  {PROG} cameras  to see this machine's devices"
        )
    return _setup(args.socket, cfg, device) if args.action == "setup" else _status(cfg, device)


def _open_control(device: str) -> EmitterControl:
    try:
        return EmitterControl(device)
    except EmitterError as exc:
        raise CommandError(str(exc), hint=_REPORT_HINT) from exc


def _status(cfg: dict[str, Any], device: str) -> int:
    with _open_control(device) as control:
        try:
            state = "on" if control.is_enabled() else "off"
        except EmitterError as exc:
            state = f"unknown ({exc})"
    wanted = bool(cfg["camera"]["enable_emitter"])
    console.print(f"{console.bold(device)}: infrared emitter is {state}")
    console.print(f"Iris {'switches it on' if wanted else 'leaves it alone'} when the camera opens")
    if state == "off" and not wanted:
        console.note(f"if frames are dark, turn it on with:  sudo {PROG} emitter setup")
    return EXIT_OK


def _sample(cfg: dict[str, Any], device: str) -> str:
    """Watch the camera briefly, as it is, and classify what the light does."""
    from iris import hardware  # imports OpenCV

    # The setting is under test, so the capture must not apply it by itself.
    neutral = {**cfg, "camera": {**cfg["camera"], "enable_emitter": False}}
    sample = hardware.sample_emitter(neutral, device, _SAMPLE_SECONDS)
    if sample.get("error"):
        raise CommandError(
            f"cannot read from {device}: {sample['error']}",
            hint="close anything else using the camera and try again",
        )
    if not sample["frames"]:
        raise CommandError(f"{device} opened but sent no frames", hint=_REPORT_HINT)
    return str(sample["emitter"])


def _setup(socket_path: str, cfg: dict[str, Any], device: str) -> int:
    with _open_control(device) as control:
        console.print("Sit in front of the camera, out of direct sunlight.")
        console.note(f"watching {device} for {_SAMPLE_SECONDS:g}s…")
        if _sample(cfg, device) != "not-firing":
            console.print("The camera already sees light, so nothing was changed.")
            console.note("if that is only daylight, try again somewhere darker")
            return EXIT_OK

        try:
            original = control.restore_point()
        except EmitterError as exc:
            raise CommandError(str(exc), hint=_REPORT_HINT) from exc

        kept = False
        try:
            try:
                control.write(control.target)
            except EmitterError as exc:
                raise CommandError(str(exc), hint=_REPORT_HINT) from exc
            console.note(f"asked for infrared light; watching for {_SAMPLE_SECONDS:g}s more…")
            if _sample(cfg, device) == "not-firing":
                raise CommandError(
                    "the camera accepted the request but its picture stayed dark, "
                    "so the change was undone",
                    hint=_REPORT_HINT,
                )
            _save(socket_path, True)
            kept = True
        finally:
            if not kept:
                _restore(control, original)

    console.print(f"{console.green('The infrared light works.')} Iris will switch it on whenever it uses the camera.")
    console.note(f"undo with:  sudo {PROG} emitter off")
    return EXIT_OK


def _restore(control: EmitterControl, entries: Any) -> None:
    try:
        control.write(entries)
    except EmitterError as exc:
        console.warn(f"could not undo the change ({exc}); shutting down and unplugging power resets the camera")


def _off(socket_path: str, device: str | None) -> int:
    _save(socket_path, False)
    if device is not None:
        try:
            with EmitterControl(device) as control:
                control.write(control.default())
        except EmitterError as exc:
            console.note(f"the camera itself was not reset: {exc}")
    console.print("Iris no longer switches the infrared light on.")
    return EXIT_OK


def _save(socket_path: str, enabled: bool) -> None:
    cfg = config_mod.load_config(config_mod.CONFIG_PATH)
    if cfg["camera"]["enable_emitter"] == enabled:
        return
    cfg["camera"]["enable_emitter"] = enabled
    writer, _effective = _write_config(cfg, socket_path)
    if writer != "daemon":
        console.note("irisd is not running; it will pick this up when it starts")
