#!/usr/bin/env python3
"""Import LeRobot demo-switcher recordings into rebot-record's ActionLibrary.

LeRobot recordings store raw leader joint angles in degrees:
  shoulder_pan.pos, shoulder_lift.pos, elbow_flex.pos,
  wrist_flex.pos, wrist_yaw.pos, wrist_roll.pos, gripper.pos

This script unwraps multi-turn servo offsets, validates completeness & finiteness,
applies the exact SeeedB601DMFollower direction/scale/limit mapping, and converts
each frame to follower radians expected by rebot-record.

Usage:
  uv run python scripts/import_lerobot_recordings.py <src_file_or_dir> [--dest ./recordings] [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.pipermate import JOINT_ANGLE_LIMITS, LEADER_RAW_RANGES, unwrap_angle_deg
from backend.storage import ActionLibrary

# Exact mapping verified against lerobot_robot_seeed_b601/config_seeed_b601_dm_follower.py
LEROBOT_TO_REBOT: list[tuple[int, str, str, float]] = [
    (0, "shoulder_pan.pos", "joint1", -1.0),
    (1, "shoulder_lift.pos", "joint2", -1.0),
    (2, "elbow_flex.pos", "joint3", 1.0),
    (3, "wrist_flex.pos", "joint4", 1.0),
    (4, "wrist_yaw.pos", "joint5", 1.0),
    (5, "wrist_roll.pos", "joint6", -1.0),
    (6, "gripper.pos", "gripper", -6.0),
]


def convert_frame_action(action: dict[str, float]) -> dict[str, float]:
    """Convert one LeRobot raw leader-deg action dict to follower-rad joint_states.

    Raises ValueError if any required joint is missing or non-finite (NaN/Inf).
    """
    out: dict[str, float] = {}
    for servo_id, src_key, dst_key, direction in LEROBOT_TO_REBOT:
        if src_key not in action:
            raise ValueError(f"Missing joint key {src_key!r} in frame action")
        raw_val = action[src_key]
        if not isinstance(raw_val, (int, float)) or not math.isfinite(raw_val):
            raise ValueError(f"Non-finite value for {src_key!r}: {raw_val!r}")
        raw_lo, raw_hi = LEADER_RAW_RANGES[servo_id]
        raw_deg = unwrap_angle_deg(float(raw_val), raw_lo, raw_hi)
        deg = raw_deg * direction
        lo, hi = JOINT_ANGLE_LIMITS[dst_key]
        clamped_deg = max(lo, min(hi, deg))
        out[dst_key] = round(math.radians(clamped_deg), 6)
    return out


def convert_lerobot_file(path: Path, end_hold_s: float = 0.15) -> tuple[str, list[dict], dict]:
    """Convert a single demo-switcher JSON file and return (name, frames, stats)."""
    data = json.loads(path.read_text(encoding="utf-8"))
    raw_frames = data.get("frames", [])
    valid_items = [item for item in raw_frames if isinstance(item, dict) and isinstance(item.get("action"), dict)]
    if not valid_items:
        raise ValueError(f"{path.name}: no valid action frames found")

    name = str(data.get("name") or path.stem).strip() or path.stem
    t0 = float(valid_items[0].get("t", 0.0))
    if not math.isfinite(t0):
        raise ValueError(f"{path.name}: invalid initial timestamp")

    frames: list[dict] = []
    max_step_rad = 0.0
    max_vel_rad_s = 0.0
    prev_js: dict[str, float] | None = None
    prev_t: float = -1.0

    for idx, item in enumerate(valid_items):
        raw_t = float(item.get("t", 0.0))
        if not math.isfinite(raw_t):
            raise ValueError(f"{path.name}: non-finite timestamp at frame {idx}")
        t = raw_t - t0
        if t < prev_t:
            raise ValueError(f"{path.name}: non-monotonic timestamp at frame {idx} ({t:.4f} < {prev_t:.4f})")
        js = convert_frame_action(item["action"])
        if prev_js is not None:
            dt = max(1e-3, t - prev_t)
            for k in ("joint1", "joint2", "joint3", "joint4", "joint5", "joint6"):
                step = abs(js[k] - prev_js[k])
                if step > max_step_rad:
                    max_step_rad = step
                vel = step / dt
                if vel > max_vel_rad_s:
                    max_vel_rad_s = vel
        frames.append({"t": round(max(0.0, t), 4), "joint_states": js})
        prev_js = js
        prev_t = t

    if end_hold_s > 0:
        last = frames[-1]
        frames.append({
            "t": round(last["t"] + end_hold_s, 4),
            "joint_states": dict(last["joint_states"]),
        })

    stats = {
        "frame_count": len(frames),
        "duration_s": frames[-1]["t"],
        "max_step_rad": max_step_rad,
        "max_vel_rad_s": max_vel_rad_s,
    }
    return name, frames, stats


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="LeRobot recording JSON file or directory")
    parser.add_argument("--dest", type=Path, default=REPO_ROOT / "recordings", help="Destination recordings root")
    parser.add_argument("--default-mode", choices=("once", "loop"), default="loop", help="Default play mode")
    parser.add_argument("--dry-run", action="store_true", help="Convert and report stats without writing")
    args = parser.parse_args()

    sources = sorted(args.source.glob("*.json")) if args.source.is_dir() else [args.source]
    if not sources:
        print(f"No JSON files found in {args.source}", file=sys.stderr)
        return 1

    library = None if args.dry_run else ActionLibrary(args.dest)
    existing_names = {a.name for a in library.list()} if library else set()
    failures = 0

    for src in sources:
        try:
            name, frames, stats = convert_lerobot_file(src)
        except Exception as e:  # noqa: BLE001
            failures += 1
            print(f"[ERROR]   {src.name}: {e}", file=sys.stderr)
            continue

        tag = "[DRY-RUN]" if args.dry_run else "[IMPORT]"
        if not args.dry_run and name in existing_names:
            print(f"[SKIP]    {src.name} -> '{name}' already exists in {args.dest}")
            continue
        if library is not None:
            created = library.create(frames=frames, name=name, default_play_mode=args.default_mode)
            existing_names.add(name)
            suffix = f"id={created.id}"
        else:
            suffix = "ok"
        print(
            f"{tag:9s} {src.name} -> '{name}' | {stats['frame_count']} frames, "
            f"{stats['duration_s']:.1f}s, max_step={stats['max_step_rad']:.3f} rad, "
            f"max_vel={stats['max_vel_rad_s']:.2f} rad/s | {suffix}"
        )

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
