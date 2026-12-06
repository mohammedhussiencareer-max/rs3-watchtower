"""Typed events, Watchtower design tokens, and immutable snapshot models."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional, Tuple


class AlertKind(str, Enum):
    SEREN = "seren"
    ARTEFACT = "artefact"
    CUSTOM = "custom"
    INV_FULL = "inv_full"
    CRAFTING = "crafting"
    LOGOUT = "logout"
    BLIND = "blind"
    AUDIO = "audio"
    FLASH = "flash"
    MANUAL = "manual"


# The Watchtower: Gielinor God-coded alert palette, glyphs, labels & priority
ALERT_META: Dict[AlertKind, dict] = {
    AlertKind.SEREN: {
        "label": "Seren Spirit",
        "glyph": "✦",
        "color": "#6FE3D6",
        "rgb": (111, 227, 214),
        "priority": 0,
    },
    AlertKind.ARTEFACT: {
        "label": "Artefact Found",
        "glyph": "⛏",
        "color": "#E0853D",
        "rgb": (224, 133, 61),
        "priority": 1,
    },
    AlertKind.CUSTOM: {
        "label": "Custom Rule",
        "glyph": "★",
        "color": "#B28BE0",
        "rgb": (178, 139, 224),
        "priority": 2,
    },
    AlertKind.INV_FULL: {
        "label": "Inventory Full",
        "glyph": "!",
        "color": "#F0C23B",
        "rgb": (240, 194, 59),
        "priority": 3,
    },
    AlertKind.CRAFTING: {
        "label": "Crafting Done",
        "glyph": "✓",
        "color": "#7FBF5A",
        "rgb": (127, 191, 90),
        "priority": 4,
    },
    AlertKind.LOGOUT: {
        "label": "Logout Soon",
        "glyph": "⏱",
        "color": "#F0594B",
        "rgb": (240, 89, 75),
        "priority": 5,
    },
    AlertKind.BLIND: {
        "label": "Capture Blind",
        "glyph": "◌",
        "color": "#F0594B",
        "rgb": (240, 89, 75),
        "priority": 6,
    },
    AlertKind.AUDIO: {
        "label": "Sound Alert",
        "glyph": "♪",
        "color": "#6C9BEA",
        "rgb": (108, 155, 234),
        "priority": 7,
    },
    AlertKind.FLASH: {
        "label": "Flash Alert",
        "glyph": "◈",
        "color": "#6C9BEA",
        "rgb": (108, 155, 234),
        "priority": 7,
    },
    AlertKind.MANUAL: {
        "label": "Test Alert",
        "glyph": "◈",
        "color": "#6C9BEA",
        "rgb": (108, 155, 234),
        "priority": 8,
    },
}


def alert_priority(kind: AlertKind) -> int:
    return int(ALERT_META.get(kind, {}).get("priority", 9))


@dataclass(frozen=True)
class AlertItem:
    alert_id: str
    client_id: str
    hwnd: int
    kind: AlertKind
    rule_id: str
    title: str
    detail: str
    score: float
    ts: float
    snapshot_file: str = ""

    def to_dict(self) -> dict:
        meta = ALERT_META.get(self.kind, ALERT_META[AlertKind.MANUAL])
        return {
            "alert_id": self.alert_id,
            "client_id": self.client_id,
            "kind": self.kind.value,
            "rule_id": self.rule_id,
            "title": self.title,
            "detail": self.detail,
            "glyph": meta["glyph"],
            "color": meta["color"],
            "priority": meta["priority"],
            "score": round(self.score, 2),
            "ts": self.ts,
            "has_snapshot": bool(self.snapshot_file),
        }


@dataclass(frozen=True)
class CustomSnipRule:
    snip_id: str
    name: str
    image_file: str  # relative filename under custom_snips/
    enabled: bool = True
    color_mode: str = "gray"  # "gray" or "color"
    trigger_on: str = "appears"  # "appears" or "disappears"
    threshold: float = 0.82
    roi: Optional[Tuple[int, int, int, int]] = None  # optional (x1, y1, x2, y2)

    def to_dict(self) -> dict:
        return {
            "snip_id": self.snip_id,
            "name": self.name,
            "image_file": self.image_file,
            "enabled": self.enabled,
            "color_mode": self.color_mode,
            "trigger_on": self.trigger_on,
            "threshold": round(self.threshold, 3),
            "roi": list(self.roi) if self.roi else None,
        }
