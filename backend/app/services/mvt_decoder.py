"""Pure-Python Mapbox Vector Tile (MVT 2.1) decoder with heuristic clipping checks.

Zero extra dependencies (no mapbox_vector_tile / protobuf runtime required).
NOTE: `possible_tile_clipping` is strictly a HEURISTIC based on decoded vertex
proximity to tile boundaries (`edge_tolerance` MVT extent units). It indicates
that a geometry *may* have been clipped by tile generation; it does NOT
conclusively prove clipping.
"""

from dataclasses import dataclass
import gzip
import math
import struct
from typing import Any, Dict, List, Optional, Tuple

from pmtiles.tile import Compression
from shapely.geometry import LineString, MultiLineString, MultiPoint, MultiPolygon, Point, Polygon
from shapely.geometry.base import BaseGeometry


@dataclass(frozen=True)
class DecodedMvtFeature:
    layer: str
    feature_id: Optional[int]
    geom_type_code: int
    properties: Dict[str, Any]
    geometry: Optional[BaseGeometry]
    tile_z: int
    tile_x: int
    tile_y: int
    tile_extent: int
    possible_tile_clipping: bool
    clipping_note: Optional[str]

    @property
    def tile_zxy(self) -> str:
        return f"{self.tile_z}/{self.tile_x}/{self.tile_y}"


def _read_varint(buf: bytes, pos: int) -> Tuple[int, int]:
    result = 0
    shift = 0
    n = len(buf)
    while pos < n:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
        if shift > 70:
            raise ValueError("Malformed protobuf varint (exceeded 10 bytes).")
    raise ValueError("Truncated protobuf varint.")


def _zigzag(n: int) -> int:
    return (n >> 1) ^ -(n & 1)


def _iter_fields(buf: bytes):
    pos = 0
    n = len(buf)
    while pos < n:
        tag, pos = _read_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x7
        if wire_type == 0:
            val, pos = _read_varint(buf, pos)
        elif wire_type == 1:
            if pos + 8 > n:
                raise ValueError("Truncated 64-bit protobuf field.")
            val = buf[pos : pos + 8]
            pos += 8
        elif wire_type == 2:
            length, pos = _read_varint(buf, pos)
            if pos + length > n:
                raise ValueError("Truncated length-delimited protobuf field.")
            val = buf[pos : pos + length]
            pos += length
        elif wire_type == 5:
            if pos + 4 > n:
                raise ValueError("Truncated 32-bit protobuf field.")
            val = buf[pos : pos + 4]
            pos += 4
        else:
            break
        yield field_num, wire_type, val


def _decode_mvt_value(buf: bytes) -> Any:
    for fnum, wtype, val in _iter_fields(buf):
        if fnum == 1 and wtype == 2:
            return val.decode("utf-8", errors="replace")
        if fnum == 2 and wtype == 5:
            return struct.unpack("<f", val)[0]
        if fnum == 3 and wtype == 1:
            return struct.unpack("<d", val)[0]
        if fnum == 4 and wtype == 0:
            return val
        if fnum == 5 and wtype == 0:
            return val
        if fnum == 6 and wtype == 0:
            return _zigzag(val)
        if fnum == 7 and wtype == 0:
            return bool(val)
    return None


def _decode_geom_ints(buf: bytes) -> List[int]:
    out: List[int] = []
    pos = 0
    n = len(buf)
    while pos < n:
        v, pos = _read_varint(buf, pos)
        out.append(v)
    return out


def _mvt_geom_to_lonlat(
    geom_type: int,
    cmds: List[int],
    extent: int,
    z: int,
    tx: int,
    ty: int,
    edge_tolerance: int = 2,
) -> Tuple[Optional[BaseGeometry], bool, Optional[str]]:
    n_tiles = 1 << z
    near_edge_sides: set[str] = set()

    def _check_edge(px: int, py: int) -> None:
        if px <= edge_tolerance:
            near_edge_sides.add("west")
        if px >= extent - edge_tolerance:
            near_edge_sides.add("east")
        if py <= edge_tolerance:
            near_edge_sides.add("north")
        if py >= extent - edge_tolerance:
            near_edge_sides.add("south")

    def _to_ll(px: int, py: int) -> Tuple[float, float]:
        lon = ((tx + px / extent) / n_tiles) * 360.0 - 180.0
        n = math.pi - 2.0 * math.pi * (ty + py / extent) / n_tiles
        lat = math.degrees(math.atan(0.5 * (math.exp(n) - math.exp(-n))))
        return lon, lat

    i = 0
    cx = cy = 0
    parts: List[List[Tuple[float, float]]] = []
    cur: List[Tuple[float, float]] = []

    while i < len(cmds):
        cmd_int = cmds[i]
        i += 1
        cid = cmd_int & 0x7
        count = cmd_int >> 3
        if cid == 1:  # MoveTo
            if cur:
                parts.append(cur)
                cur = []
            for _ in range(count):
                if i + 1 >= len(cmds):
                    break
                cx += _zigzag(cmds[i])
                cy += _zigzag(cmds[i + 1])
                i += 2
                _check_edge(cx, cy)
                cur.append(_to_ll(cx, cy))
        elif cid == 2:  # LineTo
            for _ in range(count):
                if i + 1 >= len(cmds):
                    break
                cx += _zigzag(cmds[i])
                cy += _zigzag(cmds[i + 1])
                i += 2
                _check_edge(cx, cy)
                cur.append(_to_ll(cx, cy))
        elif cid == 7:  # ClosePath
            if cur:
                cur.append(cur[0])
                parts.append(cur)
                cur = []
    if cur:
        parts.append(cur)

    geom: Optional[BaseGeometry] = None
    if geom_type == 1:
        pts = [p for part in parts for p in part]
        if pts:
            geom = Point(pts[0]) if len(pts) == 1 else MultiPoint(pts)
    elif geom_type == 2:
        lines = [LineString(p) for p in parts if len(p) >= 2]
        if lines:
            geom = lines[0] if len(lines) == 1 else MultiLineString(lines)
    elif geom_type == 3:
        polys = []
        cur_outer = None
        cur_holes: List[List[Tuple[float, float]]] = []
        for ring in parts:
            if len(ring) < 4:
                continue
            if ring[0] != ring[-1]:
                ring.append(ring[0])
            area2 = sum(
                ring[k][0] * ring[k + 1][1] - ring[k + 1][0] * ring[k][1]
                for k in range(len(ring) - 1)
            )
            if area2 < 0:
                if cur_outer is not None:
                    polys.append((cur_outer, cur_holes))
                cur_outer = ring
                cur_holes = []
            else:
                if cur_outer is None:
                    cur_outer = ring
                else:
                    cur_holes.append(ring)
        if cur_outer is not None:
            polys.append((cur_outer, cur_holes))
        if polys:
            built = [Polygon(o, h) for o, h in polys]
            geom = built[0] if len(built) == 1 else MultiPolygon(built)

    # Heuristic only — proximity to tile edge suggests possible clipping but does not prove it.
    possible_clip = bool(near_edge_sides)
    note = None
    if possible_clip:
        sides_str = ",".join(sorted(near_edge_sides))
        note = (
            f"Heuristic warning: vertex within {edge_tolerance} extent units of tile edge "
            f"({sides_str}) at z={z}; does not conclusively prove clipping."
        )
    return geom, possible_clip, note


def lonlat_to_xyz(lon: float, lat: float, zoom: int) -> Tuple[int, int]:
    n = 1 << zoom
    x = int((lon + 180.0) / 360.0 * n)
    lat_rad = math.radians(max(-85.05112878, min(85.05112878, lat)))
    y = int((1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi) / 2.0 * n)
    return max(0, min(n - 1, x)), max(0, min(n - 1, y))


def bbox_to_tiles(bounds_wgs84: List[float], zoom: int) -> List[Tuple[int, int, int]]:
    west, south, east, north = [float(v) for v in bounds_wgs84]
    x0, y0 = lonlat_to_xyz(west, north, zoom)
    x1, y1 = lonlat_to_xyz(east, south, zoom)
    return [(zoom, x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)]


def decode_mvt_tile(
    raw: bytes,
    z: int,
    tx: int,
    ty: int,
    *,
    compression: Compression = Compression.UNKNOWN,
    edge_tolerance: int = 2,
    include_layers: Optional[set[str]] = None,
    exclude_layers: Optional[set[str]] = None,
) -> Dict[str, List[DecodedMvtFeature]]:
    """Decodes one MVT tile into WGS84 Shapely geometries with heuristic clipping flags."""
    if not raw:
        return {}
    if compression == Compression.GZIP or raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)

    layers: Dict[str, List[DecodedMvtFeature]] = {}
    for fnum, wtype, lbuf in _iter_fields(raw):
        if fnum != 3 or wtype != 2:
            continue
        name = ""
        extent = 4096
        keys: List[str] = []
        values: List[Any] = []
        raw_feats: List[bytes] = []
        for lf, lw, lv in _iter_fields(lbuf):
            if lf == 1 and lw == 2:
                name = lv.decode("utf-8", errors="replace")
            elif lf == 2 and lw == 2:
                raw_feats.append(lv)
            elif lf == 3 and lw == 2:
                keys.append(lv.decode("utf-8", errors="replace"))
            elif lf == 4 and lw == 2:
                values.append(_decode_mvt_value(lv))
            elif lf == 5 and lw == 0:
                extent = int(lv) or 4096

        if include_layers is not None and name not in include_layers:
            continue
        if exclude_layers is not None and name in exclude_layers:
            continue

        decoded_list: List[DecodedMvtFeature] = []
        for fbuf in raw_feats:
            fid: Optional[int] = None
            tags: List[int] = []
            gtype = 0
            gbuf = b""
            for ff, fw, fv in _iter_fields(fbuf):
                if ff == 1 and fw == 0:
                    fid = int(fv)
                elif ff == 2 and fw == 2:
                    tags = _decode_geom_ints(fv)
                elif ff == 3 and fw == 0:
                    gtype = int(fv)
                elif ff == 4 and fw == 2:
                    gbuf = fv
            props: Dict[str, Any] = {}
            for k in range(0, len(tags) - 1, 2):
                ki, vi = tags[k], tags[k + 1]
                if ki < len(keys) and vi < len(values):
                    props[keys[ki]] = values[vi]

            geom, possible_clip, clip_note = _mvt_geom_to_lonlat(
                gtype,
                _decode_geom_ints(gbuf),
                extent,
                z,
                tx,
                ty,
                edge_tolerance=edge_tolerance,
            )
            decoded_list.append(
                DecodedMvtFeature(
                    layer=name,
                    feature_id=fid,
                    geom_type_code=gtype,
                    properties=props,
                    geometry=geom,
                    tile_z=z,
                    tile_x=tx,
                    tile_y=ty,
                    tile_extent=extent,
                    possible_tile_clipping=possible_clip,
                    clipping_note=clip_note,
                )
            )
        layers[name] = decoded_list
    return layers
