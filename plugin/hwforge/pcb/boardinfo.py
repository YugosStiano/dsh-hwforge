"""Plain board snapshot container shared by the IPC and file-based readers.

No KiCad Python import here: file-mode Studio works with any Python 3.11.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class BoardInfo:
    name: str
    bounds: tuple[float, float, float, float] = (0.0, 0.0, 100.0, 80.0)
    layers: list[str] = field(default_factory=list)
    tracks: list[dict] = field(default_factory=list)
    vias: list[dict] = field(default_factory=list)
    pads: list[dict] = field(default_factory=list)
    footprints: list[dict] = field(default_factory=list)
    zones: list[dict] = field(default_factory=list)
    shapes: list[dict] = field(default_factory=list)
    outline: list[list[tuple[float, float]]] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "bounds": [round(v, 3) for v in self.bounds],
            "layers": self.layers,
            "counts": {
                "tracks": len(self.tracks),
                "vias": len(self.vias),
                "pads": len(self.pads),
                "footprints": len(self.footprints),
                "zones": len(self.zones),
                "shapes": len(self.shapes),
            },
        }
