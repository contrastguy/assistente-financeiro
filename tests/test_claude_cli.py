import json
import os
import sys

import pytest

from fin.chat import claude_cli as cc

SCHEMA = {"type": "object"}


def envelope(**kw):
    base = {"is_error": False, "result": "", "structured_output": {"reply": "oi", "proposal": None},
            "usage": {"input_tokens": 2, "cache_creation_input_tokens": 1200,
                      "cache_read_input_tokens": 0, "output_tokens": 160},
            "total_cost_usd": 0.0066}
    base.update(kw)
    return json.dumps(base)


class Recorder:
    def __init__(self, stdout=None, code=0, exc=None):
        self.calls = []
        self.stdout = envelope() if stdout is None else stdout
        self.code = code
        self.exc = exc

    def __call__(self, cmd, stdin, env, cwd, timeout):
        self.calls.append((cmd, stdin, env, cwd, timeout))
        if self.exc:
            raise self.exc
        return cc.Completed(self.code, self.stdout, "")


def make(rec, **kw):
    return cc.ClaudeCli(exe="claude", run=rec, workdir=kw.pop("workdir", None), env=kw.pop("env", {}),
                        **kw)


def test_command_has_every_restrictive_flag_and_prompt_goes_via_stdin(tmp_path):
    rec = Recorder()
    make(rec, workdir=str(tmp_path / "w")).ask("SISTEMA", "PERGUNTA SECRETA", SCHEMA)
    cmd, stdin, _env, cwd, timeout = rec.calls[0]
    assert cmd[:2] == ["claude", "-p"]
    assert cmd[cmd.index("--tools") + 1] == ""
    assert cmd[cmd.index("--setting-sources") + 1] == ""
    assert cmd[cmd.index("--model") + 1] == "sonnet"
    assert cmd[cmd.index("--system-prompt") + 1] == "SISTEMA"
    assert json.loads(cmd[cmd.index("--json-schema") + 1]) == SCHEMA
    for flag in ("--disable-slash-commands", "--strict-mcp-config", "--no-session-persistence"):
        assert flag in cmd
    assert "--bare" not in cmd and "--mcp-config" not in cmd
    assert all("PERGUNTA SECRETA" not in a for a in cmd)  # prompt fora do argv
    assert stdin == "PERGUNTA SECRETA" and timeout == 120
    assert (tmp_path / "w").is_dir() and cwd == str(tmp_path / "w")


def test_env_drops_telegram_and_pluggy_secrets():
    rec = Recorder()
    env = {"PATH": "x", "TELEGRAM_BOT_TOKEN": "t", "telegram_chat_id": "1",
           "PLUGGY_CLIENT_SECRET": "s", "HOME": "h"}
    make(rec, env=env).ask("s", "p", SCHEMA)
    assert rec.calls[0][2] == {"PATH": "x", "HOME": "h"}


SECRETS = {"ALPHAVANTAGE_API_KEY": "av", "ALPHAVANTAGE_API_KEY_FILE": "C:/k.txt",
           "alphavantage_api_key": "av2", "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "1",
           "PLUGGY_CLIENT_ID": "i", "PLUGGY_CLIENT_SECRET": "s", "FIN_PDF_SENHAS": "123"}


def test_e10_no_secret_reaches_the_child_process():
    """E10: ALPHAVANTAGE_*, TELEGRAM_*, PLUGGY_* e FIN_PDF_* nunca chegam ao `claude -p`."""
    rec = Recorder()
    make(rec, env={"PATH": "x", "ALPHA": "fica", "FIN_DB_PATH": "db", **SECRETS}).ask("s", "p", SCHEMA)
    assert rec.calls[0][2] == {"PATH": "x", "ALPHA": "fica", "FIN_DB_PATH": "db"}


def test_e10_filter_also_applies_to_the_real_process_environment(monkeypatch):
    for k, v in SECRETS.items():
        monkeypatch.setenv(k, v)
    env = cc.clean_env()
    assert not [k for k in env if k.upper().startswith(("ALPHAVANTAGE_", "TELEGRAM_", "PLUGGY_",
                                                        "FIN_PDF_"))]
    assert "PATH" in env or "Path" in env


def test_structured_output_and_usage():
    r = make(Recorder()).ask("s", "p", SCHEMA)
    assert r.structured == {"reply": "oi", "proposal": None} and r.text == "oi"
    assert r.input_tokens == 1202 and r.output_tokens == 160 and r.cost_usd == 0.0066


def test_json_inside_result_is_accepted():
    out = envelope(structured_output=None, result=json.dumps({"reply": "ola", "proposal": None}))
    r = make(Recorder(out)).ask("s", "p", SCHEMA)
    assert r.structured == {"reply": "ola", "proposal": None} and r.text == "ola"


def test_plain_text_result_has_no_structure():
    r = make(Recorder(envelope(structured_output=None, result="só texto"))).ask("s", "p", SCHEMA)
    assert r.structured is None and r.text == "só texto"


@pytest.mark.parametrize("stdout", ["não é json", "[]", envelope(is_error=True)])
def test_garbage_or_error_envelope_fails_without_leaking(stdout):
    with pytest.raises(cc.AiFailed) as e:
        make(Recorder(stdout)).ask("s", "SEGREDO-DO-PROMPT", SCHEMA)
    assert "SEGREDO" not in str(e.value)


def test_nonzero_exit_fails():
    with pytest.raises(cc.AiFailed):
        make(Recorder(code=1)).ask("s", "p", SCHEMA)


def test_timeout_propagates_and_missing_exe(monkeypatch):
    with pytest.raises(cc.AiTimeout):
        make(Recorder(exc=cc.AiTimeout("x"))).ask("s", "p", SCHEMA)
    with pytest.raises(cc.AiUnavailable):
        make(Recorder(exc=FileNotFoundError())).ask("s", "p", SCHEMA)
    monkeypatch.setattr(cc, "find_claude", lambda: None)
    with pytest.raises(cc.AiUnavailable):
        cc.ClaudeCli(run=Recorder(), env={}).ask("s", "p", SCHEMA)


def test_run_process_timeout_kills_whole_tree(tmp_path):
    """Pai que dorme: o timeout tem de matar e levantar AiTimeout (sem processo vivo)."""
    import time
    t0 = time.time()
    with pytest.raises(cc.AiTimeout):
        cc.run_process([sys.executable, "-c", "import time; time.sleep(60)"], "", {},
                       str(tmp_path), 1)
    assert time.time() - t0 < 20


def test_run_process_real_roundtrip_via_stdin(tmp_path):
    code = "import sys; print(sys.stdin.read().upper())"
    env = {"PYTHONUTF8": "1", "SystemRoot": os.environ.get("SystemRoot", "")}
    done = cc.run_process([sys.executable, "-c", code], "olá", env, str(tmp_path), 20)
    assert done.returncode == 0 and "OLÁ" in done.stdout


def test_images_go_as_base64_blocks_through_stream_json_with_zero_tools(tmp_path):
    result = json.loads(envelope())
    result["type"] = "result"
    stdout = "\n".join([json.dumps({"type": "system", "subtype": "init"}), "ruído",
                        json.dumps(result)]) + "\n"
    rec = Recorder(stdout=stdout)
    got = make(rec, workdir=str(tmp_path)).ask("S", "PERGUNTA", SCHEMA,
                                               images=[cc.Image("image/png", b"abc")])
    cmd, stdin, *_ = rec.calls[0]
    assert cmd[cmd.index("--input-format") + 1] == "stream-json"
    assert cmd[cmd.index("--output-format") + 1] == "stream-json" and "--verbose" in cmd
    assert cmd[cmd.index("--tools") + 1] == ""
    for flag in ("--disable-slash-commands", "--strict-mcp-config", "--no-session-persistence"):
        assert flag in cmd
    event = json.loads(stdin)
    assert stdin.endswith("\n") and event["type"] == "user"
    assert event["message"]["content"] == [
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "YWJj"}},
        {"type": "text", "text": "PERGUNTA"}]
    assert got.structured == {"reply": "oi", "proposal": None} and got.text == "oi"


def test_stream_without_result_line_fails(tmp_path):
    rec = Recorder(stdout='{"type": "system"}\n')
    with pytest.raises(cc.AiFailed):
        make(rec, workdir=str(tmp_path)).ask("S", "P", SCHEMA, images=[cc.Image("image/png", b"a")])


def test_pdf_passwords_never_reach_the_subprocess():
    assert cc.clean_env({"PATH": "x", "FIN_PDF_SENHAS": "123"}) == {"PATH": "x"}


def test_image_repr_has_no_content():
    assert "abc" not in repr(cc.Image("image/png", b"abc"))
