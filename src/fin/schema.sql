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

-- Precedência das regras de categoria: vence a regra MAIS ESPECÍFICA (texto mais longo, comparado
-- com fold); em empate, a MAIS RECENTE (uma correção nova substitui a antiga).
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
    COALESCE(w.weight_pct, 100) AS weight_pct,
    CAST(ROUND(t.amount_cents * COALESCE(w.weight_pct, 100) / 100.0) AS INT) AS my_cents
FROM transactions t
LEFT JOIN account_weights w ON w.account_id = t.account_id
WHERE t.duplicate_of IS NULL;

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
    telegram_message_id INT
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
    kind TEXT NOT NULL CHECK (kind IN ('set_budget','clear_budget','add_category_rule','add_watch_rule',
                                  'set_account_share')),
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

