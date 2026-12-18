"""CLI `fin`: sync com a Pluggy, consultas, import OFX e regras de categoria.

Só `sync` exige as credenciais da Pluggy; os demais comandos leem apenas FIN_DB_PATH.
Commits: `sync` (run_sync), `import-ofx` e `regra add`. Consultas não fazem commit.
Erros conhecidos viram mensagem em stderr + exit 1, sem traceback e sem segredo.
"""
from __future__ import annotations

import json
import re
import sqlite3
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Annotated, Any
from zoneinfo import ZoneInfo

import typer

from fin import queries
from fin.categories import add_rule, list_rules
from fin.config import (ConfigError, Settings, load_backup_dir, load_db_path, load_pdf_passwords,
                        load_settings, load_telegram_settings, load_telegram_token)
from fin.db import connect, migrate
from fin.fmt import br_date, format_brl
from fin.normalize import local_date
from fin.ofx_import import import_ofx
from fin.pluggy.client import PluggyClient, PluggyError
from fin.singleton import AlreadyRunning, InstanceLock
from fin.sync import run_sync
from fin.telegram.client import TelegramClient, TelegramError

_TZ = ZoneInfo("America/Sao_Paulo")
EXIT_ALREADY_RUNNING = 3  # os scripts agendados reconhecem este código (instância anterior viva)
_MONTH_RE = re.compile(r"\d{4}-(0[1-9]|1[0-2])")

app = typer.Typer(
    help="Coletor de dados financeiros pessoais.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,  # nada de traceback com variáveis locais
)
regra_app = typer.Typer(help="Regras de categoria.", no_args_is_help=True)
app.add_typer(regra_app, name="regra")


def _default_client_factory(settings: Settings) -> PluggyClient:
    return PluggyClient(settings.client_id, settings.client_secret)


# Os testes substituem esta fábrica; os comandos a leem na hora da chamada.
client_factory: Callable[[Settings], Any] = _default_client_factory


def _today() -> date:
    return datetime.now(_TZ).date()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _consent_date(iso: str | None) -> str:
    return br_date(local_date(iso)) if iso else "-"


def _br_datetime(iso: str | None) -> str:
    """Instante ISO (UTC da Pluggy) em data/hora local; texto cru se não for ISO."""
    if not iso:
        return "-"
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return iso
    if dt.tzinfo is not None:
        dt = dt.astimezone(_TZ)
    return dt.strftime("%d/%m/%Y %H:%M")


JsonOpt = Annotated[bool, typer.Option("--json", help="Imprime JSON em vez de tabela.")]


def _print_json(data: Any) -> None:
    typer.echo(json.dumps(data, ensure_ascii=False, indent=2))


@contextmanager
def _errors() -> Iterator[None]:
    """Erros conhecidos -> mensagem em português no stderr e exit 1 (sem traceback)."""
    try:
        yield
    except (ConfigError, ValueError, PluggyError, TelegramError, sqlite3.Error) as exc:
        msg = str(exc)  # já sem segredo: ConfigError nomeia a variável, PluggyError só status/code/path
    except OSError as exc:
        msg = f"não foi possível acessar {exc.filename or 'o arquivo'}: {exc.strerror or type(exc).__name__}"
    else:
        return
    typer.echo(f"Erro: {msg}", err=True)
    raise typer.Exit(1)


@contextmanager
def _single_instance(db_path: Path, name: str, what: str) -> Iterator[None]:
    """Garante uma única instância (`<pasta do banco>/<name>.lock`); outra viva = exit 3."""
    lock = InstanceLock(Path(db_path).parent / f"{name}.lock")
    try:
        lock.acquire()
    except AlreadyRunning as exc:
        pid = f" (PID {exc.pid})" if exc.pid else ""
        typer.echo(f"Erro: {what} já está em execução{pid}; esta cópia não vai subir.", err=True)
        raise typer.Exit(EXIT_ALREADY_RUNNING) from None
    try:
        yield
    finally:
        lock.release()


@contextmanager
def _open(db_path: Path) -> Iterator[sqlite3.Connection]:
    conn = connect(db_path)
    try:
        migrate(conn)
        yield conn
    finally:
        conn.close()  # sem commit: o que não foi comitado é descartado


@app.command()
def sync(json_out: JsonOpt = False) -> None:
    """Sincroniza os itens da Pluggy listados em PLUGGY_ITEM_IDS."""
    with _errors():
        settings = load_settings()
        client = client_factory(settings)
        with _single_instance(settings.db_path, "sync", "outro sync"):
            with _open(settings.db_path) as conn:
                results = run_sync(conn, client, settings.item_ids, _today(), _now())
                levels = dict(conn.execute("SELECT id, health_level FROM items").fetchall())
    rows = [{"item_id": r.item_id, "ok": r.ok, "health_level": levels.get(r.item_id),
             "message": r.message} for r in results]
    if json_out:
        _print_json(rows)
    else:
        for r in rows:
            mark = "" if r["ok"] else " [falhou]"
            typer.echo(f"{r['health_level'] or '?':<5} {r['item_id']}{mark}  {r['message']}")
    if any(not r["ok"] or r["health_level"] == "ERRO" for r in rows):
        raise typer.Exit(1)


@app.command()
def vigia(json_out: JsonOpt = False) -> None:
    """Roda o Vigia: detecta o que é novo e enfileira os avisos (não envia nada)."""
    from fin.ops.backup import check_stale
    from fin.vigia.runner import run_vigia
    with _errors(), _open(load_db_path()) as conn:
        now = _now_utc()
        report = run_vigia(conn, now)
        conn.commit()
        # backup parado: o vigia roda mesmo quando `fin backup` não roda ou falha antes
        try:
            stale_warned = check_stale(conn, now)
            conn.commit()
        except sqlite3.Error as exc:
            conn.rollback()
            stale_warned = False
            typer.echo(f"AVISO não deu para conferir o backup: {type(exc).__name__}", err=True)
    if stale_warned and not json_out:
        typer.echo("AVISO backup parado há mais de 48 h: aviso enfileirado.")
    if json_out:
        _print_json(asdict(report))
    elif report.baseline:
        typer.echo("Vigia: base inicial criada; inventário na fila.")
    else:
        typer.echo(f"Vigia: {report.new} novos ({report.queued} na fila,"
                   f" {report.digest} no resumo, {report.suppressed} silenciados)")


@app.command()
def bot() -> None:
    """Roda o bot do Telegram (long polling). Ctrl+C encerra."""
    import logging

    from fin import stt
    from fin.chat.claude_cli import ClaudeCli
    from fin.market.refresh import daily_job as market_job
    from fin.ops import heartbeat
    from fin.telegram.bot import run_bot
    with _errors(), _single_instance(load_db_path(), "bot", "o bot"):
        settings = load_telegram_settings()
        logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                            format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        models = stt.model_dir(settings.db_path)
        transcriber = stt.Transcriber(models) if stt.is_installed(models) else None
        if transcriber is None:
            logging.getLogger("fin.bot").warning(
                "áudio desligado: rode `fin audio --instalar` e reinicie o bot")
        try:
            # catch-up do fin-sync após 26 h sem coleta boa: dispara a tarefa agendada
            catchup = heartbeat.Catchup(runner=heartbeat.schtasks_runner(),
                                        sync_running=lambda: heartbeat.sync_running(settings.db_path))
            run_bot(settings, ai=ClaudeCli(), market=market_job, transcriber=transcriber,
                    pdf_passwords=load_pdf_passwords(), catchup=catchup)
        except KeyboardInterrupt:
            typer.echo("Bot encerrado.", err=True)


@app.command()
def audio(
    arquivo: Annotated[Path | None, typer.Argument(help="Áudio para transcrever (teste).")] = None,
    instalar: Annotated[bool, typer.Option("--instalar", help="Baixa o modelo (~1 GB), uma vez.")] = False,
) -> None:
    """Transcrição local dos áudios do Telegram: instalar o modelo ou testar com um arquivo."""
    from fin import stt
    with _errors():
        models = stt.model_dir(load_db_path())
        if instalar:
            typer.echo(f"Baixando o modelo para {models} (~1 GB)...", err=True)
            stt.install(models)
        if not stt.is_installed(models):
            typer.echo("Modelo não instalado. Rode: uv run python -m fin audio --instalar", err=True)
            raise typer.Exit(1)
        if arquivo is None:
            typer.echo(f"Modelo instalado em {models}. Reinicie o bot para ele ouvir áudios.")
            return
        try:
            typer.echo(stt.Transcriber(models).transcribe(arquivo.read_bytes()) or "(sem fala)")
        except (stt.SttError, OSError) as exc:
            typer.echo(f"Erro: {exc}", err=True)
            raise typer.Exit(1) from None


def _market_http():
    """Cliente HTTP dos dados de mercado; os testes o substituem."""
    from fin.market.refresh import httpx_get
    return httpx_get


@app.command()
def mercado(
    force: Annotated[bool, typer.Option("--force", help="Busca tudo de novo, mesmo em dia.")] = False,
    offline: Annotated[bool, typer.Option("--offline", help="Só mostra o cache.")] = False,
) -> None:
    """Atualiza (1x/dia) e mostra os dados de mercado: CDI, Selic, IPCA, TR, Focus e Tesouro."""
    from fin.market import refresh as mk
    from fin.market import report, store
    with _errors(), _open(load_db_path()) as conn:
        if not offline:
            now = _now_utc()
            result = mk.refresh(conn, now, _today(), _market_http(), force=force)
            conn.commit()
            for source, state in result.items():
                typer.echo(f"[{source}: {state}]", err=True)
        typer.echo(report.market_text(store.load_snapshot(conn, _today()), _now_utc()))


@app.command()
def ativo(
    tickers: Annotated[list[str], typer.Argument(help="1 a 3 tickers (ex.: PETR4 BOVA11 IVV).")],
) -> None:
    """Cotação e desempenho de ações, ETFs e FIIs pela Alpha Vantage (o mesmo que o bot usa)."""
    from dotenv import find_dotenv, load_dotenv

    from fin.market import alphavantage as av
    load_dotenv(find_dotenv(usecwd=True))
    if not 1 <= len(tickers) <= av.MAX_TICKERS:
        typer.echo(f"Erro: informe de 1 a {av.MAX_TICKERS} tickers.", err=True)
        raise typer.Exit(1)
    with _errors(), _open(load_db_path()) as conn:   # cota e cache no banco, os mesmos do bot
        body, premises = av.analyze(tickers, av.default_client(conn, "user"))
    typer.echo(body + (f"\n\n{premises}" if premises else ""))


def _reais_to_cents(text: str) -> int:
    try:
        cents = round(float(text.strip().replace(".", "").replace(",", ".")
                            if "," in text else text.strip()) * 100)
    except ValueError:
        raise ValueError(f"valor inválido: {text!r}") from None
    if cents <= 0:
        raise ValueError("o valor deve ser maior que zero")
    return cents


@app.command()
def metas() -> None:
    """Mostra as metas com progresso, aporte necessário e data provável (como o /metas)."""
    from fin.calc import goalproj
    from fin.market import store
    with _errors(), _open(load_db_path()) as conn:
        typer.echo(goalproj.render_all(conn, store.load_snapshot(conn, _today()), _today()))


@app.command()
def parcelas() -> None:
    """Compras parceladas em andamento e o compromisso dos próximos meses."""
    from fin.calc import installments
    with _errors(), _open(load_db_path()) as conn:
        typer.echo(installments.render(installments.active(conn, _today()), _today()))


@app.command()
def comparar(
    valor: Annotated[str, typer.Argument(help="Quanto, em reais (ex.: 10000 ou 10.000,50).")],
    meses: Annotated[int, typer.Option("--meses", help="Prazo em meses (1 a 120).")] = 12,
    cdb: Annotated[float | None, typer.Option("--cdb", help="% do CDI do CDB.")] = None,
    lci: Annotated[float | None, typer.Option("--lci", help="% do CDI da LCI/LCA.")] = None,
) -> None:
    """Compara poupança, CDB, LCI/LCA e Tesouro pelo retorno líquido (dados do cache de mercado)."""
    from fin.calc import compare as cmp
    from fin.calc.scenarios import MissingMarketData
    from fin.market import store
    with _errors(), _open(load_db_path()) as conn:
        if not 1 <= meses <= 120:
            raise ValueError("o prazo vai de 1 a 120 meses")
        snap = store.load_snapshot(conn, _today())
        try:
            typer.echo(cmp.render(snap, cmp.compare(snap, _reais_to_cents(valor), meses,
                                                    cdb_pct=cdb, lci_pct=lci)))
        except MissingMarketData as err:
            raise ValueError(f"{err}; rode `fin mercado`") from None


@app.command()
def reserva(
    alvo: Annotated[int, typer.Option("--alvo", help="Meses de referência (1 a 36).")] = 6,
) -> None:
    """Quantos meses do seu custo de vida o dinheiro de liquidez imediata cobre."""
    from fin.calc import emergency
    with _errors(), _open(load_db_path()) as conn:
        if not 1 <= alvo <= 36:
            raise ValueError("o alvo vai de 1 a 36 meses")
        typer.echo(emergency.render(emergency.compute(conn, _today(), alvo)))


def _ai_factory():
    """Fábrica do ClaudeCli; os testes a substituem."""
    from fin.chat.claude_cli import ClaudeCli
    return ClaudeCli()


@app.command()
def ask(
    pergunta: Annotated[str, typer.Argument(help="Pergunta em texto livre.")],
    json_out: JsonOpt = False,
) -> None:
    """Faz uma pergunta à IA (como no Telegram) e mostra resposta e consumo.

    Nada vai ao Telegram na hora. Se a IA propõe uma alteração, a proposta vai para a fila de
    envio com os botões Salvar/Cancelar: só o toque no Telegram grava (um único caminho).
    """
    import json as _json

    from fin.chat.service import answer
    with _errors(), _open(load_db_path()) as conn:
        before = conn.execute("SELECT COALESCE(MAX(id), 0) FROM ai_calls").fetchone()[0]
        now = _now_utc()
        reply = answer(conn, _ai_factory(), pergunta, _today(), now, conn.commit)
        queued = False
        if reply.proposal_id is not None:
            summary = conn.execute("SELECT summary FROM proposals WHERE id = ?",
                                   (reply.proposal_id,)).fetchone()[0]
            when = now.isoformat(timespec="seconds")
            buttons = [[["Salvar ✅", f"pr:ok:{reply.proposal_id}"],
                        ["Cancelar", f"pr:no:{reply.proposal_id}"]]]
            conn.execute(
                # 'urgent': resposta a um pedido feito agora no PC, sai mesmo no silêncio
                "INSERT INTO outbox(text, buttons_json, not_before, created_at, urgency)"
                " VALUES (?, ?, ?, ?, 'urgent')",
                (f"Proposta feita no PC:\n{summary}\nSalvar?", _json.dumps(buttons), when, when))
            conn.commit()
            queued = True
        calls = [dict(r) for r in conn.execute(
            "SELECT kind, ok, duration_ms, input_tokens, output_tokens, cost_usd, error"
            " FROM ai_calls WHERE id > ? ORDER BY id", (before,))]
    if json_out:
        _print_json({"reply": reply.text, "proposal_id": reply.proposal_id,
                     "proposal_queued_for_telegram": queued, "calls": calls})
        return
    typer.echo(reply.text)
    if queued:
        typer.echo(f"\n[proposta #{reply.proposal_id} na fila do Telegram; só o botão grava]")
    for c in calls:
        cost = f"US$ {c['cost_usd']:.4f}" if c["cost_usd"] is not None else "?"
        typer.echo(f"[{c['kind']}: {'ok' if c['ok'] else 'FALHOU ' + str(c['error'])}, "
                   f"{c['duration_ms'] / 1000:.1f}s, tokens {c['input_tokens']}/"
                   f"{c['output_tokens']}, {cost}]", err=True)


@app.command()
def fechamento(
    mes: Annotated[str | None, typer.Argument(help="Mês AAAA-MM (padrão: o mês passado).")] = None,
    sem_ia: Annotated[bool, typer.Option("--sem-ia", help="Só números e gráficos, sem chamar a IA.")] = False,
    saida: Annotated[Path | None, typer.Option(
        "--saida", help="Grava o texto e os PNG nesta pasta (não envia nada ao Telegram).")] = None,
    auto: Annotated[bool, typer.Option(
        "--auto", help="Fecha o mês passado se ainda não foi fechado e enfileira para o bot entregar "
                       "(é o que o run-sync faz).")] = False,
) -> None:
    """Fechamento mensal: números, gráficos e análise da IA. Nunca envia nada ao Telegram.

    Sem `--auto` é um ensaio: mostra o texto (e grava os arquivos com `--saida`), sem guardar o
    relatório; só o consumo da IA fica registrado. Com `--auto` guarda o relatório e enfileira o
    envio; o bot entrega na rodada seguinte, respeitando o horário de silêncio.
    """
    from fin.report import closing as closing_mod
    from fin.report import service
    with _errors(), _open(load_db_path()) as conn:
        today, now = _today(), _now_utc()
        ai = None if sem_ia else _ai_factory()
        if auto:
            if mes or saida:
                raise ValueError("--auto não combina com mês nem com --saida")
            done = service.auto_close(conn, ai, today, now, conn.commit)
            typer.echo(f"Fechamento de {done} guardado e enfileirado para o Telegram." if done
                       else "Nada a fechar (mês passado já fechado ou sem transações).")
            if done:  # E7: plano de aportes do mês, só se o usuário ligou
                from fin.telegram import invest as telegram_invest
                if telegram_invest.monthly(conn, today, now):
                    conn.commit()
                    typer.echo("Plano de aportes do mês enfileirado.")
            return
        month = mes or closing_mod.prev_month(today.strftime("%Y-%m"))
        if not _MONTH_RE.fullmatch(month):
            raise ValueError("mês inválido; use AAAA-MM")
        if month > today.strftime("%Y-%m"):
            raise ValueError("esse mês ainda não começou")
        if not closing_mod.has_data(conn, month):
            raise ValueError(f"não há transações em {closing_mod.month_label(month)}")
        built = service.build(conn, ai, month, today, now, conn.commit)
        conn.commit()
        charts = built.charts()
        typer.echo(built.text)
        if saida is None:
            typer.echo(f"\n[{len(charts)} gráficos; use --saida PASTA para gravar os PNG]", err=True)
            return
        saida.mkdir(parents=True, exist_ok=True)
        legendas = []
        for i, (caption, png) in enumerate(charts, 1):
            (saida / f"grafico-{i}-{month}.png").write_bytes(png)
            legendas.append(f"grafico-{i}-{month}.png: {caption}")
        body = built.text + "\n\n---\nGráficos:\n" + "\n".join(legendas) + "\n"
        (saida / f"fechamento-{month}.txt").write_text(body, encoding="utf-8")
        typer.echo(f"\n[gravado em {saida}: fechamento-{month}.txt e {len(charts)} PNG]", err=True)


@app.command("telegram-chat-id")
def telegram_chat_id() -> None:
    """Mostra o chat id de quem mandou mensagem ao bot (só exige TELEGRAM_BOT_TOKEN)."""
    with _errors():
        updates = TelegramClient(load_telegram_token()).get_updates(None, 0)
    chats: dict[int, str] = {}
    for u in updates:
        chat = (u.get("message") or {}).get("chat") or {}
        if "id" not in chat:
            continue
        name = chat.get("title") or " ".join(
            p for p in (chat.get("first_name"), chat.get("last_name")) if p
        ) or chat.get("username") or "-"
        chats[chat["id"]] = name
    if not chats:
        typer.echo("Nenhuma mensagem. Mande /start para o bot e rode de novo.")
    for chat_id, name in chats.items():
        typer.echo(f"{chat_id}  {name}")


@app.command()
def status(json_out: JsonOpt = False) -> None:
    """Saúde de cada conexão, validade do consentimento e último sync bem-sucedido."""
    from fin.ops.backup import backup_status, describe
    with _errors(), _open(load_db_path()) as conn:
        rows = queries.status(conn)
        active = {r[0] for r in conn.execute("SELECT id FROM items WHERE active=1")}
        warnings = queries.renewal_warnings(conn, _today())
        now = _now_utc()
        backup_lines = describe(conn, now)
        backup_state = backup_status(conn, now)
    for r in rows:
        r["active"] = r["item_id"] in active
        r["renewal_warnings"] = [w for w in warnings if w["item_id"] == r["item_id"]]
        r["backup"] = backup_state  # aditivo: o JSON continua uma lista de conexões
    if json_out:
        _print_json(rows)
    else:
        if not rows:
            typer.echo("Nenhum item sincronizado ainda.")
        for r in rows:
            inactive = "" if r["active"] else " [inativo]"
            typer.echo(f"{r['health_level']:<5} {r['connector_name']} (conector {r['connector_id']},"
                       f" item {r['item_id']}){inactive}"
                       f"  {r['health_message']}  Último sync OK: {r['last_ok_sync'] or 'nunca'}"
                       f"  Consentimento até {_consent_date(r['consent_expires_at'])}"
                       f"  Atualizado no banco: {_br_datetime(r['last_updated_at'])}")
        for w in warnings:
            typer.echo(f"AVISO {w['message']}")
        typer.echo(backup_lines[0])
        for line in backup_lines[1:]:
            typer.echo(f"AVISO {line}")
    # item inativo (removido/renovado) não alarma: o ERRO dele ficou no passado
    if any(r["active"] and r["health_level"] == "ERRO" for r in rows):
        raise typer.Exit(1)


@app.command()
def backup(
    diario: Annotated[bool, typer.Option(
        "--diario", help="Faz o backup do dia, se ainda não foi feito (é o que o run-sync faz).")] = False,
    destino: Annotated[Path | None, typer.Option(
        "--destino", help="Pasta dos backups, caminho absoluto (padrão: FIN_BACKUP_DIR ou"
                          " E:\\Backups\\fin).")] = None,
    novo_disco: Annotated[bool, typer.Option(
        "--novo-disco", help="Com --diario: aceita disco/pasta nova (troca o marcador do backup).")] = False,
    json_out: JsonOpt = False,
) -> None:
    """Backup do banco pela API do SQLite, 1 por dia, retenção 7 diários + 4 semanais.

    Sem `--diario` só mostra o último backup. Disco ausente, cheio ou trocado não é erro do
    comando (sai com 0): fica em `backup_error`, aparece no `fin status` e vira no máximo 1
    aviso por semana. RPO de até ~24 h (1 cópia por dia).
    """
    from fin.ops import backup as ops
    with _errors():
        if destino is not None and not destino.is_absolute():
            raise ValueError("--destino tem de ser um caminho absoluto (ex.: E:\\Backups\\fin)")
        if novo_disco and not diario:
            raise ValueError("--novo-disco só vale junto com --diario")
        db_path = load_db_path()
        dest = destino or load_backup_dir()
        with _open(db_path):  # migra antes, como os outros comandos
            pass
        result = (ops.daily_backup(db_path, dest, _today(), now_utc=_now_utc(), new_volume=novo_disco)
                  if diario else None)
        with _open(db_path) as conn:
            lines = ops.describe(conn, _now_utc())
            state = ops.backup_status(conn, _now_utc())
    if json_out:
        # "backup": o mesmo estado de `fin status --json`, que vem vazio quando não há conexão
        data: dict[str, Any] = {"destino": str(dest), "estado": lines, "backup": state}
        if result is not None:
            data.update(asdict(result), path=str(result.path) if result.path else None)
        return _print_json(data)
    if result is None:
        typer.echo(f"Pasta: {dest}")
    elif result.status == "ok":
        busy = " (checkpoint ocupado; o WAL foi copiado pela API)" if result.checkpoint_busy else ""
        typer.echo(f"Backup de hoje gravado: {result.path}{busy}")
    elif result.status == "ja_feito":
        typer.echo(f"O backup de hoje já existe: {result.path}")
    else:
        if not result.state_saved:
            aviso = "o estado não foi gravado no banco e nenhum aviso foi enfileirado; detalhe no log"
        elif result.warned:
            aviso = "aviso enfileirado"
        else:
            aviso = "já avisado nesta semana"
        typer.echo(f"AVISO o backup de hoje falhou: {result.error} ({aviso}; o sync não é afetado)")
    if result is not None and result.pruned:
        typer.echo(f"Retenção: {len(result.pruned)} arquivo(s) antigo(s) apagado(s).")
    for note in result.notes if result is not None else []:
        typer.echo(f"Nota: {note}")
    if result is not None and result.status != "falhou" and not result.state_saved:
        typer.echo("AVISO o estado do backup não foi gravado no banco (travado); detalhe no log.")
    for line in lines:
        typer.echo(line)


@app.command()
def saldo(json_out: JsonOpt = False) -> None:
    """Saldo de cada conta."""
    with _errors(), _open(load_db_path()) as conn:
        rows = queries.balances(conn)
    if json_out:
        return _print_json(rows)
    if not rows:
        typer.echo("Nenhuma conta.")
    for r in rows:  # ID: usar em `fin import-ofx --conta ID`
        line = f"{r['id']:>4}  {r['name']:<28} {r['type']}/{r['subtype']:<18} {format_brl(r['balance_cents']):>16}"
        if r["available_limit_cents"] is not None or r["credit_limit_cents"] is not None:
            line += (f"  limite disponível {format_brl(r['available_limit_cents'])}"
                     f" de {format_brl(r['credit_limit_cents'])}")
        typer.echo(line)


_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _balance_label(r: dict) -> str:
    """Rótulo curto de como o número foi obtido; os detalhes vão nos avisos abaixo da linha."""
    src, when = r.get("source"), r.get("captured_at_local")
    if src == "foto":
        if r.get("captured_at_local") is None and r.get("captured_at") is None:
            return "foto do dia (sem hora)"
        hour = f", {when[11:]}" if when else ", sem hora"
        if when and when[11:] >= "23:59":
            kind = "extrato OFX do fim do dia" if r.get("origin") == "ofx" else "captura do fim do dia"
        else:
            kind = "extrato OFX do dia" if r.get("origin") == "ofx" else "captura parcial do dia"
        if r.get("diverges"):
            return kind + hour + ": DIVERGENTE da foto seguinte, faixa que cobre as duas"
        return kind + hour + (": faixa de fim de dia" if r.get("range_cents") else "")
    if src == "conferido":
        base = "extrato OFX" if r.get("origin") == "ofx" else "captura"
        hour = f" das {when[11:]}" if when else " sem hora"
        return (f"RECONSTRUÍDO/CONFERIDO: {base}{hour} estreitada pela foto de"
                f" {br_date(r['checked_with'])} (depende das transações importadas)")
    if src == "reconstruido":
        return "ESTIMATIVA"
    if src == "anterior":
        return f"saldo antigo, de {br_date(r['as_of'])} ({r['stale_days']} dia(s) antes)"
    return "sem saldo registrado"


def _balance_value(r: dict) -> str:
    if r.get("balance_cents") is not None:
        return format_brl(r["balance_cents"])
    if r.get("range_cents"):
        lo, hi = r["range_cents"]
        if lo == hi:   # ponto derivado ('conferido'): não é valor lido
            return f"{format_brl(lo)} (derivado)"
        return f"entre {format_brl(lo)} e {format_brl(hi)}"
    return "-"


_SALDO_EM_NOTES = (
    "Nenhum valor aqui é o saldo oficial do banco no fim do dia: confira no informe de"
    " rendimentos ou no extrato antes de declarar.",
    "Conta conjunta: o valor é o da conta inteira; declare só a sua parte.",
)


def _echo_balance_rows(rows: list[dict]) -> None:
    for r in rows:
        typer.echo(f"  {r['name']:<28} {_balance_value(r):>16}  {_balance_label(r)}")
        if r.get("snapshot_cents") is not None and (
                r.get("range_cents") or r.get("balance_cents") != r["snapshot_cents"]):
            when = r.get("captured_at_local")
            typer.echo(f"      valor lido {'às ' + when[11:] if when else '(hora não informada)'}:"
                       f" {format_brl(r['snapshot_cents'])} (não é o saldo de fim de dia)")
        if r.get("share_pct") == 0:
            typer.echo("      conta marcada como não minha (peso 0%): sua parte"
                       f" {format_brl(0)} (confirme)")
        elif r.get("share_cents") is not None:
            typer.echo(f"      sua parte pelo peso de gastos ({r['share_pct']}%):"
                       f" {format_brl(r['share_cents'])} (confirme)")
        for w in r.get("warnings") or ():
            typer.echo(f"      - {w}")


@app.command("saldo-em")
def saldo_em(
    data: Annotated[str, typer.Argument(help="Data AAAA-MM-DD (ex.: 2026-12-31).")],
    max_dias: Annotated[int, typer.Option(
        "--max-dias", min=0,
        help="Distância máxima, em dias, da foto usada; além disso o valor é omitido.")
    ] = queries.STALE_DAYS,
    json_out: JsonOpt = False,
) -> None:
    """Saldo de cada conta e investimento numa data (ex.: 31/12 para o IR), com origem e avisos."""
    with _errors():
        if not _DATE_RE.fullmatch(data):
            raise ValueError(f"data inválida: {data!r}; use AAAA-MM-DD.")
        day = date.fromisoformat(data)
        if day > _today():
            raise ValueError(f"{br_date(data)} ainda não chegou.")
        with _open(load_db_path()) as conn:
            rows = queries.balances_on(conn, day, max_dias)
            invs = queries.investments_on(conn, day, max_dias)
    accounts = [r for r in rows if not r["is_card"]]
    cards = [r for r in rows if r["is_card"]]
    if json_out:
        return _print_json({"date": data, "official": False, "max_stale_days": max_dias,
                            "accounts": accounts, "cards": cards, "investments": invs,
                            "notes": list(_SALDO_EM_NOTES)})
    typer.echo(f"Saldos em {br_date(data)}")
    typer.echo("Contas:")
    if not accounts:
        typer.echo("  Nenhuma conta.")
    _echo_balance_rows(accounts)
    if cards:
        typer.echo("Cartões (dívida, não é saldo de conta):")
        _echo_balance_rows(cards)
    typer.echo("Investimentos:")
    if not invs:
        typer.echo("  Nenhum investimento com saldo registrado até a data.")
    _echo_balance_rows(invs)
    for note in _SALDO_EM_NOTES:
        typer.echo(f"Atenção: {note}")


@app.command()
def gastos(
    mes: Annotated[str | None, typer.Option("--mes", help="Mês AAAA-MM (padrão: o atual).")] = None,
    json_out: JsonOpt = False,
) -> None:
    """Gastos por categoria no mês."""
    with _errors():
        month = mes or _today().strftime("%Y-%m")
        if not _MONTH_RE.fullmatch(month):
            raise ValueError(f"mês inválido: {month!r}; use AAAA-MM.")
        with _open(load_db_path()) as conn:
            rows = queries.spending(conn, month)
    if json_out:
        return _print_json(rows)
    typer.echo(f"Gastos de {month[5:]}/{month[:4]}:")
    for r in rows:
        typer.echo(f"  {r['category']:<32} {format_brl(r['total_cents']):>16}")
    typer.echo(f"  {'Total':<32} {format_brl(sum(r['total_cents'] for r in rows)):>16}")


@app.command()
def faturas(json_out: JsonOpt = False) -> None:
    """Faturas de cartão a vencer."""
    with _errors(), _open(load_db_path()) as conn:
        rows = queries.upcoming_bills(conn, _today())
    if json_out:
        return _print_json(rows)
    if not rows:
        typer.echo("Nenhuma fatura a vencer.")
    for r in rows:
        typer.echo(f"{br_date(r['due_date'])}  {r['account_name']:<28} "
                   f"{format_brl(r['total_cents']):>16}  mínimo {format_brl(r['minimum_cents'])}")


@app.command()
def investimentos(json_out: JsonOpt = False) -> None:
    """Resumo dos investimentos por tipo e por ativo."""
    with _errors(), _open(load_db_path()) as conn:
        data = queries.investments_summary(conn)
    if json_out:
        return _print_json(data)
    if not data["assets"]:
        typer.echo("Nenhum investimento.")
        return
    typer.echo("Por tipo:")
    for t in data["by_type"]:
        typer.echo(f"  {t['type']:<20} {format_brl(t['balance_cents']):>16}"
                   f"  aplicado {format_brl(t['invested_cents'])}  ({t['count']} ativos)")
    typer.echo("Ativos:")
    for a in data["assets"]:
        kind = a["type"] + (f"/{a['subtype']}" if a["subtype"] else "")
        due = f"  vence {br_date(a['due_date'])}" if a["due_date"] else ""
        typer.echo(f"  {a['name']:<32} {kind:<24} {format_brl(a['balance_cents']):>16}{due}")


@app.command("import-ofx")
def import_ofx_cmd(
    arquivo: Annotated[Path, typer.Argument(help="Arquivo OFX exportado do banco.")],
    conta: Annotated[int | None, typer.Option("--conta", help="ID interno de uma conta existente.")] = None,
    nova_conta: Annotated[str | None, typer.Option("--nova-conta", help="Nome de uma conta manual (criada se não existir).")] = None,
    json_out: JsonOpt = False,
) -> None:
    """Importa um extrato OFX (caminho de exceção quando a conexão Pluggy quebra)."""
    with _errors():
        if (conta is None) == (nova_conta is None):
            raise ValueError("informe exatamente um: --conta ID ou --nova-conta NOME.")
        with _open(load_db_path()) as conn:
            report = import_ofx(conn, arquivo, account_id=conta, new_account_name=nova_conta)
            conn.commit()
    if json_out:
        return _print_json(asdict(report))
    typer.echo(f"Importadas: {report.inserted}. Já existentes (ignoradas): {report.skipped}."
               f" Marcadas como duplicata: {report.duplicates}.")
    if report.balance_note:
        typer.echo(f"Saldo: {report.balance_note}.")


@regra_app.command("add")
def regra_add(
    padrao: Annotated[str, typer.Argument(help="Trecho da descrição (sem diferenciar maiúsculas/acentos).")],
    categoria: Annotated[str, typer.Argument(help="Categoria atribuída.")],
    json_out: JsonOpt = False,
) -> None:
    """Cria uma regra de categoria (vale também para o passado)."""
    with _errors(), _open(load_db_path()) as conn:
        rule_id = add_rule(conn, padrao, categoria)
        conn.commit()
    if json_out:
        return _print_json({"id": rule_id, "pattern": padrao, "category": categoria})
    typer.echo(f"Regra {rule_id} criada: \"{padrao}\" -> {categoria}")


@regra_app.command("list")
def regra_list(json_out: JsonOpt = False) -> None:
    """Lista as regras de categoria."""
    with _errors(), _open(load_db_path()) as conn:
        rows = list_rules(conn)
    if json_out:
        return _print_json(rows)
    if not rows:
        typer.echo("Nenhuma regra.")
    for r in rows:
        typer.echo(f"{r['id']:>4}  \"{r['pattern']}\" -> {r['category']}")
