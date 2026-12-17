"""Keep API tests isolated from the developer's local history database."""

import atexit
import os
from pathlib import Path
import shutil
import tempfile


_test_database_directory = Path(
    tempfile.mkdtemp(prefix="ai-trading-agents-tests-")
)
os.environ["MARKET_INTELLIGENCE_SQLITE_PATH"] = str(
    _test_database_directory / "simulation_history.sqlite3"
)
os.environ.setdefault("MARKET_INTELLIGENCE_ENVIRONMENT", "test")
atexit.register(
    shutil.rmtree,
    _test_database_directory,
    ignore_errors=True,
)
