import pytest

from fin.normalize import local_date, number_tail, signed_cents, to_cents


def test_to_cents_no_float_error():
    assert to_cents(0.1 + 0.2) == 30 and to_cents("1234.565") == 123457 and to_cents(None) is None


def test_local_date_crosses_month_boundary():
    assert local_date("2026-11-01T01:30:00.000Z") == "2026-10-31"


@pytest.mark.parametrize("iso", [
    "2026-10-15T00:00:00.000Z", "2026-10-15T00:00:00Z", "2026-10-15T00:00:00+00:00",
    "2026-10-15T00:00:00.000+00:00", "2026-10-15T00:00:00",
])
def test_local_date_midnight_is_calendar_date(iso):
    # meia-noite exata = data de calendário (R38): converter fuso a jogaria para o dia anterior
    assert local_date(iso) == "2026-10-15"


def test_local_date_non_midnight_still_converted():
    assert local_date("2026-10-15T02:59:59.000Z") == "2026-10-14"
    assert local_date("2026-10-15T00:00:01.000Z") == "2026-10-14"


def test_signed_cents_uses_type_not_sign():
    assert signed_cents(-50.0, "DEBIT") == -5000 and signed_cents(50.0, "DEBIT") == -5000
    assert signed_cents(-50.0, "CREDIT") == 5000


def test_number_tail():
    assert number_tail("0001/12345-6") == "3456" and number_tail(None) == ""


def test_fold_strips_accents_and_case():
    from fin.normalize import fold
    assert fold("AÇAÍ Bár") == "acai bar" and fold(None) == ""
