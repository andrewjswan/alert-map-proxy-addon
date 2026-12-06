"""SVG to PNG alert map renderer using resvg_py with in-memory caching."""

import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

import config
import defusedxml.ElementTree as SafeET
import resvg_py

LOGGER = logging.getLogger(__name__)

# Default fallback color palette matching static/colors.css
DEFAULT_COLORS = {
    "bg-color": "#111317",
    "region-default": "#252932",
    "region-border": "#383e4c",
    "oblast-border": "#525b70",
    "alert-red": "#d93829",
    "alert-yellow": "#d99b26",
    "threat-uav": "#e67e22",
    "threat-missile": "#c0392b",
    "threat-ballistic": "#8e44ad",
    "threat-kab": "#d35400",
    "threat-explosion": "#ff1e1e",
}

# Threat priority order mapped to CSS color variable names
THREAT_COLOR_PRIORITY: tuple[tuple[tuple[str, ...], str], ...] = (
    (("explosions",), "threat-explosion"),
    (("ballistic",), "threat-ballistic"),
    (("missiles",), "threat-missile"),
    (("kabs",), "threat-kab"),
    (("drones", "recon"), "threat-uav"),
)

CSS_VAR_PATTERN = re.compile(r"--([a-zA-Z0-9_-]+)\s*:\s*([^;]+);")
SVG_NS = "http://www.w3.org/2000/svg"
VIEWBOX_PARTS_COUNT = 4
ET.register_namespace("", SVG_NS)

# In-memory cache: (state_updated, svg_mtime, css_mtime, timeout_min, width, bg) -> png_bytes
_png_cache: dict[tuple, bytes] = {}
_MAX_CACHE_ENTRIES = 16


def _resolve_asset_path(filename: str) -> Path:
    """Return custom override path from /config if present, otherwise built-in static path."""
    custom_path = Path(config.YAML_CONFIG_PATH) / filename
    if custom_path.exists():
        return custom_path
    return Path(__file__).parent / "static" / filename


def _load_colors(css_path: Path) -> dict[str, str]:
    """Parse CSS custom properties from colors.css with fallback defaults."""
    colors = dict(DEFAULT_COLORS)
    if not css_path.exists():
        return colors

    css_text = css_path.read_text(encoding="utf-8")
    for match in CSS_VAR_PATTERN.finditer(css_text):
        var_name, var_value = match.group(1).strip(), match.group(2).strip()
        colors[var_name] = var_value
    return colors


def _build_reverse_mapping() -> tuple[dict[str, str], dict[str, str]]:
    """Build reverse lookup tables: any_id -> province_name and primary_id -> province_name."""
    id_to_province: dict[str, str] = {}
    primary_id_to_province: dict[str, str] = {}

    for province_name, ids in config.EXTENDED_MAPPING_MATRIX.items():
        if not isinstance(ids, list) or not ids:
            continue
        primary_str = str(ids[0])
        primary_id_to_province[primary_str] = province_name

        for idx, region_id in enumerate(ids):
            id_str = str(region_id)
            if idx == 0 or id_str not in id_to_province:
                id_to_province[id_str] = province_name

    return id_to_province, primary_id_to_province


def _is_threat_fresh(threats: dict, timeout_min: int, now_dt: datetime) -> bool:
    """Check whether tactical threats timestamp is within the allowed timeout window."""
    updated_raw = threats.get("updated")
    if timeout_min <= 0 or not isinstance(updated_raw, str):
        return False

    try:
        updated_dt = datetime.fromisoformat(updated_raw)
    except ValueError:
        return False

    if updated_dt.tzinfo is None:
        updated_dt = updated_dt.replace(tzinfo=config.CURRENT_TZ)
    return (now_dt - updated_dt).total_seconds() / 60.0 <= timeout_min


def _resolve_region_color(
    region_data: dict | None,
    colors: dict[str, str],
    timeout_min: int,
    now_dt: datetime,
) -> str | None:
    """Determine fill color for a region state, or None if inactive."""
    if not region_data:
        return None

    threats = region_data.get("threats") or {}
    if _is_threat_fresh(threats, timeout_min, now_dt):
        for threat_keys, color_key in THREAT_COLOR_PRIORITY:
            if any(threats.get(key) for key in threat_keys):
                return colors[color_key]

    alerts = region_data.get("alerts") or {}
    if alerts.get("enabled"):
        return colors["alert-yellow"] if alerts.get("yellow") else colors["alert-red"]

    return None


def _style_raion_group(
    elem: ET.Element,
    province_colors: dict[str, str | None],
    id_to_province: dict[str, str],
    primary_id_to_province: dict[str, str],
    colors: dict[str, str],
) -> None:
    """Apply fill and border attributes to all paths inside a raion <g> element."""
    r_id = elem.attrib.get("data-id", "")
    o_id = elem.attrib.get("data-oblast", "")

    # 1. Inherit parent oblast color if active
    fill_color: str | None = None
    if o_id and o_id in id_to_province:
        fill_color = province_colors.get(id_to_province[o_id])

    # 2. Override with primary raion/city color if active (or if oblast is inactive)
    if r_id and r_id in primary_id_to_province:
        specific_color = province_colors.get(primary_id_to_province[r_id])
        if specific_color or not fill_color:
            fill_color = specific_color

    final_fill = fill_color or colors["region-default"]
    region_stroke = colors["region-border"]

    for child in elem:
        if child.tag.split("}")[-1] == "path":
            child.attrib["fill"] = final_fill
            child.attrib["stroke"] = region_stroke
            child.attrib["stroke-width"] = "0.22"
            child.attrib["stroke-linejoin"] = "round"


def _style_oblast_group(elem: ET.Element, oblast_stroke: str) -> None:
    """Apply outline border attributes to all paths inside an oblast <g> element."""
    for child in elem:
        if child.tag.split("}")[-1] == "path":
            child.attrib["fill"] = "none"
            child.attrib["stroke"] = oblast_stroke
            child.attrib["stroke-width"] = "0.55"
            child.attrib["stroke-linejoin"] = "round"


def _colorize_svg(
    svg_text: str,
    colors: dict[str, str],
    timeout_min: int,
    width: int,
    bg_override: str | None,
) -> str:
    """Apply region fill colors, borders, and background rect to the SVG XML."""
    root = SafeET.fromstring(svg_text)

    # Calculate proportional height from viewBox (default 260x175)
    view_box = root.attrib.get("viewBox", "0 0 260 175").split()
    vb_width = float(view_box[2]) if len(view_box) == VIEWBOX_PARTS_COUNT else 260.0
    vb_height = float(view_box[3]) if len(view_box) == VIEWBOX_PARTS_COUNT else 175.0
    height = max(1, round(width * (vb_height / vb_width)))

    root.attrib["width"] = str(width)
    root.attrib["height"] = str(height)

    # Insert background rectangle unless bg=transparent
    bg_color = bg_override if bg_override is not None else colors["bg-color"]
    if bg_color.lower() != "transparent":
        bg_rect = ET.Element(
            f"{{{SVG_NS}}}rect",
            {
                "x": "0",
                "y": "0",
                "width": str(vb_width),
                "height": str(vb_height),
                "fill": bg_color,
            },
        )
        root.insert(0, bg_rect)

    states = config.state_cache.get("states") or {}
    id_to_province, primary_id_to_province = _build_reverse_mapping()
    now_dt = datetime.now(config.CURRENT_TZ)

    province_colors = {prov_name: _resolve_region_color(region_data, colors, timeout_min, now_dt) for prov_name, region_data in states.items()}
    oblast_stroke = colors["oblast-border"]

    for elem in root.iter():
        if elem.tag.split("}")[-1] != "g":
            continue
        elem_classes = elem.attrib.get("class", "").split()
        if "raion" in elem_classes:
            _style_raion_group(
                elem,
                province_colors,
                id_to_province,
                primary_id_to_province,
                colors,
            )
        elif "oblast" in elem_classes:
            _style_oblast_group(elem, oblast_stroke)

    return ET.tostring(root, encoding="unicode")


def render_map_png(
    timeout_min: int = 15,
    width: int = 1000,
    bg_override: str | None = None,
) -> bytes:
    """Render the current alert map state to PNG bytes with in-memory caching."""
    svg_path = _resolve_asset_path(config.YAML_MAP_PICTURE)
    css_path = _resolve_asset_path(config.YAML_MAP_COLORS)

    svg_mtime = svg_path.stat().st_mtime if svg_path.exists() else 0.0
    css_mtime = css_path.stat().st_mtime if css_path.exists() else 0.0
    state_updated = str(config.state_cache.get("updated", ""))

    cache_key = (
        state_updated,
        svg_mtime,
        css_mtime,
        timeout_min,
        width,
        bg_override,
    )
    cached = _png_cache.get(cache_key)
    if cached is not None:
        return cached

    svg_text = svg_path.read_text(encoding="utf-8")
    colors = _load_colors(css_path)
    styled_svg = _colorize_svg(svg_text, colors, timeout_min, width, bg_override)

    png_bytes = bytes(resvg_py.svg_to_bytes(svg_string=styled_svg))

    # Keep cache bounded
    if len(_png_cache) >= _MAX_CACHE_ENTRIES:
        _png_cache.clear()
    _png_cache[cache_key] = png_bytes

    return png_bytes
