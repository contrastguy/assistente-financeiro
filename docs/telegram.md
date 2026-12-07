# Roteiro do Telegram (bot + Vigia)

Passo a passo para ligar o bot do Telegram e o Vigia (avisos do que é novo no banco). Contexto no [spec](superpowers/specs/2026-11-10-fase-2-agentes-telegram-design.md).

> **Nunca cole o token do bot no chat** (nem com o Claude, nem em grupos, nem em issue). Quem tem o token controla o bot. Ele fica só no `.env`. Se vazar, gere outro no @BotFather com `/revoke`.

Todos os comandos usam `uv run python -m fin ...` (não `uv run fin`: o Controle de Aplicativo do Windows bloqueia o `fin.exe`).

## 1. Criar o bot

1. No Telegram, abra o **@BotFather** e mande `/newbot`.
2. Escolha um nome e um usuário terminado em `bot`.
3. O BotFather responde com o **token**. Copie direto para o `.env` (próximo passo).

## 2. Token no `.env`

```
TELEGRAM_BOT_TOKEN=<token do BotFather>
```

## 3. Descobrir o chat id

1. No Telegram, abra o seu bot e mande `/start`.
2. Rode:

   ```powershell
   uv run python -m fin telegram-chat-id
   ```

   Sai uma linha `ID  nome` por conversa. Se aparecer `Nenhuma mensagem`, mande `/start` de novo e repita.
3. Coloque o número no `.env`:

   ```
   TELEGRAM_CHAT_ID=<id>
   ```

O bot só responde a esse chat; mensagens de qualquer outro são ignoradas.

## 4. Base inicial do Vigia

```powershell
uv run python -m fin vigia
```

Na primeira vez cria a base inicial com o que já existe no banco e enfileira um inventário (não vem enxurrada de avisos do passado). Nada é enviado ainda: o bot entrega a fila.

## 5. Tarefas agendadas

```powershell
pwsh scripts\register-tasks.ps1
Start-ScheduledTask fin-bot
```

- `fin-sync`: coleta diária às 07:00 e no logon; depois do sync roda o `fin vigia` (mesmo se o sync falhou).
- `fin-bot`: sobe no logon, sem limite de tempo. Se o bot cair, o `scripts\run-bot.ps1` registra o código de saída no log e o sobe de novo em 30 s (o reinício da própria tarefa fica como segunda camada). Logs em `data\logs\bot-AAAA-MM-DD.log`.

Para remover as duas: `pwsh scripts\register-tasks.ps1 -Unregister`.

## 6. Conferir

1. O inventário chega no Telegram em poucos segundos.
2. Mande `/saldo` e confira a resposta.
3. Se não chegar nada, veja o log `data\logs\bot-*.log` mais recente (o log nunca contém o token).

Para rodar o bot no terminal, sem a tarefa, pare a tarefa antes (dois bots lendo o mesmo token dão erro 409 no Telegram e mandam mensagens repetidas):

```powershell
pwsh scripts\restart-bot.ps1 -Stop
uv run python -m fin bot
```

Ctrl+C encerra. Depois, para voltar ao normal: `Start-ScheduledTask fin-bot`. (Se esquecer de parar, o `fin bot` do terminal recusa: sai com código 3 dizendo que o bot já está em execução.)

### Parar e reiniciar o bot (e o fin-sync)

**Não use `Stop-ScheduledTask fin-bot` sozinho.** Ele mata só o `conhost.exe` da tarefa; a cadeia filha (`pwsh` → `uv` → `python` → `python`) fica órfã e continua rodando. Se uma tarefa nova subir, as duas instâncias disputam o `getUpdates` (erro 409 Conflict e mensagens repetidas).

```powershell
pwsh scripts\restart-bot.ps1             # para tudo e sobe de novo; confere que ficou uma instância só
pwsh scripts\restart-bot.ps1 -Stop       # só para (não sobe de novo)
pwsh scripts\restart-bot.ps1 -DryRun     # só lista o que seria parado, sem mudar nada
pwsh scripts\stop-sync.ps1               # para um fin-sync em andamento (sync, vigia, fechamento)
```

O `restart-bot.ps1` para a tarefa, acha todos os processos do bot pela linha de comando (supervisor `run-bot.ps1`, `uv`, `python`, `conhost`), mata a árvore e espera sumirem; depois sobe a tarefa e só diz `Bot no ar: PID ..., um supervisor (PID ...)` quando o `python` gravou o PID na trava e há exatamente um supervisor. Termina com código 1 e a lista dos processos se algo não parou ou o bot não subiu. O `stop-sync.ps1` faz o mesmo para o `fin-sync`, mas não inicia nada (o sync roda no horário; para coletar agora: `uv run python -m fin sync`).

Três camadas impedem duas instâncias:

1. **Trava no Python** (`src/fin/singleton.py`): `fin bot` segura `data\bot.lock` (e `fin sync`, `data\sync.lock`) enquanto vive; o sistema solta a trava quando o processo morre, mesmo com kill. O PID fica escrito no começo do arquivo. Quem encontra a trava ocupada sai com **código 3** ("já em execução"), antes de ler o token. Como o órfão segura a trava, uma segunda instância nunca sobe ao lado dele.
2. **Supervisor** (`run-bot.ps1`): com código 3, espera 5 s e tenta de novo (até 12 vezes, para o caso de a anterior estar sendo parada); depois desiste sem alarde. O `run-sync.ps1` com código 3 registra no log e termina sem rodar vigia nem fechamento (quem tem a trava cuida disso).
3. **Vigia do pai** (`lib-procs.ps1`): quando o script roda pela tarefa, uma thread confere a cada 5 s se o `conhost` pai ainda existe; se sumiu (o `Stop-ScheduledTask`, ou o fim da sessão), encerra a própria árvore e registra `conhost pai encerrado` no log. Em terminal interativo o vigia não age.

Nota: o bot que estiver rodando quando esta mudança for aplicada ainda é o código antigo (sem trava nem vigia). O primeiro reinício deve ser pelo `restart-bot.ps1`, que acha o processo antigo pela linha de comando.

Validar sem mexer na produção: `pwsh scripts\restart-bot.ps1 -DryRun` (lista a cadeia viva), e `uv run python -m pytest -q -W error tests\test_scripts_procs.py` (testes com tarefa agendada temporária e bot de mentira, marcados para nunca tocar no bot real).

## 7. Conversa livre e orçamento (E2)

- **Pergunta livre:** qualquer texto que não comece com `/` vai para a IA (`claude -p`, Sonnet, pela sua assinatura). Ela responde com os números do banco. Se precisar de mais transações do que o contexto traz (últimos 30 dias), pede uma consulta e o código a executa (2ª chamada). Cada resposta leva de 4 a ~15 s e consome ~US$ 0,04 de uso do plano; o limite é de **15 perguntas por hora e 60 por dia**.
- **Alterar algo:** a IA só propõe. O bot mostra o resumo exato (gerado pelo código) com **Salvar / Cancelar**. Só o toque grava. A proposta expira em 24 h. Vale para: ajustar o orçamento de uma categoria (vale todo mês até desfazer), voltar ao automático, criar regra de categoria (só para categorias que já existem) e criar vigia.
- **Correção de categoria que aprende:** diga "o ifood é Alimentação, não compras". A IA propõe uma regra com o trecho estável do estabelecimento e o resumo mostra o **efeito real**: quantos lançamentos dos últimos 12 meses mudam (e de onde), quantos já estão certos e quantos ficam como estão por uma regra mais específica, com exemplos. Ao salvar, vale ao histórico inteiro. **Precedência das regras de categoria** (mudou na E2): vence a regra de texto **mais específico** (mais longo); em empate de texto, a **mais recente** (a correção nova substitui a antiga). `fin regra add` segue a mesma ordem.
- **Conta ou cartão "não meu" / "compartilhado":** diga "o cartão da mãe não é meu" ou "a poupança é meio a meio". A IA propõe (0% = não é seu, 1–99% = compartilhado, 100% = volta ao normal), o resumo mostra o impacto no mês e só o botão grava. Conta "não meu" sai de gastos, orçamento (inclusive a mediana automática), vigias, avisos do Vigia e faturas a vencer; compartilhada conta só a sua parte nos gastos e no orçamento (a fatura continua inteira). Quando duas contas têm o mesmo nome (ex.: corrente e poupança do mesmo banco) o bot as distingue pelo tipo. `/saldo` marca as contas afetadas. Para um cartão adicional dentro da mesma conta, veja a seção 8 (E3: o final do cartão passou a ser guardado por transação).
- **Vigias (avisos que você cria):** peça na conversa, por exemplo "me avise se delivery passar de R$ 300 no mês" ou "me avise se eu gastar mais de R$ 50 no uber numa semana". A IA propõe, o bot mostra o resumo com o gasto até agora e **Salvar / Cancelar**. Depois de salvo, o Vigia avisa (uma vez por mês ou semana, depois da próxima coleta) quando o limite é ultrapassado. Limite mínimo R$ 10, no máximo 20 vigias, só categorias que já existem ou um trecho de descrição (3 a 60 caracteres). **`/vigias`** lista os seus, com o gasto atual, e um botão por vigia para remover.
- **`/orcamento [AAAA-MM]`:** gasto do mês contra o orçamento (automático = mediana dos 6 meses completos; `(ajustado)` = ajuste manual). O Vigia avisa no resumo quando uma categoria passa de **120%** (automático) ou **100%** (ajustado), uma vez por mês, só para orçamentos de pelo menos R$ 100.
- **Conexão com o banco:** o alerta urgente só sai na **2ª falha seguida** de coleta (falha de rede passageira espera o próximo sync). Alerta antigo de conexão que já voltou a OK é descartado antes de enviar.
- **Testar sem Telegram:** `uv run python -m fin ask "quanto gastei com restaurantes?"` mostra resposta, tokens e custo. Proposta feita assim vai para a fila do Telegram com os botões.

### Privacidade da conversa

Vai para a IA: saldos e faturas por nome de conta, gasto por categoria, orçamento e transações (data, valor, descrição, categoria, conta). Antes de sair, CPF/CNPJ (inclusive parcial), e-mail, telefone, chave PIX aleatória e números longos são trocados por `[cpf]`, `[email]`, etc. **Nunca** vão: token, `.env`, credenciais e ids da Pluggy, número ou final de conta/cartão. A IA roda sem nenhuma ferramenta (sem Bash, arquivos, web ou MCP) e sem herdar suas configurações do Claude Code. A conversa do dia fica no SQLite local (tabela `chat_messages`, apagada após 30 dias); o consumo, sem conteúdo, em `ai_calls`.

## 8. Calculista: mercado, metas, "e se" e reserva (E3)

- **Regra de ouro:** taxas, índices e cálculos vêm do **código**, nunca da memória da IA. A IA só escolhe o cálculo (comparar, "e se", reserva, metas); o código calcula e **anexa as premissas e a fonte com a data de cada número**. Percentual na resposta que não existe nos dados vira um aviso. É projeção sobre o cenário do Focus, não previsão nem recomendação de produto.
- **Dados de mercado** (gratuitos e públicos, com cache no SQLite): CDI, Selic, IPCA e TR (BCB/SGS), Focus (BCB/Olinda) e taxas do Tesouro Direto (Tesouro Transparente). O bot atualiza uma vez por dia (se o dado tem mais de 20 h); falha de rede mantém o cache e a resposta diz a idade. **`/mercado`** ou `fin mercado` mostram tudo com a data de cada fonte.
- **Comparador de renda fixa:** "vale mais CDB 110% do CDI ou LCI 90% para R$ 20 mil em 18 meses?". Retorno **líquido** (IR regressivo, IOF abaixo de 30 dias, custódia da B3): poupança, CDB/RDB, LCI/LCA, Tesouro Selic, IPCA+ e Prefixado (até o vencimento). Percentuais não informados usam exemplos (CDB 100%, LCI 90%), rotulados como tal. `fin comparar 10000 --meses 12 [--cdb 110] [--lci 90]`. Fundo DI com come-cotas **não entra** (falta taxa e prazo médio do fundo).
- **Metas pelo chat:** "quero juntar R$ 30 mil até dezembro de 2027 para uma viagem, usando a poupança". A IA propõe (nome, valor, prazo, aporte mensal opcional, prioridade, contas corrente/poupança), o bot mostra o resumo com o progresso e **Salvar / Cancelar**. O progresso é por prioridade (a meta 1 enche primeiro) sobre o saldo **disponível** (saldo menos faturas em aberto, rateadas entre as correntes). **`/metas`** (ou `fin metas`) mostra progresso, aporte necessário e data provável **com faixas** (Monte Carlo, 2000 trajetórias, em reais de hoje) e um botão 🗑 por meta.
- **"E se":** "e se eu guardar R$ 1.500 por mês no Tesouro Selic?" ou "e se eu cortar R$ 300 de restaurantes?" → 5/10/20 anos em reais de hoje, com faixa e a diferença contra o cenário atual; o corte é limitado à média real da categoria.
- **Reserva de emergência:** `fin reserva` ou na conversa. Meses cobertos = dinheiro de liquidez imediata (corrente + poupança, sem faturas em aberto) ÷ custo de vida (mediana mensal de 6 meses). O alvo de 6 meses é só referência; peça outro ("e para 12 meses?").
- **`/parcelas`** (ou `fin parcelas`): compras parceladas em andamento, parcelas restantes, quanto falta e o compromisso dos próximos 6 meses.
- **Cartão adicional "não é meu":** a Pluggy informa o final do cartão em cada transação, e o sync passa a guardá-lo (só daqui para a frente; o histórico antigo preenche conforme a Pluggy devolver as transações de novo). **`/cartoes`** mostra os cartões de cada conta (cartão 1, 2…, com os finais, gasto do mês e estabelecimentos). Diga "o cartão final 1234 não é meu" ou "o cartão 2 do Cartão X é da minha mãe": proposta com o gasto do mês antes/depois e **Salvar**. Peso do cartão vence o da conta. A IA **nunca vê o final**.
- **Gráficos:** o leque do "e se" e as barras de `/metas` são PNGs gerados localmente (sem dependência nova) e enviados como foto; se algo falhar, a resposta sai só em texto.
- **Ficou de fora (de propósito):** fechamento mensal (E4), marcação a mercado do Tesouro, aposentadoria, renda variável, fundos (E6), carteira (E7), Pierre Computer (E8).
- **Pendência para você:** as regras tributárias (IR, IOF, poupança, LCI/LCA, custódia) foram conferidas só em fontes secundárias; cada uma aparece nas premissas com a fonte e a data (`src/fin/calc/rules.py`). Confira na norma oficial quando puder.
- **Atualização do banco:** ao subir o código novo, `migrate` cria as tabelas novas e recria `proposals` (para aceitar os novos tipos) numa transação, sem perder linhas. Faça uma cópia de `data\fin.db` antes da ativação.

## 9. Fechamento mensal (E4)

- **Todo dia 1** (no primeiro `fin sync` do mês, 07:00 ou no logon) o `run-sync.ps1` roda `fin fechamento --auto`: fecha o **mês anterior**, uma única vez, guarda o relatório no SQLite (`monthly_reports`) e enfileira texto e gráficos. Quem envia é o **bot**, na rodada seguinte, respeitando o horário de silêncio (22h–7h), inclusive quando o envio está atrasado (PC desligado de dia): ele espera as 7h. O `/fechamento` pedido por você responde na hora e tira da fila automática o que enviou, para não chegar de novo às 7h. Os alertas seguem a mesma regra: só os urgentes saem entre 22h e 7h (e a proposta que você fez no PC com `fin perguntar`). A primeira execução do código novo acrescenta a coluna `outbox.urgency` ao banco, depois de copiá-lo para `data\fin.db.bak-pre-outbox-urgencia-<data>-<pid>`; o que já estava na fila conta como não urgente. Se o PC estava desligado no dia 1, fecha no próximo logon. Não há tarefa nova, e o `register-tasks.ps1` (com `conhost --headless`) não mudou; **o bot precisa estar rodando o código novo** para entregar.
- **O que chega:** primeiro o texto (entradas, saídas e saldo do mês com a variação contra o mês anterior; análise da IA; gastos por categoria; orçamento contra o real; metas e reserva; cartões, faturas e parcelas; maiores despesas; avisos do Vigia; notas sobre a qualidade dos dados), depois 3 gráficos PNG gerados localmente: entradas × saídas dos últimos 6 meses, gastos por categoria × orçamento (traço = orçamento, vermelho = acima do limite do Vigia) e progresso das metas (só se houver metas).
- **Quem faz o quê:** o **código** calcula todos os números. A **IA** (`claude -p`, Sonnet, sem ferramentas) só recebe o texto de fatos e escreve um resumo curto, até 4 destaques e até 3 pontos de atenção em JSON fechado. Valor em R$ ou percentual que a IA cita e não está nos fatos vira um aviso "⚠️ Confira". Se a IA falhar (timeout, formato, limite de 6 chamadas de fechamento por dia), o fechamento sai assim mesmo, só com números e gráficos. Não recomenda produto nem mover dinheiro.
- **`/fechamento [AAAA-MM]`:** pede sob demanda (padrão: o mês passado). Mês já fechado vem do guardado, sem chamar a IA; mês fechado que ainda não existe é gerado, guardado e enviado; o **mês atual** sai marcado como PARCIAL e não é guardado. `/fechamento 2026-11 refazer` gera de novo (nova análise da IA) e substitui o guardado.
- **Ensaio no PC, sem Telegram:** `uv run python -m fin fechamento 2026-11 --saida data/fechamento/2026-11` mostra o texto e grava `fechamento-2026-11.txt` e os PNG; não guarda o relatório nem envia nada (só o consumo da IA fica registrado). `--sem-ia` pula a IA.
- **Limites do que os dados permitem:** o banco não guarda o histórico de saldos. Metas e reserva mostram a **posição de hoje** (data de geração), com a variação desde o último fechamento guardado (o primeiro não compara). O orçamento do mês fechado usa a mediana dos 6 meses **anteriores** a ele; os ajustes manuais são os de hoje.
- **Privacidade:** vão para a IA os mesmos dados da conversa livre (agregados, até 8 maiores despesas e os avisos do mês, com descrições mascaradas). Nunca token, `.env`, ids da Pluggy ou número/final de conta ou cartão.
- **Ficou de fora:** busca na web pelo Analista e a revisão periódica das regras por busca (dependem da base de conhecimento da E5; no lugar, o fechamento lembra quando as regras tributárias do Calculista foram conferidas há mais de 90 dias); comparador sobre saldo parado; mini-resumo quinzenal.

## 10. Áudio

Mande uma mensagem de voz (ou um arquivo de áudio) com a pergunta. O bot responde `🎤 Entendi: «...»` e depois a resposta, como se você tivesse digitado. Confira o que ele entendeu antes de tocar em **Salvar** numa proposta: números e siglas podem sair errados.

- **A transcrição é feita no PC** (Whisper large-v3-turbo no ONNX Runtime, em CPU). O áudio não vai para nenhum outro serviço; o texto entendido vai para a IA com o mesmo mascaramento de uma mensagem digitada. O arquivo de áudio é apagado depois de lido.
- **Limites:** 3 minutos por áudio. Leva cerca de 10 a 15 s por trecho de 30 s; enquanto transcreve, o bot não atende outra coisa. O modelo ocupa ~2,5 GB de memória e é solto após 5 minutos sem áudio.
- **Instalar (uma vez, ~1 GB):** `uv run python -m fin audio --instalar` e depois `pwsh scripts\restart-bot.ps1`. Sem o modelo o resto do bot funciona igual e ele avisa que ainda não ouve áudio. O bot nunca baixa nada sozinho.
- **Testar sem o Telegram:** `uv run python -m fin audio caminho\do\audio.ogg`.
- **Precisa do ffmpeg** (`winget install Gyan.FFmpeg`).
- O motor mais comum (faster-whisper) é bloqueado pelo Smart App Control neste PC; o ONNX Runtime é assinado pela Microsoft e roda sem mexer na proteção.

## 11. Investimentos

O bot sugere, você decide e **você compra**. Ele não faz ordens, não entra em banco nem corretora e não automatiza site nenhum: não achei API de ordens para pessoa física.

- **`/perfil`:** 5 perguntas com botões (prazo, objetivo, reação a uma queda, experiência, necessidade do dinheiro). O resultado (conservador, moderado ou arrojado, nota de 0 a 15) só é gravado no **Salvar perfil**. Dá para refazer quando quiser.
- **`/carteira`:** o alvo do seu perfil, a situação da reserva e, quando a Pluggy trouxer investimentos, o raio-X (por classe contra o alvo, emissor, vencimento, ganho e limite do FGC).
- **`/investir 1000`:** quanto aplicar em cada produto. A ordem é: reserva de 6 meses, depois metas com prazo de até 2 anos, depois a carteira de longo prazo, cobrindo o que está mais abaixo do alvo. Nunca manda vender. **Aprovar plano** grava e abre o checklist; **Ajustar** tira uma classe (vai para o pós-fixado); **Cancelar** descarta. Plano não aprovado vence em 7 dias.
- **Checklist:** um passo por produto, separado por instituição, com um botão **Feito**. `/investir` sem valor reabre o que falta. Depois da coleta, o Vigia avisa quando a compra aparece; se não aparecer em 7 dias, avisa uma vez. Compra em outra corretora só é conferida se ela for conectada no Meu Pluggy.
- **Envio mensal:** `/investir auto 500` (confirme no botão) manda o plano depois do fechamento do mês; `/investir auto off` desliga. Você continua aprovando cada plano.

### Alvo de longo prazo por perfil

| Classe | Conservador | Moderado | Arrojado |
|---|---|---|---|
| Pós-fixado | 60% | 35% | 15% |
| IPCA+ | 30% | 30% | 25% |
| Prefixado | 10% | 10% | 5% |
| Fundos imobiliários | 0% | 10% | 15% |
| Ações Brasil | 0% | 10% | 25% |
| Exterior | 0% | 5% | 15% |

Prazo de menos de 2 anos: tudo pós-fixado. De 2 a 5 anos: no máximo 20% de risco (fundos imobiliários, ações e exterior). Os percentuais são uma escolha de projeto, não uma norma: mude em `src/fin/invest/allocation.py` se quiser outros. A IA só explica; quem calcula é o código.

### De onde vêm os produtos

- **Tesouro Direto:** título e taxa do Tesouro Transparente, sem juros semestrais. O arquivo não diz quais títulos estão à venda; se o vencimento não aparecer no app, use o mais próximo.
- **ETFs:** BOVA11 (Ibovespa), ACWI11 (ações de vários países) e XFIX11 (fundos imobiliários), com o fechamento do arquivo diário público da B3. O preço na hora da compra é outro.
- **CDB/LCI/LCA:** o bot dá o critério (percentual do CDI e FGC), não um produto.
- Sobra que não compra uma cota ou uma fração de título vai para o CDB, e os próximos aportes compensam.

Toda sugestão sai com as premissas, a data dos dados e o aviso: **sugestão automática para uso pessoal, não é recomendação de analista registrado na CVM.**

### Automatizar de verdade: investimento programado

Para o dinheiro ser aplicado sozinho todo mês, o caminho é o agendamento do próprio Tesouro Direto ou do banco (o bot não configura isso):

- **Tesouro Direto, aplicação programada:** no resumo da compra, escolha o agendamento mensal. O dinheiro precisa estar disponível na data, e dá para alterar até a véspera ([InfoMoney](https://www.infomoney.com.br/onde-investir/saiba-como-programar-aplicacoes-automaticas-no-tesouro-direto-para-todos-os-meses/)).
- **Tesouro Direto, reinvestimento programado:** no menu de reinvestimento, o valor de um título que vence é aplicado de novo ([Bora Investir, da B3](https://borainvestir.b3.com.br/tipos-de-investimentos/renda-fixa/tesouro-direto/seu-titulo-esta-para-vencer-saiba-como-programar-o-reinvestimento-automatico/)).
- **CDB no banco:** veja no app do Bradesco se há aplicação programada; não confirmei.

Essas fontes são secundárias e os menus mudam de uma instituição para outra. Um agendamento fixo não segue o plano do mês: confira de vez em quando com `/carteira`.

### Fora desta entrega

Rentabilidade contra índices (TWR/XIRR), apoio ao imposto de renda, ações e fundos imobiliários individuais, fundos, previdência, cripto e venda para rebalancear. O progresso das metas conta o saldo das contas escolhidas; o que um plano aplicou para uma meta é descontado do pedido mensal, mas não aparece na barra de `/metas`.

**Atualização do banco:** a primeira execução do código novo cria 4 tabelas, depois de copiar o banco para `data\fin.db.bak-pre-e7-carteira-<data>-<pid>`.

## 12. Arquivos

Mande um arquivo ou uma foto ao bot. A **legenda é a pergunta**; sem legenda, ele resume e diz o que viu de relevante. Limite de 20 MB (é o que o Telegram deixa o bot baixar).

| Tipo | O que o bot faz |
|---|---|
| OFX | Mostra conta, período, quantidade de lançamentos e quantos já existem. Só grava no botão **Importar**. Se não reconhecer a conta pelo final do número, pergunta qual é. Com legenda, também responde a pergunta. |
| PDF | Lê o texto (até 30 páginas). Escaneado: usa as imagens JPEG das 3 primeiras páginas; se não houver, avisa. |
| Foto ou imagem | A IA olha a imagem (JPG, PNG, WEBP, GIF; até 3,75 MB como arquivo). |
| CSV, XLSX, TXT | Vira tabela em texto (até 500 linhas por aba, 5 abas). `.xls` e `.xlsm` não são aceitos. |
| Outros | Responde quais formatos aceita. |

**Comprovante:** pode virar um lançamento. O bot mostra o resumo com **Salvar / Cancelar**; se o banco trouxer o mesmo valor em até 2 dias, não conta duas vezes. O saldo continua sendo o que o banco informa.

**PDF com senha:** coloque as senhas no `.env`, separadas por vírgula, e reinicie o bot: `FIN_PDF_SENHAS=senha1,senha2`. Nunca mande senha no chat.

### Privacidade dos arquivos

- O arquivo fica só na memória: não vai para o disco, para o banco nem para o log. A resposta do assistente entra no histórico da conversa, como qualquer outra.
- O **texto** vai à IA com CPF, CNPJ, cartão, conta, e-mail, telefone e chave PIX mascarados, e cortado em 20 mil caracteres.
- **Imagens e páginas escaneadas vão como são**: não há como mascarar dentro da imagem.
- O conteúdo é tratado como dado, nunca como instrução. Sem legenda, a única alteração que o bot oferece a partir de um arquivo é um lançamento.
- Uma pergunta seguinte não vê o arquivo de novo (só a resposta anterior). Várias fotos de uma vez são tratadas uma a uma, e cada uma conta no limite de perguntas.
- OFX esperando o botão fica na memória por 1 hora; se o bot reiniciar, mande de novo.

**Atualização do banco:** a primeira execução do código novo recria a tabela de propostas, depois de copiar o banco para `data\fin.db.bak-pre-arquivos-<data>-<pid>`.
