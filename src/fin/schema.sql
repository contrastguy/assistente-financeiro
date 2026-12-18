CREATE TABLE IF NOT EXISTS schema_version (
    version INT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY,
    connector_id INT NOT NULL,
    connector_name TEXT NOT NULL,
    active INT NOT NULL,
    status TEXT NOT NULL,
    error_code TEXT,
    consent_expires_at TEXT,
    last_updated_at TEXT,
    health_level TEXT NOT NULL,
    health_message TEXT NOT NULL,
    checked_at TEXT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY,
    account_key TEXT NOT NULL UNIQUE,
    pluggy_account_id TEXT UNIQUE,
    item_id TEXT,
    type TEXT NOT NULL,
    subtype TEXT NOT NULL,
    name TEXT NOT NULL,
    number_tail TEXT NOT NULL,
    balance_cents INT,  -- NULL = Pluggy não informou (não é zero)
    credit_limit_cents INT,
    available_limit_cents INT,
    updated_at TEXT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY,
    account_id INT NOT NULL REFERENCES accounts(id),
    source TEXT NOT NULL CHECK (source IN ('pluggy', 'ofx')),
    external_id TEXT NOT NULL,
    item_id TEXT,
    date TEXT NOT NULL,
    description TEXT NOT NULL,
    amount_cents INT NOT NULL,
    pluggy_category TEXT,
    status TEXT NOT NULL,
    installment_number INT,
    total_installments INT,
    duplicate_of INT REFERENCES transactions(id),
    imported_at TEXT NOT NULL,
    UNIQUE (source, external_id)
) STRICT;

CREATE TABLE IF NOT EXISTS bills (
    pluggy_bill_id TEXT PRIMARY KEY,
    account_id INT NOT NULL REFERENCES accounts(id),
    due_date TEXT NOT NULL,
    total_cents INT,  -- NULL = Pluggy não informou (não é zero)
    minimum_cents INT
) STRICT;

CREATE TABLE IF NOT EXISTS investments (
    id INTEGER PRIMARY KEY,
    inv_key TEXT NOT NULL UNIQUE,
    pluggy_investment_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    type TEXT NOT NULL,
    subtype TEXT,
    name TEXT NOT NULL,
    code TEXT,
    isin TEXT,
    issuer TEXT,
    balance_cents INT NOT NULL,
    invested_cents INT,
    quantity REAL,
    rate REAL,
    rate_type TEXT,
    due_date TEXT,
    updated_at TEXT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS investment_snapshots (
    investment_id INT NOT NULL REFERENCES investments(id),
    date TEXT NOT NULL,
    balance_cents INT NOT NULL,
    PRIMARY KEY (investment_id, date)
) STRICT;

CREATE TABLE IF NOT EXISTS investment_transactions (
    pluggy_tx_id TEXT PRIMARY KEY,
    investment_id INT NOT NULL REFERENCES investments(id),
    date TEXT NOT NULL,
    type TEXT NOT NULL,
    quantity REAL,
    value_cents INT,
    amount_cents INT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS category_rules (
    id INTEGER PRIMARY KEY,
    pattern TEXT NOT NULL,
    category TEXT NOT NULL,
    created_at TEXT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY,
    item_id TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    ok INT NOT NULL,
    message TEXT NOT NULL
) STRICT;

-- E2: quanto de uma conta/cartão é do usuário (sem linha = 100%). 0 = "não meu" (fica fora de
-- gastos, orçamento e avisos); 1..99 = compartilhado (conta só essa parte).
CREATE TABLE IF NOT EXISTS account_weights (
    account_id INT PRIMARY KEY REFERENCES accounts(id),
    weight_pct INT NOT NULL CHECK (weight_pct >= 0 AND weight_pct < 100),
    created_at TEXT NOT NULL
) STRICT;

-- E3: final do cartão por transação (a Pluggy manda em creditCardMetadata.cardNumber) e o peso
-- de cada cartão (adicional de outra pessoa = 0; sem linha, vale o peso da conta).
CREATE TABLE IF NOT EXISTS transaction_cards (
    transaction_id INTEGER PRIMARY KEY REFERENCES transactions(id) ON DELETE CASCADE,
    card_tail TEXT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS card_weights (
    account_id INT NOT NULL REFERENCES accounts(id),
    card_tail TEXT NOT NULL,
    weight_pct INT NOT NULL CHECK (weight_pct >= 0 AND weight_pct < 100),
    created_at TEXT NOT NULL,
    PRIMARY KEY (account_id, card_tail)
) STRICT;

-- Precedência das regras de categoria: vence a regra MAIS ESPECÍFICA (texto mais longo, comparado
-- com fold); em empate, a MAIS RECENTE (uma correção nova substitui a antiga).
-- Troca atômica: outro processo (sync, bot, vigia) não pode ver a view ausente nem criá-la em dobro.
BEGIN IMMEDIATE;
DROP VIEW IF EXISTS v_transactions;
CREATE VIEW v_transactions AS
SELECT
    t.*,
    COALESCE(
        (SELECT r.category FROM category_rules r
          WHERE r.pattern <> '' AND instr(fold(t.description), fold(r.pattern)) > 0
          ORDER BY length(fold(r.pattern)) DESC, r.id DESC LIMIT 1),
        t.pluggy_category,
        'Sem categoria'
    ) AS category,
    COALESCE(cw.weight_pct, w.weight_pct, 100) AS weight_pct,
    CAST(ROUND(t.amount_cents * COALESCE(cw.weight_pct, w.weight_pct, 100) / 100.0) AS INT) AS my_cents
FROM transactions t
LEFT JOIN account_weights w ON w.account_id = t.account_id
LEFT JOIN transaction_cards tc ON tc.transaction_id = t.id
LEFT JOIN card_weights cw ON cw.account_id = t.account_id AND cw.card_tail = tc.card_tail
WHERE t.duplicate_of IS NULL;
COMMIT;

-- E1: estado do bot/vigia, fila de saída e alertas
CREATE TABLE IF NOT EXISTS app_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY,
    text TEXT NOT NULL,
    buttons_json TEXT,
    not_before TEXT NOT NULL,
    created_at TEXT NOT NULL,
    sent_at TEXT,
    attempts INT NOT NULL DEFAULT 0,
    last_error TEXT,
    telegram_message_id INT,
    -- 'urgent' sai até no horário de silêncio; o resto espera (banco antigo: db._add_outbox_urgency)
    urgency TEXT NOT NULL DEFAULT 'immediate' CHECK (urgency IN ('urgent','immediate','digest')),
    -- E9.0 (banco antigo: db._m2): quem mandou ('vigia', 'fechamento', 'agent:<slug>', 'sistema'),
    -- formato do texto e validade.
    -- format: os escritores de antes da E9 gravam texto puro, então o padrão é 'text' (vale para
    -- as linhas antigas). Quem gravar HTML tem de mandar format='html' explicitamente.
    -- expires_at: ainda NÃO é filtrado no flush (telegram/delivery.py); entra junto com o
    -- primeiro escritor que preencher a coluna.
    source TEXT,
    format TEXT NOT NULL DEFAULT 'text' CHECK (format IN ('text','html')),
    expires_at TEXT
) STRICT;

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY,
    key TEXT NOT NULL UNIQUE,
    rule TEXT NOT NULL,
    target TEXT NOT NULL,
    urgency TEXT NOT NULL CHECK (urgency IN ('urgent','immediate','digest')),
    text TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('baseline','suppressed','queued','pending_digest','digested')),
    silenceable INT NOT NULL,
    created_at TEXT NOT NULL,
    outbox_id INT REFERENCES outbox(id)
) STRICT;

CREATE TABLE IF NOT EXISTS alert_suppressions (
    rule TEXT NOT NULL,
    target TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (rule, target)
) STRICT;

-- E2: orçamento ajustado à mão, propostas confirmáveis, conversa do dia e uso da IA
CREATE TABLE IF NOT EXISTS budget_overrides (
    category TEXT PRIMARY KEY,
    amount_cents INT NOT NULL CHECK (amount_cents >= 0),
    created_at TEXT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY,
    -- Sem CHECK desde a migração 2 (db._m2): o tipo é validado no código (chat/proposals.py).
    -- Tipos de antes da E9: set_budget, clear_budget, add_category_rule, add_watch_rule,
    -- set_account_share, set_goal, remove_goal, set_card_share, add_transaction.
    -- Não tirar "add_transaction" deste comentário: o código de antes da E9 procura esse texto no
    -- DDL e, sem ele, recriaria a tabela (importa num rollback).
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    summary TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending','applied','cancelled','expired')),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    decided_at TEXT,
    telegram_message_id INT
) STRICT;

CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY,
    day TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user','assistant')),
    text TEXT NOT NULL,
    created_at TEXT NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS idx_chat_messages_day ON chat_messages(day);

-- Sem conteúdo: só o necessário para o limite por hora e para medir o consumo.
CREATE TABLE IF NOT EXISTS ai_calls (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    ok INT NOT NULL,
    duration_ms INT NOT NULL,
    prompt_chars INT NOT NULL,
    reply_chars INT NOT NULL,
    input_tokens INT,
    output_tokens INT,
    cost_usd REAL,
    error TEXT
) STRICT;

-- E2: vigias criados pelo usuário no chat ("me avise se delivery passar de R$ 300 no mês")
CREATE TABLE IF NOT EXISTS watch_rules (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('category','merchant')),
    target TEXT NOT NULL,
    limit_cents INT NOT NULL CHECK (limit_cents > 0),
    period TEXT NOT NULL CHECK (period IN ('month','week')),
    created_at TEXT NOT NULL,
    UNIQUE (kind, target, period)
) STRICT;

-- E3: dados de mercado (fontes públicas; cada linha guarda quando foi buscada)
CREATE TABLE IF NOT EXISTS market_series (
    series TEXT NOT NULL,          -- cdi_aa, cdi_dia, selic_meta, ipca_mensal, tr
    date TEXT NOT NULL,            -- AAAA-MM-DD (início do período)
    value REAL NOT NULL,           -- como a fonte publica (% a.a., % a.d. ou % no período)
    end_date TEXT,                 -- fim do período (TR)
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (series, date)
) STRICT;

CREATE TABLE IF NOT EXISTS market_focus (
    indicator TEXT NOT NULL,       -- IPCA, Selic
    ref_year INT NOT NULL,
    data_date TEXT NOT NULL,       -- data da pesquisa Focus
    median REAL NOT NULL,
    stddev REAL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (indicator, ref_year)
) STRICT;

CREATE TABLE IF NOT EXISTS market_tesouro (
    kind TEXT NOT NULL,            -- Tesouro Selic, Tesouro IPCA+, Tesouro Prefixado ...
    maturity TEXT NOT NULL,        -- AAAA-MM-DD
    base_date TEXT NOT NULL,       -- data-base das taxas
    buy_rate REAL,
    sell_rate REAL,
    buy_pu REAL,
    sell_pu REAL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (kind, maturity)
) STRICT;

-- Última tentativa por fonte (sgs, focus, tesouro): para saber a idade do cache
CREATE TABLE IF NOT EXISTS market_meta (
    source TEXT PRIMARY KEY,
    attempted_at TEXT NOT NULL,
    ok INT NOT NULL,
    fetched_at TEXT,
    note TEXT
) STRICT;

-- E3: metas
CREATE TABLE IF NOT EXISTS goals (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    target_cents INT NOT NULL CHECK (target_cents > 0),
    deadline TEXT,                 -- AAAA-MM ou NULL
    monthly_cents INT CHECK (monthly_cents IS NULL OR monthly_cents >= 0),
    priority INT NOT NULL CHECK (priority >= 1),
    created_at TEXT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS goal_accounts (
    goal_id INT NOT NULL REFERENCES goals(id) ON DELETE CASCADE,
    account_id INT NOT NULL REFERENCES accounts(id),
    PRIMARY KEY (goal_id, account_id)
) STRICT;

-- E4: fechamento mensal. `monthly_reports` guarda o relatório (e é a trava contra fechar o mesmo
-- mês duas vezes); `report_items` é a fila de entrega em ordem (texto e depois as fotos).
CREATE TABLE IF NOT EXISTS monthly_reports (
    month TEXT PRIMARY KEY CHECK (month GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]'
                                  AND substr(month, 6, 2) BETWEEN '01' AND '12'),
    generated_at TEXT NOT NULL,
    closing_json TEXT NOT NULL,
    analysis_json TEXT,
    ai_status TEXT NOT NULL CHECK (ai_status IN ('ok','failed','skipped')),
    text TEXT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS report_items (
    id INTEGER PRIMARY KEY,
    month TEXT NOT NULL REFERENCES monthly_reports(month) ON DELETE CASCADE,
    seq INT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('text','photo')),
    body TEXT,
    png BLOB,
    not_before TEXT NOT NULL,
    sent_at TEXT,
    attempts INT NOT NULL DEFAULT 0,
    last_error TEXT,
    UNIQUE (month, seq)
) STRICT;

-- E7: perfil, plano de aportes (com os itens do checklist) e cotações de ETF
CREATE TABLE IF NOT EXISTS investor_profiles (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    level TEXT NOT NULL CHECK (level IN ('conservador','moderado','arrojado')),
    score INT NOT NULL,
    answers_json TEXT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS invest_plans (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    amount_cents INT NOT NULL CHECK (amount_cents > 0),
    excluded_json TEXT NOT NULL,
    origin TEXT NOT NULL CHECK (origin IN ('manual','mensal')),
    status TEXT NOT NULL CHECK (status IN ('proposed','approved','cancelled')),
    decided_at TEXT
) STRICT;

CREATE TABLE IF NOT EXISTS invest_items (
    id INTEGER PRIMARY KEY,
    plan_id INT NOT NULL REFERENCES invest_plans(id) ON DELETE CASCADE,
    seq INT NOT NULL,
    product TEXT NOT NULL,
    institution TEXT NOT NULL,
    amount_cents INT NOT NULL CHECK (amount_cents > 0),
    detail TEXT NOT NULL,
    parts_json TEXT NOT NULL,      -- destino -> centavos (reserva, meta:..., classes)
    match_json TEXT NOT NULL,      -- como reconhecer na coleta da Pluggy
    status TEXT NOT NULL CHECK (status IN ('pending','done','verified')),
    done_at TEXT,
    baseline_cents INT,
    verified_at TEXT,
    warned_at TEXT,
    UNIQUE (plan_id, seq)
) STRICT;

CREATE TABLE IF NOT EXISTS market_quotes (
    ticker TEXT PRIMARY KEY,
    date TEXT NOT NULL,            -- pregão (AAAA-MM-DD)
    close_cents INT NOT NULL CHECK (close_cents > 0),
    fetched_at TEXT NOT NULL
) STRICT;

-- E9.0 (migração 2, db._m2): saldo diário por conta, cota/cache de APIs e "Ver detalhes" persistente.
-- O DDL abaixo é a fonte única: _m2 lê estes CREATE daqui para o banco que já existe.
CREATE TABLE IF NOT EXISTS account_snapshots (
    account_id INT NOT NULL REFERENCES accounts(id),
    date TEXT NOT NULL,                 -- AAAA-MM-DD local
    balance_cents INT NOT NULL,
    captured_at TEXT NOT NULL,          -- UTC ISO
    source TEXT NOT NULL CHECK (source IN ('pluggy','ofx')),
    PRIMARY KEY (account_id, date)
) STRICT;

CREATE TABLE IF NOT EXISTS api_quota (
    provider TEXT NOT NULL,
    day TEXT NOT NULL,                  -- AAAA-MM-DD, data local de São Paulo
    bucket TEXT NOT NULL CHECK (bucket IN ('user','agents')),
    calls INT NOT NULL DEFAULT 0 CHECK (calls >= 0),
    PRIMARY KEY (provider, day, bucket)
) STRICT;

CREATE TABLE IF NOT EXISTS api_cache (
    provider TEXT NOT NULL,
    cache_key TEXT NOT NULL,            -- função + ticker, nunca a chave da API
    fetched_at TEXT NOT NULL,
    body_json TEXT NOT NULL,
    PRIMARY KEY (provider, cache_key)
) STRICT;

CREATE TABLE IF NOT EXISTS message_details (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    payload_json TEXT NOT NULL
) STRICT;
