#!/usr/bin/env python3
"""HT2 WAY Tool — viewer, JSON importer and exporter for Hard Truck 2 .WAY files.

The binary layout follows HT2_WAY_FORMAT.md.  It uses only the Python standard
library, preserves unknown chunks and writes a .bak copy when overwriting.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import shutil
import struct
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

CONTAINERS = {"WTWR", "GDAT", "GROM", "RNOD", "RSEG"}
COLORS = ("#1d4ed8", "#dc2626", "#059669", "#7c3aed", "#c2410c", "#0891b2", "#be123c")
MAP_COLORS = ("#2563eb", "#dc2626", "#059669", "#9333ea", "#d97706", "#0891b2")
ORIGINALS_FOLDER = "_way_originals"
ENDPOINT_TOLERANCE = 0.01
AUTO_SNAP_DISTANCE = 20.0
APP_VERSION = "1.3.0"


def app_resource(name: str) -> Path:
    """Return a bundled asset path both from source and from a PyInstaller EXE."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / name


def resample_polyline(points: list[list[float]], count: int) -> list[list[float]]:
    """Return ``count`` evenly-spaced points while preserving the path's shape."""
    if count < 2 or len(points) < 2:
        raise ValueError("Для пересчёта линии нужны минимум две точки")
    if len(points) == count:
        return [list(point) for point in points]
    lengths = [math.dist(first, second) for first, second in zip(points, points[1:])]
    total = sum(lengths)
    if total <= 0:
        return [list(points[0]) for _ in range(count)]
    targets = [total * position / (count - 1) for position in range(count)]
    result, segment, passed = [], 0, 0.0
    for target in targets:
        while segment < len(lengths) - 1 and target > passed + lengths[segment]:
            passed += lengths[segment]; segment += 1
        length = lengths[segment]
        ratio = 0.0 if length == 0 else (target - passed) / length
        start, end = points[segment], points[segment + 1]
        result.append([start[axis] + (end[axis] - start[axis]) * ratio for axis in range(3)])
    return result


def pad4(length: int) -> int:
    return (-length) & 3


@dataclass
class Chunk:
    tag: str
    payload: bytes = b""
    children: Optional[list["Chunk"]] = None

    def encode(self) -> bytes:
        payload = b"".join(x.encode() for x in self.children) if self.children is not None else self.payload
        return self.tag.encode("ascii") + struct.pack("<I", len(payload)) + payload + b"\0" * pad4(len(payload))


def parse_chunks(data: bytes, start: int = 0, end: Optional[int] = None) -> list[Chunk]:
    """Parse a complete, aligned range of chunks, rejecting malformed input."""
    end = len(data) if end is None else end
    chunks: list[Chunk] = []
    pos = start
    while pos < end:
        if pos + 8 > end:
            raise ValueError(f"Обрублен заголовок чанка по смещению 0x{pos:X}")
        raw_tag = data[pos:pos + 4]
        try:
            tag = raw_tag.decode("ascii")
        except UnicodeDecodeError as exc:
            raise ValueError(f"Не-ASCII тег по смещению 0x{pos:X}: {raw_tag!r}") from exc
        length = struct.unpack_from("<I", data, pos + 4)[0]
        payload_start, payload_end = pos + 8, pos + 8 + length
        padded_end = payload_end + pad4(length)
        if payload_end > end or padded_end > end:
            raise ValueError(f"Чанк {tag} выходит за пределы родителя (0x{pos:X})")
        payload = data[payload_start:payload_end]
        children = parse_chunks(payload) if tag in CONTAINERS else None
        chunks.append(Chunk(tag, b"" if children is not None else payload, children))
        pos = padded_end
    if pos != end:
        raise ValueError("Ошибка выравнивания чанков")
    return chunks


def walk(chunks: list[Chunk]):
    for chunk in chunks:
        yield chunk
        if chunk.children:
            yield from walk(chunk.children)


def child(chunk: Chunk, tag: str) -> Chunk:
    for item in chunk.children or []:
        if item.tag == tag:
            return item
    raise ValueError(f"В {chunk.tag} отсутствует обязательный чанк {tag}")


def remove_chunk(chunks: list[Chunk], target: Chunk) -> bool:
    """Remove one known chunk from its parent while preserving all others."""
    for index, chunk in enumerate(chunks):
        if chunk is target:
            del chunks[index]
            return True
        if chunk.children and remove_chunk(chunk.children, target):
            return True
    return False


def cstring(payload: bytes) -> str:
    return payload.split(b"\0", 1)[0].decode("cp1251", errors="replace")


def pack_cstring(value: str, previous_length: Optional[int] = None) -> bytes:
    raw = value.encode("cp1251") + b"\0"
    return raw + b"\0" * max(0, (previous_length or 0) - len(raw))


def finite(values: list[float], what: str) -> None:
    if not all(math.isfinite(v) for v in values):
        raise ValueError(f"{what}: координаты должны быть конечными числами")


def point_in_polygon(point: tuple[float, float], polygon: list[tuple[float, float]]) -> bool:
    """Return true for a point inside a freehand lasso (ray-casting test)."""
    inside = False
    px, py = point
    for index, (x1, y1) in enumerate(polygon):
        x2, y2 = polygon[index - 1]
        if (y1 > py) != (y2 > py) and px < (x2 - x1) * (py - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def orientation(a, b, c) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def segments_intersect(a, b, c, d) -> bool:
    """Strict-enough 2D intersection test for lasso/road-line selection."""
    ab_c, ab_d, cd_a, cd_b = orientation(a, b, c), orientation(a, b, d), orientation(c, d, a), orientation(c, d, b)
    return (ab_c == 0 or ab_d == 0 or (ab_c > 0) != (ab_d > 0)) and (cd_a == 0 or cd_b == 0 or (cd_a > 0) != (cd_b > 0))


@dataclass
class Node:
    chunk: Chunk
    name: str
    xyz: list[float]
    flag: int


@dataclass
class Segment:
    chunk: Chunk
    attr_a: int
    attr_value: float
    attr_b: int
    width_left: float
    width_right: float
    points: list[list[float]] = field(default_factory=list)


@dataclass
class Room:
    chunk: Chunk
    name: str
    segment_indexes: list[int] = field(default_factory=list)
    node_indexes: list[int] = field(default_factory=list)


class WayFile:
    def __init__(self, path: Path):
        self.path = path
        self.raw = path.read_bytes()
        self.root = parse_chunks(self.raw)
        if not self.root or self.root[0].tag != "WTWR":
            raise ValueError("Первый чанк должен быть WTWR")
        self.map_name = ""
        self.room_name = ""
        self.nodes: list[Node] = []
        self.segments: list[Segment] = []
        self.rooms: list[Room] = []
        self.segment_rooms: dict[int, int] = {}
        self._decode()

    def _decode(self) -> None:
        for chunk in walk(self.root):
            if chunk.tag == "MNAM":
                self.map_name = cstring(chunk.payload)
            elif chunk.tag == "RNAM":
                self.room_name = cstring(chunk.payload)
            elif chunk.tag == "RNOD":
                pos, flag = child(chunk, "POSN").payload, child(chunk, "FLAG").payload
                if len(pos) != 24 or len(flag) != 4:
                    raise ValueError("Некорректный размер POSN или FLAG")
                xyz = list(struct.unpack("<3d", pos)); finite(xyz, "RNOD")
                self.nodes.append(Node(chunk, cstring(child(chunk, "NNAM").payload), xyz, struct.unpack("<I", flag)[0]))
            elif chunk.tag == "RSEG":
                attr, width, vertices = child(chunk, "ATTR").payload, child(chunk, "WDTH").payload, child(chunk, "VDAT").payload
                if len(attr) != 16 or len(width) != 16 or len(vertices) < 4:
                    raise ValueError("Некорректный размер ATTR, WDTH или VDAT")
                count = struct.unpack_from("<I", vertices)[0]
                if len(vertices) != 4 + count * 24:
                    raise ValueError(f"VDAT: ожидается {4 + count * 24} байт, получено {len(vertices)}")
                points = [list(struct.unpack_from("<3d", vertices, 4 + index * 24)) for index in range(count)]
                for point in points: finite(point, "RSEG")
                attr_a, attr_value, attr_b = struct.unpack("<IdI", attr)
                width_left, width_right = struct.unpack("<2d", width)
                if width_left < 0 or width_right < 0:
                    raise ValueError("Ширина сегмента не может быть отрицательной")
                self.segments.append(Segment(chunk, attr_a, attr_value, attr_b, width_left, width_right, points))
        segment_by_chunk = {id(segment.chunk): index for index, segment in enumerate(self.segments)}
        node_by_chunk = {id(node.chunk): index for index, node in enumerate(self.nodes)}
        for chunk in walk(self.root):
            if chunk.tag != "GROM": continue
            room = Room(chunk, cstring(child(chunk, "RNAM").payload))
            room.segment_indexes = [segment_by_chunk[id(item)] for item in chunk.children or [] if item.tag == "RSEG" and id(item) in segment_by_chunk]
            room.node_indexes = [node_by_chunk[id(item)] for item in chunk.children or [] if item.tag == "RNOD" and id(item) in node_by_chunk]
            room_index = len(self.rooms); self.rooms.append(room)
            self.segment_rooms.update({segment_index: room_index for segment_index in room.segment_indexes})

    def _string_chunk(self, tag: str) -> Chunk:
        for chunk in walk(self.root):
            if chunk.tag == tag:
                return chunk
        raise ValueError(f"Не найден чанк {tag}")

    def validate(self) -> None:
        for node in self.nodes:
            finite(node.xyz, f"Узел {node.name}")
        for index, segment in enumerate(self.segments):
            if segment.width_left < 0 or segment.width_right < 0:
                raise ValueError(f"Сегмент {index}: ширина не может быть отрицательной")
            for point in segment.points:
                finite(point, f"Сегмент {index}")

    def sync(self) -> None:
        self.validate()
        name = self._string_chunk("MNAM"); name.payload = pack_cstring(self.map_name, len(name.payload))
        # A map can contain many GROM/RNAM pairs.  The GUI does not edit room
        # names, so never rewrite RNAM here: doing so would copy the last room
        # name into the first room and corrupt multi-room maps such as da.way.
        for node in self.nodes:
            text = child(node.chunk, "NNAM"); text.payload = pack_cstring(node.name, len(text.payload))
            child(node.chunk, "POSN").payload = struct.pack("<3d", *node.xyz)
            child(node.chunk, "FLAG").payload = struct.pack("<I", node.flag)
        for segment in self.segments:
            child(segment.chunk, "ATTR").payload = struct.pack("<IdI", segment.attr_a, segment.attr_value, segment.attr_b)
            child(segment.chunk, "WDTH").payload = struct.pack("<2d", segment.width_left, segment.width_right)
            child(segment.chunk, "VDAT").payload = struct.pack("<I", len(segment.points)) + b"".join(struct.pack("<3d", *point) for point in segment.points)

    def encode(self) -> bytes:
        self.sync()
        return b"".join(chunk.encode() for chunk in self.root)

    def is_dirty(self) -> bool:
        """Whether the in-memory document differs from the last source save."""
        return self.encode() != self.raw

    def save(self, target: Path, backup: bool = True) -> None:
        data = self.encode()
        if target.exists() and backup:
            shutil.copy2(target, target.with_suffix(target.suffix + ".bak"))
        target.write_bytes(data)
        # Verify the emitted file before claiming success.
        WayFile(target)
        if target.resolve() == self.path.resolve():
            self.raw = data

    def to_dict(self) -> dict:
        return {"format": "HT2-WAY experimental v1", "map_name": self.map_name, "room_name": self.room_name,
                "nodes": [{"name": n.name, "xyz": n.xyz, "flag": n.flag} for n in self.nodes],
                "segments": [{"attr_a": s.attr_a, "attr_value": s.attr_value, "attr_b": s.attr_b,
                              "width_left": s.width_left, "width_right": s.width_right, "points": s.points} for s in self.segments]}

    def apply_dict(self, data: dict) -> None:
        if data.get("format") not in (None, "HT2-WAY experimental v1"):
            raise ValueError("Это не JSON формата HT2-WAY experimental v1")
        nodes, segments = data.get("nodes"), data.get("segments")
        if not isinstance(nodes, list) or not isinstance(segments, list):
            raise ValueError("JSON должен содержать массивы nodes и segments")
        if len(nodes) != len(self.nodes) or len(segments) != len(self.segments):
            raise ValueError("Импорт не добавляет/удаляет сущности: число узлов и сегментов должно совпадать с шаблоном .way")
        self.map_name = str(data.get("map_name", self.map_name)); self.room_name = str(data.get("room_name", self.room_name))
        for node, incoming in zip(self.nodes, nodes):
            node.name = str(incoming["name"]); node.xyz = [float(x) for x in incoming["xyz"]]; node.flag = int(incoming["flag"])
            if len(node.xyz) != 3: raise ValueError("xyz узла должен состоять из трёх чисел")
        for segment, incoming in zip(self.segments, segments):
            segment.attr_a = int(incoming["attr_a"]); segment.attr_value = float(incoming["attr_value"]); segment.attr_b = int(incoming["attr_b"])
            segment.width_left = float(incoming["width_left"]); segment.width_right = float(incoming["width_right"])
            segment.points = [[float(x) for x in point] for point in incoming["points"]]
            if any(len(point) != 3 for point in segment.points): raise ValueError("Каждая точка сегмента должна состоять из трёх чисел")
        self.validate()

    def remove_node(self, index: int) -> Node:
        node = self.nodes[index]
        if not remove_chunk(self.root, node.chunk):
            raise ValueError("Не удалось найти RNOD в дереве чанков")
        return self.nodes.pop(index)

    def remove_segment(self, index: int) -> Segment:
        """Remove a whole RSEG and keep the decoded GROM indexes consistent."""
        segment = self.segments[index]
        if not remove_chunk(self.root, segment.chunk):
            raise ValueError("Не удалось найти RSEG в дереве чанков")
        self.segments.pop(index)
        self.segment_rooms.clear()
        for room_index, room in enumerate(self.rooms):
            room.segment_indexes = [segment_index - (segment_index > index)
                                    for segment_index in room.segment_indexes
                                    if segment_index != index]
            self.segment_rooms.update({segment_index: room_index for segment_index in room.segment_indexes})
        return segment

    def room_connections(self, tolerance: float = ENDPOINT_TOLERANCE) -> dict[int, set[int]]:
        """Undirected GROM neighbours inferred from coincident RSEG endpoints."""
        links = {index: set() for index in range(len(self.rooms))}
        endpoints = []
        for segment_index, segment in enumerate(self.segments):
            room_index = self.segment_rooms.get(segment_index)
            if room_index is not None and segment.points:
                endpoints.extend(((room_index, segment_index, segment.points[0]), (room_index, segment_index, segment.points[-1])))
        for index, (room_a, segment_a, point_a) in enumerate(endpoints):
            for room_b, segment_b, point_b in endpoints[index + 1:]:
                if room_a != room_b and segment_a != segment_b and math.dist(point_a, point_b) <= tolerance:
                    links[room_a].add(room_b); links[room_b].add(room_a)
        return links

    def suggest_98_replacements(self, tolerance: float = ENDPOINT_TOLERANCE) -> list[dict]:
        """Suggest local ordinary ATTR profiles for connected components of 98.

        A recommendation is emitted only when a component's boundary touches a
        non-98 segment with the same VDAT point count.  This avoids applying
        the ab/da 97-profile (four points) to their two-point 98 connectors.
        """
        special = [index for index, segment in enumerate(self.segments) if segment.attr_a == 98 and segment.points]
        adjacency = {index: set() for index in special}
        for pos, first in enumerate(special):
            for second in special[pos + 1:]:
                if any(math.dist(a, b) <= tolerance for a in (self.segments[first].points[0], self.segments[first].points[-1]) for b in (self.segments[second].points[0], self.segments[second].points[-1])):
                    adjacency[first].add(second); adjacency[second].add(first)
        components, remaining = [], set(special)
        while remaining:
            pending, component = [remaining.pop()], set()
            while pending:
                current = pending.pop()
                if current in component: continue
                component.add(current); remaining.discard(current); pending.extend(adjacency[current] - component)
            components.append(sorted(component))
        ordinary_endpoints = [(index, point) for index, segment in enumerate(self.segments) if segment.attr_a != 98 and segment.points for point in (segment.points[0], segment.points[-1])]
        suggestions = []
        for component in components:
            point_counts = {len(self.segments[index].points) for index in component}
            profiles = {}
            for special_index in component:
                for special_point in (self.segments[special_index].points[0], self.segments[special_index].points[-1]):
                    for ordinary_index, ordinary_point in ordinary_endpoints:
                        ordinary = self.segments[ordinary_index]
                        if len(ordinary.points) in point_counts and math.dist(special_point, ordinary_point) <= tolerance:
                            profile = (ordinary.attr_a, ordinary.attr_value, ordinary.attr_b)
                            profiles.setdefault(profile, set()).add(ordinary_index)
            if len(point_counts) == 1 and profiles:
                # The most frequently encountered matching local profile wins;
                # sorting makes equal cases deterministic and visible in UI.
                profile, neighbours = max(profiles.items(), key=lambda item: (len(item[1]), item[0]))
                suggestions.append({"segments": component, "point_count": next(iter(point_counts)), "profile": profile, "neighbours": sorted(neighbours), "reason": "Найден соседний обычный сегмент с тем же числом VDAT-точек."})
            else:
                suggestions.append({"segments": component, "point_count": ", ".join(map(str, sorted(point_counts))), "profile": None, "neighbours": [], "reason": "Нет однозначного соседнего обычного профиля с тем же числом VDAT-точек."})
        return suggestions

    def apply_98_replacements(self, suggestions: list[dict]) -> int:
        changed = 0
        for suggestion in suggestions:
            if suggestion["profile"] is None: continue
            attr_a, attr_value, attr_b = suggestion["profile"]
            for index in suggestion["segments"]:
                segment = self.segments[index]
                if (segment.attr_a, segment.attr_value, segment.attr_b) != suggestion["profile"]:
                    segment.attr_a, segment.attr_value, segment.attr_b = attr_a, attr_value, attr_b; changed += 1
        return changed

    def apply_external_98_prototype(self, prototype: Segment) -> dict[str, int]:
        """Copy a user-selected ordinary road profile to all 98 segments.

        VDAT is re-sampled along each target's own polyline to match the
        prototype's point count.  This never copies foreign coordinates.
        """
        profile = (prototype.attr_a, prototype.attr_value, prototype.attr_b)
        attrs_changed = points_resampled = 0
        for segment in self.segments:
            if segment.attr_a != 98: continue
            segment.attr_a, segment.attr_value, segment.attr_b = profile; attrs_changed += 1
            if len(segment.points) != len(prototype.points):
                segment.points = resample_polyline(segment.points, len(prototype.points)); points_resampled += 1
        self.validate()
        return {"attrs_changed": attrs_changed, "points_resampled": points_resampled}


def export_svg(way: WayFile, target: Path, size: int = 1400) -> None:
    points = [point for segment in way.segments for point in segment.points] + [node.xyz for node in way.nodes]
    if not points: raise ValueError("В файле нет точек для экспорта SVG")
    min_x, max_x = min(p[0] for p in points), max(p[0] for p in points)
    min_y, max_y = min(p[1] for p in points), max(p[1] for p in points)
    span, margin = max(max_x - min_x, max_y - min_y, 1.0), 32
    def xy(point): return margin + (point[0] - min_x) / span * (size - 2 * margin), margin + (max_y - point[1]) / span * (size - 2 * margin)
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" viewBox="0 0 {size} {size}">', '<rect width="100%" height="100%" fill="#ffffff"/>']
    for index, segment in enumerate(way.segments):
        if len(segment.points) > 1:
            vertex_string = " ".join(f"{x:.2f},{y:.2f}" for x, y in map(xy, segment.points))
            out.append(f'<polyline points="{vertex_string}" fill="none" stroke="{COLORS[index % len(COLORS)]}" stroke-width="2"><title>Segment {index}</title></polyline>')
    for node in way.nodes:
        x, y = xy(node.xyz); title = node.name.replace("&", "&amp;").replace("<", "&lt;")
        out.append(f'<circle cx="{x:.2f}" cy="{y:.2f}" r="4" fill="#111827"><title>{title}</title></circle>')
    out.append("</svg>")
    target.write_text("\n".join(out), encoding="utf-8")


def export_csv(way: WayFile, target: Path) -> None:
    with target.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.writer(stream); writer.writerow(["kind", "index", "name_or_point", "x", "y", "z", "flag", "attr_a", "attr_value", "attr_b", "width_left", "width_right"])
        for index, node in enumerate(way.nodes): writer.writerow(["node", index, node.name, *node.xyz, node.flag, "", "", "", "", ""])
        for index, segment in enumerate(way.segments):
            for point_index, point in enumerate(segment.points): writer.writerow(["segment_point", index, point_index, *point, "", segment.attr_a, segment.attr_value, segment.attr_b, segment.width_left, segment.width_right])


class WayApp:
    def __init__(self, initial: Optional[Path] = None):
        import tkinter as tk
        from tkinter import ttk
        self.tk, self.ttk = tk, ttk; self.way: Optional[WayFile] = None; self.selected: Optional[tuple[str, int]] = None
        self.documents: dict[Path, WayFile] = {}; self.current_path: Optional[Path] = None
        self.root = tk.Tk(); self.root.title(f"HT2 WAY Tool v{APP_VERSION}"); self.root.geometry("1380x850"); self.root.minsize(1000, 650)
        try:
            self.root.iconbitmap(default=str(app_resource("136.ico")))
        except tk.TclError:
            # The editor still works if a source-only launch does not have the
            # optional Windows icon; the EXE build includes it explicitly.
            pass
        self.lasso_mode = tk.BooleanVar(master=self.root, value=False); self.ignore_attr_differences = tk.BooleanVar(master=self.root, value=False); self.lock_line_editing = tk.BooleanVar(master=self.root, value=False)
        self.overlay_mode = tk.BooleanVar(master=self.root, value=False); self.map_offsets: dict[Path, tuple[float, float]] = {}
        self.lasso_points: list[tuple[float, float]] = []; self.lasso_selected: set[int] = set(); self.last_lasso_candidates: list[int] = []; self.selected_vertex: Optional[tuple[int, int]] = None
        self.status = tk.StringVar(master=self.root, value="Откройте .way файл. JSON импортируется в открытый файл-шаблон.")
        self._build(); self._bind();
        self.root.after_idle(self.show_map_hint)
        if initial: self.open_paths([initial])

    def _build(self):
        tk, ttk = self.tk, self.ttk
        menu = tk.Menu(self.root); file_menu = tk.Menu(menu, tearoff=False)
        file_menu.add_command(label="Открыть WAY…", command=self.open_dialog, accelerator="Ctrl+O")
        file_menu.add_command(label="Открыть несколько WAY…", command=self.open_many_dialog, accelerator="Ctrl+Shift+O"); file_menu.add_separator()
        file_menu.add_command(label="Импорт JSON…", command=self.import_json, accelerator="Ctrl+I")
        file_menu.add_command(label="Сохранить исходный файл", command=self.save_original, accelerator="Ctrl+S")
        file_menu.add_command(label="Сохранить все исходные файлы", command=self.save_all_originals, accelerator="Ctrl+Shift+S")
        file_menu.add_command(label="Сохранить как WAY…", command=self.save_as); file_menu.add_separator()
        file_menu.add_command(label="Экспорт JSON…", command=lambda: self.export("json")); file_menu.add_command(label="Экспорт SVG…", command=lambda: self.export("svg")); file_menu.add_command(label="Экспорт CSV…", command=lambda: self.export("csv")); file_menu.add_separator(); file_menu.add_command(label="Выход", command=self.root.destroy)
        menu.add_cascade(label="Файл", menu=file_menu); self.root.config(menu=menu)
        view_menu = tk.Menu(menu, tearoff=False); view_menu.add_command(label="Карта-подсказка", command=self.show_map_hint); menu.add_cascade(label="Вид", menu=view_menu)
        help_menu = tk.Menu(menu, tearoff=False)
        help_menu.add_command(label="Руководство и справочник…", command=self.open_help_dialog)
        help_menu.add_command(label="О программе…", command=self.open_about_dialog)
        menu.add_cascade(label="Справка", menu=help_menu)
        toolbar = ttk.Frame(self.root, padding=6); toolbar.pack(fill="x")
        for label, command in (("Открыть", self.open_dialog), ("Открыть несколько", self.open_many_dialog), ("Импорт JSON", self.import_json), ("Сохранить исходный", self.save_original), ("Сохранить все", self.save_all_originals), ("Сохранить как", self.save_as), ("JSON", lambda: self.export("json")), ("SVG", lambda: self.export("svg")), ("CSV", lambda: self.export("csv")), ("Вписать", self.fit)):
            ttk.Button(toolbar, text=label, command=command).pack(side="left", padx=(0, 6))
        self.summary = ttk.Label(toolbar, text="", foreground="#334155"); self.summary.pack(side="right")
        self.document_var = tk.StringVar(); self.document_picker = ttk.Combobox(toolbar, state="readonly", textvariable=self.document_var, width=38); self.document_picker.pack(side="right", padx=(0, 10)); self.document_picker.bind("<<ComboboxSelected>>", self.change_document)
        outer = ttk.Panedwindow(self.root, orient="horizontal"); outer.pack(fill="both", expand=True, padx=6, pady=(0, 6))
        left = ttk.Frame(outer); center = ttk.Frame(outer); right = ttk.Frame(outer); outer.add(left, weight=2); outer.add(center, weight=5); outer.add(right, weight=2)
        self.tabs = ttk.Notebook(left); self.tabs.pack(fill="both", expand=True)
        files_tab, node_tab, segment_tab = ttk.Frame(self.tabs), ttk.Frame(self.tabs), ttk.Frame(self.tabs); self.tabs.add(files_tab, text="Файлы"); self.tabs.add(node_tab, text="Узлы"); self.tabs.add(segment_tab, text="Сегменты")
        self.file_tree = ttk.Treeview(files_tab, columns=("name", "state"), show="headings", selectmode="browse"); self.file_tree.heading("name", text="Открытый файл"); self.file_tree.heading("state", text="Статус"); self.file_tree.column("name", width=180); self.file_tree.column("state", width=80, anchor="center"); self.file_tree.pack(fill="both", expand=True, padx=4, pady=4)
        file_actions = ttk.Frame(files_tab); file_actions.pack(fill="x", padx=4, pady=(0, 4))
        ttk.Checkbutton(file_actions, text="Показать все на карте", variable=self.overlay_mode, command=self.toggle_overlay_mode).pack(anchor="w", pady=(0, 4))
        ttk.Button(file_actions, text="Разложить участки заново", command=self.layout_open_maps).pack(fill="x", pady=(0, 4))
        ttk.Button(file_actions, text="Убрать из открытых", command=self.remove_document).pack(fill="x", pady=(0, 4))
        ttk.Button(file_actions, text="Восстановить выбранный", command=self.restore_selected_document).pack(fill="x", pady=(0, 4))
        ttk.Button(file_actions, text="Восстановить все из бэкапов", command=self.restore_all_documents).pack(fill="x")
        self.node_tree = ttk.Treeview(node_tab, columns=("name", "flag"), show="headings", selectmode="browse"); self.node_tree.heading("name", text="Имя"); self.node_tree.heading("flag", text="FLAG"); self.node_tree.column("name", width=230); self.node_tree.column("flag", width=60, anchor="center"); self.node_tree.pack(fill="both", expand=True)
        self.segment_tree = ttk.Treeview(segment_tab, columns=("points", "attr", "width"), show="headings", selectmode="browse");
        for key, title, width in (("points", "Точек", 60), ("attr", "ATTR", 105), ("width", "Ширина", 90)): self.segment_tree.heading(key, text=title); self.segment_tree.column(key, width=width, anchor="center")
        self.segment_tree.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(center, background="#f8fafc", highlightthickness=1, highlightbackground="#cbd5e1"); self.canvas.pack(fill="both", expand=True)
        ttk.Label(center, textvariable=self.status, anchor="w", padding=(6, 4)).pack(fill="x")
        ttk.Label(self.root, text=f"Создано Nodder & OpenAI  •  версия {APP_VERSION}", anchor="e", foreground="#64748b", padding=(8, 2, 10, 5)).pack(fill="x", side="bottom")
        ttk.Label(right, text="Свойства", font=("Segoe UI", 11, "bold")).pack(anchor="w", padx=8, pady=(8, 4)); self.form = ttk.Frame(right, padding=8); self.form.pack(fill="x")
        self.apply_button = ttk.Button(right, text="Применить изменения", command=self.apply_properties, state="disabled"); self.apply_button.pack(fill="x", padx=8, pady=8)
        line_tools = ttk.LabelFrame(right, text="Редактирование линии", padding=8); line_tools.pack(fill="x", padx=8, pady=(0, 8))
        ttk.Checkbutton(line_tools, text="Блокировать перемещение вершин", variable=self.lock_line_editing, command=self.toggle_line_lock).pack(anchor="w")
        self.remove_vertex_button = ttk.Button(line_tools, text="Удалить выбранную точку", command=self.remove_selected_vertex, state="disabled"); self.remove_vertex_button.pack(fill="x", pady=(6, 0))
        self.remove_segment_button = ttk.Button(line_tools, text="Удалить выбранный сегмент RSEG", command=self.remove_selected_segment, state="disabled"); self.remove_segment_button.pack(fill="x", pady=(5, 0))
        ttk.Label(line_tools, text="ПКМ + перетаскивание: сдвиг карты.\nShift + ПКМ: сдвиг выбранного файла в режиме совмещения.\nRSEG удаляется целиком только при снятой блокировке; RNOD удаляется целиком.", wraplength=245, foreground="#475569").pack(anchor="w", pady=(6, 0))
        room_tools = ttk.LabelFrame(right, text="Структура маршрутов", padding=8); room_tools.pack(fill="x", padx=8, pady=(0, 8))
        ttk.Button(room_tools, text="Комнаты GROM и переходы…", command=self.open_room_graph_dialog).pack(fill="x")
        self.bulk_frame = ttk.LabelFrame(right, text="Групповое изменение ATTR", padding=8); self.bulk_frame.pack(fill="x", padx=8, pady=(4, 8))
        group_actions = ttk.Frame(self.bulk_frame); group_actions.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 7))
        ttk.Button(group_actions, text="Группы ATTR…", command=self.open_attr_groups_dialog).grid(row=0, column=0, sticky="ew", padx=(0, 4), pady=(0, 4))
        ttk.Checkbutton(group_actions, text="Лассо", variable=self.lasso_mode, command=self.toggle_lasso).grid(row=0, column=1, sticky="w", pady=(0, 4))
        ttk.Checkbutton(group_actions, text="Игнорировать ATTR", variable=self.ignore_attr_differences, command=self.refresh_lasso_rule).grid(row=1, column=0, sticky="w")
        ttk.Button(group_actions, text="Сброс выделения", command=self.clear_lasso).grid(row=1, column=1, sticky="ew", padx=(4, 0))
        ttk.Button(group_actions, text="Проверка 98 и рекомендации…", command=self.open_98_analysis_dialog).grid(row=2, column=0, columnspan=2, sticky="ew", pady=(5, 0))
        group_actions.columnconfigure(0, weight=1); group_actions.columnconfigure(1, weight=1)
        self.bulk_summary = ttk.Label(self.bulk_frame, text="Лассо пока ничего не выбрало.", wraplength=245); self.bulk_summary.grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, 6))
        ttk.Label(self.bulk_frame, text="Новый attr_a").grid(row=2, column=0, sticky="w", pady=3); self.bulk_attr_a = tk.StringVar(); ttk.Entry(self.bulk_frame, textvariable=self.bulk_attr_a, width=16).grid(row=2, column=1, sticky="ew", pady=3)
        ttk.Label(self.bulk_frame, text="Новый attr_value").grid(row=3, column=0, sticky="w", pady=3); self.bulk_attr_value = tk.StringVar(); ttk.Entry(self.bulk_frame, textvariable=self.bulk_attr_value, width=16).grid(row=3, column=1, sticky="ew", pady=3)
        ttk.Label(self.bulk_frame, text="Новый attr_b").grid(row=4, column=0, sticky="w", pady=3); self.bulk_attr_b = tk.StringVar(); ttk.Entry(self.bulk_frame, textvariable=self.bulk_attr_b, width=16).grid(row=4, column=1, sticky="ew", pady=3)
        self.bulk_apply = ttk.Button(self.bulk_frame, text="Изменить выбранные", command=self.apply_bulk, state="disabled"); self.bulk_apply.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(7, 0)); self.bulk_frame.columnconfigure(1, weight=1)
        ttk.Label(right, text="Колесо: масштаб • ЛКМ: выбрать/перетащить точку\nРежим «Лассо»: обведите участки свободной линией и отпустите ЛКМ. В группу попадут только сегменты с одинаковой парой attr_a / attr_value.", wraplength=260, foreground="#475569", padding=8).pack(anchor="w")

    def _bind(self):
        self.root.bind_all("<Control-o>", lambda _: self.open_dialog()); self.root.bind_all("<Control-Shift-O>", lambda _: self.open_many_dialog()); self.root.bind_all("<Control-i>", lambda _: self.import_json()); self.root.bind_all("<Control-s>", lambda _: self.save_original()); self.root.bind_all("<Control-Shift-S>", lambda _: self.save_all_originals())
        self.node_tree.bind("<<TreeviewSelect>>", lambda _: self.select_tree("node")); self.segment_tree.bind("<<TreeviewSelect>>", lambda _: self.select_tree("segment")); self.file_tree.bind("<<TreeviewSelect>>", self.select_file_tree); self.canvas.bind("<Motion>", self.canvas_hover); self.canvas.bind("<Leave>", lambda _: self.clear_hover()); self.canvas.bind("<Button-1>", self.canvas_down); self.canvas.bind("<B1-Motion>", self.canvas_drag); self.canvas.bind("<ButtonRelease-1>", self.canvas_up); self.canvas.bind("<Button-3>", self.pan_down); self.canvas.bind("<B3-Motion>", self.pan_drag); self.canvas.bind("<ButtonRelease-3>", self.pan_up); self.canvas.bind("<MouseWheel>", self.canvas_wheel); self.canvas.bind("<Configure>", lambda _: self.redraw()); self.root.bind_all("<Escape>", lambda _: self.clear_lasso())

    def show_map_hint(self):
        """Open map.jpg as a non-editable visual reference in its own window."""
        map_path = app_resource("map.jpg")
        if not map_path.is_file(): return
        existing = getattr(self, "map_hint_window", None)
        if existing is not None and existing.winfo_exists():
            existing.deiconify(); existing.lift(); existing.focus_force(); return
        try:
            from PIL import Image, ImageTk
            image = Image.open(map_path)
            photo = ImageTk.PhotoImage(image)
        except Exception as exc:
            self.status.set(f"Не удалось открыть map.jpg: {exc}")
            return
        window = self.tk.Toplevel(self.root); window.title("Карта-подсказка — map.jpg"); window.transient(self.root)
        window.geometry(f"{image.width + 20}x{image.height + 45}")
        self.ttk.Label(window, text="Подсказка расположения участков (только просмотр)", padding=(8, 6)).pack(anchor="w")
        label = self.ttk.Label(window, image=photo); label.image = photo; label.pack(padx=8, pady=(0, 8))
        self.map_hint_window = window

    def reference_text(self, filename: str, fallback: str) -> str:
        """Load a bundled Russian reference document, with an in-app fallback."""
        try:
            return app_resource(filename).read_text(encoding="utf-8")
        except OSError:
            return fallback

    def add_reference_tab(self, notebook, title: str, text: str) -> None:
        frame = self.ttk.Frame(notebook); notebook.add(frame, text=title)
        scroll = self.ttk.Scrollbar(frame, orient="vertical")
        viewer = self.tk.Text(frame, wrap="word", padx=12, pady=10, font=("Segoe UI", 10), yscrollcommand=scroll.set)
        scroll.config(command=viewer.yview); scroll.pack(side="right", fill="y")
        viewer.pack(fill="both", expand=True); viewer.insert("1.0", text); viewer.config(state="disabled")

    def open_help_dialog(self):
        """Show the manual, ATTR 98 notes and the version history inside the GUI."""
        window = self.tk.Toplevel(self.root); window.title(f"Справка — HT2 WAY Tool v{APP_VERSION}")
        window.geometry("920x650"); window.minsize(680, 460); window.transient(self.root)
        quick_start = """Быстрый старт

1. Нажмите «Открыть» и выберите один или несколько файлов .way.
2. Выберите файл в списке «Файлы». Несохранённые изменения отмечаются звёздочкой.
3. ЛКМ выбирает точку. Перетаскивание вершины доступно, когда блокировка линии снята.
4. Для изменения ATTR у нескольких сегментов включите «Лассо», обведите сегменты и задайте три новых ATTR-поля справа.
5. Перед записью исходника используйте «Сохранить исходный файл»: до первой правки копия создаётся в папке _way_originals.

Безопасность

• Удаление RSEG доступно только при снятой блокировке и требует подтверждения.
• Удаление RNOD или изменение геометрии может нарушить игровые связи.
• Для attr_a=98 доступны только проверка и рекомендации без автоматического изменения файла.
• После любых правок обязательно проверяйте нужный маршрут в игре.
"""
        notebook = self.ttk.Notebook(window); notebook.pack(fill="both", expand=True, padx=10, pady=(10, 4))
        self.add_reference_tab(notebook, "Быстрый старт", quick_start)
        self.add_reference_tab(notebook, "Руководство", self.reference_text("WAYTOOL_GUIDE.md", "Руководство не найдено рядом с программой."))
        self.add_reference_tab(notebook, "Исследование ATTR 98", self.reference_text("ATTR_98_RESEARCH.md", "Отчёт ATTR 98 не найден рядом с программой."))
        self.add_reference_tab(notebook, "Changelog", self.reference_text("CHANGELOG.md", "Журнал изменений пока пуст."))
        self.ttk.Button(window, text="Закрыть", command=window.destroy).pack(anchor="e", padx=10, pady=(0, 10))

    def open_about_dialog(self):
        from tkinter import messagebox
        messagebox.showinfo("О программе", f"HT2 WAY Tool\nВерсия {APP_VERSION}\n\nПросмотр, импорт, экспорт и аккуратное редактирование файлов .way для Hard Truck 2: King of the Road.\n\nСоздано Nodder & OpenAI")

    def open_dialog(self):
        from tkinter import filedialog
        name = filedialog.askopenfilename(title="Открыть .way", filetypes=[("WAY files", "*.way"), ("All files", "*.*")]);
        if name: self.open_paths([Path(name)])

    def open_many_dialog(self):
        from tkinter import filedialog
        names = filedialog.askopenfilenames(title="Открыть несколько .way", filetypes=[("WAY files", "*.way"), ("All files", "*.*")])
        if names: self.open_paths([Path(name) for name in names])

    def backup_original(self, path: Path) -> Path:
        """Put a fresh pre-edit copy next to a source file, replacing an older copy."""
        source = path.resolve()
        if source.parent.name == ORIGINALS_FOLDER:
            raise ValueError(f"Нельзя открыть файл из папки {ORIGINALS_FOLDER} как рабочий документ")
        backup_dir = source.parent / ORIGINALS_FOLDER
        backup_dir.mkdir(exist_ok=True)
        target = backup_dir / source.name
        shutil.copy2(source, target)
        return target

    def refresh_document_picker(self):
        paths = list(self.documents)
        labels = [f"{'● ' if self.documents[path].is_dirty() else ''}{path.name} — {path.parent}" for path in paths]
        self.document_paths = paths; self.document_picker["values"] = labels
        if self.current_path in paths:
            self.document_picker.current(paths.index(self.current_path))

    def refresh_document_list(self):
        """Refresh both document switchers without writing any file."""
        self.refresh_document_picker()
        self.file_tree.delete(*self.file_tree.get_children())
        for index, (path, way) in enumerate(self.documents.items()):
            state = "Изменён" if way.is_dirty() else "Без изменений"
            self.file_tree.insert("", "end", iid=f"f{index}", values=(path.name, state))
        if self.current_path in self.documents:
            self.file_tree.selection_set(f"f{list(self.documents).index(self.current_path)}")

    def select_file_tree(self, _event=None):
        selected = self.file_tree.selection()
        if selected:
            path = list(self.documents)[int(selected[0][1:])]
            if path != self.current_path: self.activate_document(path)

    def remove_document(self):
        from tkinter import messagebox
        selected = self.file_tree.selection()
        if not selected: return
        path = list(self.documents)[int(selected[0][1:])]
        if self.documents[path].is_dirty() and not messagebox.askyesno("Несохранённые изменения", f"Убрать {path.name} из списка и отбросить его несохранённые изменения?"):
            return
        del self.documents[path]
        if path == self.current_path:
            self.current_path = next(iter(self.documents), None)
            if self.current_path: self.activate_document(self.current_path)
            else:
                self.way = None; self.selected = None; self.node_tree.delete(*self.node_tree.get_children()); self.segment_tree.delete(*self.segment_tree.get_children()); self.canvas.delete("all"); self.summary.config(text=""); self.status.set("Нет открытых файлов.")
        self.refresh_document_list()

    def backup_path(self, path: Path) -> Path:
        return path.parent / ORIGINALS_FOLDER / path.name

    def restore_from_backup(self, path: Path) -> None:
        """Overwrite an opened source with its pre-edit backup, then reload it."""
        backup = self.backup_path(path)
        if not backup.is_file():
            raise FileNotFoundError(f"Не найден бэкап: {backup}")
        shutil.copy2(backup, path)
        self.documents[path] = WayFile(path)

    def restore_selected_document(self):
        from tkinter import messagebox
        selected = self.file_tree.selection()
        path = list(self.documents)[int(selected[0][1:])] if selected else self.current_path
        if not path: return
        backup = self.backup_path(path)
        if not backup.is_file():
            messagebox.showerror("Нет бэкапа", f"Не найден исходный файл:\n{backup}"); return
        if not messagebox.askyesno("Восстановить файл", f"Перезаписать {path.name} версией из бэкапа?\n\nНесохранённые изменения будут потеряны."):
            return
        try:
            self.restore_from_backup(path)
            if path == self.current_path: self.activate_document(path)
            else: self.refresh_document_list()
            self.status.set(f"Восстановлено из бэкапа: {path}")
            messagebox.showinfo("Восстановлено", f"Файл восстановлен:\n{path}")
        except Exception as exc: messagebox.showerror("Ошибка восстановления", str(exc))

    def restore_all_documents(self):
        from tkinter import messagebox
        available = [path for path in self.documents if self.backup_path(path).is_file()]
        if not available:
            messagebox.showwarning("Нет бэкапов", f"Для открытых файлов не найдено бэкапов в подпапках {ORIGINALS_FOLDER}."); return
        if not messagebox.askyesno("Восстановить все файлы", f"Перезаписать из бэкапов файлов: {len(available)}?\n\nНесохранённые изменения будут потеряны."):
            return
        errors = []
        for path in available:
            try: self.restore_from_backup(path)
            except Exception as exc: errors.append(f"{path.name}: {exc}")
        if self.current_path in self.documents: self.activate_document(self.current_path)
        else: self.refresh_document_list()
        if errors: messagebox.showerror("Не удалось восстановить часть файлов", "\n".join(errors))
        else:
            self.status.set(f"Восстановлено из бэкапов файлов: {len(available)}.")
            messagebox.showinfo("Восстановлено", f"Файлов восстановлено: {len(available)}")

    def change_document(self, _event=None):
        index = self.document_picker.current()
        if index >= 0: self.activate_document(self.document_paths[index])

    def open_paths(self, paths: list[Path]):
        from tkinter import messagebox
        opened, errors = [], []
        for path in paths:
            try:
                source = path.resolve()
                if source not in self.documents:
                    backup = self.backup_original(source)
                    self.documents[source] = WayFile(source)
                    opened.append(f"{source.name} (оригинал: {backup})")
                else:
                    opened.append(source.name)
                self.current_path = source
            except Exception as exc:
                errors.append(f"{path}: {exc}")
        self.refresh_document_list()
        if self.current_path: self.activate_document(self.current_path)
        if self.overlay_mode.get(): self.layout_open_maps()
        if errors: messagebox.showerror("Не удалось открыть часть файлов", "\n".join(errors))

    def activate_document(self, path: Path):
        self.current_path = path; self.way = self.documents[path]; self.selected = None; self.selected_vertex = None; self.highlighted_room = None; self.lasso_selected.clear(); self.lasso_points.clear(); self.last_lasso_candidates.clear(); self.update_bulk_controls(); self.update_vertex_controls(); self.populate(); self.fit()
        self.refresh_document_list()
        self.status.set(f"Открыт: {path}\nИсходник до правок: {path.parent / ORIGINALS_FOLDER / path.name}")

    def populate(self):
        if not self.way: return
        self.node_tree.delete(*self.node_tree.get_children()); self.segment_tree.delete(*self.segment_tree.get_children())
        for index, node in enumerate(self.way.nodes): self.node_tree.insert("", "end", iid=f"n{index}", values=(node.name, node.flag))
        for index, segment in enumerate(self.way.segments): self.segment_tree.insert("", "end", iid=f"s{index}", values=(len(segment.points), f"{segment.attr_a} / {segment.attr_value:g} / {segment.attr_b}", f"{segment.width_left:g} / {segment.width_right:g}"))
        self.summary.config(text=f"Карта: {self.way.map_name or '—'}   Комната: {self.way.room_name or '—'}   Узлов: {len(self.way.nodes)}   Сегментов: {len(self.way.segments)}")

    def document_points(self, path: Path, way: WayFile):
        dx, dy = self.map_offsets.get(path, (0.0, 0.0)) if self.overlay_mode.get() else (0.0, 0.0)
        return [[point[0] + dx, point[1] + dy, point[2]] for segment in way.segments for point in segment.points] + [[node.xyz[0] + dx, node.xyz[1] + dy, node.xyz[2]] for node in way.nodes]

    def toggle_overlay_mode(self):
        if self.overlay_mode.get(): self.layout_open_maps()
        else: self.fit(); self.status.set("Режим совмещения выключен: отображается только выбранный файл.")

    def layout_open_maps(self):
        """Place opened maps in a row, leaving a visual gap before manual alignment."""
        if not self.documents: return
        cursor_x, gap = 0.0, 200.0
        for path, way in self.documents.items():
            raw_points = [point for segment in way.segments for point in segment.points] + [node.xyz for node in way.nodes]
            if not raw_points: self.map_offsets[path] = (cursor_x, 0.0); continue
            min_x, max_x = min(point[0] for point in raw_points), max(point[0] for point in raw_points)
            min_y = min(point[1] for point in raw_points)
            self.map_offsets[path] = (cursor_x - min_x, -min_y)
            cursor_x += max_x - min_x + gap
        if not self.overlay_mode.get(): self.overlay_mode.set(True)
        self.fit(); self.status.set("Участки разложены рядом. Для совмещения выберите файл и тяните Shift + ПКМ.")

    def coords(self):
        if not self.way: return (1, 1, 0, 0)
        documents = self.documents.items() if self.overlay_mode.get() else [(self.current_path, self.way)]
        points = [point for path, way in documents for point in self.document_points(path, way)]
        if not points: return (1, 1, 0, 0)
        min_x, max_x = min(p[0] for p in points), max(p[0] for p in points); min_y, max_y = min(p[1] for p in points), max(p[1] for p in points)
        return max(max_x - min_x, 1), max(max_y - min_y, 1), min_x, min_y

    def fit(self):
        span_x, span_y, min_x, min_y = self.coords(); width, height = max(self.canvas.winfo_width(), 400), max(self.canvas.winfo_height(), 300); self.scale = min((width - 70) / span_x, (height - 70) / span_y); self.ox = 35 - min_x * self.scale; self.oy = height - 35 + min_y * self.scale; self.redraw()

    def screen_for(self, point, path: Optional[Path]):
        dx, dy = self.map_offsets.get(path, (0.0, 0.0)) if self.overlay_mode.get() else (0.0, 0.0)
        return (point[0] + dx) * self.scale + self.ox, -(point[1] + dy) * self.scale + self.oy

    def screen(self, point): return self.screen_for(point, self.current_path)

    def world(self, x, y, z):
        dx, dy = self.map_offsets.get(self.current_path, (0.0, 0.0)) if self.overlay_mode.get() else (0.0, 0.0)
        return [(x - self.ox) / self.scale - dx, -(y - self.oy) / self.scale - dy, z]

    def redraw(self):
        if not self.way or not hasattr(self, "scale"): return
        self.canvas.delete("all")
        documents = list(self.documents.items()) if self.overlay_mode.get() else [(self.current_path, self.way)]
        for document_number, (path, way) in enumerate(documents):
            is_current = path == self.current_path
            map_color = MAP_COLORS[document_number % len(MAP_COLORS)]
            for index, segment in enumerate(way.segments):
                coords = [q for point in segment.points for q in self.screen_for(point, path)]
                if len(coords) >= 4:
                    grouped = is_current and index in self.lasso_selected
                    in_room = is_current and way.segment_rooms.get(index) == getattr(self, "highlighted_room", None)
                    color = "#9333ea" if in_room else ("#ea580c" if grouped else (COLORS[segment.attr_a % len(COLORS)] if is_current else map_color))
                    width = 5 if in_room else (4 if grouped else (3 if is_current and self.selected == ("segment", index) else (2 if is_current else 1)))
                    self.canvas.create_line(*coords, fill=color, width=width, tags=(f"s{index}",))
            for index, node in enumerate(way.nodes):
                x, y = self.screen_for(node.xyz, path); r = 5 if is_current and self.selected == ("node", index) else 3
                self.canvas.create_oval(x-r, y-r, x+r, y+r, fill="#111827" if is_current else map_color, outline="#ef4444" if is_current and self.selected == ("node", index) else "", width=2)
            if self.overlay_mode.get():
                raw_points = [point for segment in way.segments for point in segment.points] + [node.xyz for node in way.nodes]
                if raw_points:
                    x, y = self.screen_for([min(point[0] for point in raw_points), max(point[1] for point in raw_points), 0], path)
                    self.canvas.create_text(x, y-8, text=f"{path.name}{' (активен)' if is_current else ''}", anchor="sw", fill=map_color, font=("Segoe UI", 9, "bold"))
        if self.selected_vertex:
            si, pi = self.selected_vertex
            if si < len(self.way.segments) and pi < len(self.way.segments[si].points):
                x, y = self.screen(self.way.segments[si].points[pi]); self.canvas.create_oval(x-6, y-6, x+6, y+6, outline="#dc2626", width=2)
        hover = getattr(self, "hover_point", None)
        if hover:
            kind, index, point_index = hover
            if kind == "rseg":
                point = self.way.segments[index].points[point_index]; label = f"RSEG / VDAT · сегмент #{index}, вершина {point_index}"
            else:
                point = self.way.nodes[index].xyz; label = f"RNOD / POSN · узел #{index}"
            x, y = self.screen(point); self.canvas.create_oval(x-8, y-8, x+8, y+8, outline="#f59e0b", width=2)
            self.canvas.create_text(x+11, y-12, text=label, anchor="sw", fill="#92400e", font=("Segoe UI", 9, "bold"))
        if len(self.lasso_points) >= 2:
            flat = [value for point in self.lasso_points for value in point]
            if len(self.lasso_points) >= 3:
                self.canvas.create_polygon(*flat, fill="#bfdbfe", stipple="gray25", outline="#2563eb", width=2)
            else:
                self.canvas.create_line(*flat, fill="#2563eb", width=2, dash=(5, 3))

    def toggle_lasso(self):
        self.drag_point = None; self.lasso_points.clear(); self.redraw()
        self.status.set("Режим лассо: удерживайте ЛКМ и обведите нужные сегменты." if self.lasso_mode.get() else "Режим лассо выключен: снова доступно перетаскивание точек.")

    def toggle_line_lock(self):
        self.drag_point = None
        self.update_vertex_controls()
        self.status.set("Перемещение вершин линии заблокировано." if self.lock_line_editing.get() else "Перемещение вершин линии разблокировано.")

    def update_vertex_controls(self):
        enabled, label = False, "Удалить выбранную точку"
        if self.way and self.selected and self.selected[0] == "node":
            enabled, label = True, "Удалить выбранный RNOD"
        if self.way and self.selected_vertex:
            segment_index, point_index = self.selected_vertex
            points = self.way.segments[segment_index].points
            enabled, label = 0 < point_index < len(points) - 1, "Удалить выбранную вершину VDAT"
        self.remove_vertex_button.config(text=label, state="normal" if enabled else "disabled")
        can_remove_segment = bool(self.way and self.selected and self.selected[0] == "segment" and not self.lock_line_editing.get())
        self.remove_segment_button.config(state="normal" if can_remove_segment else "disabled")

    def remove_selected_segment(self):
        """Delete the selected RSEG only after the line-edit lock was removed."""
        from tkinter import messagebox
        if not self.way or not self.selected or self.selected[0] != "segment":
            return
        if self.lock_line_editing.get():
            messagebox.showwarning("Редактирование заблокировано", "Снимите блокировку перемещения вершин, чтобы удалить сегмент RSEG.")
            return
        segment_index = self.selected[1]
        segment = self.way.segments[segment_index]
        if not messagebox.askyesno("Удалить сегмент RSEG", f"Удалить сегмент #{segment_index} целиком?\n\nБудут удалены его ATTR, WDTH и все {len(segment.points)} точек VDAT. Связи маршрута могут нарушиться."):
            return
        self.way.remove_segment(segment_index)
        self.selected = None; self.selected_vertex = None; self.lasso_selected.clear(); self.last_lasso_candidates.clear()
        self.populate(); self.update_vertex_controls(); self.update_bulk_controls(); self.refresh_document_list(); self.redraw()
        self.status.set(f"Удалён сегмент RSEG #{segment_index}. Сохраните файл для проверки в игре.")

    def remove_selected_vertex(self):
        from tkinter import messagebox
        if not self.way: return
        if self.selected and self.selected[0] == "node":
            node_index = self.selected[1]; node = self.way.nodes[node_index]
            if not messagebox.askyesno("Удалить RNOD", f"Удалить RNOD «{node.name}» целиком?\n\nБудут удалены NNAM, POSN и FLAG. Это действие может нарушить игровые ссылки."):
                return
            self.way.remove_node(node_index); self.selected = None; self.selected_vertex = None; self.update_vertex_controls(); self.populate(); self.refresh_document_list(); self.redraw()
            self.status.set(f"Удалён RNOD «{node.name}». Сохраните файл для проверки.")
            return
        if not self.selected_vertex: return
        segment_index, point_index = self.selected_vertex; points = self.way.segments[segment_index].points
        if not (0 < point_index < len(points) - 1):
            messagebox.showwarning("Защищённая вершина", "Нельзя удалить первую или последнюю точку сегмента: они образуют связи маршрута."); return
        if not messagebox.askyesno("Удалить вершину", f"Удалить вершину {point_index} из сегмента #{segment_index}?\n\nATTR и концы сегмента останутся без изменений."):
            return
        del points[point_index]; self.selected_vertex = None; self.update_vertex_controls(); self.populate(); self.refresh_document_list(); self.redraw()
        self.status.set(f"Удалена внутренняя вершина сегмента #{segment_index}. Сохраните файл для проверки.")

    def nearest_canvas_point(self, x: float, y: float, include_nodes: bool = True):
        if not self.way: return None
        best = None
        for segment_index, segment in enumerate(self.way.segments):
            for point_index, point in enumerate(segment.points):
                sx, sy = self.screen(point); distance = (sx - x) ** 2 + (sy - y) ** 2
                candidate = (distance, "rseg", segment_index, point_index)
                if best is None or distance < best[0]: best = candidate
        if include_nodes:
            for node_index, node in enumerate(self.way.nodes):
                sx, sy = self.screen(node.xyz); distance = (sx - x) ** 2 + (sy - y) ** 2
                candidate = (distance, "rnod", node_index, None)
                if best is None or distance < best[0]: best = candidate
        return best if best and best[0] <= 12 ** 2 else None

    def canvas_hover(self, event):
        nearest = self.nearest_canvas_point(event.x, event.y)
        hover = None if nearest is None else nearest[1:]
        if hover != getattr(self, "hover_point", None): self.hover_point = hover; self.redraw()

    def clear_hover(self):
        if getattr(self, "hover_point", None): self.hover_point = None; self.redraw()

    def clear_lasso(self):
        self.lasso_selected.clear(); self.lasso_points.clear(); self.last_lasso_candidates.clear(); self.update_bulk_controls(); self.redraw()
        if self.way: self.status.set("Групповое выделение снято.")

    def refresh_lasso_rule(self):
        """Immediately re-evaluate the latest lasso after changing its ATTR rule."""
        if self.last_lasso_candidates:
            self.select_lasso_candidates(self.last_lasso_candidates)
        else:
            self.status.set("Различия ATTR будут игнорированы." if self.ignore_attr_differences.get() else "Лассо снова требует одинаковые attr_a и attr_value.")

    def update_bulk_controls(self):
        if not self.lasso_selected or not self.way:
            self.bulk_summary.config(text="Лассо пока ничего не выбрало."); self.bulk_apply.config(state="disabled"); return
        selected = [self.way.segments[index] for index in self.lasso_selected]
        first = selected[0]
        def common(field):
            values = [getattr(segment, field) for segment in selected]
            return values[0] if all(value == values[0] for value in values) else None
        attr_a, attr_value, attr_b = common("attr_a"), common("attr_value"), common("attr_b")
        self.bulk_attr_a.set("" if attr_a is None else str(attr_a)); self.bulk_attr_value.set("" if attr_value is None else str(attr_value)); self.bulk_attr_b.set("" if attr_b is None else str(attr_b))
        if None in (attr_a, attr_value, attr_b):
            detail = "ATTR различаются; укажите все новые значения явно."
        else:
            detail = f"Текущие ATTR: {first.attr_a} / {first.attr_value:g} / {first.attr_b}"
        self.bulk_summary.config(text=f"Выбрано сегментов: {len(self.lasso_selected)}\n{detail}")
        self.bulk_apply.config(state="normal")

    def lasso_contains_segment(self, segment: Segment) -> bool:
        polygon = self.lasso_points
        vertices = [self.screen(point) for point in segment.points]
        if any(point_in_polygon(point, polygon) for point in vertices): return True
        edges = list(zip(polygon, polygon[1:] + polygon[:1]))
        return any(segments_intersect(a, b, c, d) for a, b in zip(vertices, vertices[1:]) for c, d in edges)

    def finish_lasso(self):
        if not self.way or len(self.lasso_points) < 3: self.status.set("Для лассо нужно обвести область хотя бы тремя точками."); return
        candidates = [index for index, segment in enumerate(self.way.segments) if self.lasso_contains_segment(segment)]
        self.lasso_points.clear()
        self.last_lasso_candidates = candidates
        self.select_lasso_candidates(candidates)

    def select_lasso_candidates(self, candidates: list[int]):
        """Apply normal or relaxed ATTR matching to lasso candidates."""
        if not self.way: return
        if not candidates:
            self.lasso_selected.clear(); self.update_bulk_controls(); self.redraw(); self.status.set("Лассо не пересекло ни одного сегмента."); return
        pairs = {(self.way.segments[index].attr_a, self.way.segments[index].attr_value) for index in candidates}
        if len(pairs) != 1 and not self.ignore_attr_differences.get():
            self.lasso_selected.clear(); self.update_bulk_controls(); self.redraw(); self.status.set("Лассо захватило сегменты с разными attr_a / attr_value — группа не выбрана. Обведите только одинаковые."); return
        self.lasso_selected = set(candidates); self.update_bulk_controls(); self.redraw()
        if len(pairs) != 1:
            self.status.set(f"Лассо выбрало {len(candidates)} сегм. с разными ATTR: различия проигнорированы. Задайте новые значения справа.")
        else:
            self.status.set(f"Лассо выбрало {len(candidates)} сегм. с одинаковыми ATTR. Укажите новые значения справа.")

    def apply_bulk(self):
        from tkinter import messagebox
        if not self.way or not self.lasso_selected: return
        try:
            attr_a, attr_value, attr_b = int(self.bulk_attr_a.get()), float(self.bulk_attr_value.get()), int(self.bulk_attr_b.get())
            if attr_a < 0 or attr_a > 0xFFFFFFFF or attr_b < 0 or attr_b > 0xFFFFFFFF or not math.isfinite(attr_value): raise ValueError("attr_a и attr_b должны быть uint32, attr_value — конечным числом")
            count = len(self.lasso_selected)
            if not messagebox.askyesno("Подтвердите групповое изменение", f"Изменить все поля ATTR у {count} выбранных сегментов?"):
                return
            for index in self.lasso_selected: self.way.segments[index].attr_a = attr_a; self.way.segments[index].attr_value = attr_value; self.way.segments[index].attr_b = attr_b
            self.populate(); self.update_bulk_controls(); self.refresh_document_list(); self.redraw(); self.status.set(f"У {count} сегментов изменены все поля ATTR. Сохраните результат как новый .way.")
        except Exception as exc: messagebox.showerror("Некорректное значение", str(exc))

    def attr_groups(self) -> dict[tuple[int, float, int], list[int]]:
        """Group the current map by the complete, original ATTR triple."""
        groups: dict[tuple[int, float, int], list[int]] = {}
        if self.way:
            for index, segment in enumerate(self.way.segments):
                groups.setdefault((segment.attr_a, segment.attr_value, segment.attr_b), []).append(index)
        return groups

    def replace_attr_group(self, source: tuple[int, float, int], attr_a: int, attr_value: float, attr_b: int) -> int:
        if not self.way: return 0
        if attr_a < 0 or attr_a > 0xFFFFFFFF or attr_b < 0 or attr_b > 0xFFFFFFFF or not math.isfinite(attr_value):
            raise ValueError("attr_a и attr_b должны быть uint32, attr_value — конечным числом")
        indexes = self.attr_groups().get(source, [])
        for index in indexes:
            segment = self.way.segments[index]; segment.attr_a = attr_a; segment.attr_value = attr_value; segment.attr_b = attr_b
        return len(indexes)

    def open_attr_groups_dialog(self):
        from tkinter import messagebox
        if not self.way:
            messagebox.showwarning("Нет файла", "Сначала откройте .way файл."); return
        tk, ttk = self.tk, self.ttk
        groups = self.attr_groups()
        window = tk.Toplevel(self.root); window.title(f"Группы ATTR — {self.current_path.name if self.current_path else ''}"); window.geometry("700x440"); window.transient(self.root)
        ttk.Label(window, text="Выберите исходную группу. Будут изменены только сегменты с точно такой тройкой ATTR.", padding=(10, 10, 10, 4)).pack(anchor="w")
        tree = ttk.Treeview(window, columns=("a", "value", "b", "count", "points"), show="headings", selectmode="browse")
        for key, title, width in (("a", "attr_a", 75), ("value", "attr_value", 105), ("b", "attr_b", 75), ("count", "Сегментов", 90), ("points", "Точек VDAT", 120)):
            tree.heading(key, text=title); tree.column(key, width=width, anchor="center")
        tree.pack(fill="both", expand=True, padx=10, pady=4)
        ordered_groups = sorted(groups.items())
        for row, (group, indexes) in enumerate(ordered_groups):
            point_counts = ", ".join(map(str, sorted({len(self.way.segments[index].points) for index in indexes})))
            tree.insert("", "end", iid=f"g{row}", values=(group[0], f"{group[1]:g}", group[2], len(indexes), point_counts))
        form = ttk.LabelFrame(window, text="Новые значения ATTR", padding=10); form.pack(fill="x", padx=10, pady=(4, 10))
        new_a, new_value, new_b = tk.StringVar(), tk.StringVar(), tk.StringVar()
        for row, (label, variable) in enumerate((("Новый attr_a", new_a), ("Новый attr_value", new_value), ("Новый attr_b", new_b))):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", pady=3); ttk.Entry(form, textvariable=variable, width=20).grid(row=row, column=1, sticky="w", pady=3)
        form.columnconfigure(1, weight=1)
        selected: dict[str, Optional[tuple[int, float, int]]] = {"group": None}
        def choose(_event=None):
            rows = tree.selection()
            if not rows: return
            group = ordered_groups[int(rows[0][1:])][0]; selected["group"] = group
            new_a.set(str(group[0])); new_value.set(str(group[1])); new_b.set(str(group[2]))
        def apply():
            try:
                if selected["group"] is None: raise ValueError("Сначала выберите исходную группу")
                attr_a, attr_value, attr_b = int(new_a.get()), float(new_value.get()), int(new_b.get())
                count = len(groups[selected["group"]])
                if not messagebox.askyesno("Подтвердите замену группы", f"Изменить ATTR у {count} сегментов выбранной группы?\n\nATTR может менять роль участка в маршрутизации, включая скрытые пути; проверьте результат в игре.", parent=window): return
                changed = self.replace_attr_group(selected["group"], attr_a, attr_value, attr_b)
                # Закрываем диалог сразу после успешной правки.  Обновление
                # основной формы может быть относительно тяжёлым, и ранее
                # ошибка/задержка в нём визуально оставляла окно открытым.
                window.destroy()
                self.populate(); self.refresh_document_list(); self.redraw()
                self.status.set(f"Заменён ATTR у {changed} сегментов из одной исходной группы. Сохраните файл для проверки.")
            except Exception as exc: messagebox.showerror("Некорректное значение", str(exc), parent=window)
        tree.bind("<<TreeviewSelect>>", choose)
        buttons = ttk.Frame(window, padding=(10, 0, 10, 10)); buttons.pack(fill="x"); ttk.Button(buttons, text="Заменить выбранную группу", command=apply).pack(side="right"); ttk.Button(buttons, text="Закрыть", command=window.destroy).pack(side="right", padx=(0, 6))
        if ordered_groups: tree.selection_set("g0"); choose()

    def open_external_98_prototype_dialog(self):
        """Pick an ordinary segment from the neighbouring map as a prototype."""
        from tkinter import messagebox
        if not self.way:
            messagebox.showwarning("Нет файла", "Сначала откройте .way файл."); return
        from tkinter import filedialog
        preferred = {"ab": "ac", "da": "aa"}.get(self.way.map_name.lower())
        reference_path = self.current_path.with_name(f"{preferred}.way") if self.current_path and preferred else None
        if not reference_path or not reference_path.is_file():
            name = filedialog.askopenfilename(title="Выберите соседнюю карту-эталон", filetypes=[("WAY files", "*.way")])
            if not name: return
            reference_path = Path(name)
        try:
            reference = WayFile(reference_path)
        except Exception as exc:
            messagebox.showerror("Не удалось открыть эталон", str(exc)); return
        candidates = [(index, segment) for index, segment in enumerate(reference.segments) if segment.attr_a in (1, 2, 6, 97) and len(segment.points) >= 2]
        if not candidates:
            messagebox.showerror("Нет обычных дорог", f"В {reference_path.name} не найдены сегменты обычной дороги для эталона."); return
        window = self.tk.Toplevel(self.root); window.title(f"98 → эталон из {reference_path.name}"); window.geometry("850x500"); window.transient(self.root)
        count = sum(segment.attr_a == 98 for segment in self.way.segments)
        self.ttk.Label(window, text=(f"Выберите обычный RSEG из {reference_path.name}. Его ATTR и число VDAT-точек будут применены к {count} сегментам 98 текущего файла. "
                                     "Координаты чужой карты не копируются: каждая линия пересчитывается вдоль собственной формы."), justify="left", wraplength=810, padding=(12, 10, 12, 4)).pack(anchor="w")
        tree = self.ttk.Treeview(window, columns=("segment", "attr", "points", "room"), show="headings", selectmode="browse")
        for key, title, width in (("segment", "RSEG", 80), ("attr", "ATTR", 180), ("points", "VDAT", 80), ("room", "GROM", 260)):
            tree.heading(key, text=title); tree.column(key, width=width, anchor="center" if key != "room" else "w")
        tree.pack(fill="both", expand=True, padx=12, pady=5)
        for row, (index, segment) in enumerate(candidates):
            room_index = reference.segment_rooms.get(index); room = reference.rooms[room_index].name if room_index is not None else "—"
            tree.insert("", "end", iid=f"p{row}", values=(f"#{index}", f"{segment.attr_a} / {segment.attr_value:g} / {segment.attr_b}", len(segment.points), room))
        profile_counts: dict[tuple[int, float, int], int] = {}
        for _, segment in candidates:
            profile = (segment.attr_a, segment.attr_value, segment.attr_b); profile_counts[profile] = profile_counts.get(profile, 0) + 1
        suggested_profile = max(profile_counts, key=lambda item: (profile_counts[item], item))
        default_row = next(row for row, (_, segment) in enumerate(candidates) if (segment.attr_a, segment.attr_value, segment.attr_b) == suggested_profile)
        tree.selection_set(f"p{default_row}")
        def apply():
            selected = tree.selection()
            if not selected: return
            prototype_index = candidates[int(selected[0][1:])][0]; prototype = reference.segments[prototype_index]
            warning = (f"Применить эталон RSEG #{prototype_index}: {prototype.attr_a} / {prototype.attr_value:g} / {prototype.attr_b}, "
                       f"{len(prototype.points)} VDAT-точек?\n\nБудет обработано сегментов 98: {count}.\n\nПроверьте маршрут в игре после сохранения.")
            if not messagebox.askyesno("Подтвердите замену по эталону", warning, parent=window): return
            try:
                result = self.way.apply_external_98_prototype(prototype)
                window.destroy()
                self.populate(); self.refresh_document_list(); self.redraw()
                self.status.set(f"Эталон {reference_path.name} RSEG #{prototype_index}: ATTR изменён у {result['attrs_changed']} сегм.; VDAT пересчитан у {result['points_resampled']}. Сохраните файл для проверки.")
            except Exception as exc:
                messagebox.showerror("Ошибка замены по эталону", str(exc), parent=window)
        buttons = self.ttk.Frame(window, padding=(12, 0, 12, 12)); buttons.pack(fill="x")
        self.ttk.Button(buttons, text="Закрыть", command=window.destroy).pack(side="right")
        self.ttk.Button(buttons, text="Применить выбранный эталон", command=apply).pack(side="right", padx=(0, 6))

    def open_98_replacement_dialog(self):
        from tkinter import messagebox
        if not self.way:
            messagebox.showwarning("Нет файла", "Сначала откройте .way файл."); return
        suggestions = self.way.suggest_98_replacements()
        tk, ttk = self.tk, self.ttk
        window = tk.Toplevel(self.root); window.title(f"98 → обычные по соседям — {self.current_path.name if self.current_path else ''}"); window.geometry("920x440"); window.transient(self.root)
        ttk.Label(window, text="Для каждой связной цепочки 98 ищется соседний обычный сегмент с тем же числом VDAT-точек. Геометрия не меняется.", padding=(10, 10, 10, 4), wraplength=880).pack(anchor="w")
        tree = ttk.Treeview(window, columns=("segments", "points", "profile", "neighbours", "result"), show="headings")
        for key, title, width in (("segments", "Сегменты 98", 220), ("points", "VDAT", 60), ("profile", "Предлагаемый ATTR", 160), ("neighbours", "Эталоны", 120), ("result", "Основание", 300)):
            tree.heading(key, text=title); tree.column(key, width=width, anchor="w" if key in ("segments", "result") else "center")
        tree.pack(fill="both", expand=True, padx=10, pady=5)
        for row, item in enumerate(suggestions):
            profile = "—" if item["profile"] is None else f"{item['profile'][0]} / {item['profile'][1]:g} / {item['profile'][2]}"
            neighbours = ", ".join(f"#{index}" for index in item["neighbours"]) or "—"
            tree.insert("", "end", iid=f"s{row}", values=(", ".join(f"#{index}" for index in item["segments"]), item["point_count"], profile, neighbours, item["reason"]))
        usable = [item for item in suggestions if item["profile"] is not None]
        note = ttk.Label(window, text=f"Рекомендаций, допускающих замену: {len(usable)} из {len(suggestions)}. Для ab/da без геометрического аналога рекомендация не появится.", padding=(10, 4))
        note.pack(anchor="w")
        def apply():
            if not usable: return
            count = sum(len(item["segments"]) for item in usable)
            if not messagebox.askyesno("Применить локальные профили", f"Заменить ATTR у {count} сегментов 98 по найденным локальным аналогам?\n\nКоординаты и VDAT останутся без изменений.", parent=window): return
            changed = self.way.apply_98_replacements(usable)
            self.populate(); self.refresh_document_list(); self.redraw(); self.status.set(f"Заменены ATTR у {changed} сегментов 98 по локальным обычным профилям.")
            window.destroy()
        buttons = ttk.Frame(window, padding=(10, 0, 10, 10)); buttons.pack(fill="x")
        ttk.Button(buttons, text="Закрыть", command=window.destroy).pack(side="right")
        ttk.Button(buttons, text=f"Применить рекомендации ({sum(len(item['segments']) for item in usable)})", command=apply, state="normal" if usable else "disabled").pack(side="right", padx=(0, 6))

    def analyze_98_connectivity(self) -> list[dict]:
        """Inspect endpoint topology of attr_a=98 segments without changing data."""
        if not self.way: return []
        endpoints = [(index, side, point) for index, segment in enumerate(self.way.segments) for side, point in ((0, segment.points[0]), (1, segment.points[-1])) if segment.points]
        result = []
        for index, segment in enumerate(self.way.segments):
            if segment.attr_a != 98 or not segment.points: continue
            for side, point in ((0, segment.points[0]), (1, segment.points[-1])):
                links = [(other_index, other_side) for other_index, other_side, other_point in endpoints if other_index != index and math.dist(point, other_point) <= ENDPOINT_TOLERANCE]
                linked_segments = sorted({other_index for other_index, _ in links})
                recommendation, candidate, nearest_distance = "Связь найдена; исправление не требуется.", None, None
                if not linked_segments:
                    nearest = sorted((math.dist(point, other_point), other_point, other_index, other_side) for other_index, other_side, other_point in endpoints if other_index != index)
                    if nearest:
                        nearest_distance, nearest_point = nearest[0][0], nearest[0][1]
                        # A snap is safe only when all equally-close candidates refer to one coordinate.
                        tied = [item for item in nearest if abs(item[0] - nearest_distance) <= ENDPOINT_TOLERANCE]
                        same_coordinate = all(math.dist(nearest_point, item[1]) <= ENDPOINT_TOLERANCE for item in tied)
                        if nearest_distance <= AUTO_SNAP_DISTANCE and same_coordinate:
                            candidate = list(nearest_point)
                            recommendation = f"Безопасная привязка к ближайшему концу ({nearest_distance:.2f} м)."
                        else:
                            recommendation = f"Нет безопасной автопривязки; ближайший конец в {nearest_distance:.2f} м. Проверьте маршрут вручную."
                    else:
                        recommendation = "В файле нет другого конца для соединения."
                result.append({"segment": index, "side": side, "point": list(point), "links": linked_segments, "nearest": nearest_distance, "candidate": candidate, "recommendation": recommendation})
        return result

    def apply_safe_98_fixes(self, analysis: list[dict]) -> int:
        """Snap only recommendations explicitly marked safe by the analyser."""
        if not self.way: return 0
        changed = 0
        for item in analysis:
            if item["candidate"] is None: continue
            segment = self.way.segments[item["segment"]]
            point_index = 0 if item["side"] == 0 else -1
            if math.dist(segment.points[point_index], item["candidate"]) > ENDPOINT_TOLERANCE:
                segment.points[point_index] = list(item["candidate"]); changed += 1
        if changed: self.way.validate()
        return changed

    def open_98_analysis_dialog(self):
        from tkinter import messagebox
        if not self.way:
            messagebox.showwarning("Нет файла", "Сначала откройте .way файл."); return
        tk, ttk = self.tk, self.ttk
        analysis = self.analyze_98_connectivity()
        window = tk.Toplevel(self.root); window.title(f"Анализ 98 — {self.current_path.name if self.current_path else ''}"); window.geometry("980x540"); window.transient(self.root)
        ttk.Label(window, text=f"Проверка концов сегментов attr_a=98. Точность связи: {ENDPOINT_TOLERANCE:g} м; безопасная автопривязка: до {AUTO_SNAP_DISTANCE:g} м.", padding=(10, 10, 10, 4)).pack(anchor="w")
        tree = ttk.Treeview(window, columns=("segment", "end", "links", "nearest", "recommendation"), show="headings", selectmode="browse")
        for key, title, width in (("segment", "Сегмент", 70), ("end", "Конец", 80), ("links", "Связи", 130), ("nearest", "Ближайший", 90), ("recommendation", "Рекомендация", 530)):
            tree.heading(key, text=title); tree.column(key, width=width, anchor="w" if key == "recommendation" else "center")
        tree.pack(fill="both", expand=True, padx=10, pady=4)
        for row, item in enumerate(analysis):
            links = ", ".join(f"#{index}" for index in item["links"]) or "нет"
            nearest = "—" if item["nearest"] is None else f"{item['nearest']:.2f} м"
            tree.insert("", "end", iid=f"r{row}", values=(f"#{item['segment']}", "начало" if item["side"] == 0 else "конец", links, nearest, item["recommendation"]))
        safe_count = sum(item["candidate"] is not None for item in analysis)
        dangling_count = sum(not item["links"] for item in analysis)
        note = ttk.Label(window, text=(f"Найдено концов 98: {len(analysis)}; без точной связи: {dangling_count}; безопасных автопривязок: {safe_count}.\n"
                                      "Автоисправление меняет только координату проблемного конца, не меняя ATTR, ширину или число точек."), justify="left", padding=(10, 5))
        note.pack(anchor="w")
        def apply_fixes():
            if not safe_count: return
            if not messagebox.askyesno("Применить автоисправления", f"Привязать {safe_count} висячих концов 98 к единственным ближайшим соседям?\n\nИзменятся только координаты этих концов.", parent=window): return
            try:
                changed = self.apply_safe_98_fixes(analysis)
                self.populate(); self.refresh_document_list(); self.redraw(); self.status.set(f"Автоисправлено концов 98: {changed}. Проверьте файл в игре.")
                window.destroy()
            except Exception as exc: messagebox.showerror("Ошибка автоисправления", str(exc), parent=window)
        buttons = ttk.Frame(window, padding=(10, 0, 10, 10)); buttons.pack(fill="x")
        ttk.Button(buttons, text="Закрыть", command=window.destroy).pack(side="right")
        ttk.Button(buttons, text=f"Применить безопасные исправления ({safe_count})", command=apply_fixes, state="normal" if safe_count else "disabled").pack(side="right", padx=(0, 6))

    def open_room_graph_dialog(self):
        from tkinter import messagebox
        if not self.way:
            messagebox.showwarning("Нет файла", "Сначала откройте .way файл."); return
        tk, ttk = self.tk, self.ttk
        connections = self.way.room_connections()
        window = tk.Toplevel(self.root); window.title(f"Комнаты GROM и переходы — {self.current_path.name if self.current_path else ''}"); window.geometry("900x560"); window.transient(self.root)
        ttk.Label(window, text="Связи определяются по точному совпадению концов RSEG. Это геометрическая топология, а не подтверждённое направление движения ИИ.", padding=(10, 10, 10, 4), wraplength=860).pack(anchor="w")
        pane = ttk.Panedwindow(window, orient="horizontal"); pane.pack(fill="both", expand=True, padx=10, pady=6)
        left, right = ttk.Frame(pane), ttk.Frame(pane); pane.add(left, weight=3); pane.add(right, weight=4)
        tree = ttk.Treeview(left, columns=("room", "segments", "links"), show="headings", selectmode="browse")
        for key, title, width in (("room", "Комната", 155), ("segments", "RSEG", 90), ("links", "Переходов", 80)):
            tree.heading(key, text=title); tree.column(key, width=width, anchor="center" if key != "room" else "w")
        tree.pack(fill="both", expand=True)
        for index, room in enumerate(self.way.rooms):
            attrs = ", ".join(str(self.way.segments[segment_index].attr_a) for segment_index in room.segment_indexes)
            tree.insert("", "end", iid=f"g{index}", values=(room.name, attrs or "—", len(connections[index])))
        detail = tk.Text(right, wrap="word", height=20, state="disabled", font=("Consolas", 10)); detail.pack(fill="both", expand=True)
        def select(_event=None):
            rows = tree.selection()
            if not rows: return
            room_index = int(rows[0][1:]); room = self.way.rooms[room_index]
            lines = [f"{room.name}", "", "Сегменты комнаты:"]
            for segment_index in room.segment_indexes:
                segment = self.way.segments[segment_index]
                lines.append(f"  #{segment_index}: ATTR {segment.attr_a} / {segment.attr_value:g} / {segment.attr_b}; VDAT: {len(segment.points)}")
            lines.extend(("", "Соседние комнаты по совпадающим концам:"))
            if connections[room_index]:
                lines.extend(f"  {self.way.rooms[neighbour].name}" for neighbour in sorted(connections[room_index]))
            else:
                lines.append("  нет")
            detail.config(state="normal"); detail.delete("1.0", "end"); detail.insert("1.0", "\n".join(lines)); detail.config(state="disabled")
            self.highlighted_room = room_index; self.redraw()
        def close():
            self.highlighted_room = None; self.redraw(); window.destroy()
        tree.bind("<<TreeviewSelect>>", select)
        ttk.Button(window, text="Закрыть", command=close).pack(anchor="e", padx=10, pady=(0, 10))
        if self.way.rooms: tree.selection_set("g0"); select()

    def select_tree(self, kind: str):
        tree = self.node_tree if kind == "node" else self.segment_tree; picked = tree.selection()
        if picked: self.set_selected(kind, int(picked[0][1:]))

    def set_selected(self, kind: str, index: int, vertex_index: Optional[int] = None):
        self.selected = (kind, index); self.selected_vertex = (index, vertex_index) if kind == "segment" and vertex_index is not None else None
        self.show_properties(); self.update_vertex_controls(); self.redraw()

    def show_properties(self):
        for widget in self.form.winfo_children(): widget.destroy()
        self.inputs = {}
        if not self.way or not self.selected: self.apply_button.config(state="disabled"); return
        kind, index = self.selected; item = self.way.nodes[index] if kind == "node" else self.way.segments[index]
        values = (("name", item.name), ("x", item.xyz[0]), ("y", item.xyz[1]), ("z", item.xyz[2]), ("flag", item.flag)) if kind == "node" else (("attr_a", item.attr_a), ("attr_value", item.attr_value), ("attr_b", item.attr_b), ("width_left", item.width_left), ("width_right", item.width_right), ("points", len(item.points)))
        for row, (key, value) in enumerate(values):
            self.ttk.Label(self.form, text=key).grid(row=row, column=0, sticky="w", pady=3); var = self.tk.StringVar(value=str(value)); entry = self.ttk.Entry(self.form, textvariable=var); entry.grid(row=row, column=1, sticky="ew", pady=3); self.inputs[key] = var
            if key == "points": entry.config(state="readonly")
        self.form.columnconfigure(1, weight=1); self.apply_button.config(state="normal")

    def apply_properties(self):
        from tkinter import messagebox
        try:
            if not self.way or not self.selected: return
            kind, index = self.selected
            if kind == "node":
                node = self.way.nodes[index]; node.name = self.inputs["name"].get(); node.xyz = [float(self.inputs[q].get()) for q in ("x", "y", "z")]; node.flag = int(self.inputs["flag"].get())
            else:
                seg = self.way.segments[index]; seg.attr_a = int(self.inputs["attr_a"].get()); seg.attr_value = float(self.inputs["attr_value"].get()); seg.attr_b = int(self.inputs["attr_b"].get()); seg.width_left = float(self.inputs["width_left"].get()); seg.width_right = float(self.inputs["width_right"].get())
            self.way.validate(); self.populate(); self.refresh_document_list(); self.redraw(); self.status.set("Изменения применены (сохраните исходный файл или сохраните как новый .way).")
        except Exception as exc: messagebox.showerror("Некорректное значение", str(exc))

    def canvas_down(self, event):
        if not self.way: return
        if self.lasso_mode.get():
            self.drag_point = None; self.lasso_points = [(event.x, event.y)]; self.status.set("Рисуйте лассо свободной линией; отпустите ЛКМ, чтобы завершить."); return
        nearest = self.nearest_canvas_point(event.x, event.y)
        self.drag_point = None
        if nearest is None: return
        _, kind, index, point_index = nearest
        if kind == "rnod":
            self.set_selected("node", index); self.status.set(f"RNOD #{index}; POSN: {self.way.nodes[index].name}"); return
        self.set_selected("segment", index, point_index)
        if not self.lock_line_editing.get(): self.drag_point = (index, point_index)
        self.status.set(f"RSEG #{index}, вершина VDAT {point_index}; " + ("перетаскивание заблокировано." if self.lock_line_editing.get() else "перетаскивание меняет X/Y, Z сохраняется."))

    def canvas_drag(self, event):
        if self.lasso_mode.get():
            if not self.lasso_points or (event.x - self.lasso_points[-1][0]) ** 2 + (event.y - self.lasso_points[-1][1]) ** 2 >= 9:
                self.lasso_points.append((event.x, event.y)); self.redraw()
            return
        if self.lock_line_editing.get() or not self.way or not getattr(self, "drag_point", None): return
        si, pi = self.drag_point; old = self.way.segments[si].points[pi]; self.way.segments[si].points[pi] = self.world(event.x, event.y, old[2]); self.redraw()

    def canvas_up(self, event):
        if self.lasso_mode.get() and self.lasso_points:
            if (event.x - self.lasso_points[-1][0]) ** 2 + (event.y - self.lasso_points[-1][1]) ** 2 >= 9:
                self.lasso_points.append((event.x, event.y))
            self.finish_lasso()
        self.drag_point = None
        if self.way: self.refresh_document_list()

    def pan_down(self, event):
        if self.overlay_mode.get() and self.current_path and event.state & 0x0001:  # Shift
            dx, dy = self.map_offsets.get(self.current_path, (0.0, 0.0))
            self.document_pan_origin = (event.x, event.y, dx, dy)
            self.pan_origin = None; self.canvas.config(cursor="hand2")
            self.status.set(f"Сдвиг отображения: {self.current_path.name}. Координаты файла не меняются.")
            return
        self.pan_origin = (event.x, event.y, self.ox, self.oy)
        self.document_pan_origin = None
        self.canvas.config(cursor="fleur")

    def pan_drag(self, event):
        if getattr(self, "document_pan_origin", None):
            start_x, start_y, origin_x, origin_y = self.document_pan_origin
            self.map_offsets[self.current_path] = (origin_x + (event.x - start_x) / self.scale, origin_y - (event.y - start_y) / self.scale)
            self.redraw(); return
        if not getattr(self, "pan_origin", None): return
        start_x, start_y, origin_x, origin_y = self.pan_origin
        self.ox, self.oy = origin_x + event.x - start_x, origin_y + event.y - start_y
        self.redraw()

    def pan_up(self, _event):
        self.pan_origin = None
        self.document_pan_origin = None
        self.canvas.config(cursor="")

    def canvas_wheel(self, event):
        if not self.way: return
        factor = 1.15 if event.delta > 0 else 1 / 1.15; self.scale *= factor; self.ox = event.x - (event.x - self.ox) * factor; self.oy = event.y - (event.y - self.oy) * factor; self.redraw()

    def import_json(self):
        from tkinter import filedialog, messagebox
        if not self.way: messagebox.showwarning("Нет шаблона", "Сначала откройте .way файл, в который будет импортирован JSON."); return
        name = filedialog.askopenfilename(title="Импорт JSON", filetypes=[("JSON", "*.json"), ("All files", "*.*")])
        if not name: return
        try:
            self.way.apply_dict(json.loads(Path(name).read_text(encoding="utf-8"))); self.populate(); self.refresh_document_list(); self.fit(); self.status.set("JSON импортирован. Сохраните исходный файл или сохраните результат в новый .way файл.")
        except Exception as exc: messagebox.showerror("Ошибка импорта", str(exc))

    def save_original(self):
        """Overwrite the active source only after its pre-edit copy has been secured."""
        from tkinter import messagebox
        if not self.way or not self.current_path: return
        if not self.way.is_dirty():
            self.status.set(f"{self.current_path.name}: изменений нет, запись не выполнялась.")
            return
        try:
            self.way.save(self.current_path, backup=False)
            self.refresh_document_list()
            self.status.set(f"Сохранено под исходным именем: {self.current_path}\nИсходная версия: {self.current_path.parent / ORIGINALS_FOLDER / self.current_path.name}")
            messagebox.showinfo("Готово", f"Файл перезаписан:\n{self.current_path}\n\nИсходник сохранён в:\n{self.current_path.parent / ORIGINALS_FOLDER}")
        except Exception as exc: messagebox.showerror("Ошибка сохранения", str(exc))

    def save_all_originals(self):
        from tkinter import messagebox
        if not self.documents: return
        saved, skipped, errors = [], [], []
        for path, way in self.documents.items():
            if not way.is_dirty():
                skipped.append(path.name); continue
            try: way.save(path, backup=False); saved.append(path.name)
            except Exception as exc: errors.append(f"{path.name}: {exc}")
        if errors: messagebox.showerror("Не удалось сохранить часть файлов", "\n".join(errors))
        self.refresh_document_list()
        if saved:
            self.status.set(f"Сохранено исходных файлов: {len(saved)}; без изменений: {len(skipped)}. Оригиналы лежат в папках {ORIGINALS_FOLDER}.")
            messagebox.showinfo("Готово", f"Сохранено файлов: {len(saved)}\nПропущено без изменений: {len(skipped)}\n\nОригинальные версии находятся в подпапках {ORIGINALS_FOLDER}.")
        elif skipped:
            self.status.set(f"Изменений нет: {len(skipped)} файлов не перезаписывались.")

    def save_as(self):
        from tkinter import filedialog, messagebox
        if not self.way: return
        name = filedialog.asksaveasfilename(title="Сохранить WAY", defaultextension=".way", filetypes=[("WAY files", "*.way")])
        if name:
            try: self.way.save(Path(name)); self.status.set(f"Сохранено: {name}"); messagebox.showinfo("Готово", f"Файл сохранён и повторно проверен.\n{name}")
            except Exception as exc: messagebox.showerror("Ошибка сохранения", str(exc))

    def export(self, kind: str):
        from tkinter import filedialog, messagebox
        if not self.way: return
        extension = {"json": ".json", "svg": ".svg", "csv": ".csv"}[kind]; name = filedialog.asksaveasfilename(title=f"Экспорт {kind.upper()}", defaultextension=extension, filetypes=[(kind.upper(), f"*{extension}")])
        if not name: return
        try:
            target = Path(name)
            if kind == "json": target.write_text(json.dumps(self.way.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
            elif kind == "svg": export_svg(self.way, target)
            else: export_csv(self.way, target)
            self.status.set(f"Экспортировано: {target}"); messagebox.showinfo("Готово", f"Создан файл:\n{target}")
        except Exception as exc: messagebox.showerror("Ошибка экспорта", str(exc))

    def run(self): self.root.mainloop()


def main() -> None:
    parser = argparse.ArgumentParser(description="HT2 WAY Tool: viewer, importer and exporter")
    parser.add_argument("way", nargs="?", type=Path, help="файл .way для открытия")
    sub = parser.add_subparsers(dest="command")
    for command in ("info", "gui"): sub.add_parser(command)
    export = sub.add_parser("export-json"); export.add_argument("out", type=Path)
    import_json = sub.add_parser("import-json"); import_json.add_argument("json", type=Path); import_json.add_argument("out", type=Path)
    svg = sub.add_parser("svg"); svg.add_argument("out", type=Path)
    csv_command = sub.add_parser("csv"); csv_command.add_argument("out", type=Path)
    args = parser.parse_args()
    if args.command in (None, "gui"):
        WayApp(args.way).run(); return
    if not args.way: parser.error("для этой команды необходим путь к .way")
    way = WayFile(args.way)
    if args.command == "info": print(f"map={way.map_name!r} room={way.room_name!r} nodes={len(way.nodes)} segments={len(way.segments)}")
    elif args.command == "export-json": args.out.write_text(json.dumps(way.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    elif args.command == "import-json": way.apply_dict(json.loads(args.json.read_text(encoding="utf-8"))); way.save(args.out)
    elif args.command == "svg": export_svg(way, args.out)
    elif args.command == "csv": export_csv(way, args.out)


if __name__ == "__main__":
    try: main()
    except Exception as error: print(f"ERROR: {error}", file=sys.stderr); sys.exit(1)
