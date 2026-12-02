"""Tests for reading the rates LUS publishes on lus.org."""

from datetime import date, datetime
from pathlib import Path

import aiohttp
import pytest

from custom_components.lus import published as pub
from custom_components.lus.cost import SITE_TZ, BillingCycles, Rates, RateSchedule
from custom_components.lus.published import (
    PublishedRate,
    PublishedRates,
    PublishedRatesError,
    document_url,
    fetch_published_rates,
    parse_schedule,
    pdf_text,
)

FIXTURES = Path(__file__).parent / "fixtures" / "lus_rates"
PAGES = {kind: (FIXTURES / f"{kind}-rates.html").read_text() for kind in pub.RATE_PAGES}


def fixture_text(name: str) -> str:
    return pdf_text((FIXTURES / name).read_bytes())


def values(rates: list[PublishedRate]) -> dict[str, tuple[float, date]]:
    return {r.field: (pytest.approx(r.value), r.effective) for r in rates}


# --- Finding and reading the schedules -------------------------------------


@pytest.mark.parametrize(
    ("kind", "area", "name"),
    [
        ("fuel", "in_city", "2026-December-1-Electric-Monthly-Fuel-Charge.pdf"),
        ("fuel", "non_city", "2026-December-1-Electric-Monthly-Fuel-Charge.pdf"),
        ("electric", "in_city", "2026.11.01_Electric-Rates_Residential.pdf"),
        ("electric", "non_city", "2026.11.01_Electric-Rates_Residential-Noncity.pdf"),
        ("water", "in_city", "2024.11.01_Water-Rates_Residential.pdf"),
        ("water", "non_city", "2024.11.01_Water-Rates_Residential-Noncity.pdf"),
        ("wastewater", "in_city", "2024.11.01_Wastewater-Rates_Residential.pdf"),
        ("wastewater", "non_city", "2024.11.01_Wastewater-Rates_Residential-Noncity.pdf"),
    ],
)
def test_rate_pages_link_each_residential_schedule(kind, area, name):
    page = PAGES[pub._LINKS[kind][0]]
    assert document_url(kind, page, area).endswith("/" + name)


def test_a_missing_link_is_an_error():
    with pytest.raises(PublishedRatesError):
        document_url("water", "<p>No documents today</p>", "in_city")


def test_fuel_charge_dates_from_its_meter_readings():
    rates = parse_schedule("fuel", fixture_text("2026-December-1-Electric-Monthly-Fuel-Charge.pdf"))
    assert values(rates) == {"electric_fuel_adjustment_rate": (0.050, date(2026, 12, 1))}


@pytest.mark.parametrize(
    ("suffix", "expected"),
    [
        ("", {"electric_customer_charge": 14.00, "electric_energy_rate": 0.05362}),
        ("-Noncity", {"electric_customer_charge": 15.40, "electric_energy_rate": 0.05898}),
    ],
)
def test_electric_schedule(suffix, expected):
    text = fixture_text(f"2026.11.01_Electric-Rates_Residential{suffix}.pdf")
    assert values(parse_schedule("electric", text)) == {
        field: (pytest.approx(value), date(2026, 11, 1)) for field, value in expected.items()
    }


@pytest.mark.parametrize(
    ("suffix", "expected"),
    [
        ("", {"water_tier1_rate": 0.00209, "water_tier2_rate": 0.00331, "water_customer_charge": 6.99}),
        ("-Noncity", {"water_tier1_rate": 0.00418, "water_tier2_rate": 0.00662, "water_customer_charge": 13.98}),
    ],
)
def test_water_schedule(suffix, expected):
    text = fixture_text(f"2024.11.01_Water-Rates_Residential{suffix}.pdf")
    assert values(parse_schedule("water", text)) == {
        field: (pytest.approx(value), date(2024, 11, 1)) for field, value in expected.items()
    }


@pytest.mark.parametrize(
    ("suffix", "expected"),
    [
        ("", {"wastewater_rate": 0.00747, "wastewater_customer_charge": 11.29}),
        ("-Noncity", {"wastewater_rate": 0.00899, "wastewater_customer_charge": 13.52}),
    ],
)
def test_wastewater_schedule(suffix, expected):
    text = fixture_text(f"2024.11.01_Wastewater-Rates_Residential{suffix}.pdf")
    assert values(parse_schedule("wastewater", text)) == {
        field: (pytest.approx(value), date(2024, 11, 1)) for field, value in expected.items()
    }


def test_a_changed_document_is_rejected():
    with pytest.raises(PublishedRatesError):
        parse_schedule("electric", "Rates are effective with the November 2026 billing cycle.")


def test_an_implausible_value_is_rejected():
    text = (
        "effective with the November 2026 billing cycle. "
        "Customer charge, per billing period: $14.00 Energy charge: $5.362 / kWh"
    )
    with pytest.raises(PublishedRatesError, match="electric_energy_rate"):
        parse_schedule("electric", text)


# --- Keeping what was read ---------------------------------------------------


def test_merge_reports_the_earliest_new_or_changed_date():
    rates = PublishedRates()
    first = [
        PublishedRate("electric_energy_rate", 0.05362, date(2026, 11, 1)),
        PublishedRate("electric_fuel_adjustment_rate", 0.050, date(2026, 12, 1)),
    ]
    assert rates.merge(first) == date(2026, 11, 1)
    assert rates.merge(first) is None  # nothing new
    assert rates.merge([PublishedRate("electric_fuel_adjustment_rate", 0.047, date(2027, 1, 1))]) == date(2027, 1, 1)
    # A correction to an earlier month counts from that month.
    assert rates.merge([PublishedRate("electric_fuel_adjustment_rate", 0.051, date(2026, 12, 1))]) == date(2026, 12, 1)
    assert rates.earliest == date(2026, 11, 1)


def test_overrides_use_the_latest_rate_by_the_closing_read():
    rates = PublishedRates(
        [
            PublishedRate("electric_fuel_adjustment_rate", 0.050, date(2026, 12, 1)),
            PublishedRate("electric_fuel_adjustment_rate", 0.047, date(2027, 1, 1)),
            PublishedRate("electric_energy_rate", 0.05362, date(2026, 11, 1)),
        ]
    )
    assert rates.overrides(date(2026, 10, 31)) == {}
    assert rates.overrides(date(2026, 11, 23)) == {"electric_energy_rate": 0.05362}
    assert rates.overrides(date(2026, 12, 23)) == {
        "electric_energy_rate": 0.05362,
        "electric_fuel_adjustment_rate": 0.050,
    }
    assert rates.overrides(date(2027, 1, 23))["electric_fuel_adjustment_rate"] == 0.047


def test_rates_round_trip_through_storage():
    rates = PublishedRates([PublishedRate("wastewater_rate", 0.00747, date(2024, 11, 1))])
    assert PublishedRates.from_list(rates.as_list()).entries == rates.entries


# --- Applying them to bills ----------------------------------------------------


def local(y, m, d, h=0):
    return datetime(y, m, d, h, tzinfo=SITE_TZ)


# Bills read on the 23rd: each period runs from midnight on the 24th.
BILLS = BillingCycles(
    [
        (local(2026, 9, 24), local(2026, 10, 24)),
        (local(2026, 10, 24), local(2026, 11, 24)),
        (local(2026, 11, 24), local(2026, 12, 24)),
    ]
)
ENTERED = Rates(electric_energy_rate=0.05224, electric_fuel_adjustment_rate=0.0485)
PUBLISHED = PublishedRates(
    [
        PublishedRate("electric_energy_rate", 0.05362, date(2026, 11, 1)),
        PublishedRate("electric_fuel_adjustment_rate", 0.050, date(2026, 12, 1)),
    ]
)


def test_published_rates_apply_to_whole_bill_periods_by_closing_read():
    schedule = RateSchedule([(None, ENTERED)], BILLS).with_published(PUBLISHED)
    # Read 10/23: before both schedules.
    assert schedule.at(local(2026, 10, 20)) == ENTERED
    # Read 11/23: the November electric schedule from the period's first day,
    # with the fuel charge still the one entered.
    early = schedule.at(local(2026, 10, 24))
    assert early.electric_energy_rate == 0.05362
    assert early.electric_fuel_adjustment_rate == 0.0485
    # Read 12/23: December's fuel charge too, though the period started in November.
    late = schedule.at(local(2026, 11, 25))
    assert (late.electric_energy_rate, late.electric_fuel_adjustment_rate) == (0.05362, 0.050)
    # Values LUS doesn't publish still come from the form.
    assert late.garbage_charge == ENTERED.garbage_charge


def test_entered_dates_and_cycles_keep_the_published_rates():
    schedule = RateSchedule([(None, ENTERED)]).with_published(PUBLISHED)
    schedule = schedule.with_bill_cycles(BILLS).with_rates(date(2026, 11, 24), Rates(garbage_charge=41.0))
    rates = schedule.at(local(2026, 12, 1))
    assert (rates.garbage_charge, rates.electric_fuel_adjustment_rate) == (41.0, 0.050)


def test_without_published_rates_the_entered_ones_stand():
    schedule = RateSchedule([(None, ENTERED)], BILLS).with_published(PublishedRates())
    assert schedule.at(local(2026, 12, 1)) == ENTERED


# --- Fetching ---------------------------------------------------------------------


class FakeResponse:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self.body, self.status = body, status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self):
        if self.status >= 400:
            raise aiohttp.ClientResponseError(None, (), status=self.status)

    async def read(self):
        return self.body


class FakeSession:
    """Serves the saved rate pages and schedules; fails the first `drops` requests."""

    def __init__(self, drops: int = 0) -> None:
        self.drops = drops
        self.urls: list[str] = []

    def get(self, url, **kwargs):
        self.urls.append(url)
        if self.drops:
            self.drops -= 1
            raise aiohttp.ServerDisconnectedError()
        for kind, page in pub.RATE_PAGES.items():
            if url == page:
                return FakeResponse(PAGES[kind].encode())
        return FakeResponse((FIXTURES / url.rsplit("/", 1)[1]).read_bytes())


async def read_pdf(content: bytes) -> str:
    return pdf_text(content)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    async def sleep(seconds):
        return None

    monkeypatch.setattr(pub.asyncio, "sleep", sleep)


async def test_fetch_reads_every_schedule_for_the_area():
    session = FakeSession()
    rates = await fetch_published_rates(session, "non_city", read_pdf)
    assert {r.field for r in rates} == set(pub.LIMITS)
    assert values(rates)["electric_energy_rate"] == (pytest.approx(0.05898), date(2026, 11, 1))
    # Each rate page is read once.
    assert sum(url in pub.RATE_PAGES.values() for url in session.urls) == 3


async def test_fetch_retries_a_dropped_connection():
    session = FakeSession(drops=2)
    rates = await fetch_published_rates(session, "in_city", read_pdf)
    assert len(rates) == len(pub.LIMITS)
    assert session.urls[0] == session.urls[2]


async def test_fetch_gives_up_after_three_tries():
    with pytest.raises(aiohttp.ServerDisconnectedError):
        await fetch_published_rates(FakeSession(drops=3), "in_city", read_pdf)


async def test_a_page_that_is_not_a_pdf_is_an_error():
    class HtmlSession(FakeSession):
        def get(self, url, **kwargs):
            if url.endswith(".pdf"):
                return FakeResponse(b"<html>Moved</html>")
            return super().get(url, **kwargs)

    with pytest.raises(PublishedRatesError, match="isn't a PDF"):
        await fetch_published_rates(HtmlSession(), "in_city", read_pdf)
