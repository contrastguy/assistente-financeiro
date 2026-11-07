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
| `fin status` | saúde de cada item e validade do consentimento |
| `fin saldo` | saldos das contas |
| `fin gastos [--mes AAAA-MM]` | gastos por categoria no mês |
| `fin faturas` | faturas do cartão |
| `fin investimentos` | posição em investimentos |
| `fin import-ofx ARQUIVO (--conta ID \| --nova-conta NOME)` | importa extrato OFX |
| `fin regra add PADRAO CATEGORIA` | cria regra de categoria (vale também para o passado) |
| `fin regra list` | lista as regras |

Use `uv run fin ...` se o ambiente não estiver ativado.

## Coleta agendada

```powershell
pwsh scripts\register-tasks.ps1              # registra/atualiza a tarefa fin-sync
pwsh scripts\register-tasks.ps1 -Unregister  # remove
```

Roda `fin sync` diariamente às 07:00 e no logon. Logs em `data\logs\` (30 dias).
