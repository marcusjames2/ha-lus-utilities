"""Rates LUS publishes on lus.org, read from its rate schedule PDFs.

Each service's rate page links the current schedules. Every schedule dates
itself by meter reading: the monthly fuel charge applies "beginning with meter
readings dated December 1, 2026", and the base schedules are "effective with
the November 2026 billing cycle". So a published rate applies to every bill
whose closing meter reading is on or after that date, for the whole bill period.

Kept free of Home Assistant imports so it can be tested on its own.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
import html
from io import BytesIO
import re
from typing import Any

import aiohttp

RATE_PAGES = {
    "electric": "https://lus.org/rates/electric-rates/",
    "water": "https://lus.org/rates/water-rates/",
    "wastewater": "https://lus.org/rates/wastewater-rates/",
}
AREAS = ("in_city", "non_city")

# Plausible values; anything outside means the document changed and isn't used.
LIMITS: dict[str, tuple[float, float]] = {
    "electric_fuel_adjustment_rate": (0.001, 0.25),
    "electric_energy_rate": (0.005, 0.40),
    "electric_customer_charge": (1.0, 100.0),
    "water_tier1_rate": (0.0002, 0.03),
    "water_tier2_rate": (0.0002, 0.05),
    "water_customer_charge": (1.0, 100.0),
    "wastewater_rate": (0.0005, 0.05),
    "wastewater_customer_charge": (1.0, 100.0),
}

_RETRIES = 3
_TIMEOUT = aiohttp.ClientTimeout(total=60)
_HEADERS = {"User-Agent": "Mozilla/5.0 (Home Assistant LUS integration)"}


class PublishedRatesError(Exception):
    """A rate page or schedule couldn't be read as expected."""


@dataclass(frozen=True)
class PublishedRate:
    """One rate from a schedule, from the first meter reading it applies to."""

    field: str  # a Rates field
    value: float
    effective: date


class PublishedRates:
    """Every published rate seen so far, by field and effective date.

    Earlier values are kept when newer ones arrive, so history stays priced
    at the rates of its own bills.
    """

    def __init__(self, entries: Iterable[PublishedRate] = ()) -> None:
        self._by_field: dict[str, dict[date, float]] = {}
        for entry in entries:
            self._by_field.setdefault(entry.field, {})[entry.effective] = entry.value

    def __bool__(self) -> bool:
        return bool(self._by_field)

    @property
    def entries(self) -> list[PublishedRate]:
        return sorted(
            (
                PublishedRate(field, value, effective)
                for field, by_date in self._by_field.items()
                for effective, value in by_date.items()
            ),
            key=lambda e: (e.effective, e.field),
        )

    @property
    def earliest(self) -> date | None:
        dates = [d for by_date in self._by_field.values() for d in by_date]
        return min(dates) if dates else None

    def merge(self, rates: Iterable[PublishedRate]) -> date | None:
        """Add `rates`; return the earliest effective date that's new or changed."""
        changed: date | None = None
        for rate in rates:
            by_date = self._by_field.setdefault(rate.field, {})
            if by_date.get(rate.effective) != rate.value:
                by_date[rate.effective] = rate.value
                changed = min(changed or rate.effective, rate.effective)
        return changed

    def overrides(self, read: date) -> dict[str, float]:
        """The published value of each field for a bill whose closing read is `read`."""
        result = {}
        for field, by_date in self._by_field.items():
            dates = [d for d in by_date if d <= read]
            if dates:
                result[field] = by_date[max(dates)]
        return result

    def as_list(self) -> list[dict[str, Any]]:
        return [
            {"field": e.field, "value": e.value, "effective": e.effective.isoformat()}
            for e in self.entries
        ]

    @classmethod
    def from_list(cls, items: Iterable[Mapping[str, Any]]) -> PublishedRates:
        return cls(
            PublishedRate(i["field"], float(i["value"]), date.fromisoformat(i["effective"]))
            for i in items
        )


# --- Finding the documents --------------------------------------------------

# Link text on the rate pages for each document; the fuel charge has no area.
_LINKS = {
    "fuel": ("electric", r"Fuel Charge"),
    "electric": ("electric", r"Residential Electric Service \({area}\)"),
    "water": ("water", r"Residential Water Service \({area}\)"),
    "wastewater": ("wastewater", r"Residential Wastewater Service \({area}\)"),
}
_AREA_TEXT = {"in_city": "in-city", "non_city": "non-city"}


def find_links(page_html: str) -> list[tuple[str, str]]:
    """(link text, PDF URL) for every PDF linked on a rate page."""
    links = []
    for match in re.finditer(
        r'<a\s[^>]*href="([^"]+\.pdf)"[^>]*>(.*?)</a>', page_html, re.S | re.I
    ):
        text = html.unescape(re.sub(r"<[^>]+>", " ", match.group(2)))
        links.append((" ".join(text.split()), html.unescape(match.group(1))))
    return links


def document_url(kind: str, page_html: str, area: str) -> str:
    """URL of a kind of schedule ("fuel", "electric", "water", "wastewater")."""
    _, pattern = _LINKS[kind]
    regex = re.compile(
        "^" + pattern.format(area=re.escape(_AREA_TEXT[area])) + "$", re.I
    )
    for text, url in find_links(page_html):
        if regex.match(text):
            return url
    raise PublishedRatesError(f"No '{kind}' schedule linked on the rate page")


# --- Reading the documents ----------------------------------------------------


def pdf_text(content: bytes) -> str:
    """The text of a PDF, with runs of whitespace collapsed."""
    import pdfplumber  # noqa: PLC0415 - only needed when published rates are on

    with pdfplumber.open(BytesIO(content)) as pdf:
        text = " ".join((page.extract_text() or "") for page in pdf.pages)
    return " ".join(text.split())


def _money(pattern: str, text: str, what: str) -> float:
    match = re.search(pattern, text, re.I)
    if not match:
        raise PublishedRatesError(f"No {what} found")
    return float(match.group(1).replace(",", ""))


def _billing_cycle_month(text: str) -> date:
    """First day of the month in "effective with the November 2026 billing cycle"."""
    match = re.search(r"effective with the (\w+) (\d{4}) billing cycle", text, re.I)
    if not match:
        raise PublishedRatesError("No effective billing cycle found")
    month = datetime.strptime(match.group(1)[:3], "%b").month
    return date(int(match.group(2)), month, 1)


def parse_schedule(kind: str, text: str) -> list[PublishedRate]:
    """The rates in one schedule's text. Raises PublishedRatesError if it doesn't read."""
    if kind == "fuel":
        match = re.search(
            r"\(\$(\d+\.\d+)\)\s*per\s*kilowatt-?\s*hour\s+beginning with meter readings dated\s+"
            r"(\w+ \d{1,2}, \d{4})",
            text,
            re.I,
        )
        if not match:
            raise PublishedRatesError("No fuel charge found")
        effective = datetime.strptime(match.group(2), "%B %d, %Y").date()
        rates = [PublishedRate("electric_fuel_adjustment_rate", float(match.group(1)), effective)]
    elif kind == "electric":
        effective = _billing_cycle_month(text)
        rates = [
            PublishedRate(
                "electric_customer_charge",
                _money(r"Customer charge, per billing period:\s*\$(\d[\d,]*\.\d+)", text, "customer charge"),
                effective,
            ),
            PublishedRate(
                "electric_energy_rate",
                _money(r"Energy charge:\s*\$(\d+\.\d+)\s*/\s*kWh", text, "energy charge"),
                effective,
            ),
        ]
    elif kind == "water":
        effective = _billing_cycle_month(text)
        rates = [
            PublishedRate(
                "water_tier1_rate",
                _money(r"Summer Tier 1 is \$(\d+\.\d+) per 1,000 gallons", text, "tier 1 rate") / 1000,
                effective,
            ),
            PublishedRate(
                "water_tier2_rate",
                _money(r"Summer Tier 2 is \$(\d+\.\d+) per 1,000 gallons", text, "tier 2 rate") / 1000,
                effective,
            ),
            # The residential meter size; larger meters aren't modelled.
            PublishedRate(
                "water_customer_charge",
                _money(r"¾ or less \$(\d[\d,]*\.\d+)", text, "¾-inch customer charge"),
                effective,
            ),
        ]
    elif kind == "wastewater":
        effective = _billing_cycle_month(text)
        rates = [
            PublishedRate(
                "wastewater_rate",
                _money(r"volumetric charge shall be \$(\d+\.\d+) per 1,000 gallons", text, "volume charge") / 1000,
                effective,
            ),
            PublishedRate(
                "wastewater_customer_charge",
                _money(r"charged \$(\d[\d,]*\.\d+) per month", text, "customer charge"),
                effective,
            ),
        ]
    else:
        raise ValueError(kind)

    for rate in rates:
        low, high = LIMITS[rate.field]
        if not low <= rate.value <= high:
            raise PublishedRatesError(f"{rate.field} {rate.value} is outside {low}-{high}")
    return rates


# --- Fetching -------------------------------------------------------------------


async def fetch_published_rates(
    session: aiohttp.ClientSession,
    area: str,
    read_pdf: Callable[[bytes], Awaitable[str]],
) -> list[PublishedRate]:
    """Read every residential schedule for `area` from lus.org.

    `read_pdf` turns PDF bytes into text (pdf_text, run off the event loop).
    Raises PublishedRatesError or aiohttp errors when something can't be read.
    """
    pages: dict[str, str] = {}
    rates: list[PublishedRate] = []
    for kind, (page, _) in _LINKS.items():
        if page not in pages:
            pages[page] = (await _get(session, RATE_PAGES[page])).decode("utf-8", "replace")
        content = await _get(session, document_url(kind, pages[page], area))
        if not content.startswith(b"%PDF"):
            raise PublishedRatesError(f"The {kind} schedule isn't a PDF")
        rates.extend(parse_schedule(kind, await read_pdf(content)))
    return rates


async def _get(session: aiohttp.ClientSession, url: str) -> bytes:
    for attempt in range(_RETRIES):
        try:
            async with session.get(url, headers=_HEADERS, timeout=_TIMEOUT) as resp:
                resp.raise_for_status()
                return await resp.read()
        except (aiohttp.ClientPayloadError, aiohttp.ClientConnectionError, asyncio.TimeoutError):
            if attempt == _RETRIES - 1:
                raise
            await asyncio.sleep(2**attempt)
    raise AssertionError("unreachable")
