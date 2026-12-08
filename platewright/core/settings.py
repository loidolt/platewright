"""Deployment settings: wording, targets, printers, palette. Stored as JSON values."""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from platewright.core.palette import validate_palette

DEFAULTS: dict = {
    "unit_name": "part",
    "period_target": 0,  # good parts per month; 0 = no target
    "max_plate_hours": 14,
    "assumed_fail_rate": 0.03,
    "reorder_days": 21,
    "operator_group": "Platewright operators",
    "library_folder": "Production plates",
    "retired_folder": "Retired plates",
    "printers": {},
    "palette": {},
    "messages": True,  # demand alerts and the weekly summary through Bambuddy's channels
    "summary_weekday": 0,  # Monday
    "summary_hour": 8,
    # A Brother QL label printer on the network, for spool and bag labels. No address = none.
    "label_printer_host": "",
    "label_printer_protocol": "ipp",  # ipp (port 631) or raw (port 9100)
    "label_printer_model": "QL-810W",
    "label_size": "29x90",
    # The request page, as outside requesters see it: its name (also the sender name of its
    # emails), a few welcome lines, and who to ask (an email address, phone or name).
    "portal_title": "Requests",
    "portal_intro": "",
    "portal_contact": "",
}


@dataclass(frozen=True)
class Settings:
    unit_name: str = "part"
    period_target: int = 0
    max_plate_hours: float = 14
    assumed_fail_rate: float = 0.03
    reorder_days: float = 21
    operator_group: str = "Platewright operators"
    library_folder: str = "Production plates"
    retired_folder: str = "Retired plates"
    printers: dict = field(default_factory=dict)
    palette: dict = field(default_factory=dict)
    messages: bool = True
    summary_weekday: int = 0
    summary_hour: int = 8
    label_printer_host: str = ""
    label_printer_protocol: str = "ipp"
    label_printer_model: str = "QL-810W"
    label_size: str = "29x90"
    portal_title: str = "Requests"
    portal_intro: str = ""
    portal_contact: str = ""

    @classmethod
    def from_values(cls, values: dict) -> Settings:
        v = {**DEFAULTS, **{k: values[k] for k in DEFAULTS if k in values}}
        return cls(
            unit_name=str(v["unit_name"]) or "part",
            period_target=int(v["period_target"] or 0),
            max_plate_hours=float(v["max_plate_hours"]),
            assumed_fail_rate=float(v["assumed_fail_rate"]),
            reorder_days=float(v["reorder_days"]),
            operator_group=str(v["operator_group"]),
            library_folder=str(v["library_folder"]),
            retired_folder=str(v["retired_folder"]),
            printers=dict(v["printers"]),
            palette=dict(v["palette"]),
            messages=bool(v["messages"]),
            summary_weekday=int(v["summary_weekday"]) % 7,
            summary_hour=min(max(int(v["summary_hour"]), 0), 23),
            label_printer_host=str(v["label_printer_host"]).strip(),
            label_printer_protocol=str(v["label_printer_protocol"]).strip(),
            label_printer_model=str(v["label_printer_model"]).strip(),
            label_size=str(v["label_size"]).strip(),
            portal_title=" ".join(str(v["portal_title"]).split())[:60] or "Requests",
            portal_intro=str(v["portal_intro"]).strip()[:600],
            portal_contact=" ".join(str(v["portal_contact"]).split())[:120],
        )

    @property
    def labels_on(self) -> bool:
        return bool(self.label_printer_host)

    def unit(self, n: int | None = None) -> str:
        return self.unit_name if n == 1 else self.unit_name + "s"

    @property
    def plates_per_day(self) -> float:
        return sum(float(p.get("plates_per_day", 1)) for p in self.printers.values()) or 1.0

    @property
    def printer_models(self) -> list[str]:
        return sorted({p["model"] for p in self.printers.values() if p.get("model")})

    def problems(self) -> list[str]:
        out = validate_palette(self.palette)
        if not self.printers:
            out.append("no printers set up")
        if not self.library_folder.strip() or not self.retired_folder.strip():
            out.append("both Bambuddy folder names are needed")
        elif self.library_folder.strip() == self.retired_folder.strip():
            out.append("retired plates need a different Bambuddy folder than production plates")
        if not (math.isfinite(self.assumed_fail_rate) and 0 <= self.assumed_fail_rate < 0.9):
            out.append("the assumed fail rate must be 0 to 90 %")
        for label, v in (("monthly target", self.period_target), ("longest plate", self.max_plate_hours),
                         ("reorder days", self.reorder_days)):
            if not math.isfinite(v) or v < 0:
                out.append(f"{label} can't be negative")
        for key, p in self.printers.items():
            per = float(p.get("plates_per_day", 1))
            if not math.isfinite(per) or per < 0:
                out.append(f"printer {key}: plates per day can't be negative")
        return out

    def printer_key(self, bambuddy_name: str | None) -> str:
        """The settings' printer for a printer name Bambuddy reports."""
        n = (bambuddy_name or "").lower()
        for key, info in self.printers.items():
            if n and n in (key.lower(), (info.get("bambuddy_name") or "").lower()):
                return key
        if len(self.printers) == 1:
            return next(iter(self.printers))
        return bambuddy_name or "?"


def from_toys_config(cfg: dict) -> dict:
    """Settings values from a toys.py config.json."""
    out = {k: cfg[k] for k in ("unit_name", "max_plate_hours", "assumed_fail_rate", "reorder_days",
                               "printers", "palette") if k in cfg}
    if "monthly_target" in cfg:
        out["period_target"] = cfg["monthly_target"]
    return out
