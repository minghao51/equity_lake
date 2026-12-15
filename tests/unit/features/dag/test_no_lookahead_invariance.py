"""Invariance guard: a future price row must not move a past feature value.

The rest of the DAG suite checks that features are *shaped* correctly (right
window, right nulls, right range). None of it checks the direction of time, so a
centered rolling window, a shifted-by-one ``shift``, or a broadcast of the whole
series would keep every other test green while inflating every metric in the
repo. Leakage is behaviour, not shape, so it is pinned by an invariance claim:

    perturbing input rows strictly after a cutoff X leaves the emitted feature
    rows at dates <= X bit-for-bit identical.

The claim is *exact* (``rtol=0``/``atol=0``) on purpose: every rolling window,
EWM, ``shift`` and ``cum_sum`` in the DAG is backward-looking, so a perturbed
future row cannot legitimately change a past value by even one ULP.

The invariance half alone is satisfiable by a DAG that ignores its input, so the
same test carries the mutation it must survive: perturbing the rows *at or
before* X must change the computed feature columns. Only the negative control
proves the positive one is meaningful.

Target node: ``next_day_return`` is deliberately future-dependent (``shift(-1)``)
and is therefore not requested here — ``compute_technical`` defaults to
``include_target=False``, and the invariance claim is about predictors only.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, timedelta

import polars as pl
import pytest
from polars.testing import assert_frame_equal

from equity_lake.features.pipeline import FeaturePipeline

#: 60 business days: comfortably past the DAG's longest warm-up (``macd``'s slow
#: EMA, span 26) so that every row inside a compared block is fully populated,
#: while staying small enough that the whole test runs in milliseconds.
_ROW_COUNT = 60

#: Longest explicit rolling window in the DAG (``bb_*``/``volume_ma_20``/
#: ``volatility_20``). Used only to prove the compared block is not all nulls.
_LONGEST_WINDOW = 20
_WINDOWED_COLUMNS = ("rsi_14", "bb_upper", "atr_14", "volume_ma_20", "volatility_20")

#: Columns the DAG copies verbatim from the input. Any other emitted column is
#: computed, so only a computed column can show that features depend on input.
_PASSTHROUGH_COLUMNS = frozenset({"ticker", "date", "open", "high", "low", "close", "volume", "feature_schema_version"})

Perturbation = Callable[[pl.DataFrame, pl.Expr], pl.DataFrame]


def _business_days(start: date, count: int) -> list[date]:
    days: list[date] = []
    current = start
    while len(days) < count:
        if current.weekday() < 5:
            days.append(current)
        current += timedelta(days=1)
    return days


def _price_frame() -> pl.DataFrame:
    """Deterministic one-ticker OHLCV frame (no ``random``, no network).

    Close is a gentle uptrend plus a per-row sawtooth so no two rows are
    interchangeable — that matters for the ``reverse`` perturbation, which would
    be a no-op on a monotone-free-of-duplicates series of identical rows.
    """
    days = _business_days(date(2024, 1, 1), _ROW_COUNT)
    close = [100.0 + index * 0.05 + (index % 9) * 0.7 for index in range(_ROW_COUNT)]
    open_ = [value * 0.995 + (index % 4) * 0.03 for index, value in enumerate(close)]
    return pl.DataFrame(
        {
            "ticker": ["AAPL"] * _ROW_COUNT,
            "date": days,
            "open": open_,
            "high": [max(open_value, close_value) * 1.004 for open_value, close_value in zip(open_, close, strict=True)],
            "low": [min(open_value, close_value) * 0.996 for open_value, close_value in zip(open_, close, strict=True)],
            "close": close,
            "volume": [1_000_000.0 + (index % 10) * 25_000.0 for index in range(_ROW_COUNT)],
        }
    )


def _scale(frame: pl.DataFrame, mask: pl.Expr) -> pl.DataFrame:
    """Materially amplify the masked rows (prices x3, volume x7).

    Scaling every price column together keeps the Silver ``high >= max(open,
    close, low)`` / positive-price contracts satisfiable, so the perturbed frame
    is still valid input rather than a validation rejection.
    """
    scaled = frame.with_columns(
        pl.when(mask).then(pl.col(column) * 3.0).otherwise(pl.col(column)).alias(column) for column in ("open", "high", "low", "close")
    )
    return scaled.with_columns(pl.when(mask).then(pl.col("volume") * 7.0).otherwise(pl.col("volume")).alias("volume"))


def _reverse(frame: pl.DataFrame, mask: pl.Expr) -> pl.DataFrame:
    """Reverse the masked rows' values across those rows, holding dates fixed.

    Every date keeps its slot, so the only thing that moves is the information
    each row carries — the signature of look-ahead is the opposite of this being
    invisible to earlier rows. Whole rows are reversed together, so OHLC
    relationships still hold.
    """
    selected = frame.filter(mask)
    reversed_columns = [pl.Series(column, selected[column].reverse()) for column in ("open", "high", "low", "close", "volume")]
    return pl.concat([frame.filter(~mask), selected.with_columns(reversed_columns)]).sort("date")


@pytest.mark.parametrize("cutoff_index", [30, 45], ids=["cutoff-day-30", "cutoff-day-45"])
@pytest.mark.parametrize("perturb", [_scale, _reverse], ids=["scale", "reverse"])
def test_future_rows_do_not_change_past_features(cutoff_index: int, perturb: Perturbation) -> None:
    """Features at dates <= X are invariant to input rows after X — and provably not vacuous."""
    frame = _price_frame()
    cutoff = frame["date"][cutoff_index]
    assert isinstance(cutoff, date)

    pipeline = FeaturePipeline()
    baseline = pipeline.compute_technical(frame)
    past = pl.col("date") <= cutoff

    # --- the invariance claim -------------------------------------------------
    future_perturbed = pipeline.compute_technical(perturb(frame, ~past))

    # ``rel_tol=0``/``abs_tol=0`` is the point, not a default: the claim is
    # bit-for-bit equality, so no tolerance may mask a leak-through.
    assert_frame_equal(
        baseline.filter(past),
        future_perturbed.filter(past),
        rel_tol=0,
        abs_tol=0,
    )

    # The comparison must cover warmed-up, non-null feature rows: an all-null
    # block would satisfy exact equality without exercising a single window.
    compared = baseline.filter(past)
    assert compared.height == cutoff_index + 1
    assert cutoff_index > _LONGEST_WINDOW
    for column in _WINDOWED_COLUMNS:
        assert compared[column].null_count() < compared.height, f"{column} is entirely null inside the compared block"

    # --- the negative control -------------------------------------------------
    # Perturbing rows at or before X *must* move the features on those dates.
    # Without this, a DAG that ignored its input entirely would pass above.
    past_perturbed = pipeline.compute_technical(perturb(frame, past)).filter(past)
    differing = sorted(
        column for column in past_perturbed.columns if column not in _PASSTHROUGH_COLUMNS and not compared[column].equals(past_perturbed[column])
    )
    assert differing, (
        "perturbing rows at or before the cutoff changed no computed feature column: "
        "the invariance assertion above is vacuous and this test cannot fail"
    )
