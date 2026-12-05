import pytest


@pytest.fixture(autouse=True)
def _isolate_tests_from_local_dotenv(monkeypatch: pytest.MonkeyPatch):
    """Keep offline unit/API tests deterministic even when a local .env enables live LLM."""
    monkeypatch.setenv("CHA_BAGAN_REASONING_ADAPTER", "rules")
