# Fase 2 · E1 — Bot Telegram + Vigia — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Bot do Telegram (só para o chat do Matheus) com comandos `/saldo /gastos /faturas /status /ajuda` e o Vigia: regras diárias sem IA que avisam na hora, no resumo das 20h ou ficam quietas, com botão "Normal, não avisar mais".

**Architecture:** Dois processos sobre o mesmo SQLite. `fin vigia` (roda logo depois de `fin sync`, na tarefa agendada) aplica as regras, grava alertas deduplicados por chave e enfileira mensagens numa outbox. `fin bot` (processo sempre no ar, tarefa no logon com reinício) faz long polling no Telegram, responde comandos e botões, e esvazia a outbox respeitando silêncio noturno e o resumo das 20h. O Vigia nunca fala com o Telegram; o bot nunca roda regras.

**Tech Stack:** Python 3.12, uv, httpx (cliente Telegram próprio — sem biblioteca de bot), typer, SQLite (STRICT), pytest + respx.

**Spec:** `docs/superpowers/specs/2026-11-10-fase-2-agentes-telegram-design.md` (§6.1 E1, §6.2, §6.4, §7). Base: `docs/superpowers/specs/2026-11-07-assistente-financeiro-design.md`.

## Global Constraints

- Rodar tudo como `uv run python -m fin ...` e `uv run python -m pytest -q -W error` (App Control bloqueia `fin.exe`/`pytest.exe`). uv fora do PATH: `%LOCALAPPDATA%\Microsoft\WinGet\Packages\astral-sh.uv_*\uv.exe`.
- Dinheiro sempre em centavos `int`; texto via `format_brl` (`R$ 1.234,56`).
- Fuso: `America/Sao_Paulo` para tudo que é horário de usuário; instantes gravados em UTC ISO (`timespec="seconds"`).
- Bot responde **só** ao `TELEGRAM_CHAT_ID`; qualquer outro chat é ignorado em silêncio.
- Long polling (`getUpdates`), **nunca** webhook.
- Segredos (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`) só no `.env`; o token nunca aparece em mensagem de erro, log ou repr.
- Mensagens em texto puro (sem `parse_mode`): descrições de transação são texto não confiável. Nunca CPF nem número completo de conta/cartão (só nome e final).
- Funções de domínio não fazem commit; quem commita é o comando CLI / iteração do bot (padrão da fase 1).
- Commits: mensagem curta de uma linha, identidade `contrastguy <kgmatheus11@gmail.com>`, **sem** trailers Co-Authored-By/Claude-Session.
- Padrões do Vigia (spec §6.4): fora do padrão = por transação, > 3× mediana da categoria em 6 meses **e** > R$300 → resumo; > R$1.000 → imediato. Duplicada: mesmo valor, mesma conta, descrição igual por `fold`, ≤3 dias, não parcela. Fatura: vence em ≤3 dias, 1x por fatura. Assinatura: mesmo estabelecimento, ±10%, 2 meses seguidos, 1ª vez. Conexão: ERRO imediato inclusive à noite; AVISO de consentimento ≤30 dias no máximo 1x/semana. Resumo diário 20h só se houver algo. Silêncio 22h–7h (exceto conexão). Primeira execução: histórico vira base silenciosa + uma mensagem de inventário de recorrências ordenada pelo custo anual.

## Review Focus

1. **Texto maior que o limite do Telegram (4096)** — inventário/resumo com muitos itens: deve ser quebrado em várias mensagens, nunca rejeitado pela API. Teste na Task 6.
2. **PC desligado ou Telegram fora às 20h** — o resumo sai na próxima janela fora do silêncio, uma vez só; nada se perde. Teste na Task 6.
3. **Vigia rodando duas vezes no mesmo dia** (sync no logon + 07:00) — nenhum alerta repetido. Teste na Task 5.
4. **Update ou clique de botão vindo de outro chat** — ignorado, sem resposta, e o offset avança (não fica preso). Teste na Task 7.
5. **Descrição de transação com texto hostil/longo** (`<b>`, `*`, quebras de linha, 300 caracteres) — chega como texto puro, cortada em 80 caracteres. Teste na Task 4.

---

## File Structure

| Arquivo | Responsabilidade |
|---|---|
| `src/fin/fmt.py` (novo) | `format_brl`, `br_date` compartilhados (CLI e bot) |
| `src/fin/schema.sql` | + tabelas `app_state`, `alerts`, `alert_suppressions`, `outbox` |
| `src/fin/config.py` | + `TelegramSettings`, `load_telegram_settings` |
| `src/fin/telegram/client.py` (novo) | Cliente HTTP do Bot API (`TelegramClient`, `TelegramError`) |
| `src/fin/vigia/config.py` (novo) | `VigiaConfig` com os padrões do spec |
| `src/fin/vigia/merchant.py` (novo) | `merchant_key`, `short_desc` |
| `src/fin/vigia/rules.py` (novo) | Regras → `Candidate` (puras, só leem o banco) |
| `src/fin/vigia/runner.py` (novo) | `run_vigia`: base inicial, dedupe, supressão, enfileiramento, inventário |
| `src/fin/telegram/delivery.py` (novo) | Silêncio, resumo das 20h, envio da outbox, quebra de texto |
| `src/fin/telegram/handlers.py` (novo) | Comandos, botão de supressão, allowlist |
| `src/fin/telegram/bot.py` (novo) | `bot_iteration` e laço `run_bot` |
| `src/fin/cli.py` | + `fin vigia`, `fin bot`, `fin telegram-chat-id`; usa `fin.fmt` |
| `scripts/run-sync.ps1`, `scripts/run-bot.ps1` (novo), `scripts/register-tasks.ps1` | vigia após sync; tarefa `fin-bot` |
| `docs/telegram.md` (novo), `README.md`, `.env.example` | roteiro do BotFather e variáveis |
| `tests/factories.py` (novo) | inserção de items/contas/transações/faturas para testes |

---

### Task 1: Base — fmt, schema novo, configuração do Telegram

**Files:**
- Create: `src/fin/fmt.py`, `tests/test_fmt.py`, `tests/factories.py`
- Modify: `src/fin/cli.py` (importar `format_brl`/`br_date` de `fin.fmt`; manter `from fin.fmt import format_brl` exposto em `fin.cli` para os testes existentes), `src/fin/schema.sql`, `src/fin/config.py`, `.env.example`
- Test: `tests/test_db.py`, `tests/test_config.py`

**Interfaces:**
- Produces:
  - `fin.fmt.format_brl(cents: int | None) -> str` (movida de `cli.py`, mesmo comportamento) e `fin.fmt.br_date(iso: str | None) -> str` (`"2026-11-10"` → `"10/11/2026"`, `None` → `"-"`).
  - Tabelas (STRICT, `CREATE TABLE IF NOT EXISTS` em `schema.sql`, `outbox` antes de `alerts`; bancos existentes ganham as tabelas no `migrate`):
    - `app_state(key TEXT PRIMARY KEY, value TEXT NOT NULL)` — chaves usadas: `vigia_baseline_at`, `telegram_offset`.
    - `alerts(id INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE, rule TEXT NOT NULL, target TEXT NOT NULL, urgency TEXT NOT NULL CHECK (urgency IN ('urgent','immediate','digest')), text TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('baseline','suppressed','queued','pending_digest','digested')), silenceable INT NOT NULL, created_at TEXT NOT NULL, outbox_id INT REFERENCES outbox(id))`
    - `alert_suppressions(rule TEXT NOT NULL, target TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY (rule, target))`
    - `outbox(id INTEGER PRIMARY KEY, text TEXT NOT NULL, buttons_json TEXT, not_before TEXT NOT NULL, created_at TEXT NOT NULL, sent_at TEXT, attempts INT NOT NULL DEFAULT 0, last_error TEXT, telegram_message_id INT)`
  - `fin.config.TelegramSettings(token: str, chat_id: int, db_path: Path)` (frozen; `__repr__` mostra `token='***'`) e `load_telegram_settings(env: Mapping[str, str] | None = None) -> TelegramSettings` — exige `TELEGRAM_BOT_TOKEN` e `TELEGRAM_CHAT_ID` (inteiro, pode ser negativo); ausente → `ConfigError("Variável de ambiente ausente: <NOME>")`; chat id não inteiro → `ConfigError("TELEGRAM_CHAT_ID inválido")`. **Não** exige as variáveis da Pluggy.
  - `tests/factories.py`: `add_item(conn, item_id="it1", level="OK", message="ok", active=1) -> str`, `add_account(conn, name="Conta", type="BANK", subtype="CHECKING_ACCOUNT", tail="1234", item_id="it1") -> int`, `add_tx(conn, account_id, date, desc, cents, category=None, status="POSTED", total_installments=None) -> int`, `add_bill(conn, account_id, due_date, total_cents, bill_id=None) -> str`. Sem commit.

- [ ] **Step 1: Testes que falham**
  - `test_fmt.py`: os casos de `format_brl` que hoje estão em `test_cli.py` (0 → `"R$ 0,00"`, 123456 → `"R$ 1.234,56"`, -5 → `"-R$ 0,05"`, None → `"-"`) importando de `fin.fmt`; `br_date("2026-11-10") == "10/11/2026"`, `br_date(None) == "-"`.
  - `test_db.py::test_migrate_creates_e1_tables`: após `migrate`, as 4 tabelas existem; `migrate` duas vezes não falha; inserir dois `alerts` com a mesma `key` → `sqlite3.IntegrityError`.
  - `test_config.py`: `load_telegram_settings({"TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "-100"})` → `chat_id == -100`; sem token → `ConfigError` com `"TELEGRAM_BOT_TOKEN"`; `TELEGRAM_CHAT_ID="abc"` → `ConfigError`; `"123:abc" not in repr(settings)`.
- [ ] **Step 2:** `uv run python -m pytest tests/test_fmt.py tests/test_db.py tests/test_config.py -q` → FAIL (módulo/tabelas inexistentes).
- [ ] **Step 3:** Implementar `fmt.py`, tabelas, `TelegramSettings`, `factories.py`; `cli.py` passa a importar de `fin.fmt`. `.env.example` ganha `TELEGRAM_BOT_TOKEN=` e `TELEGRAM_CHAT_ID=`.
- [ ] **Step 4:** `uv run python -m pytest -q -W error` → tudo verde (217 antigos + novos).
- [ ] **Step 5:** `git commit -m "feat: base da E1 (fmt, tabelas do vigia/outbox, config do Telegram)"`

---

### Task 2: Cliente do Telegram

**Files:**
- Create: `src/fin/telegram/__init__.py`, `src/fin/telegram/client.py`, `tests/test_telegram_client.py`

**Interfaces:**
- Produces:
  - `class TelegramError(Exception)`: atributos `method: str`, `status: int | None`, `description: str | None`, `retry_after: int | None`; `str()` = `"Telegram <method>: status=<s> <description>"` — **nunca** a URL nem o token.
  - `class TelegramClient(token: str, *, http: httpx.Client | None = None)`, base `https://api.telegram.org/bot{token}/`. `__repr__` sem token.
    - `get_updates(offset: int | None, timeout: int = 25) -> list[dict]` — POST `getUpdates` com `allowed_updates=["message","callback_query"]`; timeout HTTP = `timeout + 10`.
    - `send_message(chat_id: int, text: str, buttons: list[list[tuple[str, str]]] | None = None) -> int` — retorna `message_id`; `buttons` vira `reply_markup.inline_keyboard` (`text`, `callback_data`); sem `parse_mode`; `link_preview_options={"is_disabled": True}`.
    - `answer_callback(callback_id: str, text: str) -> None`
  - Resposta `{"ok": false, ...}` ou HTTP ≥400 → `TelegramError` (com `retry_after` de `parameters.retry_after` no 429). Erro de rede (`httpx.HTTPError`) → `TelegramError(method, None, "sem resposta")`.

- [ ] **Step 1: Testes (respx, `base_url="https://api.telegram.org"`)**
  - `test_send_message_plain_text_with_buttons`: rota `POST /botTOKEN123:abc/sendMessage` responde `{"ok": true, "result": {"message_id": 42}}`; `send_message(7, "<b>x</b>", [[("Normal, não avisar mais", "sup:5")]]) == 42`; o JSON enviado tem `"text": "<b>x</b>"`, não tem `parse_mode`, e `reply_markup == {"inline_keyboard": [[{"text": "Normal, não avisar mais", "callback_data": "sup:5"}]]}`.
  - `test_get_updates_passes_offset_and_allowed_updates`: corpo enviado tem `offset == 10`, `timeout == 25`, `allowed_updates == ["message", "callback_query"]`; retorna a lista de `result`.
  - `test_error_never_contains_token`: 401 `{"ok": false, "description": "Unauthorized"}` → `TelegramError`; `"TOKEN123:abc" not in str(err)` e `"Unauthorized" in str(err)`; mesmo para erro de rede (`side_effect=httpx.ConnectError`).
  - `test_429_exposes_retry_after`: 429 com `{"ok": false, "parameters": {"retry_after": 7}}` → `err.retry_after == 7`.
- [ ] **Step 2:** rodar → FAIL.
- [ ] **Step 3:** Implementar.
- [ ] **Step 4:** `uv run python -m pytest tests/test_telegram_client.py -q -W error` → PASS.
- [ ] **Step 5:** `git commit -m "feat: cliente HTTP do Telegram (long polling, sem webhook)"`

---

### Task 3: Regras do Vigia — conexão, fatura, duplicada, fora do padrão

**Files:**
- Create: `src/fin/vigia/__init__.py`, `src/fin/vigia/config.py`, `src/fin/vigia/merchant.py`, `src/fin/vigia/rules.py`, `tests/test_vigia_rules.py`

**Interfaces:**
- Consumes: `tests/factories.py` (Task 1); `fin.queries.EXCLUDED_FROM_SPENDING`, `fin.queries.renewal_warnings`, view `v_transactions` (categoria efetiva com regras do usuário).
- Produces:
  - `VigiaConfig` (frozen dataclass, defaults): `outlier_factor=3.0`, `outlier_min_cents=30_000`, `outlier_urgent_cents=100_000`, `outlier_lookback_days=180`, `outlier_min_samples=5`, `dup_window_days=3`, `bill_days=3`, `sub_tolerance=0.10`, `recent_days=40`, `digest_hour=20`, `quiet_start=22`, `quiet_end=7`.
  - `@dataclass(frozen=True) Candidate(key: str, rule: str, target: str, urgency: Literal["urgent","immediate","digest"], text: str, silenceable: bool = True)`
  - `merchant.short_desc(desc: str) -> str` — colapsa espaços/quebras de linha, corta em 80 caracteres (com `…`).
  - `merchant.merchant_key(desc: str) -> str` — `fold`, corta a partir de `" - docto"`, remove tokens que contêm dígito, troca não-alfanumérico por espaço, colapsa espaços. Ex.: `"WIX.COM 1266763209     SANTDOPARNAIB BRA"` → `"wix com santdoparnaib bra"`; `"PIX ENVIADO - DES  Bruno Roriz Spinelli  28/09 - DOCTO: 2315542"` → `"pix enviado des bruno roriz spinelli"`.
  - `rules.item_accounts_label(conn, item_id: str) -> str` — nomes distintos das contas do item, em ordem de id, unidos por `" / "` (ex.: `"Banco Bradesco / VISA SIGNATURE"`); sem contas → `connector_name`. Usada aqui e pelo `/status` da Task 7.
  - Em `rules.py`, cada regra `(conn, today: date, cfg: VigiaConfig, since: date | None) -> list[Candidate]`; `since=None` = histórico inteiro (base inicial), senão só transações com `date >= since`:
    - `rule_connection` — items ativos: `health_level == "ERRO"` → key `conn:{item_id}:{today}` (repete 1x/dia enquanto quebrado), urgency `urgent`, `silenceable=False`; `AVISO` → key `connwarn:{item_id}:{ano-semana ISO}`, `immediate`, `silenceable=False`. `renewal_warnings` → key `renew:{account_id}:{ano-semana}`, `immediate`, `silenceable=False`. Texto usa os nomes das contas do item (ex.: `"Banco Bradesco / VISA SIGNATURE"`), não `"MeuPluggy"`.
    - `rule_bill_due` — faturas de conta visível com `0 <= (due - today).days <= cfg.bill_days` e `total_cents > 0` → key `bill:{pluggy_bill_id}`, `immediate`, target `account:{account_id}`.
    - `rule_duplicate` — pares em `v_transactions`, ambos `POSTED`, mesma conta, mesmo `amount_cents < 0`, `fold(description)` igual, `abs(dias) <= cfg.dup_window_days`, `total_installments` NULL ou ≤1, categoria efetiva fora de `EXCLUDED_FROM_SPENDING`; key `dup:{id_menor}:{id_maior}`, `immediate`, target `merchant:{merchant_key}`.
    - `rule_outlier` — saída (`amount_cents < 0`) com categoria efetiva fora de `EXCLUDED_FROM_SPENDING`; amostra = saídas da mesma categoria nos `outlier_lookback_days` **anteriores** à data da transação; precisa de `>= outlier_min_samples`; dispara se `abs > factor × mediana` e `abs > outlier_min_cents`; urgency `immediate` se `abs > outlier_urgent_cents`, senão `digest`; key `out:{tx_id}`; target `category:{categoria}`.

- [ ] **Step 1: Testes**
  - `merchant_key` com os dois exemplos acima e `"EBN SPOTIFY            CURITIBA      BRA"` → `"ebn spotify curitiba bra"`.
  - `test_connection_error_is_urgent_not_silenceable`: item `ERRO` → 1 candidato, `urgency == "urgent"`, `silenceable is False`, key termina com a data; item `OK` → nenhum; item inativo com `ERRO` → nenhum.
  - `test_bill_due_window`: faturas vencendo hoje, em 3 e em 4 dias → só as duas primeiras; `total_cents=0` → nenhuma.
  - `test_duplicate_pair`: duas saídas `-5590` "NETFLIX" na mesma conta nos dias 1 e 3 → 1 candidato `dup:{a}:{b}`; dias 1 e 5 → nenhum; uma `PENDING` → nenhum; `total_installments=10` → nenhum; categoria `"Credit card payment"` → nenhum.
  - `test_outlier_thresholds`: 6 compras `"Shopping"` de `-10000` nos 6 meses anteriores; nova de `-35000` → `digest`; de `-120000` → `immediate`; de `-25000` (abaixo de R$300) → nada; com só 4 amostras → nada; amostra posterior à transação não conta.
  - `test_since_limits_scan`: transação de 50 dias atrás não gera candidato com `since=today-40d`, mas gera com `since=None`.
- [ ] **Step 2:** rodar → FAIL.
- [ ] **Step 3:** Implementar.
- [ ] **Step 4:** `uv run python -m pytest tests/test_vigia_rules.py -q -W error` → PASS.
- [ ] **Step 5:** `git commit -m "feat: regras do vigia (conexão, fatura, duplicada, fora do padrão)"`

---

### Task 4: Regras do Vigia — assinatura nova, tarifas, estorno + textos

**Files:**
- Modify: `src/fin/vigia/rules.py`
- Test: `tests/test_vigia_rules.py`

**Interfaces:**
- Produces:
  - `recurrences(conn, today: date, cfg: VigiaConfig) -> list[dict]` — por `merchant_key` (saídas fora de `EXCLUDED_FROM_SPENDING`, sem parcela >1): meses-calendário com cobrança; é recorrente se existem dois meses **consecutivos** com cobranças cujo valor difere ≤ `sub_tolerance` (relativo ao maior). Cada item: `{"merchant": str, "label": str (short_desc da cobrança mais recente), "monthly_cents": int (mediana das 3 últimas), "annual_cents": int (soma dos últimos 365 dias), "last_date": str, "first_pair": (mês_a, mês_b)}`. Ordenado por `annual_cents` desc.
  - `rule_new_subscription` — para cada recorrência com `last_date >= since` (ou todas, se `since is None`): key `sub:{merchant}`, `digest`, target `merchant:{merchant}`.
  - `rule_fees` — saídas com categoria efetiva em `{"Bank fees", "Late payment and overdraft costs", "Interests charged", "Tax on financial operations"}` (comparação `fold`) → key `fee:{tx_id}`, `digest`, target `category:{categoria}`.
  - `rule_refund_without_purchase` — entrada (`amount_cents > 0`) em conta `CREDIT`, categoria efetiva fora de `EXCLUDED_FROM_SPENDING ∪ {"Transfer - Internal", "Transfers"}`, sem saída de mesmo valor absoluto e mesmo `merchant_key` na mesma conta nos 90 dias anteriores → key `ref:{tx_id}`, `digest`, target `merchant:{merchant}`.
  - `ALL_RULES: tuple` com as 7 regras na ordem: conexão, fatura, duplicada, fora do padrão, assinatura, tarifas, estorno.
  - Textos (todas as regras usam `short_desc`, `format_brl`, `br_date`; exemplos exatos):
    - conexão: `"⚠️ Conexão com o banco ({contas}): {health_message}"`
    - fatura: `"💳 Fatura {conta} vence {dd/mm/aaaa} ({hoje|amanhã|em N dias}): {valor}"`
    - duplicada: `"🔁 Cobrança repetida? {desc} {valor} em {conta}, dias {dd/mm} e {dd/mm}"`
    - fora do padrão: `"📈 Gasto acima do normal: {desc} {valor} em {categoria} ({conta}, {dd/mm}). Normal nessa categoria: ~{mediana}"`
    - assinatura: `"🆕 Assinatura nova? {label} ~{mensal}/mês"`
    - tarifa: `"🏦 Tarifa/juros/IOF: {desc} {valor} ({conta}, {dd/mm})"`
    - estorno: `"↩️ Crédito sem compra correspondente: {desc} {valor} ({conta}, {dd/mm})"`

- [ ] **Step 1: Testes**
  - `test_recurrence_two_consecutive_months`: `"EBN SPOTIFY CURITIBA BRA"` `-2190` em 2026-09-05 e 2026-10-05 → 1 recorrência, `monthly_cents == 2190`; meses 08 e 10 (não consecutivos) → nenhuma; `-2190` e `-3000` (fora de ±10%) → nenhuma.
  - `test_recurrences_sorted_by_annual_cost`: duas recorrências → a de maior soma anual primeiro.
  - `test_new_subscription_since`: recorrência com última cobrança antes de `since` → nenhum candidato; depois → `sub:ebn spotify curitiba bra`.
  - `test_fees_and_iof`: `"IOF S/ TRANS INTER REAIS"` categoria `"Tax on financial operations"` → 1 candidato `fee:`.
  - `test_refund_without_purchase`: crédito `+5000` "LOJA X" no cartão sem compra anterior → candidato; com compra `-5000` "LOJA X" 10 dias antes → nenhum; `"PAGTO DEBITO AUTOMATICO"` categoria `"Transfer - Internal"` → nenhum.
  - **Review Focus 5** `test_hostile_description_is_plain_and_short`: descrição `"<b>OI</b> *x*\n" + "A"*300` em saída fora do padrão → `text` contém `"<b>OI</b> *x*"` literal, não contém `"\n"` da descrição e o trecho da descrição tem ≤ 80 caracteres.
- [ ] **Step 2:** rodar → FAIL.
- [ ] **Step 3:** Implementar.
- [ ] **Step 4:** `uv run python -m pytest tests/test_vigia_rules.py -q -W error` → PASS.
- [ ] **Step 5:** `git commit -m "feat: regras do vigia (assinatura, tarifas, estorno) e textos"`

---

### Task 5: Execução do Vigia + `fin vigia`

**Files:**
- Create: `src/fin/vigia/runner.py`, `tests/test_vigia_runner.py`
- Modify: `src/fin/cli.py`, `tests/test_cli.py`

**Interfaces:**
- Consumes: `ALL_RULES`, `recurrences`, `Candidate`, `VigiaConfig` (Tasks 3–4); tabelas da Task 1.
- Produces:
  - `@dataclass VigiaReport(baseline: bool, new: int, queued: int, digest: int, suppressed: int)`
  - `run_vigia(conn, now_utc: datetime, cfg: VigiaConfig = VigiaConfig()) -> VigiaReport` — sem commit:
    1. `today` = data local de `now_utc`. Primeira execução = `app_state` sem `vigia_baseline_at`.
    2. Base inicial: roda todas as regras com `since=None`; grava cada candidato com status `baseline`; grava `vigia_baseline_at`; enfileira **uma** mensagem de inventário (outbox, `not_before` pela regra de silêncio) com `recurrences` cujo `last_date` está nos últimos 45 dias. Texto: `"👀 Vigia ligado. Cobranças recorrentes que você já tem:"`, uma linha por item `"• {label}: {mensal}/mês · {anual} em 12 meses"`, linha final `"Total: {soma anual}/ano. Daqui pra frente só aviso o que for novo."`; sem recorrências: `"👀 Vigia ligado. Não achei cobranças recorrentes. Daqui pra frente só aviso o que for novo."`. Exceção: candidatos `urgent` e de `rule_bill_due` na base inicial **são** enviados normalmente (problema de conexão e fatura vencendo são atuais, não histórico).
    3. Execuções seguintes: regras com `since = today - cfg.recent_days`; `INSERT` só de keys novas (key existente = ignora).
    4. Para cada candidato novo: se `(rule, target)` está em `alert_suppressions` e `silenceable` → status `suppressed`; `urgency in ("urgent", "immediate")` → cria linha na outbox (botão `[[("Normal, não avisar mais", f"sup:{alert_id}")]]` se `silenceable`) com `not_before = schedule_time(now_utc, urgency, cfg)` e status `queued`; `digest` → status `pending_digest`.
  - `schedule_time(now_utc: datetime, urgency: str, cfg: VigiaConfig) -> datetime` (UTC) — `urgent` → agora; senão, se a hora local está em `[quiet_end, quiet_start)` → agora, senão → próximo `quiet_end:00` local. (Definida aqui; a Task 6 reutiliza.)
  - CLI `fin vigia [--json]`: abre o banco (`load_db_path`), `run_vigia`, `commit`; imprime `"Vigia: N novos (X na fila, Y no resumo, Z silenciados)"`, ou `"Vigia: base inicial criada; inventário na fila."` na primeira vez. Não exige Pluggy nem Telegram.

- [ ] **Step 1: Testes**
  - `test_first_run_is_silent_baseline_plus_inventory`: banco com recorrência Spotify, uma duplicada antiga e um gasto fora do padrão antigo → `report.baseline is True`; todos os alerts com status `baseline`; outbox com exatamente 1 linha, contendo `"Vigia ligado"` e `"Spotify"`/label.
  - `test_first_run_still_sends_connection_error_and_bill`: item `ERRO` e fatura vencendo amanhã na base inicial → 2 linhas extras na outbox.
  - **Review Focus 3** `test_second_run_same_day_adds_nothing`: rodar 2x no mesmo `now` após a base → segunda `report.new == 0`, outbox não cresce.
  - `test_new_outlier_after_baseline_is_queued_with_button`: após a base, inserir saída de `-150000` → 1 linha na outbox com `buttons_json` contendo `"sup:"`; alerta `queued`.
  - `test_suppressed_target_not_sent`: inserir `alert_suppressions(rule="outlier", target="category:Shopping")` → novo outlier de Shopping fica `suppressed`, outbox inalterada.
  - `test_connection_error_has_no_button`: alerta de conexão na outbox com `buttons_json` NULL.
  - `schedule_time`: `immediate` às 23:30 local de 10/11 → 07:00 local de 11/11 (em UTC: `2026-11-11T10:00:00+00:00`); `immediate` às 12:00 → agora; `urgent` às 03:00 → agora.
  - `test_cli.py::test_vigia_command`: com banco semeado, `fin vigia` sai 0 e imprime `"base inicial"`; rodar de novo imprime `"Vigia: 0 novos"`.
- [ ] **Step 2:** rodar → FAIL.
- [ ] **Step 3:** Implementar.
- [ ] **Step 4:** `uv run python -m pytest tests/test_vigia_runner.py tests/test_cli.py -q -W error` → PASS.
- [ ] **Step 5:** `git commit -m "feat: execução do vigia com base inicial, dedupe e fila (fin vigia)"`

---

### Task 6: Entrega — fila, silêncio, resumo das 20h, quebra de texto

**Files:**
- Create: `src/fin/telegram/delivery.py`, `tests/test_delivery.py`

**Interfaces:**
- Consumes: `outbox`, `alerts` (Task 1/5); `schedule_time`, `VigiaConfig` (Task 5); interface do `TelegramClient.send_message` (Task 2) — os testes usam um fake com a mesma assinatura.
- Produces:
  - `split_text(text: str, limit: int = 4000) -> list[str]` — quebra em fronteira de linha; linha maior que o limite é cortada.
  - `is_quiet(now_utc: datetime, cfg: VigiaConfig) -> bool`
  - `digest_due(now_utc: datetime, oldest_pending_utc: datetime, cfg: VigiaConfig) -> bool` — `not is_quiet(now)` **e** (hora local ≥ `digest_hour` **ou** data local do alerta pendente mais antigo < data local de agora).
  - `build_digest(conn, now_utc: datetime, cfg: VigiaConfig) -> int | None` — se há `pending_digest` e `digest_due`: cria **uma** linha na outbox com `"📋 Resumo do dia {dd/mm}: {n} {item|itens}"` + linhas `"{i}. {texto}"`, botões de supressão só para os silenciáveis `[("🔕 {i}", f"sup:{alert_id}")]` (até 8 por linha de teclado), marca os alertas `digested` com `outbox_id`; retorna o id ou `None`.
  - `flush_outbox(conn, client, chat_id: int, now_utc: datetime) -> int` — envia linhas com `sent_at IS NULL AND not_before <= now`, em ordem de id; texto > limite vai em várias mensagens (botões só na última); sucesso grava `sent_at` e `telegram_message_id`; `TelegramError` → `attempts += 1`, `last_error = str(err)` e **para** o flush desta rodada (tenta de novo na próxima). Retorna quantas linhas foram enviadas. Sem commit.

- [ ] **Step 1: Testes** (fake client que grava chamadas e pode levantar `TelegramError` na N-ésima)
  - **Review Focus 1** `test_split_long_inventory`: texto de 150 linhas de 60 caracteres → todas as partes ≤ 4000 e `"".join` sem perder linha; `flush_outbox` faz 3 chamadas e só a última leva `buttons`.
  - `test_quiet_hours`: 21:59 local → não quieto; 22:00 → quieto; 06:59 → quieto; 07:00 → não.
  - `test_digest_at_20h_only_if_pending`: com 2 `pending_digest` criados às 09:00, `build_digest` às 19:59 → `None`; às 20:00 → 1 linha com `"2 itens"` e botões `🔕 1`, `🔕 2`; chamar de novo → `None` (nada pendente).
  - **Review Focus 2** `test_missed_digest_goes_out_next_morning_once`: pendente criado às 09:00 de 10/11, PC "volta" às 23:30 (quieto) → `None`; às 07:05 de 11/11 → sai; segunda chamada → `None`.
  - `test_send_failure_keeps_row_and_stops`: 2 linhas devidas, a primeira falha → nenhuma marcada enviada, `attempts == 1`, `last_error` preenchido, segunda não tentada; próxima rodada com client ok → ambas enviadas uma vez.
  - `test_not_before_in_future_not_sent`.
- [ ] **Step 2:** rodar → FAIL.
- [ ] **Step 3:** Implementar.
- [ ] **Step 4:** `uv run python -m pytest tests/test_delivery.py -q -W error` → PASS.
- [ ] **Step 5:** `git commit -m "feat: entrega com silêncio noturno, resumo das 20h e quebra de texto"`

---

### Task 7: Comandos, botão de supressão e allowlist

**Files:**
- Create: `src/fin/telegram/handlers.py`, `tests/test_handlers.py`

**Interfaces:**
- Consumes: `fin.queries` (`balances`, `spending`, `upcoming_bills`, `status`), `fin.fmt`, `fin.vigia.rules.item_accounts_label` (Task 3); `alerts`/`alert_suppressions`; `TelegramClient.send_message/answer_callback`.
- Produces:
  - `handle_update(conn, client, chat_id: int, update: dict, today: date, now_utc: datetime) -> None` — sem commit.
    - Allowlist: só processa `message` com `message.chat.id == chat_id` e `callback_query` com `callback_query.message.chat.id == chat_id`; o resto é ignorado sem nenhuma chamada ao client.
    - Comandos (primeira palavra, aceita `@nomedobot`): `/start` e `/ajuda` → lista de comandos; `/saldo` → uma linha por conta `"{nome}: {saldo}"` + `" (limite disponível {x} de {y})"` para cartão; `/gastos` e `/gastos AAAA-MM` → como `fin gastos` (`"Gastos de MM/AAAA:"`, linhas, `"Total: ..."`), mês inválido → `"Mês inválido. Use /gastos AAAA-MM."`; `/faturas` → como `fin faturas`; `/status` → por item ativo `"{OK|AVISO|ERRO} {contas do item}: {health_message} · consentimento até {dd/mm/aaaa}"`. Texto que não é comando → `"Ainda não converso livremente (vem na próxima etapa). Comandos: /ajuda"`.
    - Callback `sup:{alert_id}`: alerta existe e `silenceable` → `INSERT OR IGNORE` em `alert_suppressions(rule, target)` e `answer_callback(id, "Ok, não aviso mais sobre isso.")`; inexistente/não silenciável → `answer_callback(id, "Esse aviso não pode ser silenciado.")`.

- [ ] **Step 1: Testes** (fake client gravando chamadas)
  - **Review Focus 4** `test_other_chat_ignored`: mensagem `/saldo` de `chat.id = 999` com `chat_id=7` → nenhuma chamada; callback de outro chat → nenhuma chamada e nenhuma supressão gravada.
  - `test_saldo_lists_accounts_and_card_limit`: conta corrente `4011674` e cartão → texto contém `"R$ 40.116,74"` e `"limite disponível"`.
  - `test_gastos_month_argument_and_invalid`: `/gastos 2026-10` → `"Gastos de 10/2026:"`; `/gastos 2026-13` → `"Mês inválido"`.
  - `test_status_uses_bank_account_names`: item com contas "Banco Bradesco" e "VISA SIGNATURE" → texto contém `"Banco Bradesco"` e não `"MeuPluggy"`.
  - `test_suppress_button`: alerta silenciável → supressão gravada e `answer_callback` com `"Ok, não aviso mais"`; repetir o clique não falha; alerta de conexão (`silenceable=0`) → nenhuma supressão.
  - `test_command_with_bot_suffix`: `/saldo@finbot` funciona.
  - `test_free_text_reply`.
- [ ] **Step 2:** rodar → FAIL.
- [ ] **Step 3:** Implementar.
- [ ] **Step 4:** `uv run python -m pytest tests/test_handlers.py -q -W error` → PASS.
- [ ] **Step 5:** `git commit -m "feat: comandos do bot, botão de silenciar e allowlist do chat"`

---

### Task 8: Laço do bot, CLI, tarefas agendadas e roteiro

**Files:**
- Create: `src/fin/telegram/bot.py`, `tests/test_bot.py`, `scripts/run-bot.ps1`, `docs/telegram.md`
- Modify: `src/fin/cli.py`, `tests/test_cli.py`, `scripts/run-sync.ps1`, `scripts/register-tasks.ps1`, `README.md`

**Interfaces:**
- Consumes: `handle_update` (Task 7), `build_digest`, `flush_outbox` (Task 6), `TelegramClient` (Task 2), `load_telegram_settings` (Task 1).
- Produces:
  - `bot_iteration(conn, client, chat_id: int, now_utc: datetime, cfg: VigiaConfig = VigiaConfig(), poll_timeout: int = 25) -> None` — lê `telegram_offset` de `app_state`; `get_updates(offset, poll_timeout)`; para cada update: `handle_update`, grava `offset = update_id + 1`, **commit** (um update com erro inesperado é logado e pulado — offset avança, não trava o bot); depois `build_digest` + `flush_outbox` + commit. `TelegramError` no `get_updates` propaga para o laço.
  - `run_bot(settings: TelegramSettings, client=None, clock=..., sleep=time.sleep, max_iterations: int | None = None) -> None` — laço infinito de `bot_iteration`; `TelegramError` → log (sem token) e espera com backoff (5s, dobrando até 300s; `retry_after` quando houver); abre a conexão com `connect` + `migrate`. Logging: logger `fin.bot`; logger `httpx` fixado em WARNING (a URL do httpx contém o token).
  - CLI `fin bot`: `load_telegram_settings` + `run_bot`; Ctrl+C sai com 0.
  - CLI `fin telegram-chat-id`: só exige `TELEGRAM_BOT_TOKEN`; chama `get_updates(None, 0)` e imprime `"{chat_id}  {nome/título}"` de cada chat que mandou mensagem; nenhum → `"Nenhuma mensagem. Mande /start para o bot e rode de novo."`.
  - `scripts/run-sync.ps1`: depois do `fin sync`, roda `python -m fin vigia` (mesmo log), **mesmo se o sync falhou**; o código de saída do script continua sendo o do sync.
  - `scripts/run-bot.ps1`: mesmo padrão do `run-sync.ps1` (uv resolvido, `PYTHONUTF8=1`, log `data\logs\bot-AAAA-MM-DD.log`, rotação 30 dias) executando `python -m fin bot`.
  - `scripts/register-tasks.ps1`: registra também `fin-bot` — gatilho no logon, `ExecutionTimeLimit` zero (sem limite), `RestartCount 999` a cada 1 minuto, `MultipleInstances IgnoreNew`; `-Unregister` remove as duas.
  - `docs/telegram.md`: criar o bot no @BotFather, colocar o token no `.env`, mandar `/start` ao bot, `uv run python -m fin telegram-chat-id`, colocar `TELEGRAM_CHAT_ID` no `.env`, `uv run python -m fin vigia` (base inicial), `pwsh scripts\register-tasks.ps1`, `Start-ScheduledTask fin-bot`, conferir o inventário no Telegram e testar `/saldo`. Aviso: nunca colar o token no chat.
  - `README.md`: seção curta "Telegram" apontando para `docs/telegram.md`.

- [ ] **Step 1: Testes**
  - `test_iteration_handles_updates_and_advances_offset`: fake client com 2 updates (`update_id` 10 e 11) → `telegram_offset == "12"`; próxima iteração chama `get_updates(12, ...)`.
  - `test_iteration_skips_poison_update`: `handle_update` levanta `RuntimeError` no update 10 → offset vai para 12, update 11 processado.
  - `test_iteration_flushes_outbox_and_digest`: outbox devida → enviada na mesma iteração.
  - `test_run_bot_backs_off_on_error`: `get_updates` levanta `TelegramError` 2x e depois funciona, `max_iterations=3` → `sleep` chamado com `5` e `10`; log não contém o token.
  - `test_cli.py::test_telegram_chat_id_lists_chats` (respx): updates com chat 555 "Matheus" → saída contém `"555"`; sem updates → `"Mande /start"`.
  - `test_cli.py::test_bot_requires_telegram_env`: sem `TELEGRAM_BOT_TOKEN` → exit 1, `"TELEGRAM_BOT_TOKEN"` no stderr, sem traceback.
- [ ] **Step 2:** rodar → FAIL.
- [ ] **Step 3:** Implementar código, scripts e docs.
- [ ] **Step 4:** `uv run python -m pytest -q -W error` → suíte inteira PASS. Verificação manual dos scripts sem token real: `pwsh -NoProfile -File scripts\run-sync.ps1` grava no log a linha do `fin vigia` depois do sync.
- [ ] **Step 5:** `git commit -m "feat: laço do bot, fin bot/telegram-chat-id e tarefa fin-bot"`

---

## Depois do merge (com Matheus)

Seguir `docs/telegram.md` com o token real: criar o bot, chat id, `fin vigia` (base inicial com o banco real), registrar as tarefas, conferir o inventário e os comandos no celular. Ajustar thresholds só se o volume de mensagens incomodar (E2 permite mudar pelo chat).
