# Fixtures Pluggy (fictícias)

## Divergências

Conferido em docs.pluggy.ai (07/11/2026) contra o plano:

1. `GET /accounts` e `GET /bills` SÃO paginados (`page/total/totalPages/results`), assim como `/investments`, `/investments/{id}/transactions` e `/transactions`. Tudo usa `_paginate` (`pageSize=500`). https://docs.pluggy.ai/reference/accounts-list , https://docs.pluggy.ai/reference/bills-list
2. `GET /transactions` está **deprecado e só existe até 2026-12-31**; o substituto é `GET /v2/transactions` com paginação por cursor. Este cliente usa o `/transactions` do plano; migrar antes do prazo. https://docs.pluggy.ai/reference/transactions-list
3. Datas de transação/investimento vêm como ISO UTC com ms (`2026-10-15T00:00:00.000Z`); `dueDate` de bill vem sem fuso (`2026-11-20T00:00:00`). A conversão para data local fica para a normalização.
4. Transação `type` observado: `CREDIT`/`DEBIT`; `status` documentado só como `POSTED`; `PENDING` aparece na fixture por exigência do plano (não confirmado na doc). O sinal de `amount` não é confiável (fixture `...0002`: DEBIT com amount positivo).
5. Unidade de `balance`/`creditLimit`: a doc não declara; o exemplo de accounts usa inteiros (120950), mas `amount` de transações usa reais decimais (-212.45). As fixtures usam reais decimais; normalização faz `Decimal(str(x))` * 100.
6. `USER_AUTHORIZATION_EXPIRED` **não aparece na doc**; os documentados são `USER_AUTHORIZATION_REVOKED`, `USER_AUTHORIZATION_NOT_GRANTED`, `USER_AUTHORIZATION_PENDING`. `item_expired.json` usa o código pedido pelo plano. Status do item: a doc só exemplifica `UPDATED` / `executionStatus: SUCCESS` (sem enumeração).
7. `isin` e `dueDate` existem no objeto Investment (página retrieve), não na de list. Tx de investimento: `amount`, `value`, `quantity`, `type` (BUY/SELL/TAX/TRANSFER/INTEREST/AMORTIZATION), `movementType` (CREDIT/DEBIT), `tradeDate`, `date`. https://docs.pluggy.ai/reference/investment-transactions-list
8. `/auth` devolve `{"apiKey": ...}` com body `clientId`/`clientSecret` (conforme o plano). A validade da apiKey não é documentada, por isso o cliente reautentica em 401.

Arquivos: `item.json`, `item_expired.json`, `accounts.json`, `transactions.json` (DEBIT normal, DEBIT com amount positivo, CREDIT, PENDING, parcela 3/10, descrição acentuada), `bills.json`, `investments.json` (um com isin; um só nome+dueDate), `investment_transactions.json`.
