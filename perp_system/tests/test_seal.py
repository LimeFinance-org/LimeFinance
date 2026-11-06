import pytest

from perp import config
from perp.data.loader import SealedDataError, check_seal


def test_holdout_is_sealed(monkeypatch):
    monkeypatch.delenv(config.HOLDOUT_UNLOCK_ENV, raising=False)
    check_seal(config.SEALED_FROM_MS)                 # end is exclusive: up to the seal is fine
    with pytest.raises(SealedDataError):
        check_seal(config.SEALED_FROM_MS + 60_000)


def test_unlock_token(monkeypatch):
    monkeypatch.setenv(config.HOLDOUT_UNLOCK_ENV, "1")
    check_seal(config.SEALED_FROM_MS + 60_000)
