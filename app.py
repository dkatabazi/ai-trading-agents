"""Compatibility entry point for running the FastAPI application."""

from decimal import Decimal
import os
from pathlib import Path

from src.market_intelligence.api import app
from src.market_intelligence.agent_adapter import FeatureAgentAdapter
from src.market_intelligence.feature_calculator import FeatureCalculator
from src.market_intelligence.feature_decision import FeatureDecisionCoordinator
from src.market_intelligence.instruments import (
    INSTRUMENTS,
    InstrumentCatalogue,
)
from src.market_intelligence.market_data_service import MarketDataService
from src.market_intelligence.orchestration import MarketIntelligenceOrchestrator
from src.market_intelligence.persistence import SQLiteSimulationHistory
from src.market_intelligence.synthetic_provider import SyntheticMarketDataProvider
from src.market_intelligence.twelve_data_provider import TwelveDataProvider


_SUPPORTED_SIMULATION_SYMBOLS = {"EUR/USD", "XAU/USD"}
_catalogue = InstrumentCatalogue(
    instrument
    for instrument in INSTRUMENTS
    if instrument.symbol in _SUPPORTED_SIMULATION_SYMBOLS
)
_provider_name = os.getenv("MARKET_DATA_PROVIDER", "synthetic").strip().lower()

if _provider_name == "synthetic":
    _provider = SyntheticMarketDataProvider()
elif _provider_name == "twelve_data":
    _provider = TwelveDataProvider()
else:
    raise ValueError(
        "MARKET_DATA_PROVIDER must be 'synthetic' or 'twelve_data'"
    )

app.state.market_data_provider = _provider
_market_data_service = MarketDataService(
    provider=_provider,
    catalogue=_catalogue,
)
_feature_calculator = FeatureCalculator(catalogue=_catalogue)
market_intelligence_orchestrator = MarketIntelligenceOrchestrator(
    market_data_service=_market_data_service,
    feature_calculator=_feature_calculator,
    catalogue=_catalogue,
)
app.state.market_intelligence_orchestrator = market_intelligence_orchestrator
app.state.feature_agent_adapter = FeatureAgentAdapter(
    minimum_adverse_wick_ratio=Decimal("0.5")
)
app.state.feature_decision_coordinator = FeatureDecisionCoordinator()
app.state.simulation_history_store = SQLiteSimulationHistory(
    os.environ.get(
        "MARKET_INTELLIGENCE_SQLITE_PATH",
        str(Path(".local") / "simulation_history.sqlite3"),
    ),
    initialize=False,
)
app.state.history_store_managed = True

__all__ = [
    "app",
    "market_intelligence_orchestrator",
]
