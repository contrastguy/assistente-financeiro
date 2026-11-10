import pytest

from fin.fmt import br_date, format_brl


@pytest.mark.parametrize("cents,text", [
    (0, "R$ 0,00"),
    (5, "R$ 0,05"),
    (-5, "-R$ 0,05"),
    (123456, "R$ 1.234,56"),
    (-123456, "-R$ 1.234,56"),
    (123456789, "R$ 1.234.567,89"),
    (100000000, "R$ 1.000.000,00"),
])
def test_format_brl(cents, text):
    assert format_brl(cents) == text


def test_format_brl_none():
    assert format_brl(None) == "-"


def test_br_date():
    assert br_date("2026-11-10") == "10/11/2026"


def test_br_date_none():
    assert br_date(None) == "-"
