# Assistente Financeiro Pessoal — Design

Data: 2026-11-07
Status: rascunho para aprovação

## 1. Intenção e porquê

Matheus quer um assistente financeiro pessoal que substitua apps pagos como o Pierre
(R$39–199/mês), feito e controlado por ele. Hoje o dinheiro está em **Bradesco** e
**Inter**, acompanhado "às vezes pelos apps e de cabeça" — não existe visão
consolidada. As duas prioridades declaradas são **organização** e **investimentos**,
com objetivos de **curto, médio e longo prazo** (valores e prazos serão definidos
depois, dentro do próprio assistente).

Inspiração explícita: a ideia de **vários agentes, cada um com uma tarefa** (no Pierre:
um vigia anomalias diário, um analisa tendências quinzenal, um projeta e rebalanceia
mensal). O ponto fraco do Pierre, segundo reviews, é não fazer orçamento/planejamento
mensal — aqui isso é central.

## 2. Objetivos

1. Consolidar contas, cartões e investimentos de Bradesco e Inter num só lugar,
   atualizado automaticamente, com gastos categorizados.
2. Orçamento mensal por categoria e acompanhamento de realizado vs. planejado.
3. Metas de curto/médio/longo prazo, com quanto aportar por mês e projeção de quando
   cada meta é atingida (usando CDI/IPCA reais).
4. Análise de investimentos: carteira atual, comparação com CDI/IPCA, pesquisa de
   produtos (renda fixa, Tesouro, B3/FIIs) e cenário.
5. Monitoramento ativo: anomalias, assinaturas esquecidas, cobranças duplicadas,
   faturas vencendo, metas atrasadas.
6. Acesso pelo PC e pelo **celular sem depender de sessão aberta do Claude**.

### Princípio: zero entrada manual

Decisão de Matheus: **nada deve depender de ele digitar dados**. Toda fonte tem que ser
automática; trabalho manual só em casos especiais (exceção, não fluxo). Quando uma fonte
automática falha, o primeiro fallback também deve ser automático; o manual é o último
recurso e o assistente deve avisar quando cair nele.

## 3. Não-objetivos

- Não move dinheiro: sem iniciação de pagamento, sem ordens de compra/venda,
  sem integração com login de corretora. Só leitura.
- Não é multiusuário nem produto: uso exclusivo do Matheus (o plano gratuito do
  Meu Pluggy só permite isso; abrir para terceiros = uso comercial pago).
- Não substitui assessor credenciado (CVM): entrega análise e simulação, a decisão é
  dele.
- Não precisa de app nativo de loja; PWA basta.

## 4. Anti-objetivos (falha mesmo se funcionar)

- Dados financeiros saindo da máquina para serviços além dos aprovados:
  Pluggy (coleta), Claude (perguntas dele + fechamento mensal agendado) e Telegram
  (bot com valores reais — **aprovado por Matheus**, ciente de que bots não têm
  criptografia ponta a ponta). Nada de painel hospedado em nuvem, gráficos
  renderizados em servidor de terceiros, etc.
- Custo recorrente além da assinatura Claude que ele já tem.
- Painel ou bot acessível pela internet pública.
- Credenciais (Pluggy, Telegram) em repositório ou em texto em log.
- Assistente que "inventa" números: todo valor exibido vem do banco local ou de
  fonte citada.

## 5. Restrições

- **Máquina:** este PC Windows 11 roda tudo 24h (coleta, bot, painel). PC desligado =
  serviços parados; ao voltar, a coleta se atualiza sozinha (o Pluggy guarda os dados).
  Configurar energia para não suspender.
- **Open Finance:** pessoa física não acessa a API do Open Finance direto. Caminho
  escolhido: **Meu Pluggy** (meu.pluggy.ai), gratuito para uso pessoal, até 5 conexões
  do mesmo CPF, atualização a cada 24h, só leitura. API REST: `/accounts`,
  `/transactions`, `/investments`, `/bills`, autenticada por `client_id`/`client_secret`.
- **Trial de 15 dias do dashboard Pluggy:** só dá para adicionar ou alterar conectores
  enquanto o trial está ativo. Bradesco e Inter precisam ser conectados no **primeiro
  dia** do trial, e o trial só deve ser iniciado quando o coletor estiver pronto para
  validar os dados.
- **Plano B de dados:** importação manual de OFX/CSV dos internet bankings.
- Sem custo extra: IA via Claude Code com a assinatura atual (interativo ou `claude -p`).

## 6. Decisões do "como" (tomadas na conversa)

### 6.1 Arquitetura

```
Meu Pluggy (Bradesco, Inter) ──► Coletor (agendado, diário) ──► SQLite local
OFX/CSV (plano B) ─────────────►            │
                                            ├──► Painel web PWA (via Tailscale)
brapi / python-bcb / Tesouro / yfinance ──► ├──► Bot Telegram (alertas + comandos)
                                            └──► Agentes Claude Code (análise)
```

### 6.2 Agentes (subagentes do Claude Code, no projeto)

| Agente | Função | Ritmo |
|---|---|---|
| Coletor | sincroniza Pluggy, normaliza, categoriza | diário (determinístico, sem IA) |
| Vigia | anomalias, assinaturas, duplicadas, faturas vencendo | diário |
| Organizador | orçamento mensal, realizado vs. planejado, onde cortar | sob demanda + fechamento mensal |
| Calculista | projeções, aporte por meta, juros compostos com CDI/IPCA reais | sob demanda + mensal |
| Analista de investimentos | carteira, comparação com benchmarks, pesquisa de produtos e cenário (web + MCPs) | sob demanda + mensal |
| Relator | gráficos e relatórios para o painel | junto dos demais |

**Modelo híbrido (decidido por Matheus):**

- **Todo dia, sem IA:** coleta, categorização básica e regras do Vigia (duplicada,
  valor acima do padrão, assinatura recorrente nova, fatura vencendo, meta atrasada)
  são **código determinístico**. Disparam alertas no Telegram.
- **1x por mês, IA agendada:** um `claude -p` roda o fechamento mensal
  (Organizador + Calculista + Analista + Relator), com ferramentas somente leitura,
  e grava o relatório numa tabela do SQLite, exibido no painel e resumido no Telegram.
- **Sob demanda:** todo o resto — Claude Code interativo ou pergunta livre no bot.

A coluna "Ritmo" acima vale nesse sentido: "diário" = regra sem IA; "mensal" = o
fechamento agendado.

### 6.3 Interfaces

| Uso | Como | IA? |
|---|---|---|
| Conversa completa | Claude Code no PC; no celular via Remote Control quando quiser | sim |
| Ver saldos, gastos, metas, gráficos | Painel web PWA servido do PC, acessível só pela tailnet do **Tailscale** | não |
| Alertas | Bot Telegram envia mensagem quando o Vigia acha algo, **com valores reais** | não (texto do alerta gerado por regra) |
| Comandos rápidos (`/saldo`, `/gastos`, `/metas`, …) | Bot consulta SQLite direto, **com valores reais** | não |
| Pergunta livre no Telegram | Bot repassa para `claude -p` local com ferramentas restritas | sim |

### 6.4 Ferramentas externas aprovadas

- **brapi.dev MCP oficial** (`claude mcp add --transport http brapi https://brapi.dev/api/mcp/mcp`) — B3, FIIs, dividendos, Selic. Plano gratuito.
- **python-bcb** (wilsonfreitas, MIT) — SGS (CDI/Selic/IPCA), Focus, PTAX. Sem chave.
- **tesouro_direto_br** (rafa-rod, MIT) — preços e taxas do Tesouro.
- **yfinance-mcp** (`yfmcp`, narumiruna, MIT) — ações globais e `.SA`; API não oficial, pode quebrar.
- Skills já instaladas **dataviz** e **xlsx** para gráficos/planilhas locais.
- Opcional: **anthropics/financial-services** só pelas skills de DCF/modelagem.

### 6.5 Análise e simulação de investimentos

Pedido de Matheus: ter noção real do que fazer com o dinheiro usando matemática e
gráficos, sem burlar a CVM.

**Fronteira:**
- A regulação da CVM vale para quem analisa ou recomenda investimentos a terceiros como
  serviço. Uma ferramenta pessoal que calcula sobre os próprios dados de Matheus não
  está nesse escopo.
- Mesmo assim, o assistente **mostra números, cenários e trade-offs**. Não dá ordem de
  "compre X". A decisão é sempre dele.
- Toda simulação mostra premissas e fontes. Retorno histórico é rotulado como não
  garantia de retorno futuro.

**Regra técnica:** todo cálculo roda em **código Python testado** (numpy/pandas), nunca
de cabeça pela IA. A IA escolhe a simulação, explica o resultado e pesquisa contexto.
Os números vêm do código.

**Funcionalidades:**

| Grupo | O que faz |
|---|---|
| Comparador de renda fixa | CDB, LCI/LCA, Tesouro Selic/IPCA+/Prefixado, fundos DI e poupança comparados pelo **retorno líquido**: IR regressivo, IOF, isenções, come-cotas, taxa de custódia. Responde "esse CDB de 105% do CDI de 2 anos rende mais que a LCA de 90%?" |
| Projeção de metas | Aporte mensal necessário e data provável por meta. Faixas otimista/base/pessimista com **simulação Monte Carlo** sobre CDI/IPCA, partindo das expectativas do Focus/BCB |
| Raio-X da carteira | Rentabilidade real (XIRR/TWR) contra CDI, IPCA, Ibovespa e IFIX. Concentração por classe, emissor e vencimento. Liquidez (quanto vira dinheiro em D+0, D+30, só no vencimento). **Exposição ao FGC** (limite por instituição/CPF) |
| Simulador "e se" | "Se eu cortar R$X de assinaturas e investir, quanto tenho em 5/10/20 anos?", com gastos reais do banco de dados como base. Inflação descontada (valor em reais de hoje) |
| Reserva de emergência | Quantos meses de custo de vida real a reserva cobre, e onde ela está (liquidez e risco) |
| Tesouro / marcação a mercado | Quanto ganha ou perde ao vender antes do vencimento se os juros subirem ou caírem (duration). Explica oscilações do IPCA+ e do Prefixado |
| Renda variável | Preço médio, dividend yield histórico, proventos recebidos, **IR**: isenção de R$20k/mês em ações, cálculo do DARF, compensação de prejuízo |
| Backtest | Comparações históricas, ex.: "aportar R$500/mês em ETF de Ibovespa vs CDI nos últimos 10 anos". Rótulo "histórico, não previsão" |
| Rebalanceamento | Matheus define a alocação alvo (ex.: 60% RF / 30% RV / 10% internacional). O assistente calcula quanto aportar em cada classe para voltar ao alvo. É matemática sobre o alvo dele, não recomendação |
| Aposentadoria / independência | Patrimônio necessário para renda X em reais de hoje, com taxa de retirada sustentável e cenários |
| Declaração de IR | Consolida informes e posições de 31/12 em "Bens e Direitos" e rendimentos isentos/tributáveis, para facilitar a declaração anual |

**Gráficos:** evolução patrimonial, cone de projeção das metas (faixas de Monte
Carlo), alocação atual vs. alvo, comparativo de retorno líquido entre produtos,
fluxo mensal (entradas, gastos, aportes). Ficam no painel e são gerados localmente.

**Dados de mercado:**
- python-bcb: CDI, Selic, IPCA, Focus.
- tesouro_direto_br: taxas e preços do Tesouro.
- brapi: B3, FIIs, dividendos.
- yfinance: índices e ativos globais.

**Quem faz:**
- O **Calculista** executa as simulações.
- O **Analista** interpreta, pesquisa contexto (notícias, cenário, características do
  produto) e aponta riscos.
- O **Relator** gera os gráficos.
- O fechamento mensal (IA agendada) inclui: raio-X da carteira, progresso das metas,
  desvio do alvo de alocação e alertas de vencimentos próximos.

### 6.6 Ferramentas rejeitadas

antvis/mcp-server-chart (renderização remota — dados sairiam da máquina);
cyanheads/brapi-mcp-server (outro domínio); MCPs de B3/BCB sem histórico (0★);
qualquer MCP que peça login de corretora; ai-hedge-fund / TradingAgents (apps de
estudo, muitas chaves pagas); Belvo e demais agregadores B2B (pagos).

## 7. Segurança

- Segredos (`PLUGGY_CLIENT_ID`, `PLUGGY_CLIENT_SECRET`, `TELEGRAM_BOT_TOKEN`) fora do
  repositório; `.env` no `.gitignore` ou cofre do Windows. Nunca logados.
- Bot Telegram responde **apenas** ao `chat_id` do Matheus (allowlist); qualquer outro
  é ignorado sem resposta.
- Painel escuta só em `localhost`/interface do Tailscale; sem porta aberta no roteador.
- **Injeção de prompt:** descrições de transações e conteúdo da web são texto não
  confiável. O `claude -p` acionado pelo bot roda com ferramentas **somente leitura**
  (consulta ao SQLite, MCPs de mercado), sem Bash, sem escrita, sem rede arbitrária.
- Banco SQLite fica no disco local; backup local é responsabilidade do builder propor.

## 8. Fases sugeridas

1. **Dados:** coletor Pluggy (incluindo investimentos e saúde das conexões) + schema
   SQLite + import OFX de exceção + CLI de consulta. Leitor de Gmail entra na fase 2. Matheus **ainda não tem conta** no Meu Pluggy nem no
   dashboard: a fase 1 é construída contra o **sandbox/conector de teste da Pluggy**
   (ou só a documentação, se o sandbox exigir iniciar o trial). A fase termina com um
   **roteiro de validação do dia 1** pronto: criar conta, iniciar trial, conectar
   Bradesco e Inter, rodar o coletor e checar contas, cartões, faturas e investimentos
   — tudo no mesmo dia.
2. **Agentes no Claude Code:** Vigia, Organizador, Calculista, Analista, Relator +
   MCPs/libraries de mercado.
3. **Painel PWA + Tailscale.**
4. **Bot Telegram:** alertas, comandos, pergunta livre via `claude -p`.
5. **Análise e simulação (seção 6.5):**
   - Ordem de valor sugerida: comparador de renda fixa e simulador "e se" primeiro
     (úteis mesmo antes dos dados reais); depois raio-X da carteira e projeção de
     metas; depois o resto.
   - Pode começar em paralelo com a fase 2, porque o comparador e o "e se" só precisam
     de dados de mercado.
6. **Metas:** Matheus define objetivos, valores e prazos dentro do assistente.

## 9. Chamadas minhas (Claude) — revisar

- **Local:** `H:\Projetos-contrastguy\assistente-financeiro\`, repositório git próprio
  com identidade pessoal (contrastguy).
- **Stack:** Python 3.12 + `uv` em tudo (coletor, bot, painel), porque as bibliotecas de
  dados BR são Python. Painel servido pelo mesmo backend (FastAPI + templates + Chart.js
  ou equivalente), sem build de frontend separado.
- **R (liberado por Matheus, opcional):**
  - O núcleo (coletor, bot, painel, simulações do fechamento) fica **só em Python**,
    para manter um único runtime e uma única suíte de testes.
  - R entra como ferramenta de **análise exploratória** do Analista/Calculista, via
    `Rscript` lendo o SQLite, quando o ecossistema dele for claramente melhor:
    PerformanceAnalytics (métricas de risco/retorno), rbcb (BCB), GetTDData (histórico
    do Tesouro).
  - Se uma análise em R virar rotina do fechamento mensal, ela é portada para Python ou
    ganha teste próprio.
  - Estado da máquina em 07/11: R **não instalado**, `uv` **não instalado**, Python
    3.14.2 presente. O builder instala `uv`, que gerencia o Python 3.12 do projeto. R
    só quando a primeira análise precisar.
- **Banco:** SQLite.
- **Agendamento:** Agendador de Tarefas do Windows (ou serviço via NSSM) para coletor,
  Vigia diário e bot.
- **Categorização:** usar a categoria que o Pluggy entrega como base + regras do usuário
  que sobrescrevem (ex.: "PIX para fulano = aluguel").
- **Fontes de dados, em ordem (pesquisa 07/11/2026, princípio zero entrada manual):**
  1. **Primária — Meu Pluggy, 2 Itens Open Finance:**
     - Inter (conector 823): conta, cartão, CDB/LCI/LCA, Tesouro, fundos, ações/FII/ETF.
     - Bradesco (603): conta, cartão, CDB/LCI/LCA, debêntures, fundos. Sem ações/Tesouro.
     - Coleta diária de `/accounts`, `/transactions`, `/bills`, `/investments` e
       `/investments/{id}/transactions`.
     - O Meu Pluggy é gratuito e não vence com o trial (doc oficial).
     - Conectores diretos (não Open Finance) do Bradesco foram descontinuados em 2026.
       O B3 CEI foi descontinuado em 2025.
  2. **Secundária automática — Gmail API** (conta do Matheus, leitura local):
     - Filtra e-mails de Inter/Bradesco/B3: notas de corretagem, informes de
       rendimentos, informes de previdência.
     - PDFs parseados (ex.: correpy para padrão Sinacor) e reconciliados contra o Pluggy.
     - Cobre o que o Open Finance não traz: **previdência** e eventuais lacunas.
  3. **Último recurso manual (exceção, 1–2x/ano):**
     - OFX/PDF dos bancos.
     - Export Excel da Área do Investidor B3.
     - Extrato Selic para o Tesouro.
     - Usado só quando uma conexão quebrar e enquanto não for reconsentida. O assistente
       avisa quando cair aqui.
  - Importação OFX existe com **deduplicação entre fontes** (mesma transação vinda de
    Pluggy, e-mail ou OFX conta uma vez), mas é exceção, não fluxo.
- **Saúde das conexões, automática:**
  - O consentimento Open Finance dura **1 ano**.
  - O coletor checa diariamente o status dos Items e o `consentExpiresAt`.
  - Alerta no Telegram 30 dias antes de vencer e imediatamente em
    `USER_AUTHORIZATION_EXPIRED` ou erro.
  - A renovação anual é o único passo manual previsto: reautorizar no app do banco e
    no meu.pluggy.ai. O assistente envia o passo a passo.
  - O `itemId` pode mudar na renovação; o coletor deve lidar com isso.
  - **Sem webhook do Pluggy:** exigiria endpoint público, o que viola o anti-objetivo.
    Usar polling.
- **Cadastro manual de posições:** só como exceção (ativo que nenhuma fonte cobre).
  Não é fluxo previsto.
- **Telegram com valores reais:** decisão de Matheus. Ainda assim, nada de CPF, número
  de conta/cartão completo ou tokens em mensagem.

## 10. Deixado para o builder

Schema exato, framework web e de bot, layout do painel, formato dos relatórios,
estratégia de testes, como empacotar os serviços no Windows, política de backup do
SQLite, como os agentes chamam os dados (CLI própria vs. MCP próprio mínimo).

## 11. Incertezas conhecidas

- Não está confirmado se `/investments/{id}/transactions` vem completo pelo conector
  MeuPluggy (o guia só mostra contas e transações) → validar no dia 1 do trial.
- Não está confirmado se o dashboard permite refazer o "Connect Account" de um Item
  renovado depois do trial (a doc sugere que sim) → validar antes do trial acabar.
- Não está confirmado se Inter e Bradesco mandam notas e informes por e-mail
  automaticamente ou só sob demanda → validar na fase 2 olhando a caixa do Gmail.
- correpy tem manutenção baixa (última versão 06/2024) → o builder avalia ou escreve
  um parser mínimo próprio.
- Os limites do plano gratuito da brapi não estão confirmados.
