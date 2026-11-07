# Roteiro do dia 1

Feito pelo Matheus junto com o Claude. Objetivo: conectar Bradesco PF e Inter PF, coletar os primeiros dados e validar o que a documentação da Pluggy não confirma. Contexto no [spec](superpowers/specs/2026-11-07-assistente-financeiro-design.md) (incertezas na seção 11).

Fatos úteis antes de começar:

- O uso pessoal do Meu Pluggy é gratuito, com no máximo 5 conexões para o mesmo CPF.
- A Development Application em dashboard.pluggy.ai tem **trial de 15 dias**; os conectores só podem ser adicionados ou trocados durante o trial.
- O consentimento do Open Finance dura **1 ano**. Na renovação o `itemId` pode mudar (ver [Renovação anual](#renovacao)); as contas mantêm o histórico graças às chaves estáveis.
- Conectores: Inter = 823, Bradesco = 603.
- O `GET /transactions` v1 da Pluggy está deprecado; o código já usa `/v2`.

## 1. Pré-requisitos

- Fase 1 mergeada e `uv run pytest` verde.
- PC sem suspensão na tomada (a coleta agendada precisa dele ligado):

  ```powershell
  powercfg /change standby-timeout-ac 0
  ```

## 2. Contas

1. Conectar **Bradesco PF** e **Inter PF** via Open Finance em meu.pluggy.ai.
2. Criar a conta em dashboard.pluggy.ai. **O trial de 15 dias começa aqui**: faça o resto do roteiro no mesmo dia.

## 3. Credenciais

1. No dashboard, adicionar o conector **MeuPluggy**.
2. Criar a **Development Application**.
3. Copiar `client_id` e `client_secret` para o `.env` (copie de `.env.example`):

   ```
   PLUGGY_CLIENT_ID=...
   PLUGGY_CLIENT_SECRET=...
   ```

   O `.env` está no `.gitignore`. Nunca cole o segredo em issue, chat ou log.

## 4. Items

1. No app Demo do dashboard, fazer **Connect Account** para cada banco (Bradesco e Inter).
2. Copiar os Item IDs para o `.env`, separados por vírgula:

   ```
   PLUGGY_ITEM_IDS=id-bradesco,id-inter
   ```

## 5. Primeira coleta

```powershell
uv run fin sync
uv run fin status
uv run fin saldo
uv run fin faturas
uv run fin investimentos
uv run fin gastos
```

`fin sync` sai com código 1 se algum item falhar; `fin status` mostra qual (OK/AVISO/ERRO) e a mensagem.

## 6. Checklist de validação

Anote ✔/✘ por banco.

| Item | Bradesco | Inter |
|---|---|---|
| Contas, cartão, fatura e parcelas presentes | | |
| Investimentos por tipo (Inter: CDB/LCI/LCA, Tesouro, fundos, ações/FII/ETF; Bradesco: CDB/LCI/LCA, fundos) | | |
| Movimentações de investimento completas | | |
| `consentExpiresAt` preenchido (`fin status`) | | |
| Transação com status PENDING aparece | | |
| Categorias de pagamento de fatura e de transferência própria batem com `EXCLUDED_FROM_SPENDING` | | |

Pontos não confirmados na documentação, para validar aqui:

- **Movimentações de investimento** vêm completas? Compare com o extrato do banco.
- **Parcelas de cartão** (`creditCardMetadata`) vêm preenchidas na v2?
- **Status PENDING** aparece em alguma transação?
- **Categorias da Pluggy** para pagamento de fatura e transferência entre contas próprias batem com `EXCLUDED_FROM_SPENDING` (`src/fin/queries.py`: "Credit card payment", "Same person transfer", "Same person transfer - Cash/PIX/TED", "Investments"...)? Como conferir:
  1. `uv run fin gastos --json --mes AAAA-MM` e procure essas categorias na saída. **Elas não devem aparecer**: se aparecerem (por exemplo "Transferência própria" em português), o nome da Pluggy diverge e o gasto está inflado.
  2. Para ver as categorias que a Pluggy realmente usou, inclusive as excluídas:

     ```powershell
     uv run python -c "import sqlite3; c=sqlite3.connect('data/fin.db'); [print(r) for r in c.execute('select pluggy_category, count(*) from transactions group by 1 order by 2 desc')]"
     ```

  3. Divergência: ajuste `EXCLUDED_FROM_SPENDING` ou crie uma regra com `fin regra add PADRAO CATEGORIA`.

## 7. Antes do fim do trial

Testar se dá para refazer **Connect Account** de um item depois que o trial acabar (ou ao menos se o dashboard ainda deixa mexer nos conectores). Se não der, a renovação anual exigirá nova Development Application ou outro caminho. Registre o resultado aqui e no spec (seção 11).

## 8. Renovação anual {#renovacao}

Marque no calendário 11 meses após a conexão. `fin status` mostra `consentExpiresAt`.

1. Reautorizar o consentimento no app do banco e em meu.pluggy.ai.
2. Refazer o **Connect Account** no app Demo do dashboard.
3. Trocar o Item ID antigo pelo novo em `PLUGGY_ITEM_IDS` no `.env`.
4. Rodar `uv run fin sync` e conferir que `fin saldo` **não duplicou** contas (as chaves estáveis `conector:subtipo:final-da-conta` devem reaproveitar as existentes).

## 9. Agendamento

```powershell
pwsh scripts\register-tasks.ps1
```

Cria a tarefa `fin-sync` (diária às 07:00 e no logon, roda depois se o PC estava desligado). Logs em `data\logs\sync-AAAA-MM-DD.log`, mantidos por 30 dias. Rodar de novo atualiza a tarefa; para remover: `pwsh scripts\register-tasks.ps1 -Unregister`. Teste manual: `Start-ScheduledTask fin-sync` e leia o log.
