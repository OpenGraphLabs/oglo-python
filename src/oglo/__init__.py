"""OGLO Python SDK.

A five-finger tactile glove: 80 taxels per hand at 250 Hz, plus a 9-axis IMU.

    import oglo

    with oglo.connect() as g:
        for f in g.tactile():          # nominal 250 packets/s over USB
            f.counts                   # (5, 4, 4) uint16, raw ADC, NOT force
            f.seq, f.t_us, f.host_t, f.dropped

Calibration is an explicit state-changing operation. See `docs/03_calibration.md`
before calling `g.zero(...)`, `g.clean(...)`, or `g.raw()`.

Two hands: `left, right = oglo.connect_pair()`. Use the host receive boundary only to
relate them approximately; never align two gloves on `t_us` or `device_time_us`.
Their device-clock origins and drift are unrelated, and supported firmware provides no
hardware time-synchronisation contract.
"""

from __future__ import annotations

import os
import time
from typing import List, Optional, Tuple

from ._config import Info
from .data import OGLData
from ._device import CalibrationLocked, DeviceError, Glove, SampleBatch
from ._frame import (FINGERS, R_FRAME_FROM_IMU, CleanStreamError, Frame, ImuSample, MagSample, oriented_counts)
from ._status import DeviceStatus, StatusError
from ._record import RecordError, record
from ._replay import Episode, ReplayError, replay
from ._sdk_guard import SDKUpdateError, connection as _connection
from ._sdk_updates import get_update_mode, set_update_mode, update
from ._usb import (DisconnectedError, NoGloveFound, PortBusyError, UsbError,
                   find_port, list_candidates, open_serial)
from ._usb import UsbTransport as _UsbTransport

__version__ = "0.1.0rc8.dev9"

__all__ = [
    "connect",
    "connect_pair",
    "update",
    "get_update_mode",
    "set_update_mode",
    "SDKUpdateError",
    "record",
    "replay",
    "Glove",
    "Frame",
    "ImuSample",
    "MagSample",
    "Info",
    "OGLData",
    "R_FRAME_FROM_IMU",
    "FINGERS",
    "oriented_counts",
    "Episode",
    "DeviceError",
    "CalibrationLocked",
    "SampleBatch",
    "DeviceStatus",
    "StatusError",
    "CleanStreamError",
    "UsbError",
    "PortBusyError",
    "NoGloveFound",
    "DisconnectedError",
    "RecordError",
    "ReplayError",
    "Collection",
    "CameraSelection",
]


def __getattr__(name: str):
    """Keep camera/web extras out of ordinary glove SDK imports."""
    if name in {"Collection", "CameraSelection"}:
        from .collection import CameraSelection, Collection

        return {"Collection": Collection, "CameraSelection": CameraSelection}[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@_connection
def connect(serial: Optional[str] = None, *, transport: str = "usb",
            port: Optional[str] = None, timeout: float = 6.0, firmware_policy=None) -> Glove:
    """Open one glove by its logical CONFIG serial, not its USB chip identity.

    A port path is not stable across reboots and says nothing about which hand it is,
    so `port=` exists only as an escape hatch for a board that does not enumerate the
    way discovery expects.

    `transport="ble"` connects wirelessly. Each tactile sample carries one IMU slot
    and an optional magnetometer slot, so these streams share a packet cadence and
    may repeat sensor measurements. Actual throughput depends on the host and link;
    use USB when rate or timing matters. `transport="auto"` tries USB and falls back
    to BLE only when no matching USB glove is found.
    """
    from ._firmware_package import resolve_policy, FirmwareError
    # A policy the caller did not ask for must not turn a working call into an
    # error. Firmware preparation needs USB, so a BLE connect simply skips it
    # when the policy came from the installed default; only a policy that was
    # asked for, by argument or by OGLO_FIRMWARE_POLICY, refuses the transport.
    requested = firmware_policy is not None or bool(os.environ.get("OGLO_FIRMWARE_POLICY"))
    policy = resolve_policy(firmware_policy)
    if policy is not None and not requested and transport not in ("usb", "auto"):
        policy = None
    if policy is not None:
        if transport not in ("usb", "auto"):
            raise FirmwareError("managed firmware preparation requires USB")
        from .firmware import connect_prepared
        return connect_prepared(policy, serials=(serial,) if serial else None,
                                port=port, count=1, timeout=timeout)[0]
    if transport == "ble":
        from ._ble import connect_ble

        return connect_ble(serial, address=port, scan_timeout=timeout)
    if transport == "auto":
        try:
            return connect(serial, transport="usb", port=port, timeout=timeout, firmware_policy=False)
        except NoGloveFound:
            # Only this one. A busy port, a board that will not answer, a truncated
            # config: all mean the glove is there and something specific is wrong,
            # and silently going wireless would both hide that and return a link
            # with a different IMU rate.
            from ._ble import connect_ble

            return connect_ble(serial, scan_timeout=timeout)
    if transport != "usb":
        raise ValueError(f"transport must be 'usb', 'ble' or 'auto', not {transport!r}")
    if port is not None:
        glove = _connect_usb_port(port, timeout=timeout)
        if serial is not None and glove.info.serial.casefold() != serial.casefold():
            actual = glove.info.serial
            glove.close()
            raise UsbError(
                f"{port} reports logical serial {actual!r}, not requested {serial!r}"
            )
        return glove

    if serial is None:
        return _connect_usb_port(find_port().device, timeout=timeout)

    # USB descriptor serials are chip identities (for example 68EE8F...), while the
    # public serial is the logical OGLO-L/R-... stored in CONFIG. Discovery cannot
    # know the latter without a quiet handshake, so inspect candidates and verify the
    # identity after opening. Returning a different glove is never an acceptable
    # fallback for a selector.
    candidates = list_candidates()
    if not candidates:
        raise NoGloveFound(f"no USB glove is attached while looking for {serial!r}")
    deadline = time.monotonic() + timeout
    matches: List[Glove] = []
    seen: List[str] = []
    failures: List[str] = []
    try:
        for candidate in candidates:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                failures.append("search timeout")
                break
            try:
                glove = _connect_usb_port(candidate.device, timeout=remaining)
            except Exception as exc:
                failures.append(f"{candidate.device}: {type(exc).__name__}: {exc}")
                continue
            seen.append(glove.info.serial)
            if glove.info.serial.casefold() == serial.casefold():
                matches.append(glove)
            else:
                glove.close()
    except BaseException:
        for glove in matches:
            glove.close()
        raise
    if len(matches) == 1:
        return matches[0]
    for glove in matches:
        glove.close()
    if len(matches) > 1:
        raise UsbError(f"multiple attached gloves report the duplicate logical serial {serial!r}")
    if failures:
        raise UsbError(
            f"could not safely resolve logical serial {serial!r}; "
            f"healthy devices reported {seen}, failures: {failures}"
        )
    raise NoGloveFound(f"no attached glove reports logical serial {serial!r}; saw {seen}")


def _connect_usb_port(device: str, *, timeout: float, _lease=None) -> Glove:
    port = open_serial(device) if _lease is None else open_serial(device, _lease=_lease)
    t = _UsbTransport(port)
    try:
        info, caps = t.read_config(timeout=timeout)
        return Glove(t, info, caps)
    except BaseException:
        t.close()
        raise


@_connection
def connect_pair(*, timeout: float = 10.0, serials=None, firmware_policy=None) -> Tuple[Glove, Glove]:
    """Open both hands and return them as `(left, right)`.

    Which glove is which comes from the side stored on the device, never from the
    order the ports enumerated, so swapping cables cannot mislabel a hand. The two
    devices must report opposite sides and distinct logical serials.
    """
    from ._firmware_package import resolve_policy, FirmwareError
    policy = resolve_policy(firmware_policy)
    if policy is not None:
        from .firmware import connect_prepared
        return connect_prepared(policy, serials=serials, count=2, timeout=timeout)
    if serials is not None:
        raise FirmwareError("explicit pair serial selection requires a firmware policy; otherwise use connect(serial=...)")
    cands = list_candidates()
    if len(cands) < 2:
        raise UsbError(
            f"connect_pair needs two gloves; found {len(cands)}: "
            + ", ".join(f"{c.serial_number}@{c.device}" for c in cands)
        )
    if len(cands) > 2:
        raise UsbError(
            "more than two gloves are attached; open them individually with connect(serial=...)"
        )

    gloves = []
    deadline = time.monotonic() + timeout
    try:
        for c in cands:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise UsbError(f"connect_pair timed out after {timeout:.1f}s")
            gloves.append(connect(port=c.device, timeout=remaining, firmware_policy=False))
        by_side = {g.info.side: g for g in gloves}
        if set(by_side) != {"left", "right"}:
            sides = [g.info.serial + "=" + g.info.side for g in gloves]
            raise UsbError(
                "both gloves report the same side, so a pair cannot be formed: "
                f"{sides}. Fix it on the device with SET SIDE."
            )
        if len({g.info.serial.casefold() for g in gloves}) != 2:
            raise UsbError("the two devices report the same logical serial; fix SET SERIAL first")
        return by_side["left"], by_side["right"]
    except BaseException:
        for g in gloves:
            g.close()
        raise
