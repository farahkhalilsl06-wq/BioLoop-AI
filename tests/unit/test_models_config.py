from datetime import date, time

import pytest
from pydantic import ValidationError

from bioloop.config import Settings, load_settings
from bioloop.models import CollectionRequest, Goal, WasteType


def _req(**kw):
    base = dict(id="X", source_id="S1", service_date=date(2026, 12, 10), waste_type="vegetable",
                weight_kg=10, window_start=time(8), window_end=time(9), service_min=5)
    return CollectionRequest(**{**base, **kw})


def test_request_accepts_missing_fields_as_none():
    r = _req(weight_kg=None, sorted=None)
    assert r.weight_kg is None and r.sorted is None and r.waste_type is WasteType.vegetable


# Nonpositive weight and inverted windows are kept and reported by validation.validate_requests.
@pytest.mark.parametrize("bad", [dict(waste_type="plastic"), dict(weight_kg="heavy"), dict(extra_field=1)])
def test_request_rejects_malformed(bad):
    with pytest.raises(ValidationError):
        _req(**bad)


def test_goal_target_must_be_positive():
    assert Goal(service_date=date(2026, 12, 10), target_kg=800).target_kg == 800
    with pytest.raises(ValidationError):
        Goal(service_date=date(2026, 12, 10), target_kg=0)


def test_settings_repr_masks_secrets():
    s = Settings(database_url="postgresql://u:SECRETPW@h/db", openai_api_key="sk-SECRET", smtp_password="pw-SECRET")
    assert "SECRET" not in repr(s) and "***" in repr(s)


def test_settings_require_names_missing_without_values(monkeypatch):
    for k in ("DATABASE_URL", "OPENAI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    s = load_settings(env_file=None)
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        s.require("database_url")
