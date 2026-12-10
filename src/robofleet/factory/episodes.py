"""Robot data collection: recorded episodes for the Data Collection dashboard.

Every robot task becomes an episode: what the robot did, with every stream on one clock
(joint states, gripper, wrist force/torque, fingertip tactile pads, base motion, microphone).
Robots without their own recorder (built-in simulated robots, or agents that do not upload
data) get a simulated recording: a pick-and-place trajectory solved with inverse kinematics
for an SO-101 style 5-DOF arm, so the 3D robot model in the viewer really reaches the part.

Episode index:  <data-dir>/episodes.json   (metadata only; streams are rebuilt from the seed)
Recorded data:  <data-dir>/episodes/<id>.json  (same layout as ``Episode.streams``; optional)
"""

from __future__ import annotations

import array
import io
import json
import math
import random
import threading
import time
import wave
from pathlib import Path

RATE_HZ = 30
AUDIO_HZ = 16000
MAX_EPISODES = 500

# SO-101 style arm, metres (the viewer draws the same lengths)
H0, L1, L2, L3 = 0.12, 0.12, 0.13, 0.10
JOINTS = [
    {"name": "shoulder_pan", "unit": "deg", "min": -110, "max": 110},
    {"name": "shoulder_lift", "unit": "deg", "min": -100, "max": 100},
    {"name": "elbow_flex", "unit": "deg", "min": -10, "max": 160},
    {"name": "wrist_flex", "unit": "deg", "min": -10, "max": 180},
    {"name": "wrist_roll", "unit": "deg", "min": -160, "max": 160},
    {"name": "gripper", "unit": "%", "min": 0, "max": 100},
]
TAXELS = 4  # each fingertip pad is TAXELS x TAXELS

MOBILE_KINDS = {"mobile_manipulator", "amr", "humanoid"}


def _ik(pan_deg: float, r: float, h: float, roll_deg: float = 0.0) -> list[float]:
    """Joint angles (deg) that put the fingertips at radius r, height h with the gripper pointing down."""
    dx, dy = r, h + L3 - H0
    d = min(math.hypot(dx, dy), L1 + L2 - 1e-4)
    c2 = (d * d - L1 * L1 - L2 * L2) / (2 * L1 * L2)
    t2 = math.acos(max(-1.0, min(1.0, c2)))
    t1 = math.atan2(dx, dy) - math.atan2(L2 * math.sin(t2), L1 + L2 * math.cos(t2))
    t3 = math.pi - t1 - t2
    return [pan_deg, math.degrees(t1), math.degrees(t2), math.degrees(t3), roll_deg]


def _smooth(u: float) -> float:
    u = max(0.0, min(1.0, u))
    return u * u * u * (u * (6 * u - 15) + 10)


def _r(x: float, n: int = 3) -> float:
    return round(x, n)


def skill_for(task: dict | None, robot: dict) -> dict:
    """What the episode was recorded for: the use case, the skill and the steps given to the robot."""
    frm = (task or {}).get("from_zone") or "the pick station"
    to = (task or {}).get("to_zone") or "the place station"
    part = (task or {}).get("instruction") or "Pick up the part and place it"
    steps = [f"Go to {frm}" if robot.get("kind") in MOBILE_KINDS else f"Face the part at {frm}",
             "Open the gripper and move above the part", "Lower until both fingertips touch the part",
             "Close the gripper until the fingertip pressure is even", "Lift the part 8 cm clear of the table",
             f"Carry it to {to}" if robot.get("kind") in MOBILE_KINDS else f"Swing over to {to}",
             "Lower it onto the target spot and open the gripper", "Retreat and return to the home pose"]
    return {"name": "Pick and place part", "category": "Material handling",
            "group": {"key": "factory_logistics", "title": "Factory logistics"},
            "summary": part, "instructions": "\n".join(f"{i + 1}. {s}" for i, s in enumerate(steps))}


def build_streams(seed: int, duration_s: float, mobile: bool) -> dict:
    """A deterministic pick-and-place recording: identical every time for the same seed."""
    rng = random.Random(seed)
    duration_s = max(8.0, min(90.0, duration_s))
    n = int(duration_s * RATE_HZ)
    pick_pan, place_pan = rng.uniform(-55, -20), rng.uniform(20, 60)
    if mobile:
        pick_pan, place_pan = rng.uniform(-15, 15), rng.uniform(-15, 15)
    pick_r, place_r = rng.uniform(0.16, 0.21), rng.uniform(0.15, 0.21)
    part_h = rng.uniform(0.025, 0.045)       # height of the grasp point on the part
    roll_pick, roll_place = rng.uniform(-25, 25), rng.uniform(-25, 25)
    mass = rng.uniform(0.08, 0.35)           # kg
    drive = rng.uniform(1.2, 3.0) if mobile else 0.0
    home = [0.0, -10.0, 95.0, 80.0, 0.0]

    above_pick = _ik(pick_pan, pick_r, part_h + 0.08, roll_pick)
    at_pick = _ik(pick_pan, pick_r, part_h, roll_pick)
    above_place = _ik(place_pan, place_r, part_h + 0.08, roll_place)
    at_place = _ik(place_pan, place_r, part_h, roll_place)
    lift_pick = _ik(pick_pan, pick_r, part_h + 0.09, roll_pick)
    # (time fraction, joints, gripper open %, base x, event)
    keys = [(0.00, home, 20, 0.0, "start"), (0.12, above_pick, 85, 0.0, "approach"), (0.24, at_pick, 85, 0.0, "touch"),
            (0.32, at_pick, 22, 0.0, "grasp"), (0.42, lift_pick, 22, 0.0, "lift"),
            (0.66, above_place, 22, drive, "carry"), (0.76, at_place, 22, drive, "place"),
            (0.84, at_place, 85, drive, "release"), (0.92, above_place, 85, drive, "retreat"),
            (1.00, home, 20, drive, "home")]
    if mobile:  # tuck the part while driving
        tuck = _ik(0.0, 0.13, part_h + 0.12, 0.0)
        keys[5:5] = [(0.50, tuck, 22, drive * 0.1, "drive"), (0.58, tuck, 22, drive * 0.9, "arrive")]

    events, times = [], []
    q, qd, effort, grip, ft, tactile, base = [], [], [], [], [], [], []
    holding_from, holding_to = keys[3][0], keys[7 + (2 if mobile else 0)][0]
    for name_i in range(len(keys)):
        events.append({"t_ms": int(keys[name_i][0] * duration_s * 1000), "event": keys[name_i][4]})
    noise = [rng.uniform(0, 6.28) for _ in range(12)]
    prev = None
    for i in range(n):
        u = i / (n - 1)
        t = u * duration_s
        k = max(j for j in range(len(keys)) if keys[j][0] <= u) if u < 1 else len(keys) - 2
        a, b = keys[k], keys[min(k + 1, len(keys) - 1)]
        s = _smooth((u - a[0]) / max(1e-6, b[0] - a[0]))
        joints = [a[1][j] + (b[1][j] - a[1][j]) * s + 0.35 * math.sin(2.1 * t + noise[j]) for j in range(5)]
        g = a[2] + (b[2] - a[2]) * s
        bx = a[3] + (b[3] - a[3]) * s
        holding = holding_from + 0.01 < u < holding_to + 0.01
        if holding:
            g = max(g, 18 + 4 * math.sin(t * 3 + noise[6]))  # the part stops the fingers closing
        pos = joints + [g]
        vel = [0.0] * 6 if prev is None else [(pos[j] - prev[j]) * RATE_HZ for j in range(6)]
        prev = pos
        load = mass * 9.81 if holding else 0.0
        reach = math.sin(math.radians(joints[1])) * L1 + math.sin(math.radians(joints[1] + joints[2])) * L2
        tau = [0.08 * math.sin(math.radians(joints[0] - pick_pan)) * load,
               (0.9 + load) * 0.22 * reach * 4 + 0.03 * vel[1] / 60,
               (0.5 + load) * 0.12 * math.sin(math.radians(joints[1] + joints[2])) + 0.02 * vel[2] / 60,
               0.05 + load * 0.04, 0.01 * vel[4] / 60, 0.6 * (100 - g) / 100 + (1.4 if holding else 0)]
        contact = 0.0
        for ev_u, mag in ((keys[2][0], 4.0), (keys[7 + (2 if mobile else 0) - 1][0], 3.0)):
            dt = (u - ev_u) * duration_s
            if -0.15 < dt < 0.6:
                contact += mag * math.exp(-((dt - 0.1) ** 2) / 0.02)
        f = [_r(0.4 * math.sin(t * 1.7 + noise[7]) + 0.2 * contact, 2), _r(0.3 * math.sin(t * 1.3 + noise[8]), 2),
             _r(-load - contact + 0.15 * math.sin(t * 5 + noise[9]), 2),
             _r(0.02 * math.sin(t + noise[10]) + 0.01 * contact, 3), _r(load * 0.012, 3), _r(0.004 * math.sin(t * 2 + noise[11]), 3)]
        pads = []
        squeeze = max(0.0, (40 - g) / 22) if holding else 0.0
        for pad in range(2):
            cx, cy = 1.5 + 0.4 * math.sin(seed + pad), 1.5 + 0.3 * math.cos(seed * 2 + pad)
            for yy in range(TAXELS):
                for xx in range(TAXELS):
                    v = squeeze * math.exp(-((xx - cx) ** 2 + (yy - cy) ** 2) / 2.2) * (0.9 + 0.1 * math.sin(t * 7 + xx + pad))
                    pads.append(_r(max(0.0, v), 3))
        times.append(int(t * 1000))
        q.append([_r(x, 2) for x in pos])
        qd.append([_r(x, 1) for x in vel])
        effort.append([_r(x, 3) for x in tau])
        grip.append(_r(g, 1))
        ft.append(f)
        tactile.append(pads)
        base.append([_r(bx, 3), 0.0, 0.0])
    return {"rate_hz": RATE_HZ, "t_ms": times, "q": q, "qd": qd, "effort": effort, "gripper": grip,
            "ft": ft, "tactile": tactile, "base": base, "events": events,
            "scene": {"pick": {"pan": _r(pick_pan, 2), "r": _r(pick_r), "roll": _r(roll_pick, 2)},
                      "place": {"pan": _r(place_pan, 2), "r": _r(place_r), "roll": _r(roll_place, 2), "base_x": _r(drive)},
                      "part_h": _r(part_h), "mass_kg": _r(mass), "mobile": mobile,
                      "holding": [_r(holding_from + 0.01), _r(holding_to + 0.01)]}}


def build_audio(streams: dict, seed: int) -> bytes:
    """Microphone on the robot: servo whine that follows joint speed, gripper clicks, room noise (16 kHz WAV)."""
    rng = random.Random(seed + 7)
    t_ms, qd, grip = streams["t_ms"], streams["qd"], streams["gripper"]
    total = int(t_ms[-1] / 1000 * AUDIO_HZ)
    out = array.array("h", bytes(2 * total))
    phase = 0.0
    per = AUDIO_HZ // RATE_HZ
    clicks = {int(e["t_ms"] / 1000 * AUDIO_HZ) for e in streams["events"] if e["event"] in {"grasp", "release"}}
    for k in range(len(t_ms)):
        speed = min(1.0, sum(abs(v) for v in qd[k][:5]) / 240)
        gmove = min(1.0, abs(qd[k][5]) / 150)
        freq = 180 + 520 * speed
        amp = 900 + 5200 * speed + 2600 * gmove
        for j in range(per):
            idx = k * per + j
            if idx >= total:
                break
            phase += 2 * math.pi * freq / AUDIO_HZ
            s = amp * (math.sin(phase) + 0.35 * math.sin(2 * phase)) + rng.gauss(0, 260)
            out[idx] = int(max(-32000, min(32000, s)))
    for c in clicks:
        for j in range(600):
            if 0 <= c + j < total:
                out[c + j] = int(max(-32000, min(32000, out[c + j] + 14000 * math.exp(-j / 90) * math.sin(j * 0.9))))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(AUDIO_HZ)
        w.writeframes(out.tobytes())
    return buf.getvalue()


class EpisodeStore:
    """The episode index plus a small cache of built streams and audio."""

    def __init__(self, data_dir: Path | None):
        self.data_dir = data_dir
        self.episodes: dict[str, dict] = {}
        self._cache: dict[str, dict] = {}
        self._audio: dict[str, bytes] = {}
        self._lock = threading.RLock()
        self._counter = 0
        if data_dir and (data_dir / "episodes.json").exists():
            try:
                for e in json.loads((data_dir / "episodes.json").read_text()):
                    self.episodes[e["id"]] = e
                self._counter = max([int(i.split("-")[1]) for i in self.episodes if i.split("-")[-1].isdigit()] or [0])
            except (ValueError, KeyError, OSError):
                self.episodes = {}

    def _save(self) -> None:
        if not self.data_dir:
            return
        path = self.data_dir / "episodes.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(sorted(self.episodes.values(), key=lambda e: e["created"]), indent=1))
        tmp.replace(path)

    def record(self, robot: dict, task: dict | None, duration_s: float, ok: bool = True,
               credits: float = 0.0, created: float | None = None) -> dict:
        """Adds an episode for a robot task (simulated recording unless the robot uploaded its own)."""
        with self._lock:
            self._counter += 1
            eid = f"EP-{self._counter:04d}"
            mobile = robot.get("kind") in MOBILE_KINDS
            duration_s = max(8.0, min(90.0, duration_s))
            episode = {
                "id": eid, "created": round(created or time.time(), 1), "duration_s": round(duration_s, 1),
                "seed": random.randrange(1, 2**31), "ok": ok, "source": "simulated",
                "robot": {"id": robot["id"], "name": robot.get("name") or robot["id"],
                          "model": robot.get("model") or ("Mobile manipulator + SO-101 arm" if mobile else "SO-101"),
                          "kind": robot.get("kind", "other")},
                "task_id": (task or {}).get("id"), "skill": skill_for(task, robot),
                "frames": int(duration_s * RATE_HZ), "credits": round(credits, 2),
                "size_bytes": int(duration_s * (2 * 38_000 * RATE_HZ + 3_200 + AUDIO_HZ * 2)),
            }
            self.episodes[eid] = episode
            for old in sorted(self.episodes.values(), key=lambda e: e["created"])[:-MAX_EPISODES]:
                self.episodes.pop(old["id"], None)
            self._save()
            return episode

    def list(self) -> list[dict]:
        with self._lock:
            return sorted(self.episodes.values(), key=lambda e: e["created"], reverse=True)

    def streams(self, eid: str) -> dict:
        with self._lock:
            ep = self.episodes.get(eid)
            if ep is None:
                raise KeyError(eid)
            if eid not in self._cache:
                recorded = self.data_dir / "episodes" / f"{eid}.json" if self.data_dir else None
                if recorded and recorded.is_file():
                    data = json.loads(recorded.read_text())
                else:
                    data = build_streams(ep["seed"], ep["duration_s"], ep["robot"]["kind"] in MOBILE_KINDS)
                self._cache[eid] = data
                while len(self._cache) > 12:
                    self._cache.pop(next(iter(self._cache)))
            return self._cache[eid]

    def manifest(self, eid: str) -> dict:
        streams = self.streams(eid)
        ep = self.episodes[eid]
        return ep | {"joints": JOINTS, "taxels": TAXELS, "arm": {"h0": H0, "l1": L1, "l2": L2, "l3": L3},
                     "cameras": ["head", "wrist"], "audio": {"rate": AUDIO_HZ, "start_ms": 0,
                                                             "duration_ms": streams["t_ms"][-1]},
                     "streams": streams}

    def audio(self, eid: str) -> bytes:
        with self._lock:
            if eid not in self._audio:
                self._audio[eid] = build_audio(self.streams(eid), self.episodes[eid]["seed"])
                while len(self._audio) > 6:
                    self._audio.pop(next(iter(self._audio)))
            return self._audio[eid]
