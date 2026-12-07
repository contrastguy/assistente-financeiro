# E7 — Perfil, carteira sugerida e plano de aportes

Data: 07/12/2026. Pedido do usuário: "quero poder investir e que você me indique uma carteira
diversificada baseada no meu perfil, lá no Telegram, e automatizar esse processo com a minha
permissão". Investe pelo Bradesco e por outra corretora ainda não escolhida.

## Decisões

| # | Decisão |
|---|---|
| D1 | O não-objetivo "recomendar compre X" cai (spec §3). Ordem automática em corretora continua fora: não há API de ordens para pessoa física (pesquisa de 07/12/2026 repassada pelo orquestrador). |
| D2 | Quem decide a carteira é **código** (`src/fin/invest/`), por tabela de perfil e ajustes. A IA só explica; não escolhe produto. |
| D3 | Perfil: 5 perguntas, 0–3 pontos cada. 0–5 conservador, 6–10 moderado, 11–15 arrojado. Travas: "vendo tudo" ou prazo < 2 anos → conservador; prazo de 2 a 5 anos → no máximo moderado. Grava só no botão Salvar. |
| D4 | Ordem do dinheiro: (1) reserva de 6 meses, (2) metas com prazo de até 24 meses, (3) carteira de longo prazo. |
| D5 | Aporte rebalanceia sem vender: o valor vai para as classes abaixo do alvo, na proporção da falta. |
| D6 | Produtos: Tesouro (CSV do Tesouro Transparente, já usado) e três ETFs de índice amplo — BOVA11 (Ibovespa), ACWI11 (MSCI ACWI), XFIX11 (IFIX). Nenhuma ação ou FII isolado. CDB/LCI/LCA entram como **critério**, nunca produto. |
| D7 | Preço dos ETFs: arquivo diário oficial da B3 (COTAHIST), público e sem cadastro. A brapi, citada no pedido, exige chave de uma conta que só o usuário pode criar para ETFs e FIIs. |
| D8 | Execução: o usuário compra; o bot manda o checklist, registra "Feito" e confere na coleta da Pluggy. Nenhum login nem automação de site. |
| D9 | Envio mensal do plano é opcional, ligado por botão (`/investir auto 500`), e sai depois do fechamento. |
| D10 | Banco: só tabelas novas, com backup automático antes de criá-las. |

## Alocação-alvo de longo prazo (%)

| Perfil | Pós | IPCA+ | Prefixado | FIIs | Ações BR | Exterior |
|---|---|---|---|---|---|---|
| Conservador | 60 | 30 | 10 | 0 | 0 | 0 |
| Moderado | 35 | 30 | 10 | 10 | 10 | 5 |
| Arrojado | 15 | 25 | 5 | 15 | 25 | 15 |

Ajuste por prazo: menos de 2 anos → 100% pós; de 2 a 5 anos → risco (FIIs + ações + exterior) no
máximo 20%, e o excesso vai para o pós.

São parâmetros de projeto (escolha de quem implementou, para revisão do usuário), não fruto de
otimização nem de backtest.

## Etapas (TDD)

1. `market/b3.py` + tabela `market_quotes` + fonte `b3` na atualização diária.
2. `invest/profile.py`, `invest/allocation.py`.
3. `invest/products.py`, `invest/plan.py` (montar, guardar, aprovar, ajustar, checklist, conferir).
4. `invest/portfolio.py` (classificar o que a Pluggy trouxer; raio-X).
5. `telegram/invest.py`: `/perfil`, `/carteira`, `/investir`, botões.
6. Vigia confere os itens "Feito"; fechamento dispara o plano mensal.
7. Prompt da conversa, ajuda, docs, spec; exemplo sobre cópia do banco real.

## Fora desta entrega

Rentabilidade XIRR/TWR contra índices e apoio à declaração de IR (resto do §6.11); ações e FIIs
individuais; fundos, previdência, cripto, crédito privado; venda para rebalancear.
