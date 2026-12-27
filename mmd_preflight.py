"""Offline static preflight for native MMD and Ray-MMD projects."""

import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cache
import hashlib
from itertools import count
import json
import math
import ntpath
import operator
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unicodedata


BONES = ("上半身2", "グルーブ", "腰", "左腕捩", "右腕捩", "左手捩", "右手捩",
         "左足IK親", "右足IK親", "腰キャンセル左", "腰キャンセル右", "左足IK", "右足IK")
MORPHS = ("まばたき", "笑い", "ウィンク", "ウィンク右", "あ", "い", "う", "え", "お")
AUDIO = {".wav", ".mp3", ".flac", ".ogg"}
IMAGES = {".png", ".jpg", ".jpeg", ".bmp", ".tga", ".dds", ".gif", ".tif", ".tiff",
          ".sph", ".spa", ".webp", ".hdr", ".exr", ".tpf", ".dib", ".ppm"}
MODELS = {".pmx", ".pmd", ".x"}
EFFECTS = {".fx", ".fxsub", ".conf", ".fxh", ".hlsl", ".h", ".inc"}
MEDIA = AUDIO | IMAGES | {".avi", ".mp4", ".wmv", ".webm", ".mkv", ".vmd"}
SKIP_DIRS = {"tmp", "runtime", "cache", "_preflight", "__pycache__", "_selftest"}
DOCS = ("README.md", "借物表.md")
RAY_MACROS = ("AA_QUALITY", "SSAO_QUALITY", "SSDO_QUALITY", "SHADOW_QUALITY",
              "SUN_SHADOW_QUALITY", "MAIN_LIGHT_ENABLE", "SUN_LIGHT_ENABLE",
              "IBL_QUALITY", "MULTI_LIGHT_ENABLE", "OUTLINE_QUALITY")
LEVELS = {"block": "🔴 阻断", "warn": "🟡 警告", "pass": "🟢 通过", "info": "⚪ 记录"}


def normalized(value):
    return unicodedata.normalize("NFKC", str(value)).casefold()


def contains_name(value, names):
    value = normalized(value)
    return any(re.search(r"(?<![a-z])" + name + r"(?![a-z])", value)
               if name.isascii() else name in value for name in names)


def role(path, names=()):
    stem = PureWindowsPath(str(path)).stem.strip()
    if stem:
        return normalized(stem)
    for name in names:
        if str(name).strip():
            return normalized(name)
    return None


def decode(data, preferred="cp932"):
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16"), "utf-16"
    other = "gbk" if preferred == "cp932" else "cp932"
    for encoding in ("utf-8-sig", preferred, other, "shift_jis"):
        try:
            return data.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    return data.decode(preferred, errors="replace"), preferred + "（有替换字符）"


def local_path(path):
    value = str(path)
    return not value.startswith(("\\\\", "//")) and not any(
        part.casefold() in {".codex", ".aws", ".ssh", ".gemini", ".gnupg", ".azure",
                            ".kube", ".git", "credentials"}
        for part in PureWindowsPath(value).parts
    )


@cache
def is_file(path):
    return local_path(path) and path.is_file() and local_path(path.resolve())


def path_kind(raw):
    win = PureWindowsPath(raw)
    if raw.startswith(("\\\\", "//")) or re.match(r"^[\w+.-]+://", raw):
        return "非本地路径"
    if win.is_absolute() or Path(raw).is_absolute():
        return "绝对路径"
    if win.drive or win.root:
        return "依赖当前盘路径"
    return "相对路径"


def resolve_ref(raw, bases):
    kind = path_kind(raw)
    if kind == "非本地路径" or "\x00" in raw:
        return None, kind, ()
    name = Path(raw.replace("\\", "/"))
    candidates = (name,) if kind == "绝对路径" else tuple(base / name for base in bases)
    candidates = tuple(dict.fromkeys(p for p in candidates if local_path(p)))
    for candidate in candidates:
        if is_file(candidate):
            return candidate.resolve(), kind, candidates
    return None, kind, candidates


def fixed_text(data):
    return data.split(b"\0", 1)[0]


@dataclass(frozen=True)
class Entry:
    value: str
    line: int


@dataclass
class Emm:
    path: Path
    sections: dict
    encoding: str
    anomalies: list

    @property
    def objects(self):
        return self.sections.get("object", {})

    def bindings(self, obj):
        prefix = re.compile(re.escape(obj) + r"(?=$|[.\[])")
        return {
            (channel, key[len(obj):]): entry
            for section, entries in self.sections.items()
            if (channel := effect_channel(section)) is not None
            for key, entry in entries.items() if prefix.match(key)
        }


def effect_channel(section):
    if section in {"effect", "main"}:
        return "main"
    if section.startswith("effect@"):
        return section.split("@", 1)[1]
    if section in {"materialmap", "outlinemap", "ssaomap", "envlightmap", "lightmap",
                   "fogmap", "pssm1", "pssm2", "pssm3", "pssm4"}:
        return section
    return None


@cache
def read_emm(path):
    raw = path.read_bytes()
    content, encoding = decode(raw)
    # Both legacy codecs can decode some byte strings. Existing local paths provide evidence.
    if encoding in {"cp932", "gbk"}:
        alternate = "gbk" if encoding == "cp932" else "cp932"
        try:
            alternative = raw.decode(alternate)
        except UnicodeDecodeError:
            alternative = None
        if alternative:
            def resolvable(source):
                return sum(resolve_ref(value.strip().strip('"'), (path.parent,))[0] is not None
                           for value in re.findall(r"(?im)^\w+(?:\[\d+\])?\s*=([^\r\n]+)", source)
                           if Path(value.strip().strip('"').replace("\\", "/")).suffix.lower()
                           in (MODELS | EFFECTS | MEDIA))
            if resolvable(alternative) > resolvable(content):
                content, encoding = alternative, alternate
    sections = {}
    anomalies = []
    current = None
    for number, raw_line in enumerate(content.splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith((";", "#", "//")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = sections.setdefault(line[1:-1].strip().casefold(), {})
        elif current is not None and "=" in line:
            key, value = (part.strip() for part in line.split("=", 1))
            key = key.casefold()
            if key in current:
                anomalies.append(f"L{number} {key} 重复（前一处 L{current[key].line}）")
            current[key] = Entry(value.strip('"'), number)
    if "object" not in sections:
        raise ValueError("缺少 [Object]")
    return Emm(path, sections, encoding, anomalies)


class Reader:
    def __init__(self, path):
        self.data = path.read_bytes()
        self.pos = 0

    def skip(self, size):
        end = self.pos + size
        if size < 0 or end > len(self.data):
            raise ValueError(f"二进制字段越界（偏移 0x{self.pos:x}，长度 {size}）")
        self.pos = end

    def read(self, size):
        start = self.pos
        self.skip(size)
        return self.data[start:self.pos]

    def unpack(self, fmt):
        fields = struct.Struct("<" + fmt)
        start = self.pos
        self.skip(fields.size)
        return fields.unpack_from(self.data, start)

    def num(self, fmt="i"):
        return self.unpack(fmt)[0]

    def count(self, minimum=1, fmt="i"):
        count = self.num(fmt)
        if count < 0 or count * minimum > len(self.data) - self.pos:
            raise ValueError(f"记录数量越界（偏移 0x{self.pos:x}，数量 {count}）")
        return count


@cache
def read_pmx(path):
    r = Reader(path)
    if r.read(4) != b"PMX ":
        raise ValueError("无效 PMX 签名")
    version = r.num("f")
    settings = r.read(r.num("B"))
    if len(settings) < 8 or not any(abs(version - v) < .001 for v in (2, 2.1)):
        raise ValueError(f"不支持的 PMX 版本或头部（{version:g}）")
    encoding, extra, vi, ti, mi, bi, mri, ri = settings[:8]
    if encoding not in (0, 1) or extra > 4 or any(i not in (1, 2, 4) for i in settings[2:8]):
        raise ValueError("无效 PMX 编码、附加 UV 或索引宽度")
    codec = ("utf-16-le", "utf-8")[encoding]
    index = {1: "b", 2: "h", 4: "i"}[ti]

    def string():
        return r.read(r.num()).decode(codec)

    name, english, _, _ = (string() for _ in range(4))
    weight_sizes = (bi, 2 * bi + 4, 4 * bi + 16, 2 * bi + 40, 4 * bi + 16)
    for _ in range(r.count(38)):
        r.skip(32 + 16 * extra)
        mode = r.num("B")
        if mode >= len(weight_sizes):
            raise ValueError(f"未知 PMX 顶点权重类型 {mode}")
        r.skip(weight_sizes[mode] + 4)
    r.skip(vi * r.count(vi))
    textures = [string() for _ in range(r.count(4))]
    materials = []
    for _ in range(r.count(70)):
        material, _ = string(), string()
        diffuse = r.unpack("4f")
        r.skip(16)
        ambient = r.unpack("3f")
        flags = r.num("B")
        r.skip(20)
        texture, sphere = r.unpack(index * 2)
        sphere_mode, shared_toon = r.unpack("BB")
        toon = r.num("B" if shared_toon else index)
        string()
        faces = r.num()
        materials.append(dict(name=material, diffuse=diffuse, ambient=ambient, flags=flags,
                              texture=texture, sphere=sphere if sphere_mode else -1,
                              toon=toon if not shared_toon else -1, faces=faces))
    bones = []
    for _ in range(r.count(24)):
        local, english_bone = string(), string()
        r.skip(16 + bi)
        flags = r.num("H")
        r.skip(bi if flags & 1 else 12)
        if flags & 0x300:
            r.skip(bi + 4)
        if flags & 0x400:
            r.skip(12)
        if flags & 0x800:
            r.skip(24)
        if flags & 0x2000:
            r.skip(4)
        if flags & 0x20:
            r.skip(bi + 8)
            for _ in range(r.count(bi + 1)):
                r.skip(bi)
                if r.num("B"):
                    r.skip(24)
        bones.append((local, english_bone))
    morphs = []
    morph_sizes = (mri + 4, vi + 12, bi + 28, *([vi + 16] * 5), mi + 113, mri + 4, ri + 25)
    for _ in range(r.count(14)):
        local, english_morph = string(), string()
        _, kind = r.unpack("BB")
        if kind >= len(morph_sizes):
            raise ValueError(f"未知 PMX Morph 类型 {kind}")
        size = morph_sizes[kind]
        r.skip(size * r.count(size))
        morphs.append((local, english_morph))
    return dict(names=(name, english), textures=textures, materials=materials, bones=bones, morphs=morphs)


VIDEO = {".avi", ".mp4", ".wmv", ".webm", ".mkv"}


def pmm_path(data, owner, root):
    data = fixed_text(data)
    name, encoding = decode(data)
    if encoding in {"cp932", "gbk"}:
        alternate = "gbk" if encoding == "cp932" else "cp932"
        try:
            other = data.decode(alternate)
        except UnicodeDecodeError:
            return name
        bases = (owner.parent, root)
        if not resolve_ref(name, bases)[0] and resolve_ref(other, bases)[0]:
            return other
    return name


def read_pmm_tail(r, path, root, refs, frames):
    r.skip(37 + 37)  # Camera state and initial light key.
    r.skip(41 * r.count(41))
    r.skip(24 + 5)  # Current light state and accessory UI fields.
    accessories = r.count(100, "B")
    r.skip(100 * accessories)  # Accessory display-name table.
    for _ in range(accessories):
        index = r.num("B")
        r.skip(100)  # A separate fixed accessory name, potentially with stale padding.
        offset = r.pos
        raw = pmm_path(r.read(256), path, root)
        if raw:
            refs.append((raw, f"附件 {index + 1} @0x{offset:x}"))
        r.skip(1 + 51)  # Draw order and initial key.
        for _ in range(r.count(55)):
            r.skip(4)
            frames.append(r.num("I"))
            r.skip(47)
        r.skip(39)  # Current accessory state.
    r.skip(28)  # Timeline and display settings before the WAV switch.
    wav_enabled = r.num("B")
    offset = r.pos
    raw = pmm_path(r.read(256), path, root) if wav_enabled == 1 else ""
    if raw:
        refs.append((raw, f"背景音轨 @0x{offset:x}"))
    # Independently saved background fields can contain disabled names or stale bytes.
    # Check known slots only when the extension and adjacent enable byte agree.
    wav = offset
    for delta, label, extensions in ((268, "背景视频", VIDEO), (540, "背景图", IMAGES)):
        position = wav + delta
        if position + 256 > len(r.data):
            continue
        raw = pmm_path(r.data[position:position + 256], path, root)
        flags = {r.data[position - 1], r.data[position + 256]} if position + 256 < len(r.data) else set()
        if 1 in flags and ntpath.splitext(raw)[1].casefold() in extensions:
            refs.append((raw, f"{label} @0x{position:x}"))


def read_pmm(path, root):
    r = Reader(path)
    signature = fixed_text(r.read(30))
    if signature not in {b"Polygon Movie maker 0001", b"Polygon Movie maker 0002"}:
        raise ValueError("无效 PMM 签名")
    size = r.unpack("2i")
    refs, frames = [], []
    model_data = []
    if signature.endswith(b"0002"):
        r.skip(16)
        model_count = r.num("B")
        for _ in range(model_count):
            index = r.num("B")
            for _ in range(2):
                r.skip(r.num("B"))
            offset = r.pos
            raw = pmm_path(r.read(256), path, root)
            if raw:
                refs.append((raw, f"模型 {index + 1} @0x{offset:x}"))
            r.skip(1)
            bone_count = r.count()
            for _ in range(bone_count):
                r.skip(r.num("B"))
            morph_count = r.count()
            for _ in range(morph_count):
                r.skip(r.num("B"))
            ik_count = r.count(4)
            r.skip(ik_count * 4)
            slots = r.count(4)
            r.skip(slots * 4 + 22)
            r.skip(r.num("B") + 8)
            model_frames = []
            stored = []
            for count, stride in ((bone_count, 58), (morph_count, 17), (1, 14 + ik_count + slots * 8)):
                r.skip(count * stride)
                keys = r.count(stride + 4)
                stored.append(keys)
                for _ in range(keys):
                    r.skip(4)
                    model_frames.append(r.num("I"))
                    r.skip(stride - 4)
            r.skip(31 * bone_count + 4 * morph_count + ik_count + 16 * slots + 7)
            frames.extend(model_frames)
            model_data.append(dict(path=raw, bone_keys=stored[0], morph_keys=stored[1],
                                   max_frame=max(model_frames, default=0)))
        camera_frames = [r.num("I")]
        r.skip(74)
        for _ in range(r.count(82)):
            r.skip(4)
            camera_frames.append(r.num("I"))
            r.skip(74)
        tail_problem = None
        try:
            read_pmm_tail(r, path, root, refs, frames)
        except ValueError as exc:
            tail_problem = str(exc)
    else:
        camera_frames = []
        tail_problem = "PMM 0001 只识别文件头，同名 EMM 的绑定仍单独检查。"
    return dict(version=signature[-4:].decode(), size=size, models=model_data,
                camera_keys=len(camera_frames), camera_max_frame=max(camera_frames, default=None),
                max_frame=max(frames + camera_frames, default=None), refs=list(dict.fromkeys(refs)),
                tail_problem=tail_problem)


WARMUP_BONES = set(map(normalized, ("全ての親", "センター", "グルーブ", "腰", "上半身", "上半身2",
                                   "下半身", "頭", "左足IK", "右足IK", "左足", "右足",
                                   "左腕", "右腕", "左ひざ", "右ひざ", "左ひじ", "右ひじ")))
WARMUP_FRAMES = 30
WARMUP_MOVE = 1.0
WARMUP_DEGREES = 30.0


def rotation_delta(a, b):
    norms = math.hypot(*a) * math.hypot(*b)
    if not norms:
        return 0.0
    dot = abs(sum(x * y for x, y in zip(a, b)) / norms)
    return math.degrees(2 * math.acos(min(dot, 1.0)))


def warmup(tracks):
    evidence = []
    first_frames = []
    for name, keys in tracks.items():
        keys.sort(key=lambda key: key[0])
        first, start_position, start_rotation = keys[0]
        first_frames.append(first)
        for frame, position, rotation in keys:
            if not 0 < frame < WARMUP_FRAMES:
                continue
            shift = math.dist(start_position, position)
            turn = rotation_delta(start_rotation, rotation)
            if shift >= WARMUP_MOVE or turn >= WARMUP_DEGREES:
                evidence.append(dict(bone=name, frame=frame, baseline_frame=first,
                                     translation=round(shift, 3), rotation_degrees=round(turn, 2)))
                break
    return dict(first_major_keys_frame=min(first_frames, default=None),
                early_motion=sorted(evidence, key=lambda item: (item["frame"], item["bone"])))


@cache
def read_vmd(path):
    r = Reader(path)
    signature = fixed_text(r.read(30))
    if signature == b"Vocaloid Motion Data 0002":
        name_length = 20
    elif signature == b"Vocaloid Motion Data file":
        name_length = 10
    else:
        raise ValueError("无效 VMD 签名")
    name = fixed_text(r.read(name_length)).decode("cp932", errors="replace")
    counts, maxima, firsts = {}, {}, {}
    tracks = defaultdict(list)
    bone_names, morph_names, active_morphs = set(), set(), set()
    for section, stride, name_size in (("bone", 111, 15), ("morph", 23, 15), ("camera", 61, 0),
                                        ("light", 28, 0), ("shadow", 9, 0), ("ik", 9, 0)):
        if r.pos == len(r.data) and section not in {"bone", "morph"}:
            break
        counts[section] = r.count(stride, "I")
        first, last = None, None
        for _ in range(counts[section]):
            name_raw = fixed_text(r.read(name_size)) if name_size else b""
            frame = r.num("I")
            first = frame if first is None else min(first, frame)
            last = frame if last is None else max(last, frame)
            if section == "bone":
                bone = name_raw.decode("cp932", errors="replace")
                bone_names.add(bone)
                values = r.unpack("7f")
                if normalized(bone) in WARMUP_BONES:
                    tracks[bone].append((frame, values[:3], values[3:]))
                r.skip(64)
            elif section == "morph":
                morph = name_raw.decode("cp932", errors="replace")
                morph_names.add(morph)
                if abs(r.num("f")) > .001:
                    active_morphs.add(morph)
            elif section == "ik":
                r.skip(1)
                r.skip(21 * r.count(21, "I"))
            else:
                r.skip(stride - 4)
        if first is not None:
            firsts[section], maxima[section] = first, last
    max_frame = max(maxima.values(), default=None)
    action_max = max((maxima[k] for k in ("bone", "morph") if k in maxima), default=None)
    return dict(model=name, counts=counts, first_frames=firsts, last_frames=maxima,
                max_frame=max_frame, action_max_frame=action_max,
                duration_seconds=(max_frame + 1) / 30 if max_frame is not None else 0.0,
                bone_names=sorted(bone_names), morph_names=sorted(morph_names),
                active_morphs=sorted(active_morphs), **warmup(tracks))


IDENT = r"[A-Za-z_]\w*"
COMMENTS = re.compile(r'"[^"\r\n]*"|/\*[\s\S]*?\*/|//[^\r\n]*')
DIRECTIVE = re.compile(r"^\s*#\s*(\w+)\b\s*(.*)")
TOKEN = re.compile(r"\s+|0[xX][\da-fA-F]+[uUlL]*|\d+[uUlL]*|" + IDENT +
                   r"|&&|\|\||<<|>>|==|!=|<=|>=|[!~+*/%<>&^|()-]")
NUMERIC = {
    "||": (1, lambda a, b: bool(a or b)), "&&": (2, lambda a, b: bool(a and b)),
    "|": (3, operator.or_), "^": (4, operator.xor), "&": (5, operator.and_),
    "==": (6, operator.eq), "!=": (6, operator.ne),
    "<": (7, operator.lt), "<=": (7, operator.le), ">": (7, operator.gt), ">=": (7, operator.ge),
    "<<": (8, operator.lshift), ">>": (8, operator.rshift),
    "+": (9, operator.add), "-": (9, operator.sub),
    "*": (10, operator.mul), "/": (10, lambda a, b: int(a / b)), "%": (10, operator.mod),
}
UNARY = {"!": operator.not_, "~": operator.invert, "-": operator.neg, "+": operator.pos}
RESOURCE = re.compile(r'\bResourceName\s*=\s*("[^"\r\n]*"|' + IDENT + r")", re.I)
DEFAULT_EFFECT = re.compile(r'\bDefaultEffect\s*=\s*"([^"\r\n]*)"', re.I)
CONSTANT = re.compile(r"\b(?:const\s+)?(?:static\s+)?float[234]?\s+"
                      r"(albedo|emissiveIntensity)\s*=\s*([^;\r\n]+);")
NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?[fF]?"


def macro_value(name, macros):
    chain = set()
    while name in macros and name not in chain:
        chain.add(name)
        name = macros[name]
    return name


def condition(expression, macros, expanding=frozenset()):
    expression = re.sub(r"\bdefined\s*(?:\(\s*(" + IDENT + r")\s*\)|(" + IDENT + r"))",
                        lambda m: str(int((m[1] or m[2]) in macros)), expression)
    tokens = TOKEN.findall(expression)
    if "".join(tokens) != expression or len(tokens) > 300:
        raise ValueError("条件式超出静态解析范围")
    tokens = [token for token in tokens if not token.isspace()]
    pos = 0

    def parse(minimum=0, evaluate=True):
        nonlocal pos
        if pos >= len(tokens):
            raise ValueError("条件式缺少操作数")
        token = tokens[pos]
        pos += 1
        if token == "(":
            value = parse(evaluate=evaluate)
            if pos >= len(tokens) or tokens[pos] != ")":
                raise ValueError("条件式括号不匹配")
            pos += 1
        elif token in UNARY:
            operand = parse(11, evaluate)
            value = UNARY[token](operand) if evaluate else 0
        elif token[0].isdigit():
            literal = token.rstrip("uUlL")
            base = 16 if literal.lower().startswith("0x") else 8 if literal.startswith("0") else 10
            value = int(literal, base) if evaluate else 0
        elif re.fullmatch(IDENT, token):
            if evaluate and token in macros and token not in expanding:
                if len(expanding) >= 32:
                    raise ValueError("条件宏嵌套过深")
                value = condition(macros[token] or "0", macros, expanding | {token})
            else:
                value = 0
        else:
            raise ValueError("无法解析条件式")
        while pos < len(tokens) and tokens[pos] in NUMERIC and NUMERIC[tokens[pos]][0] >= minimum:
            op = tokens[pos]
            precedence, operation = NUMERIC[op]
            pos += 1
            apply = evaluate and (op != "&&" or bool(value)) and (op != "||" or not value)
            operand = parse(precedence + 1, apply)
            if apply:
                if op in ("<<", ">>") and not 0 <= operand <= 64:
                    raise ValueError("条件式位移越界")
                value = operation(value, operand)
            elif evaluate:
                value = int(op == "||")
        return int(value)

    result = parse()
    if pos != len(tokens):
        raise ValueError("条件式含函数宏或其他未支持语法")
    return result


@cache
def shader_lines(path):
    source, _ = decode(path.read_bytes())
    stripped = COMMENTS.sub(lambda m: m[0] if m[0].startswith('"')
                            else " " + "\n" * m[0].count("\n"), source)
    logical = ""
    start = 0
    lines = []
    for number, line in enumerate(stripped.splitlines(), 1):
        if not logical:
            start = number
        if line.rstrip().endswith("\\"):
            logical += line.rstrip()[:-1] + " "
        else:
            lines.append((start, logical + line))
            logical = ""
    if logical:
        lines.append((start, logical))
    return lines


def config_name(path):
    name = path.name.casefold()
    return name == "ray.conf" or (name.startswith("ray_") and name.endswith(".conf"))


@dataclass
class Shader:
    entry: Path
    macros: dict
    definitions: dict
    constants: dict
    refs: list
    unknown: list


@cache
def read_shader(entry):
    result = Shader(entry, {}, {}, {}, [], [])

    def load(path, parents, uncertain=False):
        if path in parents or len(parents) >= 32:
            result.unknown.append(f"{path} include 循环或深度超过 32")
            return
        try:
            lines = shader_lines(path)
        except (OSError, ValueError) as exc:
            result.unknown.append(f"{path} 读取失败：{exc}")
            return
        # Each level tracks parent visibility, whether a branch was selected, and uncertainty.
        branches = []
        active = True
        guessed = uncertain
        for number, line in lines:
            directive = DIRECTIVE.match(line)
            if directive:
                key, value = directive[1], directive[2].strip()
                if key in {"if", "ifdef", "ifndef", "elif", "else", "endif"}:
                    if key in {"if", "ifdef", "ifndef"}:
                        branches.append([active, False, guessed, False])
                    if not branches:
                        result.unknown.append(f"{path}:{number} 孤立 #{key}")
                        continue
                    if key == "endif":
                        active, _, guessed, _ = branches.pop()
                        continue
                    branch = branches[-1]
                    parent_active, taken, parent_guess, branch_guess = branch
                    active = parent_active and not taken
                    if active and key != "else":
                        try:
                            if key == "ifdef":
                                active = value in result.macros
                            elif key == "ifndef":
                                active = value not in result.macros
                            else:
                                active = bool(condition(value, result.macros))
                        except (ValueError, ArithmeticError, RecursionError):
                            result.unknown.append(f"{path}:{number} #{key} {value}")
                            branch[3] = True
                            active = False
                    if active:
                        branch[1] = True
                    guessed = parent_guess or branch_guess or branch[3]
                elif active and key == "define":
                    m = re.fullmatch(r"(" + IDENT + r")(?:\s+(.*))?", value)
                    if m:
                        result.macros[m[1]] = m[2] or ""
                        if m[1] in RAY_MACROS:
                            result.definitions[m[1]] = (path, number, guessed)
                    elif m := re.match(r"(" + IDENT + r")\(", value):
                        result.macros[m[1]] = ""
                elif active and key == "undef":
                    result.macros.pop(value, None)
                    result.definitions.pop(value, None)
                elif active and key == "include":
                    expanded = macro_value(value, result.macros)
                    if len(expanded) >= 2 and expanded[0] in '"<' and expanded[-1] in '">':
                        raw = expanded[1:-1]
                        if ntpath.splitext(raw)[1].casefold() not in EFFECTS:
                            result.unknown.append(f"{path}:{number} include 扩展名超出 FX 扫描范围：{raw}")
                            continue
                        bases = (path.parent, entry.parent)
                        target = resolve_ref(raw, bases)[0]
                        result.refs.append((path, number, raw, bases, "include", guessed))
                        if target:
                            load(target, (*parents, path), guessed)
                    else:
                        result.unknown.append(f"{path}:{number} 无法解析 include {value}")
                continue
            if not active:
                continue
            for m in RESOURCE.finditer(line):
                raw = macro_value(m[1], result.macros)
                if raw.startswith('"') and raw.endswith('"') and len(raw) > 2:
                    result.refs.append((path, number, raw[1:-1], (entry.parent,), "ResourceName", guessed))
            for m in DEFAULT_EFFECT.finditer(line):
                for rule in m[1].split(";"):
                    _, _, raw = rule.partition("=")
                    raw = raw.strip()
                    if ntpath.splitext(raw)[1].lower() in EFFECTS:
                        result.refs.append((path, number, raw, (entry.parent,), "DefaultEffect", guessed))
            for m in CONSTANT.finditer(line):
                result.constants[m[1]] = (m[2], path, number, guessed)
        if branches:
            result.unknown.append(f"{path} 存在未闭合的条件分支")

    load(entry, ())
    return result


def scalar_or_vector(expression):
    expression = expression.strip()
    if m := re.fullmatch(r"float[234]\s*\((.*)\)", expression):
        expression = m[1]
    parts = [part.strip() for part in expression.split(",")]
    if not all(re.fullmatch(NUMBER, part) for part in parts):
        return None
    values = tuple(float(part.rstrip("fF")) for part in parts)
    return values if all(math.isfinite(value) for value in values) else None


def binding_value(raw):
    if raw is None:
        return None
    value = normalized(raw)
    return value if value not in {"", "none", "(none)", "0"} else None


def show_is_off(entry):
    return entry is not None and normalized(entry.value) in {"false", "0"}


def package_root(path):
    for parent in path.parents:
        if parent.name.casefold() == "project":
            return parent.parent
    return None


def effect_identity(path, root):
    if path is None:
        return None
    if root and path.is_relative_to(root):
        return path.relative_to(root).as_posix().casefold()
    return path.name.casefold()


@cache
def effect_bytes(path, root):
    data = path.read_bytes()
    if root:
        for prefix in (str(root), root.as_posix()):
            for encoding in ("utf-8", "cp932", "gbk"):
                try:
                    encoded = prefix.encode(encoding)
                except UnicodeEncodeError:
                    continue
                data = re.sub(re.escape(encoded) + rb"(?=[/\\])", b"<PACKAGE>", data, flags=re.I)
    return data.replace(b"\r\n", b"\n").removeprefix(b"\xef\xbb\xbf")


def baseline_delta(emm, obj, model, candidate, project):
    baseline, baseline_obj, root = candidate
    expected = baseline.bindings(baseline_obj)
    actual = emm.bindings(obj)
    for source, bindings in ((baseline, expected), (emm, actual)):
        for section, entries in source.sections.items():
            channel = effect_channel(section)
            if channel and (entry := entries.get("default")) and binding_value(entry.value):
                bindings[(channel, "全局默认")] = entry
    model_root = package_root(model) if model else None
    differences = []
    for channel, key in sorted(expected.keys() | actual.keys()):
        old, new = expected.get((channel, key)), actual.get((channel, key))
        old_value, new_value = (entry.value if entry else None for entry in (old, new))
        reason = None
        if key.endswith(".show"):
            if show_is_off(old) != show_is_off(new):
                reason = "漏绑" if new is None else "改槽"
        elif binding_value(old_value) or binding_value(new_value):
            old_path = resolve_ref(old_value, (baseline.path.parent, root))[0] if binding_value(old_value) else None
            new_path = resolve_ref(new_value, (emm.path.parent, project))[0] if binding_value(new_value) else None
            if binding_value(new_value) and not new_path:
                reason = "失效路径"
            elif binding_value(old_value) and not old_path:
                reason = "封版基线路径失效"
            elif old_path and not new_path:
                reason = "漏绑"
            elif not old_path or old_path.name.casefold() != new_path.name.casefold():
                reason = "改槽"
            else:
                new_root = model_root
                old_rel = effect_identity(old_path, root)
                if (not new_root or not new_path.is_relative_to(new_root)) and "/" in old_rel:
                    tail = Path(old_rel).parts
                    if tuple(part.casefold() for part in new_path.parts[-len(tail):]) == tail:
                        new_root = new_path.parents[len(tail) - 1]
                new_rel = effect_identity(new_path, new_root)
                if "/" in new_rel and new_rel != old_rel:
                    reason = "改槽"
                else:
                    try:
                        if effect_bytes(old_path, root) != effect_bytes(new_path, new_root):
                            reason = "改槽（同名 FX 内容变化）"
                    except OSError:
                        reason = "FX 内容无法读取"
        if reason:
            differences.append(dict(channel=channel, slot=key or "默认", reason=reason,
                                    expected=old_value, actual=new_value,
                                    expected_line=old.line if old else None, line=new.line if new else None))
    return differences, len(expected)


def load_baselines(report, baseline_dir):
    baselines = defaultdict(list)
    if baseline_dir is None:
        return baselines
    roots = [root for root in sorted(baseline_dir.glob("*_frozen"))
             if root.is_dir() and not root.is_symlink() and not root.is_junction()]
    if not roots and baseline_dir.is_dir():
        roots = [baseline_dir]
    for root in roots:
        search_root = (root / "project") if (root / "project").is_dir() else root
        for path in sorted(search_root.rglob("*.emm")):
            try:
                emm = read_emm(path)
                for obj, entry in emm.objects.items():
                    if not obj.startswith("pmd") or helper_model(entry.value) or stage_model(entry.value):
                        continue
                    character = role(entry.value)
                    if character:
                        baselines[character].append((emm, obj, root))
            except (OSError, ValueError) as exc:
                report.add("warn", "baseline_read", "基线 EMM 无法读取", path, str(exc))
    if baselines:
        files = {str(emm.path) for items in baselines.values() for emm, _, _ in items}
        used_roots = sorted({str(root) for items in baselines.values() for _, _, root in items})
        report.add("pass", "baseline_index", "基线 EMM 目录可读", baseline_dir,
                   f"{len(used_roots)} 套，{len(files)} 份 EMM，识别 {len(baselines)} 个模型基线", releases=used_roots)
    else:
        report.add("warn", "baseline_index", "基线目录中未找到可用的 EMM", baseline_dir)
    return baselines


def select_baselines(candidates, model):
    names = {item[2].name.casefold(): item[2] for item in candidates}
    value = normalized(model)
    for release, path in names.items():
        if release in value:
            return [item for item in candidates if item[2] == path]
    version_pattern = r"_v(\d+(?:_\d+)*)_frozen$"

    def version(item):
        match = re.search(version_pattern, item[2].name.casefold())
        return tuple(map(int, match[1].split("_"))) if match else ()

    latest = max(map(version, candidates))
    return [item for item in candidates if version(item) == latest]


def helper_model(value, names=()):
    name = PureWindowsPath(str(value)).stem.casefold()
    return bool(re.match(r"^(?:fill|marker|reference|shadow|ray(?:[_ -]|$)|sky(?:box|[_ ]|$))", name)
                or any(re.search(r"^(?:skybox|directionallight|ray_controller)$", n, re.I) for n in names))


def stage_model(value, model=None):
    names = model["names"] if model else ()
    if helper_model(value, names):
        return False
    if contains_name(PureWindowsPath(str(value)).stem + " " + " ".join(names),
                     ("stage", "circus", "ステージ", "舞台", "场景", "場景", "背景")):
        return True
    if any(re.match(r"^(?:stage|scenery|environment)(?:\W|$)", part, re.I)
           for part in PureWindowsPath(str(value)).parts[-3:-1]):
        return True
    return model is not None and len(model["bones"]) <= 2 and len(model["materials"]) >= 4


class Report:
    def __init__(self, target, project, gate):
        self.data = dict(schema_version=1, target=str(target), project=str(project), gate=gate,
                         findings=[], scenes=[], models=[], motions=[], audio=[], references=[])
        self.root = project
        self._references = set()

    def add(self, level, code, title, file, detail="", **evidence):
        self.data["findings"].append(dict(level=level, code=code, title=title, file=str(file),
                                          detail=detail, evidence=evidence))

    def ref(self, owner, location, raw, bases, level="block"):
        path, kind, candidates = resolve_ref(raw, bases)
        key = owner, location, raw, path, level
        if key not in self._references:
            self._references.add(key)
            evidence = dict(location=location, raw=raw, path_type=kind, resolved=str(path) if path else None,
                            candidates=list(map(str, candidates)))
            self.data["references"].append(dict(file=str(owner), **evidence))
            if path is None:
                if kind == "非本地路径":
                    title, severity = "离线未访问非本地引用", "warn"
                else:
                    title, severity = "失效路径", level
                tried = "；尝试 " + "、".join(map(str, candidates)) if candidates else ""
                self.add(severity, "missing_reference", title, owner,
                         f"{location} · {kind} · {raw}{tried}", **evidence)
        return path


def project_files(root, extensions, skip=SKIP_DIRS):
    for directory, dirs, files in os.walk(root, followlinks=False):
        folder = Path(directory)
        dirs[:] = sorted(name for name in dirs
                         if name.casefold() not in skip and local_path(folder / name)
                         and not (folder / name).is_symlink() and not (folder / name).is_junction())
        for name in sorted(files):
            path = folder / name
            if path.suffix.casefold() in extensions and is_file(path):
                yield path


def project_root(target):
    if target.is_dir():
        return target
    parent = target.parent
    if parent.name.casefold() in {"scenes", "project"}:
        return parent.parent
    return parent


def check_docs(report):
    for filename in DOCS:
        path = report.root / filename
        if not is_file(path):
            report.add("warn", "project_doc", f"缺少 {filename}", report.root)
            continue
        try:
            raw = path.read_bytes()
            source, encoding = decode(raw, "gbk")
            lines = sum(bool(line.strip()) for line in source.splitlines())
            if not lines:
                report.add("warn", "project_doc", f"{filename} 为空", path)
            else:
                report.add("pass", "project_doc", f"{filename} 可读", path,
                           f"{lines} 个非空行 / {len(raw)} B。", encoding=encoding)
        except OSError as exc:
            report.add("warn", "project_doc", f"{filename} 无法读取", path, str(exc))


def image_size(path):
    try:
        with path.open("rb") as file:
            data = file.read(32)
        if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
            return struct.unpack_from(">II", data, 16)
        if data.startswith(b"BM") and len(data) >= 26:
            if struct.unpack_from("<I", data, 14)[0] == 12:
                return struct.unpack_from("<HH", data, 18)
            return tuple(map(abs, struct.unpack_from("<ii", data, 18)))
        if data.startswith(b"DDS ") and len(data) >= 20:
            height, width = struct.unpack_from("<II", data, 12)
            return width, height
        if data.startswith((b"GIF87a", b"GIF89a")) and len(data) >= 10:
            return struct.unpack_from("<HH", data, 6)
        if path.suffix.casefold() == ".tga" and len(data) >= 18:
            return struct.unpack_from("<HH", data, 12)
    except OSError:
        return None
    return None


def check_model(report, path, referenced):
    try:
        model = read_pmx(path)
    except (OSError, ValueError) as exc:
        report.add("block" if referenced else "warn", "pmx_read", "PMX 解析失败", path, str(exc))
        return None
    before = len(report._references)
    textures = {}
    for slot, raw in enumerate(model["textures"]):
        if raw:
            target = report.ref(path, f"PMX 贴图表 [{slot}]", raw, (path.parent,), "block" if referenced else "warn")
            if target:
                textures[slot] = target
    character = role(path, model["names"])
    is_helper = helper_model(path, model["names"])
    is_stage = stage_model(path, model)
    kind = "辅助模型" if is_helper else "舞台" if is_stage else "角色候选"
    bone_names = {normalized(name) for pair in model["bones"] for name in pair}
    morph_names = {normalized(name) for pair in model["morphs"] for name in pair}
    bone_missing = [name for name in BONES if normalized(name) not in bone_names]
    morph_missing = [name for name in MORPHS if normalized(name) not in morph_names]
    info = dict(path=str(path), names=model["names"], role=character if kind == "角色候选" else None,
                kind=kind, referenced=referenced, material_slots=len(model["materials"]),
                bones_total=len(model["bones"]), morphs_total=len(model["morphs"]),
                texture_entries=len(model["textures"]), textures_found=len(textures))
    report.data["models"].append(info)
    report.add("pass" if len(textures) == len([raw for raw in model["textures"] if raw]) else "warn",
               "pmx_inventory", f"PMX 可读 · {kind}", path,
               f"{len(model['materials'])} 槽，{len(model['bones'])} 骨，{len(model['morphs'])} 表情，"
               f"{len(textures)}/{len(model['textures'])} 贴图表条目可解析。"
               + (" 工程引用。" if referenced else " 项目内源素材。"),
               external_references=len(report._references) - before)
    if kind == "角色候选" and (model["morphs"] or len(model["bones"]) > 5):
        display_name = model["names"][0] or path.stem
        info.update(bone_missing=bone_missing, morph_missing=morph_missing,
                    bones_matched=len(BONES) - len(bone_missing), bones_checked=len(BONES),
                    morphs_matched=len(MORPHS) - len(morph_missing), morphs_checked=len(MORPHS))
        for code, label, missing, names in (("pmx_bones", "准标准骨", bone_missing, BONES),
                                           ("pmx_morphs", "常用日文表情", morph_missing, MORPHS)):
            report.add("warn" if missing else "pass", code, f"{display_name} · {label}", path,
                       f"{len(names) - len(missing)}/{len(names)}"
                       + (f"，缺少 {'、'.join(missing)}。" if missing else "，检查名单全部匹配。"),
                       matched=[name for name in names if name not in missing], missing=missing)
    return model, textures


def inspect_accessory(report, path):
    try:
        with path.open("rb") as file:
            header = file.read(16)
            if header.startswith(b"xof ") and b"txt" in header:
                source, _ = decode(file.read())
            else:
                report.add("info", "x_textures", "X 附件贴图需复核", path,
                           "二进制、压缩 X 或未知 X 头部。")
                return
        for m in re.finditer(r'\bTextureFilename\s*\{\s*"([^"]+)"', source, re.I):
            report.ref(path, f"TextureFilename L{source.count(chr(10), 0, m.start()) + 1}",
                       m[1], (path.parent,))
    except OSError as exc:
        report.add("warn", "x_textures", "X 附件无法读取", path, str(exc))


def assess_character(report, emm, obj, raw, model_path, model, baselines, draft):
    if not baselines:
        return
    if helper_model(raw, model["names"] if model else ()) or stage_model(raw, model):
        return
    character = role(raw, model["names"] if model else ())
    if not character:
        return
    if not baselines.get(character):
        report.add("warn", "frozen_unverified", f"{character} 未匹配到基线 EMM", emm.path, f"{obj} · {raw}")
        return
    candidates = select_baselines(baselines[character], model_path or raw)
    outcomes = [(item, *baseline_delta(emm, obj, model_path, item, report.root)) for item in candidates]
    preference = {"front_fullbody": 0, "full_front": 0, "fullbody_f096": 1}
    best, changes, checked = min(
        outcomes,
        key=lambda item: (len(item[1]), min((order for name, order in preference.items()
                                             if name in item[0][0].path.stem), default=2), item[0][0].path),
    )
    slots = len(model["materials"]) if model else None
    expected_entry = best[0].objects[best[1]].value
    frozen_path = resolve_ref(expected_entry, (best[0].path.parent, best[2]))[0]
    frozen = None
    if model and frozen_path and frozen_path.suffix.casefold() == ".pmx":
        try:
            frozen = read_pmx(frozen_path)
        except (OSError, ValueError) as exc:
            report.add("block", "frozen_unverified", "封版模型材质顺序无法核对", frozen_path, str(exc))
    if frozen:
        frozen_names = [material["name"] for material in frozen["materials"]]
        names = [material["name"] for material in model["materials"]]
        if names != frozen_names:
            for index in range(max(len(names), len(frozen_names))):
                old = frozen_names[index] if index < len(frozen_names) else None
                new = names[index] if index < len(names) else None
                if old != new:
                    changes.append(dict(channel="PMX 材质顺序", slot=f"[{index}]", reason="改槽",
                                        expected=old, actual=new, expected_line=None, line=None))
    evidence = dict(character=character, object=obj, model=raw, baseline=str(best[0].path),
                    checked_bindings=checked, material_slots=slots, differences=changes)
    if changes:
        summary = "、".join(f"{reason} {count} 项" for reason, count in
                           Counter(item["reason"] for item in changes).items())
        level = "info" if draft and all(item["reason"] == "漏绑" for item in changes) else "block"
        scope = " 白底验源稿缺少 Ray 通道，供对照。" if level == "info" else ""
        report.add(level, "frozen_slots", f"{character} · 封版材质对账有差异", emm.path,
                   f"{obj}，{summary}。基线 {best[0].path}。{scope}", **evidence)
    else:
        report.add("pass", "frozen_slots", f"{character} · 封版材质对账通过", emm.path,
                   f"{obj}，{slots if slots is not None else '未知数量'} 个 PMX 材质槽，"
                   f"{checked} 项 EMM 基线记录。基线 {best[2].name}/{best[0].path.name}。", **evidence)


def assess_stage(report, emm, obj, model_path, parsed, gate):
    model, textures = parsed
    material_map = next((entries for section, entries in emm.sections.items()
                         if effect_channel(section) == "materialmap"), {})
    ao_map = next((entries for section, entries in emm.sections.items()
                   if effect_channel(section) == "ssaomap"), {})
    materials = model["materials"]
    if not materials:
        report.add("warn", "stage_slots", "舞台没有可核对的 PMX 材质槽", emm.path, f"{obj} · {model_path}")
        return
    slots, targets = [], Counter()
    ao_slots = 0
    for index, material in enumerate(materials):
        key = f"{obj}[{index}]"
        entry = material_map.get(key) or material_map.get(obj) or material_map.get("default")
        hidden = any(show_is_off(material_map.get(k)) for k in (obj + ".show", key + ".show"))
        raw = entry.value if entry else None
        path = resolve_ref(raw, (emm.path.parent, report.root))[0] if raw and binding_value(raw) else None
        if not hidden and path:
            targets[path] += 1
        ao = ao_map.get(key) or ao_map.get(obj) or ao_map.get("default")
        if ao and binding_value(ao.value) and not any(show_is_off(ao_map.get(k))
                                                     for k in (obj + ".show", key + ".show")):
            ao_slots += 1
        slots.append(dict(slot=index, name=material["name"], line=entry.line if entry else None,
                          fx=str(path) if path else None, raw=raw, hidden=hidden,
                          origin="显式" if key in material_map else "继承",
                          diffuse_alpha=round(material["diffuse"][3], 4), texture_index=material["texture"]))
    count = sum(not slot["hidden"] for slot in slots)
    generic = max((n for p, n in targets.items() if p.name.casefold() == "material_2.0.fx"), default=0)
    ratio = generic / max(count, 1)
    summary = "、".join(f"{path.name} × {n}" for path, n in targets.most_common()) or "无可读取 FX"
    detail = (f"{obj}，{len(slots)} 槽，{sum(s['origin'] == '显式' for s in slots)} 槽显式绑定，"
              f"有效 {sum(targets.values())}/{count} 槽，{len(targets)} 种 FX（{summary}）；"
              f"同一原版 material_2.0.fx {generic}/{count}（{ratio:.1%}）。")
    level = ("block" if gate >= 2 else "warn") if ratio > .8 else (
        "warn" if generic or len(targets) < 2 or sum(targets.values()) < count else "pass")
    report.add(level, "stage_slots", "舞台材质大类与单一原版 FX 占比", emm.path, detail,
               object=obj, model=str(model_path), slots=slots, generic_ratio=ratio)
    for path, used in targets.items():
        if path.name.casefold() == "material_2.0.fx":
            continue
        shader = read_shader(path)
        scale = macro_value("ALBEDO_MAP_APPLY_SCALE", shader.macros)
        albedo = shader.constants.get("albedo")
        values = scalar_or_vector(albedo[0]) if albedo else None
        if values is None or scale == "ALBEDO_MAP_APPLY_SCALE" or (albedo and albedo[3]):
            level = "warn"
        elif scale != "1" or any(not .28 <= value <= .38 for value in values):
            level = "block" if gate >= 2 else "warn"
        else:
            level = "pass"
        evidence = "、".join(str(s["slot"]) for s in slots if s["fx"] == str(path) and not s["hidden"])
        report.add(level, "stage_albedo", "舞台压光参数", path,
                   f"{emm.path.name} · {obj} 槽 {evidence}（{used} 槽），"
                   f"ALBEDO_MAP_APPLY_SCALE={scale if scale != 'ALBEDO_MAP_APPLY_SCALE' else '未定位'}，"
                   f"albedo={albedo[0] if albedo else '未定位'}，参考 1 / 0.28–0.38。",
                   slots=evidence, albedo=values, scale=scale, line=albedo[2] if albedo else None,
                   definition=str(albedo[1]) if albedo else None)
        emissive = shader.constants.get("emissiveIntensity")
        emit_enabled = macro_value("EMISSIVE_ENABLE", shader.macros)
        intensity = scalar_or_vector(emissive[0]) if emissive else None
        if emit_enabled not in {"0", "EMISSIVE_ENABLE"}:
            report.add("warn" if not intensity or max(intensity) >= .35 else "info", "stage_emissive",
                       "舞台自发光已启用", path,
                       f"{emm.path.name} · {obj} 槽 {evidence}，EMISSIVE_ENABLE={emit_enabled}，"
                       f"emissiveIntensity={emissive[0] if emissive else '未定位'}。"
                       "0.35 为静态复查参考，贴图烘焙假光与亮度需看画面。",
                       line=emissive[2] if emissive else None)
    dimensions = {str(path): size for path in sorted(set(textures.values())) if (size := image_size(path))}
    small = {p: size for p, size in dimensions.items() if max(size) < 128}
    alpha_slots = [slot["slot"] for slot in slots if slot["diffuse_alpha"] < .999]
    alpha_fx = [path.name for path in targets
                if macro_value("ALPHA_MAP_FROM", read_shader(path).macros) not in {"0", "ALPHA_MAP_FROM"}]
    report.add("info", "stage_visual_review", "舞台透明、接地与贴图精度线索", emm.path,
               f"{obj}，PMX 半透明槽 {alpha_slots or '无'}，读取 Alpha 的 FX {alpha_fx or '未识别'}，"
               f"SSAOMap 显式或继承绑定 {ao_slots}/{len(slots)} 槽，"
               f"读取 {len(dimensions)}/{len(set(textures.values()))} 张模型贴图尺寸，"
               f"最长边小于 128 px 的有 {len(small)} 张。"
               "假光、主色数、实际接地与透明排序、角色与背景精度匹配需看图。",
               object=obj, alpha_slots=alpha_slots, alpha_fx=alpha_fx, ao_slots=ao_slots,
               dimensions=dimensions, small_textures=small)


def check_shader(report, entry, scanned):
    if entry in scanned:
        return
    scanned.add(entry)
    shader = read_shader(entry)
    for file, line, raw, bases, source, uncertain in shader.refs:
        path = report.ref(file, f"{entry.name} → {source} L{line}", raw, bases, "warn" if uncertain else "block")
        if path and source == "DefaultEffect":
            check_shader(report, path, scanned)
    if shader.unknown:
        report.add("warn", "fx_partial", "FX 静态条件或包含链待核对", entry,
                   f"{len(shader.unknown)} 处无法确定启用状态。", locations=shader.unknown)


def check_ray(report, scene, roots, gate):
    for entry in sorted(roots):
        shader = read_shader(entry)
        values = {}
        for name in RAY_MACROS:
            if name in shader.definitions:
                path, line, guessed = shader.definitions[name]
                value = macro_value(name, shader.macros)
                values[name] = dict(value=value, file=str(path), line=line, uncertain=guessed)
        configs = {str(path) for owner, _, raw, bases, _, _ in shader.refs
                   if (path := resolve_ref(raw, bases)[0]) and config_name(path)}
        if config_name(entry):
            configs.add(str(entry))
        if not configs and not values:
            report.add("warn", "ray_config", "未定位 Ray 配置", entry, f"{scene.name} · 从当前 Ray 效果入口追踪。")
            continue
        aa = values.get("AA_QUALITY")
        if aa:
            try:
                aa_value = condition(aa["value"], shader.macros) if not aa["uncertain"] else None
            except (ValueError, ArithmeticError, RecursionError):
                aa_value = None
        else:
            aa_value = None
        # A missing or unsupported value never becomes a green AA check.
        level = "warn" if aa_value is None else "info"
        if gate in (1, 2) and aa_value is not None:
            level = ("block" if gate == 2 else "warn") if aa_value == 0 else "pass"
        compact = "、".join(f"{name}={meta['value']}" for name, meta in values.items()) or "无可读宏"
        if aa_value is None:
            title = "Ray 抗锯齿值待确认"
        elif aa_value == 0 and gate in (1, 2):
            title = "预览 Ray 抗锯齿关闭"
        else:
            title = "Ray 配置与抗锯齿"
        file = aa["file"] if aa else entry
        where = f"AA 定义 L{aa['line']}；" if aa else ""
        report.add(level, "ray_config", title, file, f"{scene.name} · {where}{compact}。",
                   scene=str(scene), entry=str(entry), configs=sorted(configs), macros=values,
                   aa_quality=aa_value, absent_macros=[name for name in RAY_MACROS if name not in values])


def is_ray_entry(path, accessory=False):
    if config_name(path) or path.name.casefold().startswith("ray"):
        return True
    if not accessory or path.suffix.casefold() != ".fx":
        return False
    shader = read_shader(path)
    return "AA_QUALITY" in shader.definitions or any(
        config_name(PureWindowsPath(raw)) for _, _, raw, _, source, _ in shader.refs if source == "include"
    )


def scope_state(path):
    name = path.stem.casefold()
    match = re.search(r"(?:^|[_-])gate(\d)(?:[_-]r(\d+))?(?:[_-]|$)", name)
    return (int(match[1]), int(match[2] or 0)) if match else None


def check_motion(report, path):
    try:
        motion = read_vmd(path)
    except (OSError, ValueError) as exc:
        report.add("warn", "vmd_read", "VMD 解析失败", path, str(exc))
        return None
    report.data["motions"].append(dict(path=str(path), **motion))
    counts = motion["counts"]
    maximum = motion["max_frame"]
    duration = motion["duration_seconds"]
    detail = (f"最大帧 F{maximum}（{maximum / 30:.6f} s），含末帧 {maximum + 1} 帧 / {duration:.6f} s。"
              if maximum is not None else "没有关键帧。")
    report.add("pass" if maximum is not None else "warn", "vmd_keys", "VMD 帧数与轨道", path,
               detail + f" 骨骼 {counts.get('bone', 0):,} 键、表情 {counts.get('morph', 0):,} 键、"
               f"相机 {counts.get('camera', 0):,} 键。",
               counts=counts, max_frame=maximum, duration_seconds=duration,
               first_frames=motion["first_frames"], last_frames=motion["last_frames"])
    if counts.get("bone"):
        first = motion["first_major_keys_frame"]
        early = motion["early_motion"]
        if early:
            finding = early[0]
            level, title = "warn", "动作前 30 帧存在明显变化"
            example = (f"{finding['bone']} F{finding['baseline_frame']}→F{finding['frame']}，"
                       f"位移 {finding['translation']:.3f} MMD 单位，转角 {finding['rotation_degrees']:.2f}°。"
                       f"共 {len(early)} 条主要骨轨触发。")
        elif first is None:
            level, title, example = "warn", "VMD 预热证据不足", "未识别到名单中的主要骨轨。"
        elif first >= WARMUP_FRAMES:
            level, title, example = "pass", "VMD 主要骨轨有前置空档", f"第一个主要骨键位于 F{first}。"
        else:
            level, title, example = "info", "前 30 帧未读到大动作键", f"第一个主要骨键位于 F{first}。"
        report.add(level, "vmd_warmup", title, path,
                   example + f" 对 F0–29 主要骨关键帧与该轨首键比较，位移 ≥{WARMUP_MOVE:g} 或"
                   f"旋转 ≥{WARMUP_DEGREES:g}°即提示；规范预留 30–60 帧，物理仍需试播确认。",
                   first_major_keys_frame=first, early_motion=early)
    return motion


@cache
def executable(name):
    env_key = f"{name.upper()}_BIN"
    if env_path := os.environ.get(env_key):
        if is_file(Path(env_path)):
            return env_path
    if path := shutil.which(name):
        return path
    if name == "ffmpeg":
        try:
            import imageio_ffmpeg
            bundled = imageio_ffmpeg.get_ffmpeg_exe()
            if bundled and is_file(Path(bundled)):
                return bundled
        except Exception:
            pass
    raise ValueError(f"找不到 {name}，请先安装 FFmpeg 并加入 PATH，或设置环境变量 {env_key}")


def run_media(args, timeout=120):
    result = subprocess.run(args, capture_output=True, timeout=timeout, check=False)
    if result.returncode:
        message = result.stderr.decode("utf-8", "replace").strip()
        raise ValueError(f"{Path(args[0]).name} 退出码 {result.returncode}：{message[-1200:]}")
    return result


def leading_silence(log, duration, rate):
    # Some Windows builds print "invalid param" for a zero start. The end and
    # duration fields still give the start of the first detected quiet interval.
    match = re.search(r"silence_end:\s*([\d.eE+-]+)\s*\|\s*silence_duration:\s*([\d.eE+-]+)", log)
    tolerance = 1 / rate
    if match:
        end, length = map(float, match.groups())
        return min(duration, end) if abs(end - length) <= tolerance else 0.0
    match = re.search(r"silence_start:\s*([\d.eE+-]+)", log)
    return duration if match and abs(float(match[1])) <= tolerance else 0.0


def check_audio(report, path, motions, scenes):
    try:
        ffmpeg, ffprobe = executable("ffmpeg"), executable("ffprobe")
        probe = run_media([ffprobe, "-v", "error", "-protocol_whitelist", "file", "-select_streams", "a:0",
                           "-show_entries", "stream=duration,sample_rate,channels,start_time:format=duration",
                           "-of", "json", str(path)])
        data = json.loads(probe.stdout)
        stream = data.get("streams", [{}])[0]
        stream_duration = stream.get("duration")
        duration = float(stream_duration if stream_duration not in (None, "", "N/A") else data["format"]["duration"])
        rate, channels = int(stream["sample_rate"]), int(stream["channels"])
        if not math.isfinite(duration) or duration < 0 or rate < 1:
            raise ValueError("音频流时长或采样率无效")
        raw_start = stream.get("start_time")
        start_time = float(raw_start) if raw_start not in (None, "", "N/A") else 0.0
        if not math.isfinite(start_time):
            raise ValueError("音频流起点无效")
        silence = run_media([ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-xerror",
                             "-protocol_whitelist", "file,pipe", "-i", str(path), "-map", "0:a:0",
                             "-af", "asetpts=PTS-STARTPTS,silencedetect=noise=-50dB:d=0.02", "-f", "null", "-"])
        log = silence.stderr.decode("utf-8", "replace")
        leading = leading_silence(log, duration, rate)
    except (OSError, ValueError, IndexError, KeyError, subprocess.TimeoutExpired) as exc:
        report.add("warn", "audio_read", "音频检查未完成", path, str(exc))
        return
    info = dict(path=str(path), duration_seconds=duration, sample_rate=rate, channels=channels,
                stream_start_seconds=start_time, leading_silence_seconds=leading,
                silence_dbfs=-50, silence_min_seconds=.02, comparisons=[])
    report.data["audio"].append(info)
    report.add("warn" if leading >= .02 or abs(start_time) >= .02 else "pass",
               "audio_start", "音频时长、采样率与起点", path,
               f"{duration:.6f} s，{rate:,} Hz，{channels} 声道；"
               f"流起点 {start_time:.6f} s，"
               + (f"开头静音 {leading:.6f} s" if leading else "未检出达到阈值的开头静音")
               + "（−50 dBFS，连续 ≥20 ms）。",
               duration_seconds=duration, sample_rate=rate, channels=channels,
               stream_start_seconds=start_time, leading_silence_seconds=leading)
    explicit = [scene for scene in scenes if str(path) in scene.get("audio", [])]
    scene_spans = [((scene["pmm_data"]["max_frame"] + 1) / 30, scene["pmm"])
                   for scene in explicit if scene["pmm_data"]["max_frame"] is not None]
    action_exists = any(motion["action_max_frame"] is not None for motion in motions.values())
    for motion_path, motion in motions.items():
        maximum = motion["action_max_frame"]
        if maximum is not None:
            kind = "动作 VMD"
        elif motion["counts"].get("camera"):
            maximum, kind = motion["last_frames"]["camera"], "相机 VMD"
        else:
            continue
        seconds = (maximum + 1) / 30
        delta = duration - seconds
        warn = abs(delta) > 1 / 30 and (kind == "动作 VMD" or not action_exists)
        info["comparisons"].append(dict(file=str(motion_path), kind=kind, max_frame=maximum,
                                        duration_seconds=seconds, difference_seconds=delta))
        report.add("warn" if warn else "pass" if kind == "动作 VMD" else "info",
                   "audio_vmd_duration", f"音频与{kind}的时长差", path,
                   f"{motion_path.name} F{maximum}（含末帧 {seconds:.6f} s），音频减 VMD {delta:+.6f} s。"
                   + (" 相机末键之后可延用。" if kind == "相机 VMD" and action_exists else ""),
                   motion=str(motion_path), difference_seconds=delta, duration_seconds=seconds)
    for seconds, pmm in scene_spans:
        delta = duration - seconds
        report.add("warn" if abs(delta) > 1 / 30 else "pass", "audio_pmm_duration",
                   "音频与 PMM 内嵌键跨度", path,
                   f"{Path(pmm).name} 含末帧 {seconds:.6f} s，音频减 PMM {delta:+.6f} s。"
                   " 按 30 fps 比较文件时间，节拍与画面同步需播放复核。",
                   scene=pmm, duration_seconds=seconds, difference_seconds=delta)
    if not info["comparisons"] and not scene_spans:
        report.add("info", "audio_vmd_duration", "音频缺少可比较的时间轴", path)


def emms_and_pmms(target, inventory):
    if not target.is_dir():
        pmm = target.with_suffix(".pmm")
        emm = target.with_suffix(".emm")
        return [(pmm if is_file(pmm) else None, emm if is_file(emm) else None)]
    pairs = {}
    for path in inventory:
        if path.suffix.casefold() in {".pmm", ".emm"}:
            paths = pairs.setdefault(path.with_suffix(""), [None, None])
            paths[int(path.suffix.casefold() == ".emm")] = path
    return [(paths[0], paths[1]) for paths in pairs.values()]


def inspect_scenes(report, pairs):
    contexts = []
    all_models = set()
    all_audio = set()
    all_vmd = set()
    accessories = set()
    for pmm_path, emm_path in pairs:
        scene = dict(pmm=str(pmm_path) if pmm_path else None, emm=str(emm_path) if emm_path else None,
                     version_gate=scope_state(pmm_path or emm_path), audio=[], vmd=[])
        report.data["scenes"].append(scene)
        emm = None
        scene_models = {}
        effects = set()
        ray_roots = set()
        pmm_models = set()
        if pmm_path:
            try:
                pmm = read_pmm(pmm_path, report.root)
                scene["pmm_data"] = pmm
                w, h = pmm["size"]
                maximum = pmm["max_frame"]
                detail = (f"{w}×{h}，相机 {pmm['camera_keys']} 键（含初始记录），"
                          f"内嵌最大帧 F{maximum}。" if maximum is not None else f"PMM {pmm['version']}。")
                report.add("warn" if pmm["tail_problem"] else "pass", "pmm_read", "PMM 结构与内嵌时间轴",
                           pmm_path, detail + (f" 附加字段覆盖受限：{pmm['tail_problem']}" if pmm["tail_problem"] else ""))
                for raw, where in pmm["refs"]:
                    path = report.ref(pmm_path, where, raw, (pmm_path.parent, report.root))
                    if path:
                        suffix = path.suffix.casefold()
                        if suffix == ".pmx":
                            pmm_models.add(path)
                        elif suffix == ".x":
                            accessories.add(path)
                        elif suffix in AUDIO:
                            all_audio.add(path)
                            if str(path) not in scene["audio"]:
                                scene["audio"].append(str(path))
                        elif suffix == ".vmd":
                            all_vmd.add(path)
                            if str(path) not in scene["vmd"]:
                                scene["vmd"].append(str(path))
                        elif suffix in EFFECTS:
                            effects.add(path)
                            if is_ray_entry(path):
                                ray_roots.add(path)
                all_models.update(pmm_models)
            except (OSError, ValueError) as exc:
                report.add("block", "pmm_read", "PMM 解析失败", pmm_path, str(exc))
        if not emm_path:
            report.add("block" if report.data["gate"] >= 2 else "warn", "emm_missing", "缺少同名 EMM",
                       pmm_path, "封版角色、舞台与 Ray 绑定无法核对。")
        else:
            try:
                emm = read_emm(emm_path)
                scene["emm_encoding"] = emm.encoding
                scene["emm_bindings"] = {
                    obj: dict(path=record.value, line=record.line,
                              channels={channel: {
                                  key: dict(value=entry.value, line=entry.line)
                                  for (entry_channel, key), entry in bindings.items() if entry_channel == channel
                              } for channel in sorted({channel for channel, _ in bindings})})
                    for obj, record in emm.objects.items() if (bindings := emm.bindings(obj)) or record.value
                }
                report.add("warn" if emm.anomalies or not emm.objects else "pass",
                           "emm_read", "EMM 对象与通道已读取", emm_path,
                           f"{emm.encoding}，{len(emm.objects)} 个对象，"
                           f"{sum(effect_channel(section) is not None for section in emm.sections)} 个效果通道。",
                           anomalies=emm.anomalies)
                for section, entries in emm.sections.items():
                    for key, record in entries.items():
                        raw = record.value
                        channel = effect_channel(section)
                        if not binding_value(raw) or (section != "object" and key.endswith(".show")):
                            continue
                        suffix = ntpath.splitext(raw)[1].casefold()
                        if suffix not in MODELS | EFFECTS | MEDIA:
                            if section == "object" and key.startswith(("acs", "pmd")):
                                report.add("warn", "emm_object", "EMM 对象格式待核对", emm_path,
                                           f"L{record.line} {key} = {raw}")
                            continue
                        path = report.ref(emm_path, f"{channel or section} {key} L{record.line}", raw,
                                          (emm_path.parent, report.root))
                        if section == "object" and suffix in {".pmx", ".pmd"}:
                            scene_models[key] = raw, path
                        if not path:
                            continue
                        if suffix == ".pmx":
                            all_models.add(path)
                        elif suffix == ".x":
                            accessories.add(path)
                        elif suffix in EFFECTS:
                            effects.add(path)
                            if config_name(path) or (channel == "main" and is_ray_entry(path, key.startswith("acs"))):
                                ray_roots.add(path)
                        elif suffix in AUDIO:
                            all_audio.add(path)
                            if str(path) not in scene["audio"]:
                                scene["audio"].append(str(path))
                        elif suffix == ".vmd":
                            all_vmd.add(path)
                            if str(path) not in scene["vmd"]:
                                scene["vmd"].append(str(path))
                if not any(effect_channel(section) for section in emm.sections):
                    report.add("warn", "emm_channels", "EMM 缺少效果通道", emm.path)
            except (OSError, ValueError) as exc:
                report.add("block", "emm_read", "EMM 解析失败", emm_path, str(exc))
        if pmm_models and emm is not None:
            emm_models = {path for _, path in scene_models.values() if path and path.suffix.casefold() == ".pmx"}
            if pmm_models != emm_models:
                report.add("block", "model_mismatch", "PMM 与 EMM 的 PMX 列表有差异", emm.path,
                           f"仅 PMM {len(pmm_models - emm_models)}，仅 EMM {len(emm_models - pmm_models)}。",
                           pmm_only=list(map(str, sorted(pmm_models - emm_models))),
                           emm_only=list(map(str, sorted(emm_models - pmm_models))))
            for path in sorted(pmm_models - emm_models):
                if role(path) and not helper_model(path) and not stage_model(path):
                    report.add("block", "frozen_unverified", "漏绑 · PMM 角色无对应 EMM 对象", emm.path, str(path))
        contexts.append((scene, emm, scene_models, effects, ray_roots))
    return contexts, all_models, all_audio, all_vmd, accessories


def audit(target, root, gate, baseline_dir=None, check_project_docs=False, referenced_only=False):
    report = Report(target, root, gate)
    report.data["referenced_only"] = referenced_only
    if referenced_only:
        # 单文件由 emms_and_pmms 直接找同名搭档，目录也只枚举场景入口。
        inventory = set(project_files(root, {".pmm", ".emm"})) if target.is_dir() else set()
    else:
        inventory = set(project_files(root, {".pmm", ".emm", ".pmx", ".vmd"} | AUDIO))
    pairs = emms_and_pmms(target, sorted(inventory))
    if not pairs:
        report.add("block", "project_files", "未发现 PMM 或 EMM 工程文件", target)
    if check_project_docs:
        check_docs(report)
    baselines = load_baselines(report, baseline_dir)
    contexts, all_models, all_audio, all_vmd, accessories = inspect_scenes(report, pairs)
    main_audio = set(all_audio)
    all_audio.update(path for path in inventory if path.suffix.casefold() in AUDIO)
    all_vmd.update(path for path in inventory if path.suffix.casefold() == ".vmd")
    if target.is_dir():
        extra_models = {path for path in inventory if path.suffix.casefold() == ".pmx"} - all_models
    else:
        extra_models = set()
    models = {path: check_model(report, path, path in all_models) for path in sorted(all_models | extra_models)}
    scanned = set()
    for scene, emm, scene_models, effects, ray_roots in contexts:
        for entry in sorted(effects):
            check_shader(report, entry, scanned)
        if not emm:
            continue
        stage_count = 0
        scene_gate = (scene["version_gate"] or (gate, 0))[0]
        phase = gate if not target.is_dir() else min(scene_gate, gate)
        draft = phase <= 1 and not ray_roots and not any(effect_channel(s) == "materialmap" for s in emm.sections)
        for obj, (raw, path) in scene_models.items():
            parsed = models.get(path)
            if stage_model(raw, parsed[0] if parsed else None):
                stage_count += 1
                if parsed:
                    assess_stage(report, emm, obj, path, parsed, phase)
                else:
                    report.add("warn", "stage_unverified", "舞台槽位无法核对", emm.path, f"{obj} · {raw}")
            else:
                assess_character(report, emm, obj, raw, path, parsed[0] if parsed else None, baselines, draft)
        if not stage_count:
            report.add("warn" if phase >= 2 else "info", "stage_unverified",
                       "未识别到舞台对象", emm.path, "按模型名、路径、PMX 骨与材质数量识别。")
        if ray_roots:
            check_ray(report, emm.path, ray_roots, phase)
        else:
            report.add("warn" if phase >= 2 else "info", "ray_config", "未发现当前工程引用的 Ray 配置入口",
                       emm.path, "检查了 EMM Main 与已知 PMM/EMM 配置引用。")
    for path in sorted(accessories):
        inspect_accessory(report, path)
    refs = report.data["references"]
    if refs:
        missing = sum(item["resolved"] is None for item in refs)
        report.add("info" if missing else "pass", "reference_summary", "外部引用路径汇总", target,
                   f"{len(refs) - missing}/{len(refs)} 项可解析，包含 PMM、EMM、FX、模型贴图与文本 X 的可读引用。",
                   checked=len(refs), unresolved=missing)
    motions = {path: motion for path in sorted(all_vmd) if (motion := check_motion(report, path))}
    pmm_scenes = [scene for scene, *_ in contexts if "pmm_data" in scene]
    for path in sorted(all_audio):
        if main_audio and path not in main_audio:
            report.add("info", "audio_scope", "项目内备用音频候选", path)
        candidates = motions
        if referenced_only:
            # 同一音频可能被多个场景共享，只比较至少有一场共同引用的动作。
            shared = {vmd for scene, *_ in contexts if str(path) in scene["audio"] for vmd in scene["vmd"]}
            candidates = {p: motion for p, motion in motions.items() if str(p) in shared}
        check_audio(report, path, candidates, pmm_scenes)
    if not all_vmd:
        title = "未解析到已引用的独立 VMD，未核验独立动作" if referenced_only else "未发现独立 VMD 文件"
        report.add("info", "vmd_missing", title, target, "PMM 内嵌动画另有记录。" if pmm_scenes else "")
    if not all_audio:
        title = "未解析到已引用的音频，未核验音频" if referenced_only else "未发现可读音频文件"
        report.add("info", "audio_missing", title, target)
    return report


def md_code(value):
    value = str(value).replace("\r", " ").replace("\n", " ")
    backticks = max((len(m[0]) for m in re.finditer(r"`+", value)), default=0) + 1
    fence = "`" * backticks
    return f"{fence} {value} {fence}" if backticks > 1 else f"{fence}{value}{fence}"


def markdown(data):
    counts = data["summary"]
    findings = data["findings"]
    lines = ["# MMD + Ray 渲前静态安检", "",
             f"**🔴 阻断 {counts['block']}　🟡 警告 {counts['warn']}　🟢 通过 {counts['pass']}**"
             f"　⚪ 记录 {counts['info']}", "",
             f"- 检查入口 {md_code(data['target'])}",
             f"- 项目根目录 {md_code(data['project'])}",
             f"- 检查级别 {data['gate']}，工程组 {len(data['scenes'])}，"
             "目录模式按文件名标记识别历史阶段。", "",
             "通过表示对应静态检查通过。接地、物理试播、透明排序与音画节拍仍需结合预览复核。", ""]
    if data.get("referenced_only"):
        lines.extend(["**仅检查场景引用**（--referenced-only） · 未引用的独立模型、VMD 和音频均未核验。"
                      "音频只与同一场景明确引用的动作比较，未记录路径的素材需另行确认。", ""])
    for level, heading in LEVELS.items():
        lines.extend([f"## {heading}（{counts[level]}）", ""])
        for item in (finding for finding in findings if finding["level"] == level):
            lines.append(f"- **{item['title']}** · {md_code(item['file'])}"
                         + (f" · {item['detail']}" if item["detail"] else ""))
            evidence = item["evidence"]
            differences = evidence.get("differences", [])
            for change in differences if level != "info" else differences[:6]:
                at = f" L{change['line']}" if change["line"] else ""
                baseline_at = f"（基线 L{change['expected_line']}）" if change["expected_line"] else ""
                lines.append(f"  - {change['channel']} {change['slot']}{at} · {change['reason']} ·"
                             f" 期望 {md_code(change['expected'] or '空')} {baseline_at} →"
                             f" 实际 {md_code(change['actual'] or '空')}")
            if level == "info" and len(differences) > 6:
                lines.append(f"  - 余下 {len(differences) - 6} 条槽位差异见 JSON。")
            if item["code"] == "stage_slots":
                for slot in evidence["slots"]:
                    if slot["hidden"] or not slot["fx"] or slot["raw"].casefold().endswith("material_2.0.fx"):
                        at = f" L{slot['line']}" if slot["line"] else ""
                        lines.append(f"  - 槽 [{slot['slot']}] {slot['name']}{at} · "
                                     f"{slot['origin']} · {md_code(slot['raw'] or '空')}"
                                     + (" · 通道隐藏" if slot["hidden"] else ""))
            for loc in evidence.get("locations", []) + evidence.get("anomalies", []):
                lines.append(f"  - {md_code(loc)}")
            if item["code"] == "model_mismatch":
                for key, label in (("pmm_only", "仅 PMM"), ("emm_only", "仅 EMM")):
                    if evidence[key]:
                        lines.append(f"  - {label} · " + "、".join(map(md_code, evidence[key])))
        lines.append("")
    status = "暂缓开渲" if counts["block"] else "待复核警告" if counts["warn"] else "静态检查通过"
    if data.get("referenced_only") and not counts["block"] and not counts["warn"]:
        status = "已检查的引用未见阻断，未覆盖项仍需复核"
    lines.extend(["## 渲前静态自检摘要", "",
                  f"- 工程 {md_code(data['target'])}｜检查级别 {data['gate']}｜{status}",
                  f"- 结果 阻断 {counts['block']} / 警告 {counts['warn']} / 通过 {counts['pass']}。"])
    for level in ("block", "warn"):
        items = [item for item in findings if item["level"] == level]
        for item in items[:6]:
            lines.append(f"- {LEVELS[level]} {item['title']} · {Path(item['file']).name} · {item['detail']}")
        if len(items) > 6:
            lines.append(f"- 另有 {len(items) - 6} 项{LEVELS[level][2:]}，见报告对应段落。")
    lines.extend(["- 口径 仅静态读取。接地、穿模、透明排序、画面色彩及音画节拍仍待成片或试播复核。", ""])
    return "\n".join(lines)


def report_page(data, index_bytes):
    # JSON 里的自定义字段未必出现在 Markdown 中，按实际写入的完整字节核对。
    digest = hashlib.sha256(index_bytes).hexdigest()
    return (markdown(data) + f"\n<!-- mmd-preflight v1 json-sha256={digest} -->\n").encode("utf-8")


def reusable_report(output, target):
    """默认路径只允许空位或同一目标的一对完整报告，残缺、改写或未知内容留在原地。"""
    index = output / "preflight_report.json"
    page = output / "preflight_report.md"
    if any(p.is_symlink() or p.is_junction() for p in (index, page)):
        return False
    if not index.exists() and not page.exists():
        return True
    if not index.is_file() or not page.is_file():
        return False
    try:
        index_bytes = index.read_bytes()
        data = json.loads(index_bytes)
        return (isinstance(data, dict) and data.get("schema_version") == 1 and data.get("target") == str(target)
                and page.read_bytes() == report_page(data, index_bytes))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return False


def checked_output(path, root, baseline_dir, automatic=False):
    if not local_path(path):
        raise ValueError("输出目录必须为本地路径。")
    if automatic and (path.is_symlink() or path.is_junction()):
        raise ValueError(f"默认报告目录不能是链接，请用 --out 指定其他位置：{path}")
    output = path.resolve()
    if not local_path(output) or output.is_relative_to(root) or (
        baseline_dir is not None and output.is_relative_to(baseline_dir)
    ):
        raise ValueError("报告必须写到工程与基线目录之外。")
    return output


@contextmanager
def default_report_directory(target, root, baseline_dir):
    base = checked_output(root.parent / "_preflight", root, baseline_dir, automatic=True)
    if base.exists() and not base.is_dir():
        raise ValueError(f"默认报告目录被文件占用，请用 --out 指定其他位置：{base}")
    token = hashlib.sha256(os.path.normcase(str(target)).encode("utf-8", "surrogatepass")).hexdigest()[:12]
    for number in count(0):
        candidate = base
        if number:
            suffix = "" if number == 1 else f"_{number}"
            candidate = checked_output(base / f"{target.name[:80]}_{token}{suffix}", root, baseline_dir,
                                       automatic=True)
        if candidate.exists() and not candidate.is_dir():
            continue
        candidate.mkdir(parents=True, exist_ok=True)
        # 先独占目录再判断归属，直到两份报告都写完。其他进程的占位一律绕开。
        reservation = candidate / ".preflight-writing"
        try:
            reservation.mkdir()
        except FileExistsError:
            continue
        try:
            if reusable_report(candidate, target):
                yield candidate
                return
        finally:
            reservation.rmdir()


def save_reports(report, output):
    data = report.data
    tally = Counter(item["level"] for item in data["findings"])
    data["summary"] = {key: tally[key] for key in LEVELS}
    index = (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    docs = {"preflight_report.md": report_page(data, index), "preflight_report.json": index}
    output.mkdir(parents=True, exist_ok=True)
    staged = []
    try:
        for name, contents in docs.items():
            with tempfile.NamedTemporaryFile(mode="wb", dir=output,
                                             prefix=".preflight-", delete=False) as file:
                staged.append((Path(file.name), output / name))
                file.write(contents)
        for source, target in staged:
            source.replace(target)
    finally:
        for source, _ in staged:
            source.unlink(missing_ok=True)
    return data["summary"]


def main(argv=None):
    parser = argparse.ArgumentParser(description="离线只读检查原生 MMD + Ray-MMD 工程的外部依赖、材质绑定、Ray 配置、骨骼表情与音画时长。")
    parser.add_argument("target", type=Path, help="项目目录或 .pmm/.emm 文件")
    parser.add_argument("--gate", type=int, choices=range(4), default=2, help="检查严格度级别（0–3，默认 2）")
    parser.add_argument("--out", type=Path, help="报告输出目录，默认项目同级 _preflight")
    parser.add_argument("--baseline-dir", type=Path, default=None, help="可选：角色封版基线 EMM 目录，用于跨工程比对材质绑定差异")
    parser.add_argument("--check-docs", action="store_true", help="可选：检查项目目录中的 README.md / 借物表.md")
    parser.add_argument("--referenced-only", action="store_true", help="只检查场景引用的模型、动作和音频，目录模式仍枚举所有 PMM/EMM")
    args = parser.parse_args(argv)
    try:
        if not local_path(args.target):
            parser.error("目标必须是本地工程路径。")
        target = args.target.resolve(strict=True)
        if not local_path(target) or not (target.is_dir() or (target.is_file() and
                                           target.suffix.casefold() in {".pmm", ".emm"})):
            parser.error("目标必须是本地项目目录或 .pmm/.emm 文件。")
        root = project_root(target)
        baseline_dir = None
        if args.baseline_dir is not None:
            if not local_path(args.baseline_dir):
                parser.error("基线目录必须为本地路径。")
            baseline_dir = args.baseline_dir.resolve(strict=True)
            if not local_path(baseline_dir) or not baseline_dir.is_dir():
                parser.error("基线路径必须是本地目录。")
        output = checked_output(args.out, root, baseline_dir) if args.out else None
        report = audit(target, root, args.gate, baseline_dir=baseline_dir, check_project_docs=args.check_docs,
                       referenced_only=args.referenced_only)
        if output is not None:
            counts = save_reports(report, output)
        else:
            with default_report_directory(target, root, baseline_dir) as output:
                counts = save_reports(report, output)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"安检执行失败：{exc}", file=sys.stderr)
        return 2
    scope = "仅检查场景引用 · " if args.referenced_only else ""
    print(f"{scope}级别 {args.gate} · 阻断 {counts['block']} / 警告 {counts['warn']} / 通过 {counts['pass']}")
    print(output / "preflight_report.md")
    print(output / "preflight_report.json")
    return int(bool(counts["block"]))


if __name__ == "__main__":
    sys.exit(main())
