"""Converts the Humanoid CAD export (OBJ, ~2,800 unnamed parts) into an animatable GLB.

Parts are sorted into regions by where they sit, and each region hangs on a joint node at its pivot, so the
viewer can bend shoulders, elbows, wrists and turn the head:

  humanoid ─ body
           ├ head            (pivot: neck)
           ├ arm_L_upper ─ arm_L_lower ─ hand_L   (pivots: shoulder, elbow, wrist)
           └ arm_R_upper ─ arm_R_lower ─ hand_R

Units: the CAD file is in cm; the GLB is in metres, feet on y=0, centred on x/z.
usage (needs: pip install numpy trimesh fast-simplification):
  python scripts/humanoid_to_glb.py "Humanoid v1.1.obj" src/robofleet/factory/static/models/humanoid.glb 300000

--debug-colours paints each region a different colour, to check the split after the model changes.
The region boundaries below are measured on Humanoid v1.1 (robot facing +z, arms hanging down); adjust them
if a new version of the robot has different proportions.
"""
import re
import sys
import time

import fast_simplification
import numpy as np
import trimesh

NAMED = {
    "ABS_(White)": ((0.92, 0.92, 0.90), 0.0, 0.5), "Aluminum_-_Satin": ((0.78, 0.79, 0.81), 1.0, 0.4),
    "Coating_-_Black_Oxide": ((0.08, 0.08, 0.09), 0.6, 0.5), "Fabric_(Black)": ((0.05, 0.05, 0.05), 0.0, 0.95),
    "FR4": ((0.18, 0.42, 0.22), 0.0, 0.6), "Paint_-_Enamel_Glossy_(Black)": ((0.04, 0.04, 0.045), 0.0, 0.25),
    "Paint_-_Enamel_Glossy_(Blue)": ((0.08, 0.22, 0.62), 0.0, 0.25), "Paint_-_Enamel_Glossy_(Dark_Grey)": ((0.18, 0.18, 0.2), 0.0, 0.3),
    "Paint_-_Metallic_(Black)": ((0.06, 0.06, 0.07), 0.8, 0.35), "Paint_-_Metallic_(Dark_Grey)": ((0.2, 0.2, 0.22), 0.8, 0.35),
    "Plastic_-_Matte_(Black)": ((0.06, 0.06, 0.06), 0.0, 0.8), "Rubber_-_Soft": ((0.07, 0.07, 0.07), 0.0, 0.9),
    "Steel_-_Satin": ((0.62, 0.63, 0.65), 1.0, 0.45),
}
DEBUG = {"body": (0.7, 0.7, 0.7), "head": (0.9, 0.2, 0.2), "arm_L_upper": (0.2, 0.4, 0.9), "arm_L_lower": (0.2, 0.8, 0.9),
         "hand_L": (0.9, 0.8, 0.1), "arm_R_upper": (0.2, 0.9, 0.3), "arm_R_lower": (0.6, 0.9, 0.2), "hand_R": (0.9, 0.5, 0.1)}

# region boundaries (cm, CAD coordinates)
ARM_L_X, ARM_R_X = 10.0, 37.0          # arm parts are left/right of these
ARM_Y = (55.0, 133.5)                  # arm parts sit in this height band
ELBOW_Y, WRIST_Y = 103.0, 84.0         # upper arm above the elbow, hand below the wrist
SHOULDER_Y = 128.0
HEAD_Y, HEAD_X = 135.0, (12.0, 35.0)   # head: above the neck, near the centre


def material(name):
    m = re.fullmatch(r"Opaque\((\d+),(\d+),(\d+)\)", name)
    if m:
        return tuple(int(x) / 255 for x in m.groups()), 0.0, 0.55
    base = re.sub(r"_\d+$", "", name)
    return NAMED.get(name) or NAMED.get(base) or ((0.7, 0.7, 0.72), 0.3, 0.5)


def parse(path):
    verts, groups, cur, mat = [], [], None, "default"
    with open(path, errors="replace") as f:
        for line in f:
            if line.startswith("v "):
                verts.append(line.split()[1:4])
            elif line.startswith("g "):
                cur = {"faces": [], "mats": []}
                groups.append(cur)
            elif line.startswith("usemtl"):
                mat = line.split(None, 1)[1].strip()
            elif line.startswith("f ") and cur is not None:
                idx = [int(p.split("/")[0]) for p in line.split()[1:]]
                for i in range(1, len(idx) - 1):
                    cur["faces"].append((idx[0], idx[i], idx[i + 1]))
                    cur["mats"].append(mat)
    return np.asarray(verts, dtype=np.float64), [g for g in groups if g["faces"]]


HAND_L_X, HAND_R_X = 15.0, 32.0        # below the wrist the hands reach further in (thumbs, tool tips)


def region_of(c):
    x, y = c[0], c[1]
    if ARM_Y[0] < y < WRIST_Y and (x < HAND_L_X or x > HAND_R_X):
        return "hand_R" if x < HAND_L_X else "hand_L"   # facing +z: the robot's right is at -x
    if ARM_Y[0] < y < ARM_Y[1] and (x < ARM_L_X or x > ARM_R_X):
        side = "R" if x < ARM_L_X else "L"
        if y >= ELBOW_Y:
            return f"arm_{side}_upper"
        return f"arm_{side}_lower" if y >= WRIST_Y else f"hand_{side}"
    if y > HEAD_Y and HEAD_X[0] < x < HEAD_X[1]:
        return "head"
    return "body"


def main():
    src, dst = sys.argv[1], sys.argv[2]
    target = int(sys.argv[3]) if len(sys.argv) > 3 and sys.argv[3].isdigit() else 350_000
    debug = "--debug-colours" in sys.argv
    t0 = time.time()
    v, groups = parse(src)
    vmin, vmax = v.min(0), v.max(0)
    cx, cz = (vmin[0] + vmax[0]) / 2, (vmin[2] + vmax[2]) / 2
    to_m = lambda p: np.column_stack([(p[:, 0] - cx) / 100, (p[:, 1] - vmin[1]) / 100, (p[:, 2] - cz) / 100])

    # collect triangles per (region, material)
    buckets, centroids = {}, {}
    for g in groups:
        tris = np.asarray(g["faces"], dtype=np.int64) - 1
        c = v[tris.ravel()].mean(0)
        reg = region_of(c)
        centroids.setdefault(reg, []).append(c)
        for (a, b, d), mname in zip(tris, g["mats"]):
            buckets.setdefault((reg, mname), []).append((a, b, d))
    total = sum(len(t) for t in buckets.values())
    print(f"parsed {len(v):,} vertices, {total:,} triangles, {len(groups)} parts in {time.time() - t0:.0f}s")
    for reg in sorted(centroids):
        print(f"  {reg:12s} {len(centroids[reg]):5d} parts")

    def mean_of(*regs):
        pts = np.concatenate([np.asarray(centroids[r]) for r in regs if r in centroids])
        return pts.mean(0)

    # joint pivots (CAD cm), then metres
    piv = {"humanoid": np.array([cx, vmin[1], cz]), "body": np.array([cx, vmin[1], cz])}
    for s in "LR":
        up, lo = mean_of(f"arm_{s}_upper"), mean_of(f"arm_{s}_lower")
        piv[f"arm_{s}_upper"] = np.array([up[0], SHOULDER_Y, up[2]])
        piv[f"arm_{s}_lower"] = np.array([lo[0], ELBOW_Y, lo[2]])
        piv[f"hand_{s}"] = np.array([mean_of(f"hand_{s}")[0], WRIST_Y, mean_of(f"hand_{s}")[2]])
    piv["head"] = np.array([cx, HEAD_Y, mean_of("head")[2]])
    parent = {"body": "humanoid", "head": "humanoid", "arm_L_upper": "humanoid", "arm_R_upper": "humanoid",
              "arm_L_lower": "arm_L_upper", "arm_R_lower": "arm_R_upper", "hand_L": "arm_L_lower", "hand_R": "arm_R_lower"}
    pm = {k: to_m(p[None])[0] for k, p in piv.items()}

    scene = trimesh.Scene()
    scene.graph.update(frame_to="humanoid", frame_from=scene.graph.base_frame, matrix=np.eye(4))
    for node in ["body", "head", "arm_L_upper", "arm_R_upper", "arm_L_lower", "arm_R_lower", "hand_L", "hand_R"]:
        T = np.eye(4); T[:3, 3] = pm[node] - pm[parent[node]]
        scene.graph.update(frame_to=node, frame_from=parent[node], matrix=T)

    keep = min(1.0, target / total)
    out = 0
    for (reg, mname), tris in sorted(buckets.items(), key=lambda kv: -len(kv[1])):
        tris = np.asarray(tris)
        used, inv = np.unique(tris.ravel(), return_inverse=True)
        pts = (to_m(v[used]) - pm[reg]).astype(np.float32)
        faces = inv.reshape(-1, 3).astype(np.int32)
        if keep < 1 and len(faces) > 300:
            pts, faces = fast_simplification.simplify(pts, faces, target_reduction=1 - keep)
        if len(faces) == 0:
            continue
        mesh = trimesh.Trimesh(pts, faces, process=True)
        colour, metal, rough = (DEBUG[reg], 0.0, 0.6) if debug else material(mname)
        mesh.visual = trimesh.visual.TextureVisuals(material=trimesh.visual.material.PBRMaterial(
            name=mname, baseColorFactor=[*colour, 1.0], metallicFactor=metal, roughnessFactor=rough, doubleSided=True))
        name = f"{reg}__{re.sub(r'[^A-Za-z0-9]+', '_', mname)}"
        scene.add_geometry(mesh, node_name=name, geom_name=name, parent_node_name=reg)
        out += len(mesh.faces)
    data = scene.export(file_type="glb")
    with open(dst, "wb") as f:
        f.write(data)
    print(f"wrote {dst}: {out:,} triangles, {len(data) / 1e6:.1f} MB in {time.time() - t0:.0f}s")
    print("height (m):", round((vmax[1] - vmin[1]) / 100, 2), "pivots (m):", {k: [round(float(x), 3) for x in p] for k, p in pm.items()})


if __name__ == "__main__":
    main()
