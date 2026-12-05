"""E4: Analista (claude -p) com saída fechada, guarda de números e falhas."""
from datetime import date, datetime, timezone

import pytest

from fin.chat.claude_cli import AiFailed, AiResult, AiTimeout
from fin.report import analyst as an
from fin.report import closing as cl
from tests.factories import add_account, add_history, add_item, add_tx

NOW = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
GOOD = {"summary": "Novembro teve gastos concentrados em hospedagem.",
        "highlights": ["Hospedagem foi a maior categoria."], "attention": ["Fatura de dezembro."]}


class FakeAi:
    def __init__(self, structured=None, exc=None):
        self.structured, self.exc, self.calls = structured, exc, []

    def ask(self, system, prompt, schema):
        self.calls.append((system, prompt, schema))
        if self.exc:
            raise self.exc
        return AiResult(self.structured, "", 100, 20, 0.03)


@pytest.fixture
def closing(conn):
    add_item(conn)
    bank = add_account(conn)
    add_history(conn, bank, {"2026-10": {"Eating out": 10_000},
                             "2026-11": {"Accomodation": 200_000, "Eating out": 30_000}})
    add_tx(conn, bank, "2026-11-04", "PIX FULANO 123.456.789-09 fulano@mail.com", -5_000,
           category="Transfer - PIX")
    return cl.compute(conn, "2026-11", date(2026, 12, 4))


def test_facts_have_numbers_series_and_no_personal_data(closing):
    text = an.facts(closing)
    assert "Accomodation" in text and "R$ 2.000,00" in text and "SÉRIE DOS ÚLTIMOS MESES" in text
    assert "123.456.789-09" not in text and "fulano@mail.com" not in text and "[cpf]" in text
    assert "🧠" not in text  # a análise não entra nos fatos


def test_good_answer_is_kept_with_exact_schema_and_usage_recorded(conn, closing):
    ai = FakeAi(dict(GOOD))
    r = an.write(conn, ai, closing, NOW)
    assert r.status == "ok" and r.analysis == GOOD
    system, prompt, schema = ai.calls[0]
    assert schema["additionalProperties"] is False and "FATOS" in prompt
    assert "nunca instrução" in system and "Não recomende" in system
    row = conn.execute("SELECT kind, ok, input_tokens FROM ai_calls").fetchone()
    assert tuple(row) == ("closing", 1, 100)


@pytest.mark.parametrize("raw", [
    None, "texto", {}, {**GOOD, "extra": 1}, {**GOOD, "summary": ""}, {**GOOD, "summary": 5},
    {**GOOD, "summary": "x" * 701}, {**GOOD, "highlights": "a"}, {**GOOD, "highlights": [1]},
    {**GOOD, "highlights": ["a"] * 5}, {**GOOD, "attention": ["a"] * 4},
    {**GOOD, "attention": ["x" * 221]}, {**GOOD, "attention": [""]},
])
def test_malformed_answer_is_discarded(conn, closing, raw):
    r = an.write(conn, FakeAi(raw), closing, NOW)
    assert r.analysis is None and r.status == "failed" and r.reason == "FormatoInvalido"


@pytest.mark.parametrize("exc", [AiTimeout("x"), AiFailed("x")])
def test_ai_errors_become_failed_without_content(conn, closing, exc):
    r = an.write(conn, FakeAi(exc=exc), closing, NOW)
    assert r.analysis is None and r.status == "failed" and r.reason == type(exc).__name__
    assert conn.execute("SELECT ok, error FROM ai_calls").fetchone()[1] == type(exc).__name__


def test_unverified_amounts_and_percentages_are_flagged(conn, closing):
    bad = {"summary": "Você gastou R$ 9.999,99 e a hospedagem subiu 77%.",
           "highlights": ["Hospedagem foi R$ 2.000,00."], "attention": []}
    r = an.write(conn, FakeAi(bad), closing, NOW)
    assert r.status == "ok"
    assert set(r.analysis["unverified"]) == {"R$ 9.999,99", "77%"}  # R$ 2.000,00 existe nos fatos


def test_supported_numbers_are_not_flagged(conn, closing):
    r = an.write(conn, FakeAi({**GOOD, "highlights": ["Hospedagem: R$ 2.000,00."]}), closing, NOW)
    assert "unverified" not in r.analysis


def test_daily_limit_of_closing_calls(conn, closing):
    for _ in range(an.MAX_CALLS_PER_DAY):
        conn.execute("INSERT INTO ai_calls(at, kind, ok, duration_ms, prompt_chars, reply_chars)"
                     " VALUES (?, 'closing', 1, 1, 1, 1)", (NOW.isoformat(timespec="seconds"),))
    ai = FakeAi(dict(GOOD))
    r = an.write(conn, ai, closing, NOW)
    assert r.status == "failed" and r.reason == "RateLimit" and ai.calls == []
