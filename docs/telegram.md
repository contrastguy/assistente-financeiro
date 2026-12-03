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
Stop-ScheduledTask fin-bot
uv run python -m fin bot
```

Ctrl+C encerra. Depois, para voltar ao normal: `Start-ScheduledTask fin-bot`.

## 7. Conversa livre e orçamento (E2)

- **Pergunta livre:** qualquer texto que não comece com `/` vai para a IA (`claude -p`, Sonnet, pela sua assinatura). Ela responde com os números do banco. Se precisar de mais transações do que o contexto traz (últimos 30 dias), pede uma consulta e o código a executa (2ª chamada). Cada resposta leva de 4 a ~15 s e consome ~US$ 0,04 de uso do plano; o limite é de **15 perguntas por hora e 60 por dia**.
- **Alterar algo:** a IA só propõe. O bot mostra o resumo exato (gerado pelo código) com **Salvar / Cancelar**. Só o toque grava. A proposta expira em 24 h. Vale para: ajustar o orçamento de uma categoria (vale todo mês até desfazer), voltar ao automático, criar regra de categoria (só para categorias que já existem) e criar vigia.
- **Correção de categoria que aprende:** diga "o ifood é Alimentação, não compras". A IA propõe uma regra com o trecho estável do estabelecimento e o resumo mostra o **efeito real**: quantos lançamentos dos últimos 12 meses mudam (e de onde), quantos já estão certos e quantos ficam como estão por uma regra mais específica, com exemplos. Ao salvar, vale ao histórico inteiro. **Precedência das regras de categoria** (mudou na E2): vence a regra de texto **mais específico** (mais longo); em empate de texto, a **mais recente** (a correção nova substitui a antiga). `fin regra add` segue a mesma ordem.
- **Conta ou cartão "não meu" / "compartilhado":** diga "o cartão da mãe não é meu" ou "a poupança é meio a meio". A IA propõe (0% = não é seu, 1–99% = compartilhado, 100% = volta ao normal), o resumo mostra o impacto no mês e só o botão grava. Conta "não meu" sai de gastos, orçamento (inclusive a mediana automática), vigias, avisos do Vigia e faturas a vencer; compartilhada conta só a sua parte nos gastos e no orçamento (a fatura continua inteira). Quando duas contas têm o mesmo nome (ex.: corrente e poupança do mesmo banco) o bot as distingue pelo tipo. `/saldo` marca as contas afetadas. Limite conhecido: isso vale para a conta ou cartão **inteiro**; cartão adicional dentro da mesma conta exige guardar o final do cartão por transação (pendente).
- **Vigias (avisos que você cria):** peça na conversa, por exemplo "me avise se delivery passar de R$ 300 no mês" ou "me avise se eu gastar mais de R$ 50 no uber numa semana". A IA propõe, o bot mostra o resumo com o gasto até agora e **Salvar / Cancelar**. Depois de salvo, o Vigia avisa (uma vez por mês ou semana, depois da próxima coleta) quando o limite é ultrapassado. Limite mínimo R$ 10, no máximo 20 vigias, só categorias que já existem ou um trecho de descrição (3 a 60 caracteres). **`/vigias`** lista os seus, com o gasto atual, e um botão por vigia para remover.
- **`/orcamento [AAAA-MM]`:** gasto do mês contra o orçamento (automático = mediana dos 6 meses completos; `(ajustado)` = ajuste manual). O Vigia avisa no resumo quando uma categoria passa de **120%** (automático) ou **100%** (ajustado), uma vez por mês, só para orçamentos de pelo menos R$ 100.
- **Conexão com o banco:** o alerta urgente só sai na **2ª falha seguida** de coleta (falha de rede passageira espera o próximo sync). Alerta antigo de conexão que já voltou a OK é descartado antes de enviar.
- **Testar sem Telegram:** `uv run python -m fin ask "quanto gastei com restaurantes?"` mostra resposta, tokens e custo. Proposta feita assim vai para a fila do Telegram com os botões.

### Privacidade da conversa

Vai para a IA: saldos e faturas por nome de conta, gasto por categoria, orçamento e transações (data, valor, descrição, categoria, conta). Antes de sair, CPF/CNPJ (inclusive parcial), e-mail, telefone, chave PIX aleatória e números longos são trocados por `[cpf]`, `[email]`, etc. **Nunca** vão: token, `.env`, credenciais e ids da Pluggy, número ou final de conta/cartão. A IA roda sem nenhuma ferramenta (sem Bash, arquivos, web ou MCP) e sem herdar suas configurações do Claude Code. A conversa do dia fica no SQLite local (tabela `chat_messages`, apagada após 30 dias); o consumo, sem conteúdo, em `ai_calls`.

