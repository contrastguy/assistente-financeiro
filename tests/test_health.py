from datetime import date, timedelta

from conftest import load_fixture
from fin.health import evaluate_health

TODAY = date(2026, 11, 7)


def _item(days=None, **over):
    item = load_fixture("item.json")
    item["consentExpiresAt"] = None if days is None else f"{(TODAY + timedelta(days=days)).isoformat()}T12:00:00.000Z"
    item.update(over)
    return item


def test_health_ok():
    h = evaluate_health(_item(200), TODAY)
    assert h.level == "OK" and "Inter" in h.message


def test_health_warn_30_days():
    h = evaluate_health(_item(30), TODAY)
    assert h.level == "AVISO" and "30 dias" in h.message and "Inter" in h.message


def test_health_expired_code():
    h = evaluate_health(load_fixture("item_expired.json"), TODAY)
    assert h.level == "ERRO" and "docs/dia-1.md#renovacao" in h.message and "Inter" in h.message


def test_health_revoked_code():
    h = evaluate_health(load_fixture("item_revoked.json"), TODAY)
    assert h.level == "ERRO" and "docs/dia-1.md#renovacao" in h.message


def test_health_login_error():
    h = evaluate_health(_item(200, status="LOGIN_ERROR"), TODAY)
    assert h.level == "ERRO" and "docs/dia-1.md#renovacao" not in h.message


def test_health_any_error_code():
    h = evaluate_health(_item(200, error={"code": "SITE_NOT_AVAILABLE", "message": "x"}), TODAY)
    assert h.level == "ERRO"


def test_health_consent_past():
    h = evaluate_health(_item(-1), TODAY)
    assert h.level == "ERRO" and "docs/dia-1.md#renovacao" in h.message


def test_health_consent_unknown_is_aviso():
    h = evaluate_health(_item(None), TODAY)
    assert h.level == "AVISO" and "data de validade do consentimento desconhecida" in h.message
    assert "Inter" in h.message


def _updated(days_ago):
    return f"{(TODAY - timedelta(days=days_ago)).isoformat()}T12:00:00.000Z"


def test_health_stale_last_update_is_aviso():
    h = evaluate_health(_item(200, lastUpdatedAt=_updated(4)), TODAY)
    assert h.level == "AVISO" and "há 4 dias" in h.message


def test_health_last_update_3_days_is_ok():
    assert evaluate_health(_item(200, lastUpdatedAt=_updated(3)), TODAY).level == "OK"
    assert evaluate_health(_item(200, lastUpdatedAt=None), TODAY).level == "OK"


def test_health_avisos_combined_and_erro_wins():
    h = evaluate_health(_item(10, lastUpdatedAt=_updated(9)), TODAY)
    assert h.level == "AVISO" and "10 dias" in h.message and "há 9 dias" in h.message
    assert "docs/dia-1.md#renovacao" in h.message
    h = evaluate_health(_item(None, lastUpdatedAt=_updated(9), status="OUTDATED"), TODAY)
    assert h.level == "ERRO"


def test_health_outdated_and_waiting():
    assert evaluate_health(_item(200, status="OUTDATED"), TODAY).level == "ERRO"
    assert evaluate_health(_item(200, status="WAITING_USER_INPUT"), TODAY).level == "ERRO"


def test_health_boundaries():
    assert evaluate_health(_item(31), TODAY).level == "OK"
    h = evaluate_health(_item(0), TODAY)
    assert h.level == "AVISO" and "0 dias" in h.message
    assert "1 dia." in evaluate_health(_item(1), TODAY).message


def test_health_multi_rule_message():
    h = evaluate_health(_item(-1, status="LOGIN_ERROR", error={"code": "SITE_NOT_AVAILABLE"}), TODAY)
    assert h.level == "ERRO"
    assert "SITE_NOT_AVAILABLE" in h.message and "LOGIN_ERROR" in h.message and "vencido" in h.message


def test_health_expired_by_date_only_has_hint():
    h = evaluate_health(_item(-5, error=None), TODAY)
    assert h.level == "ERRO" and "docs/dia-1.md#renovacao" in h.message
