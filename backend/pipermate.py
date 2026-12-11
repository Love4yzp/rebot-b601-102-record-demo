#!/usr/bin/env python3
"""Master arm (reBot Arm 102 / PiPER Mate) FashionStar UART reader & safety limits.

Responsibilities:
- Define the single source of truth for B601-DM 7-axis soft limits (deg & rad).
- Safely initialize and read the 7 FashionStar servos (IDs 0..6) with per-servo
  multi-turn reset (avoiding broadcast 0xFF), cache invalidation before each read
  (so 12V power loss is detected immediately), and multi-turn angle unwrapping.
- Provide a read-only probe (`probe_master_port`) to disambiguate multiple CH340
  USB-serial adapters without unlocking or commanding any servo.
"""
from __future__ import annotations

import logging
import math
import time
from typing import Optional

import serial
from fashionstar_uart_sdk.uart_pocket_handler import PortHandler as StaraiPortHandler

log = logging.getLogger(__name__)

# B601-DM follower joint limits in degrees (aligned with SeeedB601DMFollowerConfig)
JOINT_ANGLE_LIMITS: dict[str, tuple[float, float]] = {
    "joint1": (-145.0, 145.0),
    "joint2": (-170.0, 0.0),
    "joint3": (-200.0, 0.0),
    "joint4": (-80.0, 90.0),
    "joint5": (-90.0, 90.0),
    "joint6": (-90.0, 90.0),
    "gripper": (-270.0, 0.0),
}

# Precomputed radians limits used by Controller safety clamp across ALL modes
JOINT_RAD_LIMITS: dict[str, tuple[float, float]] = {
    k: (math.radians(lo), math.radians(hi))
    for k, (lo, hi) in JOINT_ANGLE_LIMITS.items()
}

# Gripper amplification ratio from leader servo to follower DM4310 gripper
GRIPPER_RATIO = 6.0

# Leader raw servo ranges (before direction flip) for multi-turn unwrapping.
# Small 1° margin on 0-bounded joints avoids false unwrap on zero-point jitter.
LEADER_RAW_RANGES: dict[int, tuple[float, float]] = {
    0: (-145.0, 145.0),
    1: (-1.0, 170.0),
    2: (-200.0, 1.0),
    3: (-80.0, 90.0),
    4: (-90.0, 90.0),
    5: (-90.0, 90.0),
    6: (0.0, 45.0),
}


def unwrap_angle_deg(value: float, min_deg: float, max_deg: float) -> float:
    """Unwrap multi-turn servo angle into the ±180° window centered on [min, max]."""
    center = 0.5 * (min_deg + max_deg)
    low = center - 180.0
    high = center + 180.0
    if low <= value <= high:
        return value
    return value - round((value - center) / 360.0) * 360.0


def clamp_joint_states_rad(js: dict[str, float]) -> dict[str, float]:
    """Clamp finite follower joint-state values (radians) into hard software limits.

    Non-finite values are NOT silently dropped to 0.0; callers checking completeness
    will see missing keys and trigger safety fault handling.
    """
    out: dict[str, float] = {}
    for k, v in js.items():
        if not isinstance(v, (int, float)) or not math.isfinite(v):
            continue
        lim = JOINT_RAD_LIMITS.get(k)
        if lim is not None:
            lo, hi = lim
            out[k] = max(lo, min(hi, float(v)))
        else:
            out[k] = float(v)
    return out


def _clear_monitor_cache(handler: StaraiPortHandler, servo_ids: list[int]) -> None:
    """Reset SDK cached angle_monitor before polling so power-loss / unplug
    never returns stale positions indefinitely.
    """
    servos = getattr(handler, "servos", None)
    if not isinstance(servos, dict):
        return
    for sid in servo_ids:
        servo_info = servos.get(sid)
        if servo_info is not None and hasattr(servo_info, "angle_monitor"):
            servo_info.angle_monitor = None


def probe_master_port(
    port: str,
    baud: int = 115200,
    servo_id: int = 0,
) -> bool:
    """Read-only handshake to verify whether a CH340 port is the reBot Arm 102 leader.

    Queries a single servo monitor frame without unlocking torque or resetting
    multi-turn counters. Returns True only if a fresh finite numeric angle is returned.
    """
    handler: Optional[StaraiPortHandler] = None
    try:
        handler = StaraiPortHandler(port, baud)
        # Avoid toggling DTR/RTS on unrelated CH340 boards where pyserial exposes them.
        uart = getattr(handler, "uart", None)
        if uart is not None:
            try:
                uart.dtr = False
                uart.rts = False
            except Exception:  # noqa: BLE001
                pass
        handler.openPort()
        _clear_monitor_cache(handler, [servo_id])
        monitor = handler.sync_read["Monitor"]({"probe": servo_id})
        item = monitor.get("probe") if isinstance(monitor, dict) else None
        pos = getattr(item, "current_position", None) if item is not None else None
        if isinstance(pos, (int, float)) and math.isfinite(pos):
            log.info("Master probe succeeded on %s (servo %d = %.2f deg)", port, servo_id, pos)
            return True
        log.debug("Master probe on %s returned no valid position: %r", port, item)
        return False
    except Exception as e:  # noqa: BLE001
        log.debug("Master probe failed on %s: %s", port, e)
        return False
    finally:
        if handler is not None:
            try:
                handler.closePort()
            except Exception:  # noqa: BLE001
                pass


class PiPER_MateAgilex:
    """FashionStar UART reader for the reBot Arm 102 / PiPER Mate leader arm."""

    def __init__(
        self,
        fashionstar_port: str = "/dev/ttyUSB0",
        piper_can_name: str = "can0",  # kept for signature backwards compatibility
        gripper_exist: bool = True,
        fashionstar_baud: int = 115200,
    ):
        self.port = fashionstar_port
        self.gripper_exist = gripper_exist
        self.fashionstar_handler = StaraiPortHandler(fashionstar_port, fashionstar_baud)
        self.fashionstar_handler.openPort()

        self.servo_ids = [0, 1, 2, 3, 4, 5]
        if gripper_exist:
            self.servo_ids.append(6)

        self.joint_names = ["joint1", "joint2", "joint3", "joint4", "joint5", "joint6"]
        if gripper_exist:
            self.joint_names.append("gripper")

        # Unlock each servo and reset multi-turn counter individually (never 0xFF broadcast).
        for servo_id in self.servo_ids:
            self.fashionstar_handler.write["Stop_On_Control_Mode"](servo_id, "unlocked", 900)
            time.sleep(0.005)
        for servo_id in self.servo_ids:
            try:
                self.fashionstar_handler.reset_multi_turn_angle(servo_id)
                time.sleep(0.005)
            except Exception as e:  # noqa: BLE001
                log.debug("reset_multi_turn_angle(id=%d) warning: %s", servo_id, e)

        # Verify all servos actually answer at least once during setup.
        initial = self.get_fashionstar_joint_states()
        if len(initial) < len(self.joint_names):
            self.close()
            raise serial.SerialException(
                f"Master arm on {fashionstar_port} did not respond on all servos"
            )

        log.info("Master arm initialized on %s (servos=%s)", fashionstar_port, self.servo_ids)

    @staticmethod
    def degrees_to_radians(degrees: float) -> float:
        return degrees * (math.pi / 180.0)

    @staticmethod
    def radians_to_degrees(radians: float) -> float:
        return radians * (180.0 / math.pi)

    def servoangle2jointstate(self, servo_id: int, servo_angle: float) -> float:
        """Convert raw leader servo degrees into clamped follower radians."""
        raw_lo, raw_hi = LEADER_RAW_RANGES.get(servo_id, (-180.0, 180.0))
        servo_angle = unwrap_angle_deg(float(servo_angle), raw_lo, raw_hi)

        if servo_id in range(6):
            if servo_id in (0, 1, 5):  # joint1, joint2, joint6 reversed
                servo_angle = -servo_angle
            joint_name = f"joint{servo_id + 1}"
            lo, hi = JOINT_ANGLE_LIMITS.get(joint_name, (-180.0, 180.0))
            limited = max(lo, min(servo_angle, hi))
            return self.degrees_to_radians(limited)

        if servo_id == 6:
            servo_angle = -servo_angle * GRIPPER_RATIO
            if servo_angle > -14.0:
                servo_angle = 0.0
            lo, hi = JOINT_ANGLE_LIMITS["gripper"]
            limited = max(lo, min(servo_angle, hi))
            return self.degrees_to_radians(limited)

        return 0.0

    def get_fashionstar_joint_states(self) -> dict[str, float]:
        """Read all leader servos and return follower-space radians.

        Invalidates cached angles before polling so 12V power loss or a loose
        servo bus cable raises SerialException instead of repeating stale values.
        """
        servos_id = dict(zip(self.joint_names, self.servo_ids))
        _clear_monitor_cache(self.fashionstar_handler, self.servo_ids)
        try:
            monitor_data = self.fashionstar_handler.sync_read["Monitor"](servos_id)
        except (serial.SerialException, OSError):
            raise
        except Exception as e:  # noqa: BLE001
            raise serial.SerialException(f"Master sync_read failed: {e}") from e

        if not isinstance(monitor_data, dict):
            raise serial.SerialException("Master sync_read returned invalid response")

        joint_states: dict[str, float] = {}
        for joint_name in self.joint_names:
            servo_id = servos_id[joint_name]
            item = monitor_data.get(joint_name)
            pos = getattr(item, "current_position", None) if item is not None else None
            if not isinstance(pos, (int, float)) or not math.isfinite(pos):
                raise serial.SerialException(
                    f"Servo {joint_name} (id={servo_id}) did not respond"
                )
            joint_states[joint_name] = self.servoangle2jointstate(servo_id, pos)
        return joint_states

    def disable_torque(self) -> None:
        try:
            for servo_id in self.servo_ids:
                self.fashionstar_handler.write["Stop_On_Control_Mode"](servo_id, "unlocked", 900)
        except Exception as e:  # noqa: BLE001
            log.debug("Master disable_torque warning: %s", e)

    def close(self) -> None:
        self.disable_torque()
        try:
            self.fashionstar_handler.closePort()
            log.info("Master arm closed (%s)", self.port)
        except Exception as e:  # noqa: BLE001
            log.warning("Master close failed (%s): %s", self.port, e)
