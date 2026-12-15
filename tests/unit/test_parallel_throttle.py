"""Rate-limit regression tests for both fetch_items_parallel branches (CONC-4)."""

from datetime import date
from unittest.mock import call, patch

from equity_lake.ingestion.parallel import fetch_items_parallel


def _work(item: str, trading_date: date) -> list[str]:
    del trading_date
    return [item]


def test_serial_branch_respects_rate_limit() -> None:
    with patch("equity_lake.ingestion.parallel.time.sleep") as sleep:
        results = fetch_items_parallel(
            ["a", "b", "c"],
            _work,
            date(2024, 1, 2),
            max_workers=1,
            rate_limit_seconds=1.0,
        )

    assert results == ["a", "b", "c"]
    assert sleep.call_args_list == [call(1.0), call(1.0)]


def test_executor_branch_respects_same_rate_limit() -> None:
    with patch("equity_lake.ingestion.parallel.time.sleep") as sleep:
        results = fetch_items_parallel(
            ["a", "b", "c"],
            _work,
            date(2024, 1, 2),
            max_workers=3,
            rate_limit_seconds=1.0,
        )

    assert set(results) == {"a", "b", "c"}
    assert sleep.call_args_list == [call(1.0), call(1.0)]


def test_executor_branch_without_rate_limit_stays_unthrottled() -> None:
    with patch("equity_lake.ingestion.parallel.time.sleep") as sleep:
        results = fetch_items_parallel(
            ["a", "b", "c"],
            _work,
            date(2024, 1, 2),
            max_workers=3,
        )

    assert set(results) == {"a", "b", "c"}
    sleep.assert_not_called()
