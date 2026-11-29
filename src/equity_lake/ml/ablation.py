"""Feature-enrichment ablation harness.

Step-4 deliverable producing the ``enrichment-ablation`` FindingCard
(axis ``ablation``, parent §6): do enriched features (macro/sentiment/SEC/analyst)
beat a technical-only feature set on out-of-sample accuracy?

The harness is **pure**: ``run_ablation`` takes the two pre-computed frames
(enriched and technical-only) and scores each arm over the *same* walk-forward
folds. The technical-only arm is produced upstream via
``FeatureEngineer.generate_features(..., include_macro=False)`` (parent §4 B6).

D12 caveat: the two arms carry different feature columns, so cross-scoring one
arm's model against the other's frame would trip the warn-only ``_check_feature_skew``
guard (``forecasting.py``). This harness scores each arm on its own columns but
emits the same warn-only ``feature_skew_detected`` log when the column sets
differ, and documents the caveat in the card conclusion.

Stage A4 (plan 20261128-01) adds one opt-in mode: ``include_text=True`` compares a
frame built with ``enable_text_features=True`` against the *identical* frame built
with the flag off, applies the **pre-registered** :data:`TEXT_DECISION_RULE` to the
pooled OOS metrics, and records the rule plus its ``supported`` / ``not supported``
verdict inside the ``text-feature-ablation`` card. A "no lift" verdict is a
first-class outcome, not a failure. Before scoring, :func:`text_arm_refusal` refuses
a comparison of two identical arms (no ``02_silver/text_features`` table, no text
columns, all-null text columns, or ``text_features_available`` all zero), because a
comparison of identical arms is a fake result (stage A0's lesson).
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import numpy as np
import polars as pl
import structlog

from equity_lake.core.paths import SILVER_TEXT_FEATURES_DIR
from equity_lake.core.schemas import TEXT_FEATURE_VALUE_COLUMNS
from equity_lake.findings.models import FindingCard, FindingVerdict
from equity_lake.findings.writer import evidence_dir, refuse_non_finite_json, write_finding_card
from equity_lake.ml._metrics import DEFAULT_FIT_PARAMS, aggregate_oos, feature_columns, log_to_wandb, resolve_ticker, scale_pos_weight
from equity_lake.ml.backends import build_estimator, fit_estimator
from equity_lake.ml.validation import PurgedEmbargoedWalkForwardSplitter

logger = structlog.get_logger(__name__)

#: Margin (in accuracy units) below which the two arms are considered tied.
_EPS: float = 0.01

#: Pre-registered decision rule for the text arm (plan 20261128-01 §3 A4-2). Written
#: before the run and recorded verbatim in the card, so the verdict is judged against a
#: rule the operator cannot renegotiate after seeing the numbers.
TEXT_DECISION_RULE: str = (
    "Text features are worth carrying forward only if, on identical purged/embargoed folds and an "
    "unchanged test window, pooled out-of-sample accuracy improves by at least 2.0 percentage points "
    "over the identical text-free baseline AND pooled out-of-sample Brier does not degrade "
    "(with-text Brier <= baseline Brier)."
)

#: The accuracy improvement the rule requires, in accuracy units (2 percentage points).
TEXT_MIN_ACCURACY_GAIN: float = 0.02

#: Stable id of the text-arm card (the enrichment card id is untouched).
TEXT_ARM_CARD_ID: str = "text-feature-ablation"

#: Evidence artifact (per-arm pooled OOS metrics) written under the card's evidence dir.
_TEXT_ARM_EVIDENCE_ARTIFACT: str = "ablation-arms.json"

#: Float slack for the rule's two thresholds, so a value that *equals* a bound
#: (``+0.02`` accuracy, ``+0.0`` Brier) is judged as satisfying it. Rounding noise must
#: never flip a boundary verdict.
_RULE_EPS: float = 1e-12

#: Text columns whose presence means the text arm can carry signal: the deterministic
#: values plus the two join facts the enrichment adds next to them.
_TEXT_SIGNAL_COLUMNS: tuple[str, ...] = (*TEXT_FEATURE_VALUE_COLUMNS, "text_documents_visible", "text_document_age_days")

#: The refusal reasons :func:`text_arm_refusal` can return, named rather than implied.
TEXT_ARM_REFUSAL_REASONS: tuple[str, ...] = (
    "text_features_table_missing",
    "text_columns_absent",
    "text_columns_all_null",
    "text_features_available_all_zero",
)


class TextArmUnavailable(RuntimeError):
    """The text arm carries no usable signal, so the comparison would be fake.

    Carries the named ``reason_code`` (one of :data:`TEXT_ARM_REFUSAL_REASONS`) and a
    human-readable ``detail`` naming what failed, so a caller can refuse with the reason
    instead of writing a card that compares two identical arms.
    """

    def __init__(self, reason_code: str, detail: str) -> None:
        self.reason_code = reason_code
        self.detail = detail
        super().__init__(f"{reason_code}: {detail}")


def text_arm_refusal(frame: pl.DataFrame, *, table_path: Path | None = None) -> tuple[str, str] | None:
    """Return ``(reason_code, detail)`` when the text arm has no usable signal, else ``None``.

    Checked in root-cause order: the silver table itself, then the columns the merge
    would have added, then whether any of them carries a value, then whether the
    availability flag ever fires. ``table_path`` overrides the canonical
    ``02_silver/text_features`` location (tests and alternate lake roots).
    """
    resolved_table = SILVER_TEXT_FEATURES_DIR if table_path is None else Path(table_path)
    if not resolved_table.exists():
        return (
            "text_features_table_missing",
            f"no 02_silver/text_features table at {resolved_table}, so the text arm cannot differ from the baseline",
        )

    present = [column for column in _TEXT_SIGNAL_COLUMNS if column in frame.columns]
    if not present:
        return (
            "text_columns_absent",
            f"the with-text frame carries none of {sorted(_TEXT_SIGNAL_COLUMNS)}, so the flag never reached the DAG",
        )

    populated = [column for column in present if frame[column].null_count() < frame.height]
    if not populated:
        return (
            "text_columns_all_null",
            f"every text column in the with-text frame is null ({len(present)} columns: {present})",
        )

    if "text_features_available" in frame.columns:
        observed = frame["text_features_available"].drop_nulls().unique().to_list()
        if not any(value != 0 for value in observed):
            return (
                "text_features_available_all_zero",
                "text_features_available is zero on every row of the with-text frame, so no admitted document reached the join",
            )
    return None


def _text_rule_outcome(with_text: dict[str, float], baseline: dict[str, float]) -> tuple[bool, str]:
    """Apply :data:`TEXT_DECISION_RULE` to the two arms' pooled OOS metrics.

    Returns ``(supported, explanation)``. Both thresholds are evaluated in accuracy /
    Brier units on the shared OOS folds; nothing is re-scaled, and a missing fold count
    is reported as *not* satisfying the rule rather than as a pass.
    """
    folds = int(max(float(with_text.get("folds", 0.0)), float(baseline.get("folds", 0.0))))
    accuracy_gain = float(with_text.get("oos_accuracy", 0.0)) - float(baseline.get("oos_accuracy", 0.0))
    brier_delta = float(with_text.get("oos_brier", 0.0)) - float(baseline.get("oos_brier", 0.0))
    if folds == 0:
        return False, "no out-of-sample folds were available, so the rule's thresholds could not be met"
    accuracy_ok = accuracy_gain >= TEXT_MIN_ACCURACY_GAIN - _RULE_EPS
    brier_ok = brier_delta <= _RULE_EPS
    explanation = (
        f"accuracy gain {accuracy_gain:+.4f} ({'meets' if accuracy_ok else 'misses'} the +{TEXT_MIN_ACCURACY_GAIN:.2f} bar); "
        f"Brier delta {brier_delta:+.4f} ({'does not degrade' if brier_ok else 'degrades'})"
    )
    return accuracy_ok and brier_ok, explanation


def _feature_columns_for(df: pl.DataFrame) -> list[str]:
    return feature_columns(df)


def _score_arm(
    df: pl.DataFrame,
    feature_cols: list[str],
    *,
    folds: list[tuple[np.ndarray, np.ndarray]],
) -> dict[str, float]:
    """Train per-fold models on this arm's own features and pool OOS metrics.

    ``df`` must already be row-aligned to ``folds`` (same height, non-null
    ``next_day_return``); the caller is responsible for that alignment.
    """
    if not feature_cols or df.is_empty():
        return aggregate_oos(np.array([]), np.array([]), 0)

    x_all = df.select([pl.col(col).cast(pl.Float64, strict=False).alias(col) for col in feature_cols]).to_numpy()
    y_all = (df["next_day_return"] > 0).cast(pl.Int64).to_numpy()

    oos_labels: list[int] = []
    oos_probs: list[float] = []
    for train_idx, test_idx in folds:
        x_tr, y_tr = x_all[train_idx], y_all[train_idx]
        x_te, y_te = x_all[test_idx], y_all[test_idx]
        model = build_estimator("xgboost", dict(DEFAULT_FIT_PARAMS), scale_pos_weight=scale_pos_weight(y_tr))
        fit_estimator(model, x_tr, y_tr, verbose=False)
        proba = model.predict_proba(x_te)[:, 1]
        oos_probs.extend(float(p) for p in proba)
        oos_labels.extend(int(v) for v in y_te)

    return aggregate_oos(np.asarray(oos_labels), np.asarray(oos_probs), len(folds))


def _build_ablation_card(
    enriched: dict[str, float],
    technical: dict[str, float],
    *,
    ticker: str,
    enriched_feature_count: int,
    technical_feature_count: int,
    train_window: int,
    test_window: int,
    embargo_window: int,
    label_horizon_days: int,
    skew_detected: bool,
) -> FindingCard:
    enriched_acc = float(enriched.get("oos_accuracy", 0.0))
    technical_acc = float(technical.get("oos_accuracy", 0.0))
    enriched_prec = float(enriched.get("oos_precision", 0.0))
    technical_prec = float(technical.get("oos_precision", 0.0))
    folds = int(max(float(enriched.get("folds", 0.0)), float(technical.get("folds", 0.0))))
    delta = enriched_acc - technical_acc

    skew_note = " Cross-scoring arms trips warn-only feature-skew (D12)." if skew_detected else ""

    verdict: FindingVerdict
    if folds == 0:
        verdict = "inconclusive"
        conclusion = "Insufficient OOS folds to compare feature arms; rerun over a longer feature history."
    elif delta > _EPS:
        verdict = "positive"
        conclusion = f"Enriched features beat technical-only on OOS accuracy by {delta:+.3f} ({technical_acc:.3f} -> {enriched_acc:.3f}).{skew_note}"
    elif delta < -_EPS:
        verdict = "negative"
        conclusion = f"Enriched features did not help: accuracy fell by {delta:+.3f} ({technical_acc:.3f} -> {enriched_acc:.3f}).{skew_note}"
    else:
        verdict = "inconclusive"
        conclusion = (
            f"Feature arms tied on accuracy ({technical_acc:.3f} vs "
            f"{enriched_acc:.3f}, delta {delta:+.3f}); no enrichment benefit detected.{skew_note}"
        )

    metrics = {
        "enriched_accuracy": enriched_acc,
        "technical_accuracy": technical_acc,
        "accuracy_delta": float(delta),
        "enriched_precision": enriched_prec,
        "technical_precision": technical_prec,
        "enriched_brier": float(enriched.get("oos_brier", 0.0)),
        "technical_brier": float(technical.get("oos_brier", 0.0)),
        "enriched_feature_count": float(enriched_feature_count),
        "technical_feature_count": float(technical_feature_count),
        "folds": float(folds),
    }
    return FindingCard(
        id="enrichment-ablation",
        axis="ablation",
        claim="Enriched features (macro/sentiment/SEC/analyst) improve OOS accuracy over technical-only features.",
        verdict=verdict,
        conclusion=conclusion,
        metrics=metrics,
        evidence_refs=[],
        run_date=date.today(),
        scope={
            "tickers": [ticker],
            "train_window": train_window,
            "test_window": test_window,
            "embargo_window": embargo_window,
            "label_horizon_days": label_horizon_days,
            "feature_skew_warn_only": True,
        },
    )


def _build_text_card(
    with_text: dict[str, float],
    baseline: dict[str, float],
    *,
    ticker: str,
    with_text_feature_count: int,
    baseline_feature_count: int,
    train_window: int,
    test_window: int,
    embargo_window: int,
    label_horizon_days: int,
    text_columns: list[str],
    shared_rows: int,
    skew_detected: bool,
) -> FindingCard:
    """Build the ``text-feature-ablation`` card, recording the rule and its verdict.

    The verdict is *computed* by :func:`_text_rule_outcome` from the two arms' pooled
    OOS metrics; a verdict of "not supported" is an ordinary, expected outcome (the
    plan's stop rule: keep the code, publish the negative card). ``verdict`` maps the
    rule's answer onto the card vocabulary: ``supported`` -> ``positive``, ``not
    supported`` -> ``negative``, and no OOS folds -> ``inconclusive``. The literal
    ``supported`` / ``not supported`` words are recorded in ``scope``.
    """
    supported, explanation = _text_rule_outcome(with_text, baseline)
    folds = int(max(float(with_text.get("folds", 0.0)), float(baseline.get("folds", 0.0))))
    accuracy_gain = float(with_text.get("oos_accuracy", 0.0)) - float(baseline.get("oos_accuracy", 0.0))
    brier_delta = float(with_text.get("oos_brier", 0.0)) - float(baseline.get("oos_brier", 0.0))
    rule_verdict = "supported" if supported else "not supported"

    skew_note = " Cross-scoring arms trips warn-only feature-skew (D12)." if skew_detected else ""
    if folds == 0:
        verdict: FindingVerdict = "inconclusive"
    elif supported:
        verdict = "positive"
    else:
        verdict = "negative"
    conclusion = (
        f"Pre-registered text rule {rule_verdict}: {explanation}; "
        f"accuracy {float(baseline.get('oos_accuracy', 0.0)):.4f} -> {float(with_text.get('oos_accuracy', 0.0)):.4f}, "
        f"Brier {float(baseline.get('oos_brier', 0.0)):.4f} -> {float(with_text.get('oos_brier', 0.0)):.4f} on the same folds.{skew_note}"
    )

    metrics = {
        "with_text_accuracy": float(with_text.get("oos_accuracy", 0.0)),
        "baseline_accuracy": float(baseline.get("oos_accuracy", 0.0)),
        "accuracy_gain": float(accuracy_gain),
        "with_text_brier": float(with_text.get("oos_brier", 0.0)),
        "baseline_brier": float(baseline.get("oos_brier", 0.0)),
        "brier_delta": float(brier_delta),
        "with_text_precision": float(with_text.get("oos_precision", 0.0)),
        "baseline_precision": float(baseline.get("oos_precision", 0.0)),
        "with_text_feature_count": float(with_text_feature_count),
        "baseline_feature_count": float(baseline_feature_count),
        "folds": float(folds),
        "n_oos": float(with_text.get("n_oos", 0.0)),
    }
    return FindingCard(
        id=TEXT_ARM_CARD_ID,
        axis="ablation",
        claim=(
            "Deterministic text features (02_silver/text_features) beat the identical text-free baseline "
            f"by at least {TEXT_MIN_ACCURACY_GAIN * 100:.0f} percentage points of pooled OOS accuracy "
            "without degrading Brier."
        ),
        verdict=verdict,
        conclusion=conclusion,
        metrics=metrics,
        evidence_refs=[],
        run_date=date.today(),
        scope={
            "tickers": [ticker],
            "decision_rule": TEXT_DECISION_RULE,
            "decision_rule_verdict": rule_verdict,
            "decision_rule_evaluation": explanation,
            "accuracy_gain_min": TEXT_MIN_ACCURACY_GAIN,
            "arms": {
                "with_text": "include_macro=True, enable_text_features=True",
                "baseline": "include_macro=True, enable_text_features=False",
            },
            "text_columns_scored": list(text_columns),
            "reproduce": "uv run equity ml ablate --with-text",
            "train_window": train_window,
            "test_window": test_window,
            "embargo_window": embargo_window,
            "label_horizon_days": label_horizon_days,
            "identical_folds": True,
            "test_window_unchanged": True,
            "shared_oos_rows": shared_rows,
            "feature_skew_warn_only": True,
        },
    )


def _write_text_arm_evidence(
    with_text: dict[str, float],
    baseline: dict[str, float],
    *,
    text_columns: list[str],
    base: Path | None,
) -> str:
    """Write the per-arm pooled OOS metrics as the card's evidence artifact.

    Reuses the existing findings evidence-directory convention (no new report type):
    ``<base>/text-feature-ablation/ablation-arms.json``. The payload is walked by the
    writer's shared non-finite refusal first, so a NaN cannot become "evidence".
    """
    path = evidence_dir(TEXT_ARM_CARD_ID, base=base) / _TEXT_ARM_EVIDENCE_ARTIFACT
    payload = {
        "card_id": TEXT_ARM_CARD_ID,
        "decision_rule": TEXT_DECISION_RULE,
        "with_text": with_text,
        "baseline": baseline,
        "text_columns": list(text_columns),
    }
    refuse_non_finite_json(_TEXT_ARM_EVIDENCE_ARTIFACT, payload)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")
    return str(path)


def run_ablation(
    *,
    enriched_features: pl.DataFrame,
    technical_features: pl.DataFrame,
    ticker: str | None = None,
    train_window: int = 252,
    test_window: int = 21,
    embargo_window: int = 1,
    label_horizon_days: int = 1,
    base: Path | None = None,
    include_text: bool = False,
    text_table_path: Path | None = None,
) -> FindingCard:
    """Score enriched vs technical-only features on the same OOS folds.

    Both frames must cover the same dates/OHLCV; the technical arm is the
    enriched frame regenerated with ``include_macro=False``. Arms are aligned
    on the shared **date set** (per-arm null filters can drop different rows,
    so heights alone cannot align them); any date-set divergence is logged and
    the arms are intersected onto the shared dates. The same
    :class:`PurgedEmbargoedWalkForwardSplitter` folds are applied to both arms
    so the comparison is apple-to-apple. Writes and returns the card.

    ``include_text=True`` selects the text arm (plan 20261128-01 §3 A4):
    ``enriched_features`` is then the **with-text** frame and ``technical_features``
    the *identical* frame built with the text flag off, so the only difference
    between the arms is the text block. The card becomes
    ``text-feature-ablation`` and is judged against the pre-registered
    :data:`TEXT_DECISION_RULE`. A "not supported" verdict is an ordinary result.

    Raises:
        TextArmUnavailable: when the text arm carries no usable signal (no silver
            ``text_features`` table, no text columns, all text columns null, or
            ``text_features_available`` all zero). Scoring two identical arms would
            produce a fake comparison, so the run is refused before it is scored.
            ``text_table_path`` overrides the canonical table location.
    """
    if include_text:
        refusal = text_arm_refusal(enriched_features, table_path=text_table_path)
        if refusal is not None:
            raise TextArmUnavailable(*refusal)

    enriched_df = enriched_features.sort("date").filter(pl.col("next_day_return").is_not_null())
    technical_df = technical_features.sort("date").filter(pl.col("next_day_return").is_not_null())

    # Handoff 08 A8: the old min(height)+.head() alignment silently paired
    # different dates into the same fold when the per-arm null filters dropped
    # different rows. Align on the date column instead: log any divergence,
    # then score both arms on the intersected date set only.
    enriched_dates = set(enriched_df["date"].to_list())
    technical_dates = set(technical_df["date"].to_list())
    if enriched_dates != technical_dates:
        logger.warning(
            "ablation_arm_date_mismatch",
            only_in_enriched=sorted(str(d) for d in enriched_dates - technical_dates),
            only_in_technical=sorted(str(d) for d in technical_dates - enriched_dates),
        )
    shared_dates = enriched_dates & technical_dates
    enriched_df = enriched_df.filter(pl.col("date").is_in(shared_dates))
    technical_df = technical_df.filter(pl.col("date").is_in(shared_dates))

    enriched_cols = _feature_columns_for(enriched_df)
    technical_cols = _feature_columns_for(technical_df)
    skew_detected = set(enriched_cols) != set(technical_cols)
    if skew_detected:
        # D12: warn-only (mirrors ``forecasting._check_feature_skew``). Cross-
        # scoring one arm's model on the other's frame would repeat this warning.
        logger.warning(
            "feature_skew_detected",
            enriched_feature_count=len(enriched_cols),
            technical_feature_count=len(technical_cols),
            only_in_enriched=sorted(set(enriched_cols) - set(technical_cols)),
            only_in_technical=sorted(set(technical_cols) - set(enriched_cols)),
        )

    # Same folds for both arms: split on the shared row count so OOS windows line up.
    splitter = PurgedEmbargoedWalkForwardSplitter(
        train_window=train_window,
        test_window=test_window,
        embargo_window=embargo_window,
        label_horizon=label_horizon_days,
    )
    shared_n = min(enriched_df.height, technical_df.height)
    folds = list(splitter.split(range(shared_n)))

    enriched_metrics = _score_arm(enriched_df.head(shared_n), enriched_cols, folds=folds)
    technical_metrics = _score_arm(technical_df.head(shared_n), technical_cols, folds=folds)
    logger.info(
        "ablation_scored",
        folds=len(folds),
        enriched_accuracy=enriched_metrics["oos_accuracy"],
        technical_accuracy=technical_metrics["oos_accuracy"],
        skew_detected=skew_detected,
    )

    resolved_ticker = resolve_ticker(enriched_features, ticker)
    if include_text:
        text_columns = [column for column in TEXT_FEATURE_VALUE_COLUMNS if column in enriched_df.columns]
        card = _build_text_card(
            enriched_metrics,
            technical_metrics,
            ticker=resolved_ticker,
            with_text_feature_count=len(enriched_cols),
            baseline_feature_count=len(technical_cols),
            train_window=train_window,
            test_window=test_window,
            embargo_window=embargo_window,
            label_horizon_days=label_horizon_days,
            text_columns=text_columns,
            shared_rows=shared_n,
            skew_detected=skew_detected,
        )
        artifact = _write_text_arm_evidence(enriched_metrics, technical_metrics, text_columns=text_columns, base=base)
        card = card.model_copy(update={"evidence_refs": [artifact]})
    else:
        card = _build_ablation_card(
            enriched_metrics,
            technical_metrics,
            ticker=resolved_ticker,
            enriched_feature_count=len(enriched_cols),
            technical_feature_count=len(technical_cols),
            train_window=train_window,
            test_window=test_window,
            embargo_window=embargo_window,
            label_horizon_days=label_horizon_days,
            skew_detected=skew_detected,
        )
    write_finding_card(card, base=base)
    log_to_wandb([card])
    return card


__all__ = [
    "TEXT_ARM_CARD_ID",
    "TEXT_ARM_REFUSAL_REASONS",
    "TEXT_DECISION_RULE",
    "TEXT_MIN_ACCURACY_GAIN",
    "TextArmUnavailable",
    "run_ablation",
    "text_arm_refusal",
]
