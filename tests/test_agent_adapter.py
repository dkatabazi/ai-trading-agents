from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from src.market_intelligence.agent_adapter import (
    FeatureAgentAdapter,
    FeatureReadiness,
)
from src.market_intelligence.feature_calculator import (
    DataQuality,
    FeatureSet,
    FeatureStatus,
    FeatureValue,
    WickFeatures,
)
from src.market_intelligence.instruments import INSTRUMENTS
from src.market_intelligence.market_data_service import RetrievalStatus
from src.market_intelligence.providers import DataStatus, Timeframe


NOW = datetime(2026, 12, 2, tzinfo=timezone.utc)
INSTRUMENT = INSTRUMENTS[0]
TIMEFRAME = Timeframe.MINUTE_5
WICK_THRESHOLD = Decimal("0.5")


def make_features(
    *,
    retrieval_status=RetrievalStatus.SUCCESS,
    rsi_value=Decimal("60"),
    rsi_status=FeatureStatus.AVAILABLE,
    wick_status=FeatureStatus.AVAILABLE,
    upper_wick_ratio=Decimal("0.6"),
    lower_wick_ratio=Decimal("0.2"),
):
    return FeatureSet(
        symbol=INSTRUMENT.symbol,
        timeframe=TIMEFRAME,
        as_of=NOW - timedelta(minutes=5),
        retrieved_at=NOW,
        rsi=FeatureValue(
            value=rsi_value,
            status=rsi_status,
            required_candles=15,
            available_candles=20,
        ),
        wick=WickFeatures(
            upper_wick=Decimal("0.6"),
            lower_wick=Decimal("0.2"),
            body=Decimal("0.2"),
            candle_range=Decimal("1"),
            upper_wick_ratio=upper_wick_ratio,
            lower_wick_ratio=lower_wick_ratio,
            body_ratio=Decimal("0.2"),
            status=wick_status,
        ),
        quality=DataQuality(
            retrieval_status=retrieval_status,
            source="fixture",
            candle_count=20,
            data_statuses=(DataStatus.HISTORICAL,) * 20,
        ),
    )


def make_proposal(side="BUY"):
    return {
        "decision": {
            "side": side,
            "rsi": Decimal("5"),
            "trap_wick": False,
            "entry": Decimal("100"),
            "sl": Decimal("99"),
            "tp": Decimal("102"),
        },
        "constraints": {"min_rr": Decimal("1.5")},
    }


def make_adapter():
    return FeatureAgentAdapter(
        minimum_adverse_wick_ratio=WICK_THRESHOLD
    )


@pytest.mark.parametrize(
    ("features", "side", "expected_readiness"),
    [
        (
            make_features(retrieval_status=RetrievalStatus.STALE),
            "BUY",
            FeatureReadiness.STALE,
        ),
        (
            make_features(rsi_status=FeatureStatus.STALE),
            "BUY",
            FeatureReadiness.STALE,
        ),
        (
            make_features(retrieval_status=RetrievalStatus.EMPTY),
            "BUY",
            FeatureReadiness.EMPTY,
        ),
        (
            make_features(
                rsi_value=None,
                rsi_status=FeatureStatus.INSUFFICIENT_HISTORY,
            ),
            "BUY",
            FeatureReadiness.INSUFFICIENT_HISTORY,
        ),
        (
            make_features(
                wick_status=FeatureStatus.UNDEFINED,
                upper_wick_ratio=None,
            ),
            "BUY",
            FeatureReadiness.UNDEFINED,
        ),
        (
            make_features(rsi_status=FeatureStatus.UNDEFINED),
            "BUY",
            FeatureReadiness.UNDEFINED,
        ),
    ],
)
def test_adapter_maps_retrieval_and_feature_statuses(
    features,
    side,
    expected_readiness,
):
    result = make_adapter().adapt(make_proposal(side), features)

    assert result.readiness is expected_readiness
    assert result.trend_proposal is None
    assert result.trap_proposal is None
    assert result.risk_proposal is None


def test_adapter_requires_explicit_finite_decimal_threshold():
    with pytest.raises(TypeError):
        FeatureAgentAdapter()

    for threshold in (
        Decimal("0"),
        Decimal("1.1"),
        Decimal("NaN"),
        0.5,
    ):
        with pytest.raises(ValueError, match="minimum_adverse_wick_ratio"):
            FeatureAgentAdapter(
                minimum_adverse_wick_ratio=threshold
            )


def test_adapter_maps_ready_features_and_keeps_risk_inputs_separate():
    proposal = make_proposal()
    result = make_adapter().adapt(proposal, make_features())

    assert result.readiness is FeatureReadiness.READY
    assert result.trend_proposal == {
        "decision": {
            "side": "BUY",
            "rsi": Decimal("60"),
        }
    }
    assert result.trap_proposal == {
        "decision": {
            "side": "BUY",
            "trap_wick": True,
            "critical_warning": False,
        }
    }
    assert result.risk_proposal == {
        "decision": {
            "side": "BUY",
            "entry": Decimal("100"),
            "sl": Decimal("99"),
            "tp": Decimal("102"),
        },
        "constraints": {"min_rr": Decimal("1.5")},
    }
    assert proposal["decision"]["rsi"] == Decimal("5")
    assert proposal["decision"]["trap_wick"] is False


def test_adapter_marks_arbitrary_old_historical_features_stale():
    old_features = replace(
        make_features(),
        as_of=NOW - timedelta(days=3),
    )

    result = make_adapter().adapt(make_proposal(), old_features)

    assert result.readiness is FeatureReadiness.STALE
    assert result.trend_proposal is None
    assert result.risk_proposal is None


def test_adapter_passes_sell_side_to_risk_proposal():
    result = make_adapter().adapt(
        make_proposal("SELL"),
        make_features(),
    )

    assert result.readiness is FeatureReadiness.READY
    assert result.risk_proposal["decision"]["side"] == "SELL"


@pytest.mark.parametrize(
    ("upper_ratio", "lower_ratio", "expected_trap"),
    [
        (Decimal("0.6"), Decimal("0.1"), True),
        (Decimal("0.1"), Decimal("0.8"), False),
        (Decimal("0.5"), Decimal("0.8"), True),
    ],
)
def test_buy_uses_only_adverse_upper_wick(
    upper_ratio,
    lower_ratio,
    expected_trap,
):
    features = make_features(
        upper_wick_ratio=upper_ratio,
        lower_wick_ratio=lower_ratio,
    )

    result = make_adapter().adapt(make_proposal("BUY"), features)

    assert result.readiness is FeatureReadiness.READY
    assert result.trap_proposal["decision"]["trap_wick"] is expected_trap
    assert result.trap_proposal["decision"]["critical_warning"] is (
        upper_ratio >= Decimal("0.75")
    )


@pytest.mark.parametrize(
    ("upper_ratio", "lower_ratio", "expected_trap"),
    [
        (Decimal("0.1"), Decimal("0.6"), True),
        (Decimal("0.8"), Decimal("0.1"), False),
        (Decimal("0.8"), Decimal("0.5"), True),
    ],
)
def test_sell_uses_only_adverse_lower_wick(
    upper_ratio,
    lower_ratio,
    expected_trap,
):
    features = make_features(
        upper_wick_ratio=upper_ratio,
        lower_wick_ratio=lower_ratio,
    )

    result = make_adapter().adapt(make_proposal("SELL"), features)

    assert result.readiness is FeatureReadiness.READY
    assert result.trap_proposal["decision"]["trap_wick"] is expected_trap
    assert result.trap_proposal["decision"]["critical_warning"] is (
        lower_ratio >= Decimal("0.75")
    )


@pytest.mark.parametrize(
    ("side", "upper_ratio", "lower_ratio"),
    [
        ("BUY", None, Decimal("0.2")),
        ("SELL", Decimal("0.2"), None),
    ],
)
def test_adapter_rejects_missing_side_relevant_wick_measurement(
    side,
    upper_ratio,
    lower_ratio,
):
    features = make_features(
        upper_wick_ratio=upper_ratio,
        lower_wick_ratio=lower_ratio,
    )

    result = make_adapter().adapt(make_proposal(side), features)

    assert result.readiness is FeatureReadiness.UNDEFINED
    assert result.trend_proposal is None
    assert result.trap_proposal is None
    assert result.risk_proposal is None


def test_adapter_rejects_missing_rsi_even_when_wick_is_available():
    features = make_features(rsi_value=None)

    result = make_adapter().adapt(make_proposal(), features)

    assert result.readiness is FeatureReadiness.UNDEFINED
    assert result.trend_proposal is None
    assert result.trap_proposal is None
    assert result.risk_proposal is None


@pytest.mark.parametrize(
    "features",
    [
        replace(make_features(), rsi=None),
        replace(make_features(), wick=None),
    ],
)
def test_adapter_rejects_missing_feature_objects(features):
    result = make_adapter().adapt(make_proposal(), features)

    assert result.readiness is FeatureReadiness.UNDEFINED
    assert result.trend_proposal is None
    assert result.trap_proposal is None
    assert result.risk_proposal is None


def test_adapter_rejects_insufficient_rsi_history_even_when_wick_is_available():
    features = make_features(
        rsi_value=None,
        rsi_status=FeatureStatus.INSUFFICIENT_HISTORY,
    )

    result = make_adapter().adapt(make_proposal(), features)

    assert result.readiness is FeatureReadiness.INSUFFICIENT_HISTORY
    assert features.wick.status is FeatureStatus.AVAILABLE
    assert result.trend_proposal is None
    assert result.trap_proposal is None
    assert result.risk_proposal is None


def test_adapter_rejects_invalid_side():
    result = make_adapter().adapt(
        make_proposal("HOLD"),
        make_features(),
    )

    assert result.readiness is FeatureReadiness.UNDEFINED
    assert result.trend_proposal is None
    assert result.trap_proposal is None
    assert result.risk_proposal is None
