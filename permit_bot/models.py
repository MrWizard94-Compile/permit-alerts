"""Normalized permit record.

Fact fields (permit_number, address, valuation, contact) are copied verbatim
from the city's API record by the source normalizers. Nothing downstream is
allowed to change them; renderers print them straight from here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

NOT_LISTED = "not listed"


@dataclass
class Permit:
    source: str                    # registry key, e.g. "nyc"
    city: str                      # display label, e.g. "New York City"
    permit_number: str             # verbatim from API
    address: str | None            # assembled only from API address parts
    valuation: float | None        # parsed from the API cost field
    contact: str | None            # verbatim name(s) from API, with role labels
    event_date: str | None         # YYYY-MM-DD
    date_kind: str                 # "Filed" or "Issued"
    description: str = ""
    work_type: str = ""
    use: str = ""                  # occupancy / building type / use code text
    dwelling_units: str = ""
    link: str | None = None
    trade_contacts: dict[str, str] = field(default_factory=dict)  # trade -> contractor already named in the record
    flags: set[str] = field(default_factory=set)   # structured hints: hvac, electrical, signage, roofing, fitout, new_building, single_family
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> str:
        return f"{self.source}:{self.permit_number}"

    def to_row(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "city": self.city,
            "permit_number": self.permit_number,
            "address": self.address,
            "valuation": self.valuation,
            "contact": self.contact,
            "event_date": self.event_date,
            "date_kind": self.date_kind,
            "description": self.description,
            "work_type": self.work_type,
            "use": self.use,
            "dwelling_units": self.dwelling_units,
            "link": self.link,
            "trade_contacts": self.trade_contacts,
            "flags": sorted(self.flags),
        }

    @classmethod
    def from_row(cls, row: dict[str, Any], raw: dict[str, Any] | None = None) -> "Permit":
        data = dict(row)
        data["flags"] = set(data.get("flags") or [])
        data["trade_contacts"] = dict(data.get("trade_contacts") or {})
        data["raw"] = raw or {}
        return cls(**data)
