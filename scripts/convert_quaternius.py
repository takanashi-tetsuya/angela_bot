"""Bake selected non-root-motion UAL Standard clips into Angela's anatomical tracks."""

import argparse
import json
from pathlib import Path
import struct
from zipfile import ZipFile

import numpy as np
from scipy.spatial.transform import Rotation, Slerp

SOURCE_BONES = {"hips": "pelvis", "spine": "spine_01", "chest": "spine_03", "neck": "neck_01", "head": "Head"}
for side, suffix in (("left", "_l"), ("right", "_r")):
    for role, bone in (("Shoulder", "clavicle"), ("UpperArm", "upperarm"), ("LowerArm", "lowerarm"),
                       ("Hand", "hand"), ("UpperLeg", "thigh"), ("LowerLeg", "calf"), ("Foot", "foot")):
        SOURCE_BONES[side + role] = bone + suffix

UPPER = [role for role in SOURCE_BONES if role.endswith(("Shoulder", "Arm", "Hand"))]
# Catalog names are stable even if another source pack uses different naming.
CLIPS = {
    "Idle_Loop": ("idle", "base"), "Walk_Loop": ("walk", "base"),
    "Sitting_Idle_Loop": ("seated", "base"), "Walk_Formal_Loop": ("formal_walk", "base"),
    "Idle_Talking_Loop": ("explain", "upper"), "Interact": ("reach_forward", "upper"),
}


class SourceRig:
    def __init__(self, glb: bytes):
        magic, version, size, length, kind = struct.unpack_from("<4sIII4s", glb)
        if (magic, version, size, kind) != (b"glTF", 2, len(glb), b"JSON"):
            raise ValueError("Expected a self-contained glTF 2 binary")
        self.doc = json.loads(glb[20:20 + length])
        binary_length, binary_kind = struct.unpack_from("<I4s", glb, 20 + length)
        self.raw = memoryview(glb)[28 + length:]
        if binary_kind != b"BIN\0" or len(self.raw) != binary_length:
            raise ValueError("Missing embedded GLB buffer")
        self.nodes = self.doc["nodes"]
        by_name = {n.get("name"): i for i, n in enumerate(self.nodes)}
        self.indices = {role: by_name[name] for role, name in SOURCE_BONES.items()}
        self.parents = {child: i for i, node in enumerate(self.nodes) for child in node.get("children", [])}
        self.rest_rot = [Rotation.from_quat(n.get("rotation", [0, 0, 0, 1])) for n in self.nodes]
        self.rest_pos = [np.array(n.get("translation", [0, 0, 0])) for n in self.nodes]
        self.rest = self._world({}, {})
        # The source has an extra spine joint. Express chest relative to our spine role.
        self.semantic_parents = {}
        mapped = set(self.indices.values())
        for i in mapped:
            p = self.parents.get(i)
            while p is not None and p not in mapped:
                p = self.parents.get(p)
            self.semantic_parents[i] = p

    def _array(self, idx):
        a = self.doc["accessors"][idx]
        view = self.doc["bufferViews"][a["bufferView"]]
        width = {"SCALAR": 1, "VEC3": 3, "VEC4": 4}[a["type"]]
        if a["componentType"] != 5126 or view.get("byteStride", 4 * width) != 4 * width:
            raise ValueError("UAL channels must use packed float32 accessors")
        offset = view.get("byteOffset", 0) + a.get("byteOffset", 0)
        return np.frombuffer(self.raw, "<f4", count=width * a["count"], offset=offset).reshape(-1, width)

    def _world(self, rotations, translations):
        world = {}

        def visit(i):
            if i not in world:
                parent_r, parent_t = visit(self.parents[i]) if i in self.parents else (Rotation.identity(), np.zeros(3))
                world[i] = (parent_r * rotations.get(i, self.rest_rot[i]),
                            parent_t + parent_r.apply(translations.get(i, self.rest_pos[i])))
            return world[i]

        for index in self.indices.values():
            visit(index)
        return world

    def bake(self, animation, name, layer):
        channels = []
        for channel in animation["channels"]:
            path = channel["target"]["path"]
            node = channel["target"]["node"]
            if path not in ("rotation", "translation") or node not in self.rest:
                continue
            sampler = animation["samplers"][channel["sampler"]]
            if sampler.get("interpolation", "LINEAR") != "LINEAR":
                raise ValueError("Unexpected sampling in UAL clip")
            times = self._array(sampler["input"]).ravel()
            values = self._array(sampler["output"])
            channels.append((node, path, times, values))

        duration = float(max(t[-1] for _, _, t, _ in channels))
        times = np.linspace(0, duration, int(np.ceil(duration * 15)) + 1)
        translations, rotations = {}, {}
        for node, path, src_times, values in channels:
            if path == "rotation":
                keys = Rotation.from_quat(values)
                if len(keys) == 1:
                    rotations[node] = Rotation.from_quat(np.tile(keys.as_quat(), (len(times), 1)))
                else:
                    rotations[node] = Slerp(src_times, keys)(times.clip(src_times[0], src_times[-1]))
            else:
                translations[node] = np.column_stack([np.interp(times, src_times, col) for col in values.T])
        world = self._world(rotations, translations)
        deltas = {i: world[i][0] * self.rest[i][0].inv() for i in self.indices.values()}
        roles = list(SOURCE_BONES) if layer == "base" else UPPER
        tracks = {}
        for role in roles:
            index = self.indices[role]
            ancestor = self.semantic_parents[index]
            relative = deltas[ancestor].inv() * deltas[index] if ancestor is not None else deltas[index]
            quats = relative.as_quat()
            # Keep adjacent keys in one hemisphere, including the final loop sample.
            for i in range(1, len(quats)):
                if quats[i - 1] @ quats[i] < 0:
                    quats[i] *= -1
            tracks[role] = np.column_stack((times, quats)).round(6).tolist()
        result = dict(id=name, layer=layer, duration=round(duration, 6), rotation_space="anatomical_quaternion",
                      tracks=tracks)
        if layer == "base":
            if name == "seated":
                result["fade"] = 0.65
            hips, head = self.indices["hips"], self.indices["head"]
            span = np.linalg.norm(self.rest[head][1] - self.rest[hips][1])
            heights = (world[hips][1][:, 1] - self.rest[hips][1][1]) / span
            result["hips_height"] = np.column_stack((times, heights)).round(6).tolist()
        else:
            result.update(mask=roles, priority=35, cooldown=6.0, states=[],
                          fade=0.20)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="Quaternius Universal Animation Library [Standard] ZIP")
    parser.add_argument("output", type=Path, help="Destination .motion.json")
    args = parser.parse_args()
    with ZipFile(args.archive) as archive:
        member, = [name for name in archive.namelist() if name.endswith("/Unreal-Godot/UAL1_Standard.glb")]
        rig = SourceRig(archive.read(member))
    animations = {a["name"]: a for a in rig.doc["animations"]}
    motions = [rig.bake(animations[source], *spec) for source, spec in CLIPS.items()]
    # One track per line keeps the generated pack compact and individual bones diffable.
    content = json.dumps({"version": 1, "motions": motions}, separators=(",", ":"), ensure_ascii=False)
    args.output.write_text(content.replace(',"', ',\n"').replace("},{", "},\n{") + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
