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
uv run python -m fin sync
uv run python -m fin status
uv run python -m fin saldo
uv run python -m fin faturas
uv run python -m fin investimentos
uv run python -m fin gastos
```

`fin sync` sai com código 1 se algum item falhar; `fin status` mostra qual (OK/AVISO/ERRO) e a mensagem. Se a mensagem do `fin sync` terminar com "(N transações ignoradas ...)", algum registro veio malformado da Pluggy: o log (`data\logs\`) traz os ids.

Anote o conector de cada item, como `fin status` mostra (`Inter (conector 823, item ...)`): `connector.id` e `connector.name`. Pelo MeuPluggy os dois bancos podem vir com o **mesmo** `connector.id`; o coletor desempata contas e investimentos de mesmo final/ativo entre items ativos, mas é bom saber disso ao ler as chaves (`conector:subtipo:final`).

## 6. Checklist de validação

Anote ✔/✘ por banco.

| Item | Bradesco | Inter |
|---|---|---|
| Contas, cartão, fatura e parcelas presentes | | |
| Investimentos por tipo (Inter: CDB/LCI/LCA, Tesouro, fundos, ações/FII/ETF; Bradesco: CDB/LCI/LCA, fundos) | | |
| Movimentações de investimento completas | | |
| `consentExpiresAt` preenchido (`fin status`: "Consentimento até DD/MM/AAAA") | | |
| Saldo e limite batem com o app do banco (`fin saldo`; a unidade de `balance`/`creditLimit` não é confirmada na doc) | | |
| Datas batem: comparar 2–3 datas de transações com o app do banco | | |
| Transação com status PENDING aparece | | |
| Categorias de pagamento de fatura e de transferência própria batem com `EXCLUDED_FROM_SPENDING` | | |

Pontos não confirmados na documentação, para validar aqui:

- **Movimentações de investimento** vêm completas? Compare com o extrato do banco.
- **Parcelas de cartão** (`creditCardMetadata`) vêm preenchidas na v2?
- **Status PENDING** aparece em alguma transação?
- **Categorias da Pluggy** para pagamento de fatura e transferência entre contas próprias batem com `EXCLUDED_FROM_SPENDING` (`src/fin/queries.py`: "Credit card payment", "Same person transfer", "Same person transfer - Cash/PIX/TED", "Investments"...)? Como conferir:
  1. `uv run python -m fin gastos --json --mes AAAA-MM` e procure essas categorias na saída. **Elas não devem aparecer.** Procure também categorias de transferência que não estão na lista: por exemplo um PIX da sua conta do Bradesco para a sua conta do Inter vindo como "Transfer - PIX" (e não "Same person transfer - PIX") conta como gasto e infla o mês.
  2. Para ver as categorias que a Pluggy realmente usou, inclusive as excluídas:

     ```powershell
     uv run python -c "import sqlite3; c=sqlite3.connect('data/fin.db'); [print(r) for r in c.execute('select pluggy_category, count(*) from transactions group by 1 order by 2 desc')]"
     ```

  3. Divergência: se só algumas transações são suas (PIX para você mesmo, aplicação), crie uma regra que as leve para uma categoria excluída, por exemplo `uv run python -m fin regra add "PIX MATHEUS" "Transferência própria"` (vale também para o passado). Se a categoria inteira da Pluggy for sempre transferência própria ou pagamento de fatura, registre aqui e no spec para incluí-la em `EXCLUDED_FROM_SPENDING`.

## 7. Antes do fim do trial

Testar se dá para refazer **Connect Account** de um item depois que o trial acabar (ou ao menos se o dashboard ainda deixa mexer nos conectores). Se não der, a renovação anual exigirá nova Development Application ou outro caminho. Registre o resultado aqui e no spec (seção 11).

<a id="renovacao"></a>

## 8. Renovação anual

Marque no calendário 11 meses após a conexão. `fin status` mostra a validade do consentimento ("Consentimento até DD/MM/AAAA") e avisa (AVISO) a partir de 30 dias antes.

1. **Antes**, anote os números de referência:

   ```powershell
   uv run python -m fin gastos --mes AAAA-MM   # mês anterior completo
   uv run python -m fin saldo --json           # conte as contas
   ```

2. Reautorizar o consentimento no app do banco e em meu.pluggy.ai.
3. Refazer o **Connect Account** no app Demo do dashboard.
4. Trocar o Item ID antigo pelo novo em `PLUGGY_ITEM_IDS` no `.env` (substituir, não acrescentar: os dois ativos ao mesmo tempo duplicam as contas).
5. Rodar `uv run python -m fin sync` e repetir os comandos do passo 1. **O total do mês anterior e o número de contas devem ser iguais aos de antes.** As chaves estáveis `conector:subtipo:final-da-conta` reaproveitam as contas existentes; se o banco reemitiu o cartão (final novo) ou o conector mudou, a conta vira outra e o histórico de 365 dias é coletado de novo nela.
6. `uv run python -m fin status`: uma linha `AVISO conta '...' do item inativo ... sem par em item ativo` indica esse caso (conta do item antigo, com transações no último ano, sem conta de mesmo subtipo e final no item novo). Se os números do passo 5 divergiram, anote e trate antes de confiar em `fin gastos`.

## 9. Import OFX (exceção)

Só quando a conexão Pluggy quebra e você precisa dos lançamentos de um período.

- Banco **já conectado pela Pluggy**: importe na conta existente, pelo ID que `fin saldo` mostra na primeira coluna (ou o campo `id` de `fin saldo --json`):

  ```powershell
  uv run python -m fin saldo
  uv run python -m fin import-ofx extrato.ofx --conta 3
  ```

  Assim a reconciliação marca como duplicata o que a Pluggy já trouxe (mesmo valor, data com até 2 dias de diferença).
- `--nova-conta NOME` só para contas **fora** da Pluggy. Usar `--nova-conta` para um banco que já está na Pluggy cria uma segunda conta e conta tudo em dobro.

## 10. Agendamento

```powershell
pwsh scripts\register-tasks.ps1
```

Cria a tarefa `fin-sync` (diária às 07:00 e no logon, roda depois se o PC estava desligado). Logs em `data\logs\sync-AAAA-MM-DD.log`, mantidos por 30 dias. Rodar de novo atualiza a tarefa; para remover: `pwsh scripts\register-tasks.ps1 -Unregister`. Teste manual: `Start-ScheduledTask fin-sync` e leia o log.

## Resultado (10/11/2026)

- Conexão pelo celular (no PC/Brave o Bradesco deu `Invalid request_uri not found`: link de autorização expirado ou reaproveitado).
- Os dois items vêm pelo conector **MeuPluggy (id 200)**, não 603/823. Consentimento até 10/11/2027.
- Saldo, limite e datas conferidos com os apps: ✔. Cartões vêm com final: ✔. PENDING aparece: ✔.
- Investimentos: 0 nos dois bancos, e está certo. O Invest Fácil do Bradesco é aplicação automática do saldo da corrente (só aparecem os rendimentos, "RENTAB.INVEST FACILCRED", na corrente); a poupança (Poupa Fácil) vem como conta `SAVINGS_ACCOUNT`.
- Pagamento de fatura pela corrente **não** vem como "Credit card payment": Bradesco usa "Credit card fees" ("GASTOS CARTAO DE CREDITO", "PROVISAO GASTO CART CRED") e Inter usa "Transfers" ("Pagamento Fatura", "Fatura cartão Inter"). Corrigido com 4 regras `fin regra add ... "Credit card payment"`; não dá para excluir as categorias inteiras (tarifa de cartão real e transferências de verdade cairiam junto).
- Pendente: testar Connect Account depois do fim do trial (~25/11/2026).
