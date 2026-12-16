"""Self-contained SVG status badge generation from GhostState receipts."""

from __future__ import annotations

import html
import json
from dataclasses import dataclass
from pathlib import Path

BADGE_GREEN = "#2ea44f"
BADGE_RED = "#cf222e"
BADGE_YELLOW = "#dfb317"
BADGE_LABEL_BG = "#555555"


class BadgeError(RuntimeError):
    """Raised when reading a receipt or generating an SVG badge fails."""


@dataclass(frozen=True)
class BadgeSpec:
    """Visual specification for a rendered GhostState SVG badge."""

    label: str
    message: str
    color: str
    text_color: str


def badge_spec_for_status(status: str) -> BadgeSpec:
    """Map a verification receipt status string to badge text and color."""
    if status == "clean_pass":
        return BadgeSpec(
            label="ghoststate",
            message="verified clean",
            color=BADGE_GREEN,
            text_color="#ffffff",
        )
    if status in ("isolated", "dirty_also_fails"):
        return BadgeSpec(
            label="ghoststate",
            message="hidden state found",
            color=BADGE_RED,
            text_color="#ffffff",
        )
    return BadgeSpec(
        label="ghoststate",
        message="inconclusive",
        color=BADGE_YELLOW,
        text_color="#1f2328",
    )


def render_badge_svg(status: str) -> str:
    """Render a crisp, self-contained SVG badge for a verification status."""
    spec = badge_spec_for_status(status)
    left_width = max(72, round(len(spec.label) * 6.6) + 14)
    right_width = max(84, round(len(spec.message) * 6.5) + 18)
    total_width = left_width + right_width

    title_text = html.escape(f"{spec.label}: {spec.message}")
    label_text = html.escape(spec.label)
    message_text = html.escape(spec.message)
    left_x = left_width / 2
    right_x = left_width + (right_width / 2)

    msg_shadow = (
        f'<text x="{right_x:.1f}" y="15" fill="#ffffff" fill-opacity="0.35">{message_text}</text>'
        if spec.text_color == "#1f2328"
        else f'<text x="{right_x:.1f}" y="15" fill="#010101" fill-opacity="0.3">{message_text}</text>'
    )

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{total_width}" height="20" '
        f'role="img" aria-label="{title_text}">\n'
        f"  <title>{title_text}</title>\n"
        f'  <linearGradient id="gs-grad" x2="0" y2="100%">\n'
        f'    <stop offset="0" stop-color="#bbb" stop-opacity=".1"/>\n'
        f'    <stop offset="1" stop-opacity=".1"/>\n'
        f"  </linearGradient>\n"
        f'  <clipPath id="gs-clip">\n'
        f'    <rect width="{total_width}" height="20" rx="3" fill="#fff"/>\n'
        f"  </clipPath>\n"
        f'  <g clip-path="url(#gs-clip)">\n'
        f'    <rect width="{left_width}" height="20" fill="{BADGE_LABEL_BG}"/>\n'
        f'    <rect x="{left_width}" width="{right_width}" height="20" fill="{spec.color}"/>\n'
        f'    <rect width="{total_width}" height="20" fill="url(#gs-grad)"/>\n'
        f"  </g>\n"
        f'  <g fill="#fff" text-anchor="middle" '
        f'font-family="Verdana,Geneva,DejaVu Sans,sans-serif" '
        f'text-rendering="geometricPrecision" font-size="11">\n'
        f'    <text x="{left_x:.1f}" y="15" fill="#010101" fill-opacity="0.3">{label_text}</text>\n'
        f'    <text x="{left_x:.1f}" y="14" fill="#ffffff">{label_text}</text>\n'
        f"    {msg_shadow}\n"
        f'    <text x="{right_x:.1f}" y="14" fill="{spec.text_color}">{message_text}</text>\n'
        f"  </g>\n"
        f"</svg>\n"
    )


def write_badge_from_receipt(receipt_path: Path, out_path: Path) -> BadgeSpec:
    """Read receipt_path, render its SVG badge, and write it to out_path."""
    try:
        raw = receipt_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BadgeError(f"Could not read receipt file '{receipt_path}': {exc}") from exc

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise BadgeError(f"Invalid JSON in receipt file '{receipt_path}': {exc}") from exc

    if not isinstance(payload, dict) or not isinstance(payload.get("status"), str):
        raise BadgeError(f"Receipt file '{receipt_path}' is missing a string 'status' field.")

    status = payload["status"]
    spec = badge_spec_for_status(status)
    svg = render_badge_svg(status)
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(svg, encoding="utf-8")
    except OSError as exc:
        raise BadgeError(f"Could not write badge SVG '{out_path}': {exc}") from exc
    return spec
