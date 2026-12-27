from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest

from t2core.prices import Bar, History, PriceError, PriceStore

TODAY = date(2026, 11, 20)  # a Friday


def weekdays(start: date, end: date) -> list[date]:
    days = []
    day = start
    while day < end:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


class FakeYahoo:
    """Serves a fixed price series and records every request."""

    def __init__(self, first: date = date(2025, 1, 1), last: date = TODAY) -> None:
        self.closes = {d: 100.0 + i for i, d in enumerate(weekdays(first, last + timedelta(1)))}
        self.adjust = 1.0
        self.dividends: list[tuple[date, float]] = []
        self.calls: list[tuple[date, date]] = []

    def history(self, symbol: str, start: date, end: date) -> History:
        self.calls.append((start, end))
        bars = [
            Bar(d, None, None, None, c, c * self.adjust, 1000.0)
            for d, c in self.closes.items()
            if start <= d < end
        ]
        divs = [(d, a) for d, a in self.dividends if start <= d < end]
        return History(bars=bars, dividends=divs)


@pytest.fixture
def yahoo() -> FakeYahoo:
    return FakeYahoo()


@pytest.fixture
def store(tmp_path: Path, yahoo: FakeYahoo) -> PriceStore:
    return PriceStore(tmp_path / "var" / "prices.db", yahoo)


def test_first_request_downloads_and_caches_completed_bars(
    store: PriceStore, yahoo: FakeYahoo
) -> None:
    start = date(2026, 1, 5)
    bars = store.history("NVDA", start, TODAY)

    assert yahoo.calls == [(start, TODAY + timedelta(1))]
    assert bars[0].day == start
    assert bars[-1].day == TODAY  # today's bar is returned...
    cached = store.cached_bars("NVDA", date.min, date.max)
    assert cached[-1].day == TODAY - timedelta(1)  # ...but not cached
    assert len(cached) == len(bars) - 1


def test_second_request_downloads_only_the_overlap(store: PriceStore, yahoo: FakeYahoo) -> None:
    start = date(2026, 1, 5)
    first = store.history("NVDA", start, TODAY - timedelta(7))
    yahoo.calls.clear()

    second = store.history("NVDA", start, TODAY)

    assert len(yahoo.calls) == 1
    overlap_start, _ = yahoo.calls[0]
    assert overlap_start > start
    assert overlap_start <= first[-1].day
    assert second[-1].day == TODAY
    assert [b.day for b in second] == weekdays(start, TODAY + timedelta(1))


def test_readjusted_prices_trigger_a_full_download(store: PriceStore, yahoo: FakeYahoo) -> None:
    start = date(2026, 1, 5)
    store.history("NG.L", start, TODAY - timedelta(7))
    yahoo.adjust = 0.97  # a dividend re-adjusts every past close
    yahoo.calls.clear()

    bars = store.history("NG.L", start, TODAY)

    assert yahoo.calls[-1] == (start, TODAY + timedelta(1))
    assert all(b.adj_close == pytest.approx(b.close * 0.97) for b in bars)


def test_earlier_start_than_cached_downloads_full_history(
    store: PriceStore, yahoo: FakeYahoo
) -> None:
    store.history("NVDA", date(2026, 6, 1), TODAY)
    yahoo.calls.clear()

    bars = store.history("NVDA", date(2025, 6, 2), TODAY)

    assert yahoo.calls == [(date(2025, 6, 2), TODAY + timedelta(1))]
    assert bars[0].day == date(2025, 6, 2)


def test_later_start_is_served_from_cache(store: PriceStore, yahoo: FakeYahoo) -> None:
    store.history("NVDA", date(2025, 6, 2), TODAY)
    yahoo.calls.clear()

    bars = store.history("NVDA", date(2026, 6, 1), TODAY)

    assert len(yahoo.calls) == 1 and yahoo.calls[0][0] > date(2026, 6, 1)
    assert bars[0].day == date(2026, 6, 1)


def test_closes_are_adjusted_unless_asked(store: PriceStore, yahoo: FakeYahoo) -> None:
    yahoo.adjust = 0.5
    start = date(2026, 11, 2)
    adjusted = store.closes("NVDA", start, TODAY)
    raw = store.closes("NVDA", start, TODAY, adjusted=False)
    assert adjusted == [c * 0.5 for c in raw]


def test_dividends_are_cached(store: PriceStore, yahoo: FakeYahoo) -> None:
    yahoo.dividends = [(date(2026, 6, 4), 0.32), (TODAY, 0.5)]
    store.history("NG.L", date(2026, 1, 5), TODAY)
    assert store.dividends("NG.L", date.min, date.max) == [(date(2026, 6, 4), 0.32)]


def test_symbols_are_kept_apart(store: PriceStore) -> None:
    store.history("NVDA", date(2026, 11, 2), TODAY)
    assert store.cached_bars("AMD", date.min, date.max) == []


def test_no_prices_raises(tmp_path: Path) -> None:
    store = PriceStore(tmp_path / "prices.db", FakeYahoo(first=date(2027, 1, 1)))
    with pytest.raises(PriceError):
        store.history("NEW", date(2026, 1, 5), TODAY)


def test_store_survives_reopening(tmp_path: Path, yahoo: FakeYahoo) -> None:
    path = tmp_path / "prices.db"
    PriceStore(path, yahoo).history("NVDA", date(2026, 11, 2), TODAY)
    assert PriceStore(path, yahoo).cached_bars("NVDA", date.min, date.max)


def test_short_answer_keeps_the_stored_history(
    store: PriceStore, yahoo: FakeYahoo, caplog: pytest.LogCaptureFixture
) -> None:
    start = date(2025, 1, 6)
    yahoo.dividends = [(date(2026, 6, 4), 0.32)]
    store.history("NG.L", start, TODAY)
    stored = store.cached_bars("NG.L", date.min, date.max)
    complete = yahoo.closes
    yahoo.adjust = 0.97
    yahoo.dividends = []

    for day in (TODAY - timedelta(1), TODAY):
        yahoo.closes = {day: complete[day]}
        caplog.clear()
        assert store.history("NG.L", start, TODAY) == stored  # no differently adjusted live bar
        assert "incomplete history for NG.L" in caplog.text
    assert store.cached_bars("NG.L", date.min, date.max) == stored
    assert store.dividends("NG.L", date.min, date.max) == [(date(2026, 6, 4), 0.32)]

    yahoo.closes = complete  # the next complete answer replaces them
    bars = store.history("NG.L", start, TODAY)
    assert [b.day for b in bars] == weekdays(start, TODAY + timedelta(1))
    assert all(b.adj_close == pytest.approx(b.close * 0.97) for b in bars)


def test_history_with_many_missing_days_keeps_the_stored_history(
    store: PriceStore, yahoo: FakeYahoo
) -> None:
    start = date(2026, 1, 5)
    store.history("NG.L", start, TODAY)
    stored = store.cached_bars("NG.L", date.min, date.max)
    yahoo.adjust = 0.97
    yahoo.closes = {d: c for d, c in yahoo.closes.items() if d.weekday() in (0, 3)}

    store.history("NG.L", start, TODAY)

    assert store.cached_bars("NG.L", date.min, date.max) == stored


def test_short_answer_to_an_earlier_start_keeps_the_stored_history(
    store: PriceStore, yahoo: FakeYahoo
) -> None:
    store.history("NVDA", date(2026, 1, 5), TODAY)
    stored = store.cached_bars("NVDA", date.min, date.max)
    complete = yahoo.closes
    yahoo.closes = {TODAY: complete[TODAY]}
    store.history("NVDA", date(2025, 6, 2), TODAY)
    assert store.cached_bars("NVDA", date.min, date.max) == stored

    yahoo.closes = complete  # the earlier start still isn't covered, so it is asked for again
    assert store.history("NVDA", date(2025, 6, 2), TODAY)[0].day == date(2025, 6, 2)


def test_readjusted_prices_with_a_later_start_replace_the_whole_history(
    store: PriceStore, yahoo: FakeYahoo
) -> None:
    start = date(2025, 6, 2)
    store.history("NG.L", start, TODAY)
    yahoo.adjust = 0.97

    bars = store.history("NG.L", date(2026, 6, 1), TODAY)

    assert bars[0].day == date(2026, 6, 1)
    cached = store.cached_bars("NG.L", date.min, date.max)
    assert [b.day for b in cached] == weekdays(start, TODAY)
    assert all(b.adj_close == pytest.approx(b.close * 0.97) for b in cached)


def test_recently_listed_symbol_is_stored_and_readjusted(tmp_path: Path) -> None:
    listed = date(2026, 11, 17)
    yahoo = FakeYahoo(first=listed)
    store = PriceStore(tmp_path / "prices.db", yahoo)
    start = date(2025, 1, 6)
    assert [b.day for b in store.history("NEW", start, TODAY)] == weekdays(
        listed, TODAY + timedelta(1)
    )

    yahoo.adjust = 0.5
    bars = store.history("NEW", start, TODAY)

    assert len(bars) == 4
    assert all(b.adj_close == b.close * 0.5 for b in bars)
