# Fase 2 — Agentes + Telegram — Design

Data: 2026-11-10
Status: rascunho para aprovação
Base: [design geral](2026-11-07-assistente-financeiro-design.md) (este documento o
complementa e, onde diverge, prevalece) e fase 1 na `main` (coletor Pluggy → SQLite,
CLI `fin`).

## 1. Intenção e porquê

As IAs dos bancos são limitadas e, principalmente, **esperam Matheus perguntar**. O que
ele quer é o contrário: um assistente **automatizado que vem até ele** com o que
importa, organiza o dinheiro, acompanha metas e mostra números sobre investimentos — sem
ele abrir app nem digitar dados.

Situação real depois do dia 1 (10/11/2026): Bradesco (corrente, poupança, Visa) e Inter
(corrente, Gold) conectados, 12 meses de histórico, **nenhum investimento** além da
poupança e do Invest Fácil (aplicação automática da corrente). Gastos de
R$1,3–4,8 mil/mês. Grande parte do patrimônio está em corrente + poupança.

## 2. Objetivos

1. **Telegram como canal principal**, já nesta fase (antes era a fase 4): alertas,
   comandos rápidos e conversa livre com a IA.
2. **Vigia:** monitoramento diário por regras, que avisa só quando há algo.
3. **Organizador:** orçamento por categoria gerado do histórico (sem digitação),
   realizado vs. planejado, alerta de estouro.
4. **Calculista:** metas (criadas conversando no Telegram), aporte mensal e data
   provável, comparador de renda fixa (ex.: poupança vs. CDI vs. CDB vs. Tesouro, líquido
   de IR) com dados de mercado reais.
5. **Fechamento mensal** (Relator + Analista): resumo e gráficos no Telegram todo dia 1.
6. **Agentes também no Claude Code do PC** (subagentes do projeto), usando as mesmas
   ferramentas de leitura.

**Sucesso:** num dia normal, no máximo uma mensagem (o resumo das 20h, se houver algo);
Matheus cria e ajusta metas e orçamento só conversando; todo número que o bot mostra vem
do SQLite ou de fonte citada.

## 3. Não-objetivos

- Leitor de Gmail (estava na fase 2 do design geral): **adiado**. Servia a notas e
  informes de investimento, que Matheus hoje não tem. *(chamada minha)*
- Painel PWA (fase 3) — continua depois.
- Funcionalidades de carteira de investimentos da seção 6.5 do design geral (raio-X,
  renda variável/IR, backtest, rebalanceamento, Tesouro MaM): ficam para quando houver
  carteira. Nesta fase entram só o **comparador de renda fixa** e as **metas**.
- Mover dinheiro, recomendar "compre X" — continua fora (design geral §3).

## 4. Anti-objetivos (falha mesmo se funcionar)

- **Bot barulhento:** mensagens demais → Matheus silencia o chat → o assistente morre.
- **IA gravando dados sozinha.** Toda escrita passa por botão de confirmação (§6.3).
- Bot respondendo a alguém além do `chat_id` do Matheus.
- Número inventado pela IA: cálculo é sempre código Python testado; a IA explica.
- Dados saindo para serviços além dos aprovados (Pluggy, Claude, Telegram; fontes
  públicas de mercado só **recebem** consultas sem dado pessoal).
- Custo recorrente novo.

## 5. Restrições

- Tudo roda neste PC Windows 24h (já há a tarefa `fin-sync` às 07:00 + logon).
- **Atualização dos dados é diária**, não em tempo real: o Meu Pluggy atualiza a cada
  ~24h. "Aviso na hora" significa "logo após a coleta da manhã".
- Bot sem endpoint público: **long polling** do Telegram, nunca webhook.
- IA = `claude -p` local (assinatura atual). Cada pergunta consome limite de uso do
  plano.
- Executáveis gerados pelo uv são bloqueados pelo Controle de Aplicativo do Windows:
  tudo roda como `uv run python -m ...`.
- Segredos novos (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`) só no `.env`.

## 6. Decisões do "como"

### 6.1 Entregas, em ordem *(ordem é chamada minha)*

| # | Entrega | Pronto quando |
|---|---|---|
| E1 | **Bot + Vigia:** bot com allowlist, comandos `/saldo /gastos /faturas /status /ajuda`, regras do Vigia, envio imediato/resumo diário/silêncio noturno, botão "Normal, não avisar mais" | Matheus recebe o primeiro resumo real |
| E2 | **Conversa livre + escrita confirmada + Organizador:** pergunta livre via `claude -p`, propostas com botão Salvar/Cancelar, orçamento automático, `/orcamento`, alerta de estouro, regra de categoria pelo chat | Matheus ajusta um orçamento conversando |
| E3 | **Calculista:** dados de mercado (CDI, Selic, IPCA, Focus, Tesouro), comparador de renda fixa, metas pelo chat, `/metas`, projeção com faixas | Matheus cria uma meta conversando e vê aporte/data |
| E4 | **Fechamento mensal:** Relator (gráficos locais) + Analista (texto via `claude -p`), todo dia 1 | Chega o fechamento de um mês real |

Cada entrega é mergeável e útil sozinha. Se o dia 1/12 chegar antes da E4, não há
fechamento de novembro — aceitável.

### 6.2 Telegram (decidido por Matheus: entra agora, com valores reais)

- Bot criado por Matheus no BotFather (passo manual único, num roteiro como o
  `dia-1.md`). Responde **só** ao `TELEGRAM_CHAT_ID`; qualquer outro chat é ignorado em
  silêncio.
- Processo do bot fica sempre no ar (sobe no logon, reinicia se cair). Mensagens a enviar
  passam por uma **fila no SQLite** (outbox): se a rede ou o Telegram falhar, reenvia
  depois; nenhuma mensagem se perde nem sai duplicada.
- Valores reais permitidos; **nunca** CPF, número completo de conta/cartão (só final),
  tokens.
- Na conversa livre o bot **lembra a conversa do dia** (para refinar uma meta em várias
  mensagens) e começa do zero no dia seguinte. *(chamada minha)*

### 6.3 Escrita só com confirmação (decidido por Matheus)

A IA que conversa no Telegram **só lê**. Quando a conversa leva a uma mudança, a IA gera
uma **proposta**; o bot mostra o resumo com botões **Salvar / Cancelar**; só o toque em
Salvar executa a gravação, feita pelo **código do bot**, não pela IA.

Vale para tudo que muda dados: criar/editar/apagar meta, ajustar orçamento de categoria,
criar regra de categoria, silenciar um tipo de alerta. Propostas não confirmadas expiram
em 24h. *(prazo é chamada minha)*

Motivo: descrições de transações e conteúdo da web são texto não confiável (injeção de
prompt); a proteção do design geral §7 continua valendo.

### 6.4 Vigia (padrões são chamada minha — Matheus "não sabe ainda"; ajustáveis depois pelo bot)

Roda depois de cada coleta, sem IA. Cada alerta tem uma chave de deduplicação: o mesmo
fato nunca é avisado duas vezes.

| Regra | Quando dispara | Envio |
|---|---|---|
| Conexão com o banco | `fin status` com ERRO, ou AVISO de consentimento (≤30 dias, no máximo 1x/semana) | imediato, inclusive à noite |
| Cobrança duplicada | mesmo valor, mesma conta, descrição igual (comparação `fold`), até 3 dias de distância, que não seja parcela | imediato |
| Gasto fora do padrão | **por transação**: saída maior que 3× a mediana das transações da mesma categoria nos últimos 6 meses **e** acima de R$300 | resumo; imediato se acima de R$1.000 |
| Fatura vencendo | vence em ≤3 dias, uma vez por fatura | imediato |
| Assinatura nova | mesmo estabelecimento, valor parecido (±10%), em 2 meses seguidos, pela primeira vez | resumo |
| Categoria estourando o orçamento (E2) | realizado do mês ≥ 100% do orçado | resumo |
| Lançamento estranho | estorno sem compra correspondente, tarifa/juros/multa bancária, IOF | resumo |

- **Resumo diário às 20h**, só se houver algo. Dia sem novidade = sem mensagem.
- **Silêncio das 22h às 7h**; o que cair nesse horário espera até 7h (exceto conexão).
- Todo alerta tem o botão **"Normal, não avisar mais"**: grava uma supressão por
  regra + alvo (estabelecimento, categoria ou conta), sem precisar de confirmação extra
  (o próprio toque é a confirmação).
- Thresholds e horários ficam em configuração, alteráveis pelo chat (com confirmação).
- **Primeira execução:** o histórico existente (12 meses) vira **base silenciosa** —
  nada dele gera alerta. Em vez disso, o Vigia manda **uma única mensagem de
  inventário**: as recorrências/assinaturas que já existem, com valor mensal e total no
  ano, ordenadas pelo custo (atende "assinaturas esquecidas" do design geral §2.5 sem
  inundar o chat). Daí em diante, só fatos novos. *(chamada minha)*

### 6.5 Organizador

- **Orçamento automático:** por categoria, a mediana dos gastos dos últimos 6 meses
  completos (mesma regra de exclusões do `fin gastos`). Matheus não digita nada; só
  ajusta, se quiser, pelo chat. *(mediana de 6 meses é chamada minha)*
- Ajustes manuais sobrescrevem o automático daquela categoria até serem desfeitos.
- `/orcamento` mostra realizado vs. orçado do mês atual; alerta de estouro vai pelo
  Vigia.
- Na conversa, responde "onde estou gastando mais que o normal" com os números do banco.

### 6.6 Calculista

- **Dados de mercado** locais, atualizados 1x/dia e guardados no SQLite: CDI, Selic, IPCA
  e TR (SGS do BCB), expectativas do Focus, taxas do Tesouro. Bibliotecas do design
  geral §6.4 (python-bcb, tesouro_direto_br) ou as fontes públicas por trás delas.
- **Comparador de renda fixa:** poupança, CDB/RDB (% do CDI), LCI/LCA (isento), Tesouro
  Selic/IPCA+/Prefixado e fundo DI, pelo **retorno líquido**: IR regressivo, IOF,
  isenções, come-cotas, taxa de custódia. Inclui o **retrospectivo**: "o que a poupança
  rendeu nos últimos 12 meses vs. o que o mesmo saldo teria rendido em X".
  As regras tributárias e de custódia vigentes devem ser conferidas na fonte oficial e
  citadas no código/teste.
- **Metas** (criadas pelo chat, com confirmação): nome, valor alvo, prazo, prioridade e
  quais contas contam para ela. Progresso = saldo dessas contas distribuído entre as
  metas por ordem de prioridade (a primeira meta é preenchida primeiro). *(modelo de
  progresso é chamada minha; Matheus vai definir metas e valores conversando)*
- **Saldo disponível de uma conta corrente** para metas e comparador = saldo menos as
  faturas em aberto dos cartões (o dinheiro que já tem destino não conta). *(chamada
  minha)*
- **Rendimento do dinheiro onde ele está** = o **observado** nos dados: poupança pelos
  créditos de rendimento; corrente Bradesco pelos créditos do Invest Fácil
  ("RENTAB.INVEST FACILCRED", ~R$2–5/mês em 2026, ou seja, quase todo o saldo da corrente
  está praticamente parado); corrente Inter ≈ 0. Investimentos que surgirem usam o
  indexador deles.
- Para cada meta: **aporte mensal necessário** e **data provável**, com faixas
  otimista/base/pessimista (Monte Carlo sobre CDI/IPCA partindo do Focus), em reais de
  hoje. A projeção principal usa o **rendimento observado** das contas da meta; ao lado,
  sempre a mesma projeção "se esse dinheiro rendesse X" para os produtos do comparador
  (ex.: Tesouro Selic, CDB 100% CDI) — mostrando a diferença em reais e meses, sem
  escolher um produto. *(chamada minha: evita supor que ele já investiu e evita
  recomendar)*
- `/metas` lista metas, progresso, aporte e data.
- Fronteira da CVM (design geral §6.5): mostra números, premissas e fontes; não manda
  comprar nada.

### 6.7 Fechamento mensal (Relator + Analista)

- Dia 1, depois da coleta da manhã. Primeiro o código calcula todos os números do mês
  (entradas, saídas, por categoria, orçamento, variação vs. mês anterior, metas,
  comparador sobre o saldo parado). Depois o `claude -p` escreve um texto curto
  explicando, **só com esses números** e ferramentas de leitura.
- Gráficos gerados **localmente** (PNG) e enviados no Telegram: fluxo do mês
  (entradas × saídas), gastos por categoria vs. orçamento, progresso das metas.
- Se o `claude -p` falhar, o fechamento sai mesmo assim, só com números e gráficos.
- O relatório fica guardado no SQLite (para o painel da fase 3).
- O Analista pode usar busca na web para contexto de mercado **só no fechamento**; a
  conversa livre não acessa a web. *(chamada minha)*

### 6.8 Como a IA acessa os dados

Uma camada única de **ferramentas somente leitura** sobre o SQLite e os dados de mercado
(consultas, simulações do Calculista, geração de proposta), usada por:

- o `claude -p` do bot (conversa livre e fechamento), com **todas** as outras
  ferramentas desligadas (sem Bash, sem escrita de arquivo, sem web na conversa livre);
- os subagentes do Claude Code no PC (Vigia, Organizador, Calculista, Analista,
  Relator), para Matheus conversar com cada um quando estiver no computador.

Gerar uma proposta (§6.3) é a única "escrita" exposta à IA, e ela só cria um pedido
pendente que nada faz até o botão ser tocado.

**Subagentes do PC** também ficam restritos a essas ferramentas de leitura (sem Bash,
sem escrita), porque leem as mesmas descrições não confiáveis. Uma proposta feita no PC
vai para o Telegram e é confirmada lá pelo mesmo botão — um único caminho de gravação.
Para mexer no código ou no banco à mão, Matheus usa o Claude Code normal, não esses
subagentes. *(chamada minha)*

## 7. Segurança (além do design geral §7)

- Allowlist do `chat_id`; token só no `.env`; nunca em log.
- O que vem do Telegram é texto do Matheus, mas o que a IA lê no banco (descrições) e na
  web não é confiável → IA sem ferramentas de escrita/execução, escrita só por botão.
- Propostas exibem exatamente o que será gravado, antes do Salvar.
- Limite de uso da conversa livre (ex.: N perguntas por hora) para não esgotar a cota do
  plano Claude num loop. *(valor é do builder)*

## 8. Deixado para o builder

Biblioteca do bot; como manter o bot no ar no Windows (Agendador vs. NSSM); formato
exato da camada de ferramentas (MCP local mínimo vs. CLI com saída JSON); schema das
tabelas novas (alertas, supressões, outbox, propostas, orçamentos, metas, mercado,
relatórios); texto exato das mensagens; biblioteca de gráficos; estratégia de testes
(Telegram e `claude -p` simulados nos testes); como o Vigia acha "mesmo
estabelecimento"; limite de uso da conversa livre; roteiro manual de criação do bot.

## 9. Incertezas conhecidas

- Quanto do limite do plano Claude cada pergunta livre consome — medir na E2.
- Qualidade da categoria da Pluggy para "assinatura": a regra de assinatura nova depende
  de reconhecer o mesmo estabelecimento em descrições que variam.
- Bibliotecas de mercado (python-bcb, tesouro_direto_br) podem ter mudado de API; o
  builder confirma antes de depender delas.
