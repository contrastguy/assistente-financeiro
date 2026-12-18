# Assistente financeiro (fase 1: dados)

Coletor pessoal de finanças. Puxa contas, cartão, faturas e investimentos de Bradesco e Inter via Open Finance (Pluggy / Meu Pluggy), guarda tudo em SQLite local e responde por uma CLI em português: `fin`.

Somente leitura: o código só faz `POST /auth` e `GET` na Pluggy. Nenhum servidor nesta fase.

- Desenho completo: [spec](docs/superpowers/specs/2026-11-07-assistente-financeiro-design.md)
- Primeiro uso: [roteiro do dia 1](docs/dia-1.md)

## Instalação

```powershell
winget install astral-sh.uv
uv sync
```

(Python 3.12 é gerenciado pelo `uv`.) Testes: `uv run pytest`.

## Configuração (`.env`)

Copie `.env.example` para `.env` na raiz do projeto (ignorado pelo git):

| Variável | Descrição |
|---|---|
| `PLUGGY_CLIENT_ID` | client id da Development Application |
| `PLUGGY_CLIENT_SECRET` | client secret |
| `PLUGGY_ITEM_IDS` | Item IDs separados por vírgula |
| `FIN_DB_PATH` | opcional; padrão `data/fin.db` |
| `FIN_BACKUP_DIR` | opcional; pasta do backup diário, caminho absoluto; padrão `E:\Backups\fin` |

## Comandos

Todos aceitam `--json`.

| Comando | O que faz |
|---|---|
| `fin sync` | coleta dados da Pluggy (sai com código 1 se algum item falhar) |
| `fin status` | saúde de cada item, validade do consentimento, última atualização no banco e avisos de renovação |
| `fin saldo` | saldos das contas, com o ID interno de cada uma (usado em `import-ofx --conta`) |
| `fin gastos [--mes AAAA-MM]` | gastos por categoria no mês |
| `fin faturas` | faturas do cartão |
| `fin investimentos` | posição em investimentos |
| `fin import-ofx ARQUIVO (--conta ID \| --nova-conta NOME)` | importa extrato OFX (veja abaixo) |
| `fin regra add PADRAO CATEGORIA` | cria regra de categoria (vale também para o passado) |
| `fin regra list` | lista as regras |
| `fin mercado` | atualiza (1x/dia) e mostra CDI, Selic, IPCA, TR, Focus e Tesouro, com a data de cada fonte |
| `fin comparar VALOR [--meses N] [--cdb PCT] [--lci PCT]` | compara poupança, CDB, LCI/LCA e Tesouro pelo retorno líquido |
| `fin metas` | metas com progresso, aporte necessário e data provável |
| `fin parcelas` | compras parceladas em andamento e compromisso dos próximos meses |
| `fin reserva` | quantos meses do custo de vida a liquidez imediata cobre |
| `fin ask "pergunta"` | pergunta à IA como no Telegram, com resposta e consumo |
| `fin fechamento [AAAA-MM] [--sem-ia] [--saida PASTA] [--auto]` | fechamento do mês (números, gráficos PNG e análise da IA); sem `--auto` é só um ensaio no PC, nunca envia ao Telegram |
| `fin backup [--diario] [--destino PASTA] [--novo-disco]` | sem `--diario` mostra o último backup; com ele faz o backup do dia (veja abaixo) |

Use `uv run python -m fin ...` (não `uv run fin`: o Controle de Aplicativo do Windows bloqueia o `fin.exe` gerado pelo uv). Valor que a Pluggy não informou (saldo, total de fatura) aparece como `-`.

### Import OFX

- Banco que **já está na Pluggy**: `fin import-ofx ARQUIVO --conta ID`, com o ID da primeira coluna de `fin saldo` (ou `id` em `fin saldo --json`). A reconciliação descarta o que a Pluggy já trouxe.
- `--nova-conta NOME` **só** para contas fora da Pluggy; para um banco já conectado ela cria uma conta paralela e duplica os gastos.

## Coleta agendada

```powershell
pwsh scripts\register-tasks.ps1              # registra/atualiza a tarefa fin-sync
pwsh scripts\register-tasks.ps1 -Unregister  # remove
```

Roda `fin sync` diariamente às 07:00 e no logon. Logs em `data\logs\` (30 dias).

### Backup

No fim de cada coleta o `run-sync` roda `fin backup --diario`: 1 cópia por dia do banco (pela API de backup do SQLite, conferida com `quick_check`) em `FIN_BACKUP_DIR`, como `fin-AAAA-MM-DD.db`. Guarda os 7 mais recentes e o último de cada uma das 4 semanas anteriores.

- **RPO de até ~24 h:** o que entrar no banco depois da cópia do dia só vai para o backup do dia seguinte (mais, se o PC ficar desligado).
- Disco ausente, cheio ou **trocado** (a pasta tem um marcador `.fin-backup-id`; outro disco com a mesma letra não recebe backup) não derruba o sync: aparece em `fin status` e `/status`, com no máximo 1 aviso por semana no Telegram. Se trocou de disco de propósito: `fin backup --diario --novo-disco`.
- O `fin vigia` avisa (no máximo 1 vez por semana) se o último backup tiver mais de 48 h, mesmo que o `fin backup` nem esteja rodando.
- Arquivo do dia que não passa na conferência vira `fin-AAAA-MM-DD.db.<carimbo>.bad` e a cópia é refeita. Ficam no máximo 3 `.bad`, nenhum com mais de 30 dias.
- Para restaurar: pare o bot e a tarefa, copie o `fin-AAAA-MM-DD.db` escolhido sobre o `fin.db` (apague `fin.db-wal` e `fin.db-shm` antes) e rode `fin status`. Faça isso com o **mesmo usuário do Windows que roda a tarefa agendada** ou num **prompt elevado** (Administrador): quando o `fin backup` cria a pasta, só esse usuário, SYSTEM e Administradores têm acesso a ela.
- Estado do backup em JSON: `fin backup --json` (chave `backup`). O `fin status --json` também traz essa chave, mas em cada conexão: sem nenhuma conexão a lista vem vazia, sem o estado do backup.

### Batimento, aviso "voltei" e catch-up

- O bot grava um batimento (`app_state.bot_heartbeat`) no máximo 1 vez por minuto. Ao **subir**, se o último tiver mais de 30 min, enfileira "Fiquei fora das HH:MM às HH:MM." (no silêncio, 22h–7h, sai às 07:00).
- **Hibernação:** o aviso só sai na subida do processo. Se o PC hibernar ou dormir e o processo do bot sobreviver, ele volta sem "voltei" (o batimento só é atualizado).
- **Catch-up:** se a última coleta boa (`sync_runs` com `ok=1`) tiver mais de 26 h, fora do silêncio e sem `fin sync` rodando (`sync.lock`), o bot dispara `schtasks /Run /TN fin-sync`, no máximo 1 vez a cada 6 h (`app_state.sync_catchup_at`). Falha do disparo vira aviso no log, só com o código de saída.

### Alpha Vantage (`fin ativo` e o chat)

Cotação e desempenho de ações, ETFs e FIIs (`ALPHAVANTAGE_API_KEY` ou `ALPHAVANTAGE_API_KEY_FILE`). Cota, intervalo e cache ficam no banco (`market/quota.py`), divididos entre o bot e o `fin ativo`.

- **Cota:** 22 chamadas por dia (data de São Paulo) das 25 da chave grátis; os agentes usam no máximo 8. Cada ativo sem cache gasta 2 chamadas (diária e semanal).
- **Intervalo:** 1,5 s entre chamadas de qualquer processo, então 3 ativos sem cache levam ~7,5 s. Depois de 10 s de espera somada a consulta desiste com "muitas consultas seguidas".
- **Cache:** série diária vale 6 h; semanal, 7 dias para ativo dos EUA e 6 h para a B3. Linha com data no futuro (relógio do PC voltou) é descartada e buscada de novo.
- **Avisos da fonte:** limite diário (ou aviso desconhecido) encerra as consultas do dia; aviso de rajada e de consulta premium não encerram. Nenhum aviso entra no cache, e a chamada conta mesmo assim. Ordem da classificação (vence a primeira): "per second"/"spreading out"/"burst" = rajada (o aviso real de rajada também cita "25 requests per day"); "per day"/"daily" = diário; "per minute"/"higher api call frequency" = rajada; "premium" = premium; o resto = desconhecido.
- **Lote interrompido:** se o limite do dia, a rajada ou o teto de 10 s de espera param a consulta no meio, os tickers seguintes só saem do cache válido (sem gastar cota); a resposta nomeia os que ficaram sem consulta.
- **Para quem mexe no código:** reservar a cota **commita qualquer escrita pendente** da conexão. Quem for chamar `av.*` (`stats`, `collect`, `analyze`) deve commitar a própria escrita antes da chamada, para não gravar pela metade algo que ainda dependia de confirmação.

## Telegram

Bot do Telegram e Vigia (avisos do que é novo): `fin bot`, `fin vigia`, `fin telegram-chat-id` e a tarefa agendada `fin-bot`. Passo a passo em [docs/telegram.md](docs/telegram.md). Conversa livre com a IA, `/orcamento` e `fin ask` (E2): seção 7 do mesmo roteiro. Dados de mercado, comparador de renda fixa, metas, "e se", reserva, parcelas e cartão adicional (E3): seção 8. Fechamento mensal com gráficos e `/fechamento` (E4): seção 9. Arquivos enviados ao bot (OFX, PDF, foto, CSV, XLSX, TXT): seção 12.
