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

## Telegram

Bot do Telegram e Vigia (avisos do que é novo): `fin bot`, `fin vigia`, `fin telegram-chat-id` e a tarefa agendada `fin-bot`. Passo a passo em [docs/telegram.md](docs/telegram.md). Conversa livre com a IA, `/orcamento` e `fin ask` (E2): seção 7 do mesmo roteiro. Dados de mercado, comparador de renda fixa, metas, "e se", reserva, parcelas e cartão adicional (E3): seção 8. Fechamento mensal com gráficos e `/fechamento` (E4): seção 9. Arquivos enviados ao bot (OFX, PDF, foto, CSV, XLSX, TXT): seção 12.
