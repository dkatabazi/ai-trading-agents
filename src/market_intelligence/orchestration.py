"""Orchestration for read-only market-feature requests."""

from dataclasses import dataclass
from datetime import datetime

from src.market_intelligence.feature_calculator import (
    FeatureCalculator,
    FeatureSet,
)
from src.market_intelligence.instruments import InstrumentCatalogue
from src.market_intelligence.market_data_service import (
    MarketDataResult,
    MarketDataService,
)
from src.market_intelligence.providers import Timeframe


@dataclass(frozen=True)
class MarketFeatureRequest:
    """Request historical market features for one instrument and timeframe."""

    symbol: str
    timeframe: Timeframe | str
    start: datetime
    end: datetime
    limit: int | None = None


class MarketIntelligenceOrchestrator:
    """Coordinate catalogue validation, candle retrieval, and feature calculation.

    The injected market-data service and calculator should be configured with
    the same catalogue supplied here.
    """

    def __init__(
        self,
        market_data_service: MarketDataService,
        feature_calculator: FeatureCalculator,
        catalogue: InstrumentCatalogue,
    ) -> None:
        if market_data_service.catalogue is not catalogue:
            raise ValueError(
                "market_data_service must use the orchestrator catalogue instance"
            )
        if feature_calculator.catalogue is not catalogue:
            raise ValueError(
                "feature_calculator must use the orchestrator catalogue instance"
            )

        self._market_data_service = market_data_service
        self._feature_calculator = feature_calculator
        self._catalogue = catalogue

    @property
    def catalogue(self) -> InstrumentCatalogue:
        """Return the catalogue used to validate orchestration requests."""
        return self._catalogue

    def get_market_data(self, request: MarketFeatureRequest) -> MarketDataResult:
        """Return validated historical candles without calculating features."""
        instrument = self._catalogue.get_by_symbol(request.symbol)
        if not instrument.enabled:
            raise ValueError(f"instrument is disabled: {instrument.symbol}")

        return self._market_data_service.get_historical_candles(
            instrument=instrument,
            timeframe=request.timeframe,
            start=request.start,
            end=request.end,
            limit=request.limit,
        )

    def get_features(self, request: MarketFeatureRequest) -> FeatureSet:
        """Return calculated features while preserving retrieval metadata."""
        _, features = self.get_market_data_and_features(request)
        return features

    def get_market_data_and_features(
        self, request: MarketFeatureRequest
    ) -> tuple[MarketDataResult, FeatureSet]:
        """Fetch once and return the exact validated candles used for features."""
        instrument = self._catalogue.get_by_symbol(request.symbol)
        if not instrument.enabled:
            raise ValueError(f"instrument is disabled: {instrument.symbol}")

        market_data = self._market_data_service.get_historical_candles(
            instrument=instrument,
            timeframe=request.timeframe,
            start=request.start,
            end=request.end,
            limit=request.limit,
        )
        features = self._feature_calculator.calculate(
            market_data,
            instrument=instrument,
            timeframe=request.timeframe,
        )
        return market_data, features

    def calculate_features_from_data(
        self, market_data: MarketDataResult, *, symbol: str,
        timeframe: Timeframe | str,
    ) -> FeatureSet:
        """Calculate from an already retrieved snapshot without another fetch."""
        instrument = self._catalogue.get_by_symbol(symbol)
        if not instrument.enabled:
            raise ValueError(f"instrument is disabled: {instrument.symbol}")
        return self._feature_calculator.calculate(
            market_data, instrument=instrument, timeframe=Timeframe(timeframe)
        )
