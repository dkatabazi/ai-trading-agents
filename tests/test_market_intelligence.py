from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import Mock

import pytest

from src.market_intelligence.feature_calculator import (
    FeatureCalculator,
    FeatureStatus,
)
from src.market_intelligence.instruments import (
    INSTRUMENTS,
    Instrument,
    InstrumentCatalogue,
    InstrumentCategory,
)
from src.market_intelligence.market_data_service import (
    InvalidMarketDataError,
    MarketDataService,
    RetrievalStatus,
)
from src.market_intelligence.orchestration import (
    MarketFeatureRequest,
    MarketIntelligenceOrchestrator,
)
from src.market_intelligence.providers import (
    DataStatus,
    MarketCandle,
    MarketDataProvider,
    Timeframe,
)


UTC = timezone.utc
NOW = datetime(2026, 12, 2, 8, 0, tzinfo=UTC)
INSTRUMENT = INSTRUMENTS[0]
TIMEFRAME = Timeframe.MINUTE_5


def candle(
    timestamp: datetime,
    *,
    open_price: Decimal = Decimal("1.1"),
    high: Decimal = Decimal("1.2"),
    low: Decimal = Decimal("1.0"),
    close: Decimal = Decimal("1.15"),
    data_status: DataStatus = DataStatus.HISTORICAL,
    symbol: str = INSTRUMENT.symbol,
) -> MarketCandle:
    return MarketCandle(
        symbol=symbol,
        timeframe=TIMEFRAME,
        timestamp=timestamp,
        open=open_price,
        high=high,
        low=low,
        close=close,
        volume=Decimal("100"),
        source="mock-provider",
        data_status=data_status,
    )


def make_provider(response):
    provider = Mock(spec=MarketDataProvider)
    provider.provider_code = "mock-provider"
    provider.provides_continuous_data = False
    provider.supported_timeframes = tuple(Timeframe)
    provider.get_historical_candles.return_value = response
    return provider


class RecordingFeatureCalculator:
    def __init__(self, catalogue):
        self.catalogue = catalogue
        self.market_data = None
        self._calculator = FeatureCalculator(catalogue=catalogue)

    def calculate(self, market_data, *, instrument, timeframe):
        self.market_data = market_data
        return self._calculator.calculate(
            market_data,
            instrument=instrument,
            timeframe=timeframe,
        )


def make_orchestrator(
    response,
    *,
    catalogue: InstrumentCatalogue | None = None,
    provider_error: Exception | None = None,
    feature_calculator: FeatureCalculator | None = None,
):
    catalogue = catalogue or InstrumentCatalogue(INSTRUMENTS)
    provider = make_provider(response)
    if provider_error is not None:
        provider.get_historical_candles.side_effect = provider_error

    service = MarketDataService(
        provider=provider,
        catalogue=catalogue,
        stale_after=timedelta(minutes=5),
        clock=lambda: NOW,
    )
    calculator = feature_calculator or FeatureCalculator(catalogue=catalogue)
    orchestrator = MarketIntelligenceOrchestrator(
        market_data_service=service,
        feature_calculator=calculator,
        catalogue=catalogue,
    )
    return orchestrator, provider


def test_get_features_preserves_metadata_and_historical_candle_values():
    first_timestamp = NOW - timedelta(days=180)
    candles = tuple(
        candle(
            first_timestamp + timedelta(minutes=5 * index),
            open_price=Decimal(str(1 + index)),
            high=Decimal(str(2 + index)),
            low=Decimal(str(index)),
            close=Decimal(str("1.5" if index == 0 else index + 1)),
        )
        for index in range(15)
    )
    original_values = tuple(
        (
            item.timestamp,
            item.open,
            item.high,
            item.low,
            item.close,
            item.volume,
            item.data_status,
        )
        for item in candles
    )
    catalogue = InstrumentCatalogue(INSTRUMENTS)
    calculator_spy = RecordingFeatureCalculator(catalogue)
    orchestrator, provider = make_orchestrator(
        candles,
        catalogue=catalogue,
        feature_calculator=calculator_spy,
    )
    request = MarketFeatureRequest(
        symbol="eur/usd",
        timeframe=TIMEFRAME,
        start=first_timestamp,
        end=candles[-1].timestamp,
        limit=15,
    )

    result = orchestrator.get_features(request)

    assert result.symbol == INSTRUMENT.symbol
    assert result.timeframe is TIMEFRAME
    assert result.quality.retrieval_status is RetrievalStatus.SUCCESS
    assert result.quality.source == "mock-provider"
    assert result.quality.candle_count == len(candles)
    assert result.quality.data_statuses == (DataStatus.HISTORICAL,) * 15
    assert result.as_of == candles[-1].timestamp
    assert result.retrieved_at == NOW
    assert result.rsi.status is FeatureStatus.AVAILABLE
    calculated_market_data = calculator_spy.market_data
    assert calculated_market_data.candles == candles
    assert tuple(
        (
            item.timestamp,
            item.open,
            item.high,
            item.low,
            item.close,
            item.volume,
            item.data_status,
        )
        for item in calculated_market_data.candles
    ) == original_values
    assert tuple(
        (
            item.timestamp,
            item.open,
            item.high,
            item.low,
            item.close,
            item.volume,
            item.data_status,
        )
        for item in candles
    ) == original_values
    provider.get_historical_candles.assert_called_once_with(
        symbol=INSTRUMENT.symbol,
        timeframe=TIMEFRAME,
        start=first_timestamp,
        end=candles[-1].timestamp,
        limit=15,
    )


def test_get_features_preserves_stale_and_empty_statuses():
    old_live_candle = candle(
        NOW - timedelta(minutes=6),
        data_status=DataStatus.LIVE,
    )
    stale_orchestrator, _ = make_orchestrator([old_live_candle])
    stale_result = stale_orchestrator.get_features(
        MarketFeatureRequest(
            symbol=INSTRUMENT.symbol,
            timeframe=TIMEFRAME,
            start=NOW - timedelta(hours=1),
            end=NOW,
        )
    )

    empty_orchestrator, _ = make_orchestrator([])
    empty_result = empty_orchestrator.get_features(
        MarketFeatureRequest(
            symbol=INSTRUMENT.symbol,
            timeframe=TIMEFRAME,
            start=NOW - timedelta(hours=1),
            end=NOW,
        )
    )

    assert stale_result.quality.retrieval_status is RetrievalStatus.STALE
    assert stale_result.quality.source == "mock-provider"
    assert stale_result.quality.candle_count == 1
    assert stale_result.quality.data_statuses == (DataStatus.LIVE,)
    assert stale_result.as_of == old_live_candle.timestamp
    assert stale_result.retrieved_at == NOW
    assert stale_result.rsi.status is FeatureStatus.STALE

    assert empty_result.quality.retrieval_status is RetrievalStatus.EMPTY
    assert empty_result.quality.source == "mock-provider"
    assert empty_result.quality.candle_count == 0
    assert empty_result.quality.data_statuses == ()
    assert empty_result.as_of is None
    assert empty_result.retrieved_at == NOW


def test_get_features_rejects_unknown_instrument_before_provider_call():
    orchestrator, provider = make_orchestrator([])

    with pytest.raises(KeyError, match="unknown instrument"):
        orchestrator.get_features(
            MarketFeatureRequest(
                symbol="BTC/USD",
                timeframe=TIMEFRAME,
                start=NOW - timedelta(hours=1),
                end=NOW,
            )
        )

    provider.get_historical_candles.assert_not_called()


def test_get_features_rejects_disabled_instrument_before_provider_call():
    disabled = Instrument(
        symbol="EUR/USD",
        display_name="Euro / US Dollar",
        category=InstrumentCategory.FOREX,
        base_currency="EUR",
        quote_currency="USD",
        enabled=False,
    )
    catalogue = InstrumentCatalogue([disabled])
    orchestrator, provider = make_orchestrator(
        [],
        catalogue=catalogue,
    )

    with pytest.raises(ValueError, match="instrument is disabled"):
        orchestrator.get_features(
            MarketFeatureRequest(
                symbol=disabled.symbol,
                timeframe=TIMEFRAME,
                start=NOW - timedelta(hours=1),
                end=NOW,
            )
        )

    provider.get_historical_candles.assert_not_called()


@pytest.mark.parametrize(
    ("service_uses_other_catalogue", "calculator_uses_other_catalogue"),
    [
        (True, False),
        (False, True),
        (True, True),
    ],
)
def test_orchestrator_rejects_mismatched_catalogue_dependencies(
    service_uses_other_catalogue,
    calculator_uses_other_catalogue,
):
    orchestrator_catalogue = InstrumentCatalogue(INSTRUMENTS)
    other_catalogue = InstrumentCatalogue(INSTRUMENTS)
    provider = make_provider([])
    service = MarketDataService(
        provider=provider,
        catalogue=(
            other_catalogue
            if service_uses_other_catalogue
            else orchestrator_catalogue
        ),
        clock=lambda: NOW,
    )
    calculator = FeatureCalculator(
        catalogue=(
            other_catalogue
            if calculator_uses_other_catalogue
            else orchestrator_catalogue
        )
    )

    with pytest.raises(ValueError, match="orchestrator catalogue instance"):
        MarketIntelligenceOrchestrator(
            market_data_service=service,
            feature_calculator=calculator,
            catalogue=orchestrator_catalogue,
        )

    provider.get_historical_candles.assert_not_called()


@pytest.mark.parametrize(
    "defaulted_dependency",
    ["market_data_service", "feature_calculator"],
)
def test_orchestrator_rejects_default_catalogue_with_injected_catalogue(
    defaulted_dependency,
):
    catalogue = InstrumentCatalogue(INSTRUMENTS)
    provider = make_provider([])
    service = MarketDataService(
        provider=provider,
        catalogue=(
            None
            if defaulted_dependency == "market_data_service"
            else catalogue
        ),
        clock=lambda: NOW,
    )
    calculator = FeatureCalculator(
        catalogue=(
            None
            if defaulted_dependency == "feature_calculator"
            else catalogue
        )
    )

    with pytest.raises(ValueError, match="orchestrator catalogue instance"):
        MarketIntelligenceOrchestrator(
            market_data_service=service,
            feature_calculator=calculator,
            catalogue=catalogue,
        )

    provider.get_historical_candles.assert_not_called()


def test_get_features_propagates_provider_errors():
    provider_error = RuntimeError("provider unavailable")
    orchestrator, provider = make_orchestrator(
        [],
        provider_error=provider_error,
    )

    with pytest.raises(RuntimeError, match="provider unavailable") as error:
        orchestrator.get_features(
            MarketFeatureRequest(
                symbol=INSTRUMENT.symbol,
                timeframe=TIMEFRAME,
                start=NOW - timedelta(hours=1),
                end=NOW,
            )
        )

    assert error.value is provider_error
    provider.get_historical_candles.assert_called_once()


def test_get_features_propagates_invalid_provider_data_errors():
    orchestrator, provider = make_orchestrator([object()])

    with pytest.raises(InvalidMarketDataError):
        orchestrator.get_features(
            MarketFeatureRequest(
                symbol=INSTRUMENT.symbol,
                timeframe=TIMEFRAME,
                start=NOW - timedelta(hours=1),
                end=NOW,
            )
        )

    provider.get_historical_candles.assert_called_once()
