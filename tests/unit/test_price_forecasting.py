"""Regression tests for price forecasting model selection."""

from datetime import date
from pathlib import Path
from runpy import run_path
from typing import Any, cast

import numpy as np
import pandas as pd
import polars as pl
import pytest

from equity_lake.core.availability import (  # pyright: ignore[reportMissingImports] -- source import verified by uv
    AVAILABILITY_SCHEMA_VERSION,
    PRICE_ADJUSTMENT_VERSION,
)
from equity_lake.core.instruments import (  # pyright: ignore[reportMissingImports] -- source import verified by uv
    IDENTITY_SCHEMA_VERSION,
    InstrumentKey,
)
from equity_lake.core.schemas import FEATURE_SCHEMA_VERSION
from equity_lake.ml.candidates import build_candidate_frame
from equity_lake.ml.forecasting import (
    MODEL_PROVENANCE_VERSION,
    ModelIncompatibleError,
    ModelProvenanceError,
    PriceForecaster,
)
from equity_lake.ml.labeling import apply_triple_barrier_labels

_pit_fixtures = run_path(str(Path(__file__).with_name("_pit_fixtures.py")))
synthetic_feature_proof_columns = _pit_fixtures["synthetic_feature_proof_columns"]
with_synthetic_feature_proof = _pit_fixtures["with_synthetic_feature_proof"]


def _noop_feature_loader_init(self: object) -> None:
    return None


def _with_action_proof(frame: pd.DataFrame | pl.DataFrame) -> pd.DataFrame | pl.DataFrame:
    if isinstance(frame, pl.DataFrame):
        identities = frame.select("market", "mic", "symbol").unique().to_dicts()
        if len(identities) != 1:
            raise ValueError("Synthetic feature fixture must contain one canonical instrument")
        instrument = InstrumentKey(**identities[0])
        return with_synthetic_feature_proof(frame, instrument)

    identities = frame[["market", "mic", "symbol"]].drop_duplicates()
    if len(identities) != 1:
        raise ValueError("Synthetic feature fixture must contain one canonical instrument")
    instrument = InstrumentKey(**identities.iloc[0].to_dict())
    if bool(frame["ticker"].isna().any()) or set(frame["ticker"].astype(str).unique()) != {instrument.symbol}:
        raise ValueError(f"Synthetic feature ticker does not match {instrument.display_key}")
    columns = synthetic_feature_proof_columns(instrument, frame["date"].tolist())
    result = frame.copy()
    for name, values in columns.items():
        result[name] = values
    return result


def _make_training_frame(ticker: str, periods: int = 80) -> pd.DataFrame:
    dates = pd.date_range("2024-01-01", periods=periods, freq="B")
    close = pd.Series(range(100, 100 + periods), dtype=float)
    return cast(
        pd.DataFrame,
        _with_action_proof(
            pd.DataFrame(
                {
                    "market": ["us_equity"] * len(dates),
                    "mic": ["XNAS"] * len(dates),
                    "symbol": [ticker] * len(dates),
                    "identity_schema_version": [IDENTITY_SCHEMA_VERSION] * len(dates),
                    "ticker": [ticker] * len(dates),
                    "date": dates,
                    "open": close,
                    "high": close + 1,
                    "low": close - 1,
                    "close": close,
                    "volume": [1_000_000] * len(dates),
                    "next_day_return": [0.01 if i % 2 == 0 else -0.01 for i in range(len(dates))],
                    "label_available_date": [dates[i + 1] if i + 1 < len(dates) else pd.NaT for i in range(len(dates))],
                    "feature_schema_version": [FEATURE_SCHEMA_VERSION] * len(dates),
                    "price_adjustment_version": [PRICE_ADJUSTMENT_VERSION] * len(dates),
                    "availability_schema_version": [AVAILABILITY_SCHEMA_VERSION] * len(dates),
                    "rsi_14": [50.0 + (i % 5) for i in range(len(dates))],
                    "macd": [0.1 * (i % 3) for i in range(len(dates))],
                }
            )
        ),
    )


def _install_training_frame(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point training at the synthetic fixture instead of the lake."""

    def _fake_load_features(
        self: object, ticker: str | InstrumentKey, start_date: date, end_date: date, *, require_available_by: date | None = None
    ) -> pd.DataFrame:
        return _make_training_frame(str(ticker))

    monkeypatch.setattr("equity_lake.ml.feature_loader.FeatureLoader.__init__", _noop_feature_loader_init)
    monkeypatch.setattr(PriceForecaster, "load_features", _fake_load_features)


def _install_frame(monkeypatch: pytest.MonkeyPatch, frame: pd.DataFrame) -> None:
    """Point every forecaster path at *frame* instead of the lake."""

    def _fake_load_features(
        self: object, ticker: str | InstrumentKey, start_date: date, end_date: date, *, require_available_by: date | None = None
    ) -> pd.DataFrame:
        return frame

    monkeypatch.setattr("equity_lake.ml.feature_loader.FeatureLoader.__init__", _noop_feature_loader_init)
    monkeypatch.setattr(PriceForecaster, "load_features", _fake_load_features)


def test_backtest_handles_null_target_on_final_row(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A1 (handoff 08): the DAG target (``next_day_return > 0`` via shift(-1)) is
    null on the final features row; ``backtest()`` must drop null-target rows
    (mirroring ``_prepare_training_frame``'s consumers) instead of raising
    ``TypeError`` on ``int(null)`` at the last loop index."""
    monkeypatch.setattr("equity_lake.ml.feature_loader.FeatureLoader.__init__", _noop_feature_loader_init)

    frame = _make_training_frame("AAPL", periods=40)
    frame.loc[frame.index[-1], "next_day_return"] = None

    def _fake_load_features(
        self: object, ticker: str | InstrumentKey, start_date: date, end_date: date, *, require_available_by: date | None = None
    ) -> pd.DataFrame:
        return frame

    monkeypatch.setattr(PriceForecaster, "load_features", _fake_load_features)

    forecaster = PriceForecaster(model_dir=str(tmp_path))
    try:
        result = forecaster.backtest("AAPL", date(2024, 1, 1), date(2024, 2, 28), train_window=10)

        assert not result.is_empty()
        # The null-target final row must be excluded, not scored.
        last_frame_date = str(frame["date"].iloc[-1])[:10]
        result_last_date = str(result["date"].max())[:10]
        assert result_last_date < last_frame_date
        assert result["actual"].null_count() == 0
        assert set(result["prediction"].unique()).issubset({0, 1})
    finally:
        forecaster.close()


def test_backtest_fits_with_training_scale_pos_weight(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A3 (handoff 08): ``backtest()`` refits must be class-weighted exactly like
    ``train_model`` — every fit, in both paths, supplies the inverse class frequency
    of the labels it is actually fitting, not an unweighted (``1.0``) estimator.

    Parity is asserted against the shared rule (``compute_class_weights``) rather
    than a hardcoded ``2.5``, so a refactor of the fit seam keeps a real contract.
    """
    from equity_lake.ml.backends import build_estimator as real_build_estimator
    from equity_lake.ml.backends import fit_estimator as real_fit_estimator
    from equity_lake.ml.trainer import compute_class_weights

    frame = _make_training_frame("AAPL", periods=40)
    # Imbalanced 1-in-4 positives, so an unweighted fit is distinguishable from the
    # weighted one and every fit slice carries both classes.
    frame["next_day_return"] = [0.01 if i % 4 == 0 else -0.01 for i in range(len(frame))]
    _install_frame(monkeypatch, frame)

    fitted: list[tuple[float | None, pl.Series]] = []
    supplied: dict[str, float | None] = {"scale_pos_weight": None}

    def _recording_build_estimator(backend: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        supplied["scale_pos_weight"] = kwargs.get("scale_pos_weight")
        return real_build_estimator(backend, params, **kwargs)

    def _recording_fit_estimator(model: Any, X: Any, y: Any, **kwargs: Any) -> Any:
        fitted.append((supplied["scale_pos_weight"], pl.Series("target", y)))
        return real_fit_estimator(model, X, y, **kwargs)

    monkeypatch.setattr("equity_lake.ml.forecasting.build_estimator", _recording_build_estimator)
    monkeypatch.setattr("equity_lake.ml.forecasting.fit_estimator", _recording_fit_estimator)

    forecaster = PriceForecaster(model_dir=str(tmp_path))
    try:
        forecaster.train_model("AAPL", date(2024, 1, 1), date(2024, 2, 28), max_model_age_days=0, train_window=10)
        training_fits = len(fitted)
        assert training_fits == 1, "train_model fits once outside hyperparameter tuning"

        metadata = forecaster.load_training_metadata("AAPL", date(2024, 2, 28))
        assert metadata is not None

        forecaster.backtest("AAPL", date(2024, 1, 1), date(2024, 2, 28), train_window=10)
    finally:
        forecaster.close()

    assert len(fitted) > training_fits, "backtest must refit at least once"
    for scale_pos_weight, labels in fitted:
        assert scale_pos_weight is not None, "an unfitted/absent class weight is the unweighted-estimator bug"
        assert scale_pos_weight == pytest.approx(compute_class_weights(labels)["scale_pos_weight"])
        assert scale_pos_weight > 1.0, "3:1 negative-to-positive labels must not be fit unweighted"

    # The operator-visible record of the training fit agrees with what was fitted.
    assert metadata["class_balance"]["scale_pos_weight"] == pytest.approx(fitted[0][0])


def test_backtest_predicts_with_optimized_threshold(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A3 (handoff 08): backtest predictions must apply the optimized decision
    threshold (the backtest analog of live ``predict()``'s stored
    ``optimized_threshold``), not a fixed 0.5 cut."""
    monkeypatch.setattr("equity_lake.ml.feature_loader.FeatureLoader.__init__", _noop_feature_loader_init)

    frame = _make_training_frame("AAPL", periods=40)

    def _fake_load_features(
        self: object, ticker: str | InstrumentKey, start_date: date, end_date: date, *, require_available_by: date | None = None
    ) -> pd.DataFrame:
        return frame

    monkeypatch.setattr(PriceForecaster, "load_features", _fake_load_features)
    monkeypatch.setattr("equity_lake.ml.forecasting.optimize_threshold", lambda y_true, y_proba: 0.7)

    # A deterministic stub estimator: real XGBoost on this tiny synthetic
    # frame produces near-uniform probabilities, which cannot discriminate
    # a 0.7 threshold from a 0.5 one. The stub cycles probabilities that
    # straddle both cuts (0.6 differs between >=0.7 and >0.5).
    stub_probabilities = [0.2, 0.6, 0.8, 0.4]

    class _StubModel:
        def __init__(self) -> None:
            self.calls = 0

        def predict_proba(self: Any, X: Any) -> np.ndarray:
            n = int(np.asarray(X).shape[0])
            if n == 1:
                p = stub_probabilities[self.calls % len(stub_probabilities)]
                self.calls += 1
                return np.array([[1 - p, p]])
            return np.array(
                [[1 - stub_probabilities[i % len(stub_probabilities)], stub_probabilities[i % len(stub_probabilities)]] for i in range(n)]
            )

    monkeypatch.setattr("equity_lake.ml.forecasting.build_estimator", lambda *args, **kwargs: _StubModel())
    monkeypatch.setattr("equity_lake.ml.forecasting.fit_estimator", lambda *args, **kwargs: None)

    forecaster = PriceForecaster(model_dir=str(tmp_path))
    try:
        result = forecaster.backtest("AAPL", date(2024, 1, 1), date(2024, 2, 28), train_window=10)

        expected = [int(p >= 0.7) for p in result["probability"].to_list()]
        assert result["prediction"].to_list() == expected
        # A fixed-0.5 threshold would disagree on the 0.6 probabilities.
        fixed = [int(p > 0.5) for p in result["probability"].to_list()]
        assert expected != fixed
        assert 0.6 in result["probability"].to_list()
    finally:
        forecaster.close()


def test_tuning_refuses_when_short_history_fits_no_purged_fold(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A2 (handoff 08): tuning on a short window must fail, not fall back.

    The old code silently fell back to unpurged ``KFold(2)``, leaking test data
    into hyperparameter selection exactly when history is shortest. Driven through
    ``train_model`` so the refusal is the public behaviour, and the failed run must
    leave no artifact behind.
    """
    _install_frame(monkeypatch, _make_training_frame("AAPL"))

    forecaster = PriceForecaster(model_dir=str(tmp_path))
    try:
        with pytest.raises(ValueError, match="purged walk-forward fold"):
            forecaster.train_model(
                "AAPL",
                date(2024, 1, 1),
                date(2024, 4, 30),
                tune_hyperparams=True,
                max_model_age_days=0,
                train_window=252,
                test_window=21,
                embargo_window=1,
            )
        assert list(tmp_path.glob("*.pkl")) == []
        assert forecaster.last_training_summary() is None
    finally:
        forecaster.close()


def test_trained_feature_list_excludes_labels_and_barriers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Feature columns must never include the label or triple-barrier bookkeeping.

    Regression test for a label-leakage bug where ``NON_FEATURE_COLUMNS`` omitted
    ``target`` / ``barrier_start_idx`` / ``barrier_end_idx``, causing the model to
    train on its own labels. Asserted through the persisted ``metadata["features"]``
    that inference compatibility is checked against, not the private selector.
    """
    frame = _make_training_frame("AAPL")
    frame["target"] = 1
    frame["barrier_start_idx"] = 0
    frame["barrier_end_idx"] = 5
    _install_frame(monkeypatch, frame)

    forecaster = PriceForecaster(model_dir=str(tmp_path))
    try:
        forecaster.train_model("AAPL", date(2024, 1, 1), date(2024, 4, 19), max_model_age_days=0)
        metadata = forecaster.load_training_metadata("AAPL", date(2024, 4, 19))
        assert metadata is not None

        features = metadata["features"]
        assert set(features).isdisjoint({"target", "barrier_start_idx", "barrier_end_idx", "next_day_return", "label_available_date"})
        # Genuine features must still be selected.
        assert {"rsi_14", "macd"}.issubset(features)
    finally:
        forecaster.close()


def test_predict_selects_the_newest_artifact_not_after_the_prediction_date(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Historical inference must pick the newest artifact whose refit boundary is
    not after the prediction date, not the newest file on disk.

    Selection among several *valid* artifacts is covered nowhere else, so this
    drives the public ``predict`` and reads the choice back from the payload's own
    verified provenance fields.
    """
    _install_frame(monkeypatch, _make_training_frame("AAPL"))

    forecaster = PriceForecaster(model_dir=str(tmp_path))
    try:
        for end_date in (date(2024, 2, 1), date(2024, 3, 1), date(2024, 3, 15)):
            forecaster.train_model("AAPL", date(2024, 1, 1), end_date, max_model_age_days=0)
        assert len(list(tmp_path.glob("*.pkl"))) == 3

        as_of = date(2024, 3, 6)
        prediction = forecaster.predict("AAPL", as_of, max_model_age_days=7)

        assert prediction["date"] == as_of
        assert prediction["model_trained_at"] == date(2024, 3, 1)
        assert prediction["model_trained_at"] < date(2024, 3, 15), "the newest artifact is a future model for this date"
        assert str(date(2024, 3, 1)) in prediction["model_version"]
        assert prediction["model_age_days"] == (as_of - date(2024, 3, 1)).days
        assert prediction["threshold_source"] == "stored_optimized"
    finally:
        forecaster.close()


def test_resolve_model_path_rejects_legacy_artifacts_without_identity_provenance(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("equity_lake.ml.feature_loader.FeatureLoader.__init__", _noop_feature_loader_init)
    forecaster = PriceForecaster(model_dir=str(tmp_path))
    try:
        (tmp_path / "AAPL_xgboost_2026-06-01.pkl").write_bytes(b"legacy")

        resolved = forecaster._resolve_model_path("AAPL", date(2026, 6, 15))

        assert resolved is None
    finally:
        forecaster.close()


def test_train_model_writes_validation_metadata(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def _noop_setup(self: object) -> None:
        return None

    def _fake_load_features(
        self: object, ticker: str | InstrumentKey, start_date: date, end_date: date, *, require_available_by: date | None = None
    ) -> pd.DataFrame:
        return _make_training_frame(str(ticker))

    monkeypatch.setattr("equity_lake.ml.feature_loader.FeatureLoader.__init__", _noop_feature_loader_init)
    monkeypatch.setattr(PriceForecaster, "load_features", _fake_load_features)

    forecaster = PriceForecaster(model_dir=str(tmp_path))
    try:
        forecaster.train_model(
            "AAPL",
            date(2024, 1, 1),
            date(2024, 4, 30),
            validate=True,
            max_model_age_days=0,
            train_window=30,
            test_window=10,
            embargo_window=2,
        )
        metadata = forecaster.load_training_metadata("AAPL", date(2024, 4, 30))

        assert metadata is not None
        assert metadata["model_mode"] == "v1_direction"
        assert metadata["validation"]["validation_mode"] == "purged_walk_forward"
        assert metadata["validation"]["embargo_window"] == 2

        summary = forecaster.load_training_summary("AAPL", date(2024, 4, 30))
        assert summary is not None
        assert summary["validation_fold_count"] >= 0
        # R3: a fold count without a measurement must not become a zero metric.
        if summary["validation_fold_count"] == 0:
            assert summary["validation_status"] == "unavailable"
            assert summary["validation_unavailable_reason"]
            assert "mean_accuracy" not in summary
        else:
            assert summary["validation_status"] == "verified"
            assert 0.0 <= float(summary["mean_accuracy"]) <= 1.0
        instrument = InstrumentKey(market="us_equity", mic="XNAS", symbol="AAPL")
        summary_name = f"instrument-v{IDENTITY_SCHEMA_VERSION}-{instrument.artifact_token}_xgboost_v1_direction_2024-04-30.training_summary.json"
        summary_path = tmp_path / summary_name
        assert summary_path.exists()
    finally:
        forecaster.close()


def test_train_model_without_validation_does_not_blame_the_folds(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """R3: ``validate=False`` must say validation was not requested, not that no fold fits."""
    _install_training_frame(monkeypatch)
    forecaster = PriceForecaster(model_dir=str(tmp_path))
    try:
        forecaster.train_model(
            "AAPL",
            date(2024, 1, 1),
            date(2024, 4, 30),
            validate=False,
            max_model_age_days=0,
            train_window=30,
            test_window=10,
            embargo_window=2,
        )

        summary = forecaster.last_training_summary()
        assert summary is not None
        assert summary["status"] == "trained"
        assert summary["validation_status"] == "unavailable"
        assert "not requested" in summary["validation_unavailable_reason"]
        assert "fold fits" not in summary["validation_unavailable_reason"]
        assert "mean_accuracy" not in summary
    finally:
        forecaster.close()


def test_train_model_zero_fold_validation_blames_the_window(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """R3: a real validation run that fits no purged fold reports the fold, not a 0.000 metric."""
    _install_training_frame(monkeypatch)
    forecaster = PriceForecaster(model_dir=str(tmp_path))
    try:
        forecaster.train_model(
            "AAPL",
            date(2024, 1, 1),
            date(2024, 4, 30),
            validate=True,
            max_model_age_days=0,
            # 79 labelled rows (one null target dropped) cannot hold a 252-row training window.
            train_window=252,
            test_window=10,
            embargo_window=2,
        )

        summary = forecaster.last_training_summary()
        assert summary is not None
        assert summary["validation_fold_count"] == 0
        assert summary["validation_status"] == "unavailable"
        assert summary["validation_unavailable_reason"] == "no purged walk-forward fold fits in 79 labelled rows"
        assert "mean_accuracy" not in summary
    finally:
        forecaster.close()


def test_candidate_generation_deduplicates_mixed_strategy_events() -> None:
    dates = pd.date_range("2024-01-01", periods=6, freq="B")
    df = pd.DataFrame(
        {
            "ticker": ["AAPL"] * len(dates),
            "date": dates,
            "close": [100.0, 101.0, 102.0, 110.0, 112.0, 113.0],
        }
    )

    candidates = build_candidate_frame(
        df,
        [
            {"name": "fast", "lookback_days": 2, "buy_threshold": 0.01, "sell_threshold": -1.0},
            {"name": "slow", "lookback_days": 3, "buy_threshold": 0.01, "sell_threshold": -1.0},
        ],
    )

    assert not candidates.is_empty()
    assert candidates["date"].n_unique() == candidates.height


def test_candidate_generation_returns_empty_when_no_candidates() -> None:
    dates = pd.date_range("2024-01-01", periods=5, freq="B")
    df = pd.DataFrame(
        {
            "ticker": ["AAPL"] * len(dates),
            "date": dates,
            "close": [100.0] * len(dates),
        }
    )

    candidates = build_candidate_frame(
        df,
        [{"name": "momentum", "lookback_days": 2, "buy_threshold": 0.5, "sell_threshold": -0.5}],
    )

    assert candidates.is_empty()


@pytest.mark.parametrize(
    ("volatility", "expected_upper", "expected_lower"),
    [(0.0, 0.0075, 0.005), (0.02, 0.03, 0.02)],
    ids=["floor-below-minimum", "above-floor"],
)
def test_triple_barrier_uses_low_volatility_floor(volatility: float, expected_upper: float, expected_lower: float) -> None:
    """A zero low-volatility reading must not collapse the barrier to zero width.

    ``max(volatility_20, 0.005)`` is the floor; the above-floor case proves the
    floor is a floor and not a constant that ignores the measured volatility.
    Expected values are products of a float, so they are compared approximately.
    """
    dates = pd.date_range("2024-01-01", periods=4, freq="B")
    full_df = _with_action_proof(
        pd.DataFrame(
            {
                "market": ["us_equity"] * len(dates),
                "mic": ["XNAS"] * len(dates),
                "symbol": ["AAPL"] * len(dates),
                "ticker": ["AAPL"] * len(dates),
                "date": dates,
                "open": [100.0, 100.5, 101.0, 101.5],
                "high": [100.4, 100.9, 101.3, 101.7],
                "low": [99.8, 100.1, 100.6, 101.0],
                "close": [100.0, 100.6, 101.1, 101.5],
                "price_adjustment_version": [PRICE_ADJUSTMENT_VERSION] * len(dates),
                "availability_schema_version": [AVAILABILITY_SCHEMA_VERSION] * len(dates),
                "volatility_20": [volatility] * len(dates),
            }
        )
    )
    candidates = _with_action_proof(
        pd.DataFrame(
            {
                "market": ["us_equity"],
                "mic": ["XNAS"],
                "symbol": ["AAPL"],
                "ticker": ["AAPL"],
                "date": [dates[0]],
                "candidate_action": ["BUY"],
                "candidate_source": ["momentum"],
                "candidate_score": [0.2],
                "price_adjustment_version": [PRICE_ADJUSTMENT_VERSION],
                "availability_schema_version": [AVAILABILITY_SCHEMA_VERSION],
            }
        )
    )

    labeled = apply_triple_barrier_labels(
        candidates,
        full_df,
        vertical_barrier_days=2,
        pt_mult=1.5,
        sl_mult=1.0,
    )

    assert labeled["upper_barrier_return"][0] == pytest.approx(expected_upper)
    assert labeled["lower_barrier_return"][0] == pytest.approx(expected_lower)


def test_train_model_handles_sparse_optional_feature_columns(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("equity_lake.ml.feature_loader.FeatureLoader.__init__", _noop_feature_loader_init)

    def _fake_load_features(
        self: object, ticker: str | InstrumentKey, start_date: date, end_date: date, *, require_available_by: date | None = None
    ) -> pl.DataFrame:
        frame = pl.from_pandas(_make_training_frame(str(ticker)))
        return frame.with_columns(pl.Series("social_sentiment_score", [None] * frame.height, dtype=pl.Float64))

    monkeypatch.setattr(PriceForecaster, "load_features", _fake_load_features)

    forecaster = PriceForecaster(model_dir=str(tmp_path))
    try:
        forecaster.train_model(
            "AAPL",
            date(2024, 1, 1),
            date(2024, 4, 30),
            max_model_age_days=0,
        )
        assert forecaster.last_training_summary() is not None
        metadata = forecaster.load_training_metadata("AAPL", date(2024, 4, 30))
        assert metadata is not None
        assert metadata["feature_dtypes"]["social_sentiment_score"] == "Float64"
        assert metadata["missing_value_policy"] == "native_nan-v1"
    finally:
        forecaster.close()


def test_v2_training_persists_audit_artifact(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("equity_lake.ml.feature_loader.FeatureLoader.__init__", _noop_feature_loader_init)

    def _fake_load_features(
        self: object, ticker: str | InstrumentKey, start_date: date, end_date: date, *, require_available_by: date | None = None
    ) -> pd.DataFrame:
        dates = pd.date_range("2024-01-01", periods=30, freq="B")
        close = [100.0, 102.0, 101.0, 103.0, 102.0, 104.0, 103.0, 105.0, 104.0, 106.0] * 3
        frame = pd.DataFrame(
            {
                "market": ["us_equity"] * len(dates),
                "mic": ["XNAS"] * len(dates),
                "symbol": ["AAPL"] * len(dates),
                "identity_schema_version": [IDENTITY_SCHEMA_VERSION] * len(dates),
                "ticker": ["AAPL"] * len(dates),
                "date": dates,
                "open": close,
                "high": [value + 1.2 for value in close],
                "low": [value - 1.2 for value in close],
                "close": close,
                "volume": [1_000_000] * len(dates),
                "feature_schema_version": [FEATURE_SCHEMA_VERSION] * len(dates),
                "price_adjustment_version": [PRICE_ADJUSTMENT_VERSION] * len(dates),
                "availability_schema_version": [AVAILABILITY_SCHEMA_VERSION] * len(dates),
                "next_day_return": [0.01 if i % 2 == 0 else -0.01 for i in range(len(dates))],
                "rsi_14": [50.0 + (i % 5) for i in range(len(dates))],
                "macd": [0.1 * ((i % 4) - 1) for i in range(len(dates))],
                "volatility_20": [0.02] * len(dates),
            }
        )
        return cast(pd.DataFrame, _with_action_proof(frame))

    monkeypatch.setattr(PriceForecaster, "load_features", _fake_load_features)

    forecaster = PriceForecaster(
        model_dir=str(tmp_path),
        model_mode="v2_meta_label",
        ml_config={"candidate_strategies": [{"name": "momentum", "lookback_days": 3, "buy_threshold": 0.0, "sell_threshold": -1.0}]},
    )
    try:
        forecaster.train_model(
            "AAPL",
            date(2024, 1, 1),
            date(2024, 2, 15),
            max_model_age_days=0,
        )

        instrument = InstrumentKey(market="us_equity", mic="XNAS", symbol="AAPL")
        audit_name = f"instrument-v{IDENTITY_SCHEMA_VERSION}-{instrument.artifact_token}_xgboost_v2_meta_label_2024-02-15.training_audit.parquet"
        audit_path = tmp_path / audit_name
        assert audit_path.exists()

        audit_df = pl.read_parquet(audit_path)
        assert {
            "ticker",
            "date",
            "candidate_action",
            "candidate_source",
            "candidate_score",
            "meta_label",
            "barrier_outcome",
            "upper_barrier_return",
            "lower_barrier_return",
            "vertical_barrier_days",
        }.issubset(audit_df.columns)
    finally:
        forecaster.close()


def test_predict_uses_trained_feature_set_when_scoring_columns_evolve(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("equity_lake.ml.feature_loader.FeatureLoader.__init__", _noop_feature_loader_init)

    training_frame = _make_training_frame("AAPL")

    def _load_training(
        self: object, ticker: str | InstrumentKey, start_date: date, end_date: date, *, require_available_by: date | None = None
    ) -> pd.DataFrame:
        return training_frame

    monkeypatch.setattr(PriceForecaster, "load_features", _load_training)

    forecaster = PriceForecaster(model_dir=str(tmp_path))
    try:
        forecaster.train_model(
            "AAPL",
            date(2024, 1, 1),
            date(2024, 4, 19),
            max_model_age_days=0,
        )

        prediction_date = date(2024, 4, 19)

        def _load_scoring(
            self: object, ticker: str | InstrumentKey, start_date: date, end_date: date, *, require_available_by: date | None = None
        ) -> pd.DataFrame:
            scoring = training_frame[training_frame["date"] <= pd.Timestamp(prediction_date)].copy()
            return scoring.drop(columns=["macd"]).assign(extra_feature=1.0)

        monkeypatch.setattr(PriceForecaster, "load_features", _load_scoring)

        model_loads: list[Path] = []
        monkeypatch.setattr(PriceForecaster, "_load_model", lambda _self, model_path: model_loads.append(model_path))
        with pytest.raises(ModelIncompatibleError, match="feature names/dtypes"):
            forecaster.predict("AAPL", prediction_date)
        assert model_loads == []
    finally:
        forecaster.close()


def test_predict_payload_carries_verified_artifact_provenance(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """P1 (ADR-0021): ``predict()`` exposes the artifact digest and provenance
    version it already verified, and a tampered artifact still fails closed."""
    monkeypatch.setattr("equity_lake.ml.feature_loader.FeatureLoader.__init__", _noop_feature_loader_init)

    def _fake_load(
        self: object, ticker: str | InstrumentKey, start_date: date, end_date: date, *, require_available_by: date | None = None
    ) -> pd.DataFrame:
        return _make_training_frame(str(ticker))

    monkeypatch.setattr(PriceForecaster, "load_features", _fake_load)

    forecaster = PriceForecaster(model_dir=str(tmp_path))
    try:
        forecaster.train_model("AAPL", date(2024, 1, 1), date(2024, 4, 19), max_model_age_days=0)
        prediction_date = date(2024, 4, 19)
        metadata = forecaster.load_training_metadata("AAPL", prediction_date)
        assert metadata is not None

        prediction = forecaster.predict("AAPL", prediction_date, max_model_age_days=0)

        digest = prediction["model_artifact_sha256"]
        assert isinstance(digest, str)
        assert len(digest) == 64 and all(character in "0123456789abcdef" for character in digest)
        assert digest == metadata["artifact_sha256"]
        assert prediction["model_provenance_version"] == MODEL_PROVENANCE_VERSION
        assert prediction["model_provenance_version"] == metadata["provenance_version"]

        model_path = next(tmp_path.glob("*.pkl"))
        model_path.write_bytes(b"tampered model bytes")
        with pytest.raises(ModelProvenanceError):
            forecaster.predict("AAPL", prediction_date, max_model_age_days=0)
    finally:
        forecaster.close()


def test_class_balance_recorded_in_metadata(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Imbalanced training set should record class_balance and scale_pos_weight."""
    monkeypatch.setattr("equity_lake.ml.feature_loader.FeatureLoader.__init__", _noop_feature_loader_init)

    def _fake_load(
        self: object, ticker: str | InstrumentKey, start_date: date, end_date: date, *, require_available_by: date | None = None
    ) -> pd.DataFrame:
        frame = _make_training_frame(str(ticker), periods=120)
        frame["next_day_return"] = [0.01 if i % 5 == 0 else -0.01 for i in range(len(frame))]
        return frame

    monkeypatch.setattr(PriceForecaster, "load_features", _fake_load)
    forecaster = PriceForecaster(model_dir=str(tmp_path))
    try:
        forecaster.train_model("AAPL", date(2024, 1, 1), date(2024, 6, 30), max_model_age_days=0)
        metadata = forecaster.load_training_metadata("AAPL", date(2024, 6, 30))
        assert metadata is not None
        assert "class_balance" in metadata
        cb = metadata["class_balance"]
        assert cb["scale_pos_weight"] > 1.0
        assert cb["positive_count"] + cb["negative_count"] > 0
    finally:
        forecaster.close()


@pytest.mark.parametrize("validation_tail", ["mixed", "single_class"], ids=["mixed-tail", "single-class-tail"])
def test_optimized_threshold_recorded_in_metadata(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, validation_tail: str) -> None:
    """The recorded threshold must be *measured* on the validation tail, and used.

    A bound like ``0.1 <= threshold <= 0.9`` also passes for the default ``0.5``,
    so it cannot detect "optimisation never ran". This asserts the opposite: the
    value is recorded under ``stored_optimized`` (never the fallback), and it
    responds to the one input that should move it — the class balance of the
    validation tail, where a single-class tail has no f1 to optimise.
    """
    frame = _make_training_frame("AAPL", periods=120)
    if validation_tail == "single_class":
        # Rows 95+ are the 20% validation tail (119 labelled rows -> split at 95).
        frame["next_day_return"] = [0.01 if (i < 95 and i % 3 == 0) else -0.01 for i in range(len(frame))]
    _install_frame(monkeypatch, frame)

    forecaster = PriceForecaster(model_dir=str(tmp_path))
    try:
        as_of = frame["date"].iloc[-1].date()
        forecaster.train_model("AAPL", date(2024, 1, 1), as_of, max_model_age_days=0)
        metadata = forecaster.load_training_metadata("AAPL", as_of)
        assert metadata is not None
        threshold = metadata["optimized_threshold"]

        assert 0.0 <= threshold <= 1.0
        prediction = forecaster.predict("AAPL", as_of, max_model_age_days=0)
        assert prediction["threshold_source"] == "stored_optimized", "the optimiser's value must be recorded, not the 0.5 fallback"
        assert prediction["threshold_used"] == pytest.approx(threshold)
        assert prediction["prediction"] == int(prediction["probability"] >= threshold)

        if validation_tail == "single_class":
            # No positive/negative mix in the tail => no f1 to maximise => the
            # documented default, recorded explicitly.
            assert threshold == pytest.approx(0.5)
        else:
            # With a mixed tail the f1 grid search beats the 0.5 default.
            assert threshold != pytest.approx(0.5)
    finally:
        forecaster.close()
