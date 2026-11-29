"""Stage A4 (plan 20261128-01): the honest text ablation, proven offline.

Every test here runs with no network, no vendor call and no W&B (the autouse fixture
removes ``WANDB_API_KEY`` so the registry adapter stays a silent no-op). What is
pinned:

* ``equity ml ablate --with-text`` builds the comparison arm with
  ``enable_text_features=True`` and the baseline with it off, and both arms reach one
  ``run_ablation`` call — asserted on the frames that are actually scored;
* both arms are scored on the *same* purged/embargoed folds from a single splitter;
* the pre-registered :data:`TEXT_DECISION_RULE` is evaluated by code and recorded in
  the card, with ``supported`` and ``not supported`` both reachable;
* each refusal condition (no silver table, no text columns, all-null text columns,
  ``text_features_available`` all zero) reports its named reason and exits ``1``
  instead of writing a card that compares two identical arms;
* the no-flag path is byte-identical to the pre-A4 behaviour.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import polars as pl
import pytest
from typer.testing import CliRunner

from equity_lake.cli.__main__ import app
from equity_lake.core.schemas import TEXT_FEATURE_VALUE_COLUMNS
from equity_lake.ml import ablation
from equity_lake.ml._metrics import feature_columns
from equity_lake.ml.ablation import (
    TEXT_ARM_CARD_ID,
    TEXT_ARM_REFUSAL_REASONS,
    TEXT_DECISION_RULE,
    TextArmUnavailable,
    run_ablation,
    text_arm_refusal,
)
from equity_lake.ml.validation import PurgedEmbargoedWalkForwardSplitter
from tests.helpers.cli import strip_ansi  # pyright: ignore[reportMissingImports] -- resolved by pytest's rootdir sys.path

runner = CliRunner()

#: Text columns the enrichment adds next to the availability flag (a subset is enough
#: to prove the arm carries signal; the refusal logic reads the declared column list).
_TEXT_VALUE_COLUMNS = ["text_char_count_log", "text_risk_term_count", "text_section_share"]


@pytest.fixture(autouse=True)
def _no_wandb_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the registry adapter a no-op: nothing here may reach W&B."""
    monkeypatch.delenv("WANDB_API_KEY", raising=False)


@pytest.fixture(autouse=True)
def _no_logging_reconfiguration(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop the CLI preamble from reconfiguring structlog for the whole session.

    ``setup_structured_logging`` configures structlog with
    ``cache_logger_on_first_use=True``, which freezes already-imported module loggers
    onto the processor list that existed when they were first used. A CLI invocation
    here would then hide those events from ``structlog.testing.capture_logs`` in every
    test that runs later in the same session, so the logger setup is a no-op.
    """
    monkeypatch.setattr("equity_lake.cli.commands.ml._init_logging", lambda *args, **kwargs: None)


def _arm_frame(
    *,
    with_text: bool,
    periods: int = 120,
    ticker: str = "AAPL",
    text_values: str = "signal",
) -> pl.DataFrame:
    """Synthetic single-ticker arm frame.

    ``with_text=False`` is the text-free baseline; ``with_text=True`` adds the text
    columns. ``text_values`` selects the refusal shapes: ``signal`` (usable values),
    ``null`` (columns present but all null) or ``zero_flag`` (values present, the
    availability flag never fires).
    """
    dates = [date(2024, 1, 1) + timedelta(days=index) for index in range(periods)]
    frame = pl.DataFrame(
        {
            "ticker": [ticker] * periods,
            "date": dates,
            "close": [100.0 + index * 0.5 for index in range(periods)],
            "volume": [1_000_000.0] * periods,
            "next_day_return": [0.01 if index % 2 == 0 else -0.01 for index in range(periods)],
            "rsi_14": [50.0 + (index % 5) for index in range(periods)],
            "macd": [0.1 * (index % 3) for index in range(periods)],
            "gdp_growth": [0.02 + (index % 3) * 0.001 for index in range(periods)],
        }
    )
    if not with_text:
        return frame
    values: list[float | None] = [None] * periods if text_values == "null" else [5.0 + (index % 4) for index in range(periods)]
    flag = 0 if text_values == "zero_flag" else 1
    bookkeeping_none: bool = text_values == "null"
    return frame.with_columns(
        [pl.Series(column, values, dtype=pl.Float64) for column in _TEXT_VALUE_COLUMNS]
        + [pl.Series("text_features_available", [flag] * periods, dtype=pl.Int8)]
        # The three bookkeeping columns the enrichment adds next to the values: a
        # session date and two join facts (mirrors ``_TEXT_CARRIED_COLUMNS``).
        + [
            pl.Series(
                "text_as_of_session",
                [None] * periods if bookkeeping_none else [date(2024, 1, 1)] * periods,
                dtype=pl.Date,
            ),
            pl.Series("text_documents_visible", [None] * periods if bookkeeping_none else [1] * periods, dtype=pl.Int32),
            pl.Series("text_document_age_days", [None] * periods if bookkeeping_none else [3] * periods, dtype=pl.Int32),
        ]
    )


def _metrics(*, accuracy: float, brier: float, folds: int = 3, n_oos: float = 63.0) -> dict[str, float]:
    return {
        "oos_accuracy": accuracy,
        "oos_precision": accuracy,
        "oos_brier": brier,
        "oos_mean_prob": 0.5,
        "folds": float(folds),
        "n_oos": n_oos,
    }


def _stub_scoring(monkeypatch: pytest.MonkeyPatch, with_text: dict[str, float], baseline: dict[str, float]) -> list[Any]:
    """Replace per-fold scoring with fixed metrics; return the captured call log.

    The frames themselves still flow through ``run_ablation`` unchanged, so both the
    refusal checks and the arm→role mapping are exercised for real.
    """
    captured: list[Any] = []
    results = [with_text, baseline]

    def _fake_score_arm(df: pl.DataFrame, feature_cols: list[str], *, folds: list[tuple[Any, Any]]) -> dict[str, float]:
        captured.append({"frame": df, "features": feature_cols, "folds": folds})
        return dict(results[len(captured) - 1])

    monkeypatch.setattr(ablation, "_score_arm", _fake_score_arm)
    return captured


@pytest.fixture
def text_table(tmp_path: Path) -> Path:
    """An existing ``02_silver/text_features`` location (existence is all A4 inspects)."""
    table = tmp_path / "02_silver" / "text_features"
    table.mkdir(parents=True)
    return table


# ---------------------------------------------------------------------------
# Refusals: a comparison of identical arms is a fake result
# ---------------------------------------------------------------------------


class TestTextArmRefusals:
    @pytest.mark.parametrize(
        ("case", "expected_reason"),
        [
            ("table_missing", "text_features_table_missing"),
            ("columns_absent", "text_columns_absent"),
            ("all_null", "text_columns_all_null"),
            ("flag_all_zero", "text_features_available_all_zero"),
        ],
    )
    def test_each_condition_has_its_named_reason(
        self,
        case: str,
        expected_reason: str,
        tmp_path: Path,
        text_table: Path,
    ) -> None:
        if case == "table_missing":
            reason = text_arm_refusal(_arm_frame(with_text=True), table_path=tmp_path / "absent")
        elif case == "columns_absent":
            reason = text_arm_refusal(_arm_frame(with_text=False), table_path=text_table)
        elif case == "all_null":
            reason = text_arm_refusal(_arm_frame(with_text=True, text_values="null"), table_path=text_table)
        else:
            reason = text_arm_refusal(_arm_frame(with_text=True, text_values="zero_flag"), table_path=text_table)

        assert reason is not None
        reason_code, detail = reason
        assert reason_code == expected_reason
        assert reason_code in TEXT_ARM_REFUSAL_REASONS
        assert detail  # the operator is told which condition failed

    def test_usable_arm_is_not_refused(self, text_table: Path) -> None:
        assert text_arm_refusal(_arm_frame(with_text=True), table_path=text_table) is None

    @pytest.mark.parametrize(
        ("case", "expected_reason"),
        [
            ("table_missing", "text_features_table_missing"),
            ("columns_absent", "text_columns_absent"),
            ("all_null", "text_columns_all_null"),
            ("flag_all_zero", "text_features_available_all_zero"),
        ],
    )
    def test_run_ablation_refuses_instead_of_carding(
        self,
        case: str,
        expected_reason: str,
        tmp_path: Path,
        text_table: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        if case == "table_missing":
            with_text = _arm_frame(with_text=True)
            table: Path | None = tmp_path / "absent"
        elif case == "columns_absent":
            with_text = _arm_frame(with_text=False)
            table = text_table
        elif case == "all_null":
            with_text = _arm_frame(with_text=True, text_values="null")
            table = text_table
        else:
            with_text = _arm_frame(with_text=True, text_values="zero_flag")
            table = text_table
        _stub_scoring(monkeypatch, _metrics(accuracy=0.6, brier=0.2), _metrics(accuracy=0.6, brier=0.2))

        with pytest.raises(TextArmUnavailable) as excinfo:
            run_ablation(
                enriched_features=with_text,
                technical_features=_arm_frame(with_text=False),
                include_text=True,
                text_table_path=table,
                base=tmp_path,
            )

        assert excinfo.value.reason_code == expected_reason
        assert expected_reason in str(excinfo.value)
        # Nothing was written: a refused run has no card to mistake for evidence.
        assert not (tmp_path / f"{TEXT_ARM_CARD_ID}.json").exists()


class TestCliRefusals:
    """``equity ml ablate --with-text`` exits 1 with the named reason and no card."""

    @pytest.mark.parametrize(
        ("case", "expected_reason"),
        [
            ("table_missing", "text_features_table_missing"),
            ("columns_absent", "text_columns_absent"),
            ("all_null", "text_columns_all_null"),
            ("flag_all_zero", "text_features_available_all_zero"),
        ],
    )
    def test_cli_refuses_with_named_reason(
        self,
        case: str,
        expected_reason: str,
        tmp_path: Path,
        text_table: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        if case == "table_missing":
            table = tmp_path / "absent"
            with_text_values = "signal"
        elif case == "columns_absent":
            table = text_table
            with_text_values = "absent"
        elif case == "all_null":
            table = text_table
            with_text_values = "null"
        else:
            table = text_table
            with_text_values = "zero_flag"
        monkeypatch.setattr(ablation, "SILVER_TEXT_FEATURES_DIR", table)
        _install_fake_engineer(monkeypatch, with_text_values)
        _stub_scoring(monkeypatch, _metrics(accuracy=0.6, brier=0.2), _metrics(accuracy=0.6, brier=0.2))

        result = runner.invoke(app, ["ml", "ablate", "--with-text", "--output-dir", str(tmp_path / "findings")])

        assert result.exit_code == 1
        assert expected_reason in result.output
        assert "Ablation complete" not in result.output
        assert not (tmp_path / "findings" / f"{TEXT_ARM_CARD_ID}.json").exists()


# ---------------------------------------------------------------------------
# The two arms, built from the flag alone
# ---------------------------------------------------------------------------


class _FakeEngineer:
    """Stand-in for ``FeatureEngineer`` that answers per text flag and records calls."""

    def __init__(self, text_values: str = "signal") -> None:
        self.text_values = text_values
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    def generate_features(self, tickers: list[str], start_date: date, end_date: date, **kwargs: Any) -> pl.DataFrame:
        self.calls.append({"tickers": list(tickers), "kwargs": dict(kwargs)})
        with_text = kwargs.get("include_text_features") is True
        values = "null" if self.text_values == "null" else self.text_values
        if self.text_values == "absent":
            with_text = False
        if self.text_values == "zero_flag" and with_text:
            values = "zero_flag"
        return _arm_frame(with_text=with_text, text_values=values if with_text else "signal")

    def close(self) -> None:
        self.closed = True


def _install_fake_engineer(monkeypatch: pytest.MonkeyPatch, text_values: str = "signal") -> _FakeEngineer:
    engineer = _FakeEngineer(text_values)

    def _load() -> _FakeEngineer:
        return engineer

    monkeypatch.setattr("equity_lake.features.load_feature_engineer", _load)
    return engineer


class TestArmsBuiltFromTheFlag:
    def test_cli_builds_text_arm_on_and_baseline_off(
        self,
        tmp_path: Path,
        text_table: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The flag decides the arms; everything else about them is identical."""
        monkeypatch.setattr(ablation, "SILVER_TEXT_FEATURES_DIR", text_table)
        engineer = _install_fake_engineer(monkeypatch)
        captured = _stub_scoring(monkeypatch, _metrics(accuracy=0.61, brier=0.20), _metrics(accuracy=0.59, brier=0.20))

        result = runner.invoke(app, ["ml", "ablate", "--with-text", "--output-dir", str(tmp_path)])

        assert result.exit_code == 0, result.output
        assert engineer.closed
        # Asserted on the calls made, not on a mock's expectations.
        assert len(engineer.calls) == 2
        text_flags = [call["kwargs"].get("include_text_features") for call in engineer.calls]
        assert text_flags == [False, True]
        assert all(call["kwargs"].get("include_macro") is True for call in engineer.calls)

        # And on the frames that were actually scored: the comparison arm carries the
        # text columns, the baseline does not, and the roles are not swapped.
        assert len(captured) == 2
        with_text_frame, baseline_frame = captured[0]["frame"], captured[1]["frame"]
        assert "text_char_count_log" in with_text_frame.columns
        assert "text_char_count_log" not in baseline_frame.columns
        assert with_text_frame["date"].to_list() == baseline_frame["date"].to_list()

    def test_no_flag_path_is_unchanged(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Without ``--with-text`` the historical two arms are built, untouched."""
        engineer = _install_fake_engineer(monkeypatch)
        captured = _stub_scoring(monkeypatch, _metrics(accuracy=0.59, brier=0.20), _metrics(accuracy=0.58, brier=0.21))

        result = runner.invoke(app, ["ml", "ablate", "--output-dir", str(tmp_path)])

        assert result.exit_code == 0, result.output
        assert len(engineer.calls) == 2
        # Exactly the pre-A4 call shape: no text flag is passed at all.
        assert [call["kwargs"] for call in engineer.calls] == [{"include_macro": True}, {"include_macro": False}]
        card = json.loads((tmp_path / "enrichment-ablation.json").read_text(encoding="utf-8"))
        assert card["id"] == "enrichment-ablation"
        assert card["evidence_refs"] == []
        assert "decision_rule" not in card["scope"]
        assert len(captured) == 2

    def test_harness_default_path_is_unchanged(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """``run_ablation`` without ``include_text`` emits the enrichment card exactly as before."""
        _stub_scoring(monkeypatch, _metrics(accuracy=0.59, brier=0.20), _metrics(accuracy=0.58, brier=0.21))

        card = run_ablation(
            enriched_features=_arm_frame(with_text=True),
            technical_features=_arm_frame(with_text=False),
            base=tmp_path,
        )

        assert card.id == "enrichment-ablation"
        assert card.evidence_refs == []
        assert set(card.scope) == {
            "tickers",
            "train_window",
            "test_window",
            "embargo_window",
            "label_horizon_days",
            "feature_skew_warn_only",
        }


# ---------------------------------------------------------------------------
# Identical folds
# ---------------------------------------------------------------------------


def test_both_arms_share_one_splitter_and_the_same_folds(
    tmp_path: Path,
    text_table: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One splitter, one fold list, both arms scored on identical indices."""
    built: list[dict[str, Any]] = []
    real_splitter = PurgedEmbargoedWalkForwardSplitter

    class _CountingSplitter:
        def __init__(self, **kwargs: Any) -> None:
            built.append(dict(kwargs))
            self._inner = real_splitter(**kwargs)

        def split(self, frame: Any) -> list[tuple[Any, Any]]:
            return list(self._inner.split(frame))

    monkeypatch.setattr(ablation, "PurgedEmbargoedWalkForwardSplitter", _CountingSplitter)
    captured: list[dict[str, Any]] = []

    def _fake_score_arm(df: pl.DataFrame, feature_cols: list[str], *, folds: list[tuple[Any, Any]]) -> dict[str, float]:
        captured.append({"frame": df, "folds": folds})
        return _metrics(accuracy=0.6, brier=0.2, folds=len(folds))

    monkeypatch.setattr(ablation, "_score_arm", _fake_score_arm)

    run_ablation(
        enriched_features=_arm_frame(with_text=True, periods=400),
        technical_features=_arm_frame(with_text=False, periods=400),
        train_window=252,
        test_window=21,
        embargo_window=1,
        include_text=True,
        text_table_path=text_table,
        base=tmp_path,
    )

    assert len(built) == 1, "a second splitter would allow different folds per arm"
    assert len(captured) == 2
    with_text_folds, baseline_folds = captured[0]["folds"], captured[1]["folds"]
    assert with_text_folds is baseline_folds
    assert len(with_text_folds) > 0
    for (train_a, test_a), (train_b, test_b) in zip(with_text_folds, baseline_folds, strict=True):
        assert (train_a == train_b).all()
        assert (test_a == test_b).all()


# ---------------------------------------------------------------------------
# The pre-registered rule, recorded in the card
# ---------------------------------------------------------------------------


class TestDecisionRuleCard:
    @pytest.mark.parametrize(
        ("with_text", "baseline", "expected_verdict", "expected_rule_verdict"),
        [
            # +3 points, Brier improves: the rule is met.
            (_metrics(accuracy=0.62, brier=0.18), _metrics(accuracy=0.59, brier=0.20), "positive", "supported"),
            # Exactly +2 points with unchanged Brier: the boundary counts as met.
            (_metrics(accuracy=0.61, brier=0.20), _metrics(accuracy=0.59, brier=0.20), "positive", "supported"),
            # +1 point: below the bar even though it improved.
            (_metrics(accuracy=0.60, brier=0.18), _metrics(accuracy=0.59, brier=0.20), "negative", "not supported"),
            # +5 points but Brier degrades: the rule fails on the second clause.
            (_metrics(accuracy=0.64, brier=0.22), _metrics(accuracy=0.59, brier=0.20), "negative", "not supported"),
            # A tie is a legitimate, expected outcome.
            (_metrics(accuracy=0.59, brier=0.20), _metrics(accuracy=0.59, brier=0.20), "negative", "not supported"),
        ],
    )
    def test_card_records_the_rule_and_the_verdict(
        self,
        with_text: dict[str, float],
        baseline: dict[str, float],
        expected_verdict: str,
        expected_rule_verdict: str,
        tmp_path: Path,
        text_table: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _stub_scoring(monkeypatch, with_text, baseline)

        card = run_ablation(
            enriched_features=_arm_frame(with_text=True),
            technical_features=_arm_frame(with_text=False),
            include_text=True,
            text_table_path=text_table,
            base=tmp_path,
        )

        assert card.id == TEXT_ARM_CARD_ID
        assert card.axis == "ablation"
        # The rule is recorded verbatim, and the verdict the card carries is the one
        # code derived from the metrics — not a string an operator typed.
        assert card.scope["decision_rule"] == TEXT_DECISION_RULE
        assert card.scope["decision_rule_verdict"] == expected_rule_verdict
        assert card.verdict == expected_verdict
        assert expected_rule_verdict in card.conclusion

        assert card.metrics["with_text_accuracy"] == with_text["oos_accuracy"]
        assert card.metrics["baseline_accuracy"] == baseline["oos_accuracy"]
        assert card.metrics["accuracy_gain"] == pytest.approx(with_text["oos_accuracy"] - baseline["oos_accuracy"])
        assert card.metrics["brier_delta"] == pytest.approx(with_text["oos_brier"] - baseline["oos_brier"])
        assert card.metrics["with_text_brier"] == with_text["oos_brier"]
        assert card.metrics["baseline_brier"] == baseline["oos_brier"]

        # Scope: reproducibility and the "no shrinkage" clause, never per-symbol text.
        assert card.scope["tickers"] == ["AAPL"]
        assert card.scope["accuracy_gain_min"] == ablation.TEXT_MIN_ACCURACY_GAIN
        assert card.scope["identical_folds"] is True
        assert card.scope["test_window_unchanged"] is True
        assert card.scope["text_columns_scored"] == _TEXT_VALUE_COLUMNS
        assert set(card.scope["text_columns_scored"]).issubset(TEXT_FEATURE_VALUE_COLUMNS)
        assert "reproduce" in card.scope
        assert not any("Item 1A" in str(value) or str(value) == "body" for value in card.scope.values())

    def test_card_evidence_ref_points_at_the_ablation_artifact(
        self,
        tmp_path: Path,
        text_table: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _stub_scoring(monkeypatch, _metrics(accuracy=0.62, brier=0.18), _metrics(accuracy=0.59, brier=0.20))

        card = run_ablation(
            enriched_features=_arm_frame(with_text=True),
            technical_features=_arm_frame(with_text=False),
            include_text=True,
            text_table_path=text_table,
            base=tmp_path,
        )

        assert len(card.evidence_refs) == 1
        artifact = Path(card.evidence_refs[0])
        assert artifact.exists()
        payload = json.loads(artifact.read_text(encoding="utf-8"))
        assert payload["decision_rule"] == TEXT_DECISION_RULE
        assert payload["with_text"]["oos_accuracy"] == 0.62
        assert payload["baseline"]["oos_accuracy"] == 0.59
        assert payload["text_columns"]

    def test_card_is_written_and_reloads(self, tmp_path: Path, text_table: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _stub_scoring(monkeypatch, _metrics(accuracy=0.62, brier=0.18), _metrics(accuracy=0.59, brier=0.20))

        run_ablation(
            enriched_features=_arm_frame(with_text=True),
            technical_features=_arm_frame(with_text=False),
            include_text=True,
            text_table_path=text_table,
            base=tmp_path,
        )

        written = json.loads((tmp_path / f"{TEXT_ARM_CARD_ID}.json").read_text(encoding="utf-8"))
        assert written["scope"]["decision_rule"] == TEXT_DECISION_RULE
        assert written["scope"]["decision_rule_verdict"] == "supported"


class TestModelMatrix:
    """The text block's measured values are features; its bookkeeping columns are not."""

    def test_availability_flag_and_session_date_are_not_features(self) -> None:
        feature_cols = feature_columns(_arm_frame(with_text=True))

        assert "text_char_count_log" in feature_cols
        assert "text_risk_term_count" in feature_cols
        # An availability flag and a session date would otherwise enter the model
        # matrix (the date as an ordinal day count — a time index); both are excluded
        # through the shared NON_FEATURE_COLUMNS mechanism.
        assert "text_features_available" not in feature_cols
        assert "text_as_of_session" not in feature_cols

    def test_real_scoring_trains_both_arms(self, tmp_path: Path, text_table: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The un-stubbed harness really fits both arms and yields a judged card."""
        monkeypatch.delenv("WANDB_API_KEY", raising=False)

        card = run_ablation(
            enriched_features=_arm_frame(with_text=True, periods=400),
            technical_features=_arm_frame(with_text=False, periods=400),
            include_text=True,
            text_table_path=text_table,
            base=tmp_path,
        )

        assert card.metrics["folds"] >= 1
        assert card.metrics["with_text_feature_count"] > card.metrics["baseline_feature_count"]
        assert card.scope["decision_rule_verdict"] in {"supported", "not supported"}


class TestCliHelp:
    def test_with_text_option_is_documented(self) -> None:
        result = runner.invoke(app, ["ml", "ablate", "--help"])

        assert result.exit_code == 0
        help_stdout = strip_ansi(result.stdout)
        assert "--with-text" in help_stdout
        assert "text-free baseline" in help_stdout
