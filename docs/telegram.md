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
- `fin-bot`: sobe no logon, sem limite de tempo, e reinicia sozinho se cair. Logs em `data\logs\bot-AAAA-MM-DD.log`.

Para remover as duas: `pwsh scripts\register-tasks.ps1 -Unregister`.

## 6. Conferir

1. O inventário chega no Telegram em poucos segundos.
2. Mande `/saldo` e confira a resposta.
3. Se não chegar nada, veja o log do dia em `data\logs\bot-*.log` (o log nunca contém o token).

Para rodar o bot no terminal, sem a tarefa: `uv run python -m fin bot` (Ctrl+C encerra).
