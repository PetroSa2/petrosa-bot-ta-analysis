from ta_bot.services.data_manager_identity import data_manager_headers


def test_default_service_name_is_canonical(monkeypatch):
    monkeypatch.delenv("DM_SERVICE_NAME", raising=False)
    monkeypatch.delenv("DM_SERVICE_TOKEN", raising=False)
    assert data_manager_headers()["X-Petrosa-Service"] == "bot-ta-analysis"


def test_explicit_service_name_wins(monkeypatch):
    monkeypatch.setenv("DM_SERVICE_NAME", "custom-name")
    monkeypatch.delenv("DM_SERVICE_TOKEN", raising=False)
    assert data_manager_headers()["X-Petrosa-Service"] == "custom-name"
