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


_catalogue = InstrumentCatalogue(INSTRUMENTS)
_app_environment = os.getenv(
    "APP_ENV",
    os.getenv("MARKET_INTELLIGENCE_ENVIRONMENT", ""),
).strip().lower()
_default_provider = "synthetic" if _app_environment == "test" else "twelve_data"
_provider_name = os.getenv("MARKET_DATA_PROVIDER", _default_provider).strip().lower()

if _provider_name == "synthetic" and _app_environment in {"development", "test"}:
    _provider = SyntheticMarketDataProvider()
elif _provider_name == "twelve_data":
    _provider = TwelveDataProvider()
else:
    raise ValueError(
        "Twelve Data is the production provider. Synthetic data is allowed only with APP_ENV=development or test."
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
