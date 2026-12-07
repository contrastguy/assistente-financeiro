"""Leitura dos arquivos recebidos no Telegram (puro: sem rede, sem banco)."""
import logging

import pytest

from fin import files
from fin.chat.mask import mask_document
from fin.config import load_pdf_passwords
from tests import sample_files as s


@pytest.mark.parametrize("name,mime,data,kind", [
    ("extrato.ofx", "", s.ofx(), "ofx"),
    ("sem-extensao", "application/octet-stream", s.ofx(), "ofx"),
    ("fatura.pdf", "application/pdf", s.pdf_text("x"), "pdf"),
    ("fatura", "", s.pdf_text("x"), "pdf"),
    ("a.xlsx", "", s.xlsx([["a"]]), "xlsx"),
    ("a.csv", "text/csv", b"a;b\n", "csv"),
    ("a.TXT", "", b"oi", "txt"),
    ("foto.jpg", "image/jpeg", s.JPEG, "image"),
    ("print", "", s.PNG, "image"),
    ("a.docx", "", b"PK\x03\x04", None),
    ("a.xlsm", "", s.xlsx([["a"]]), None),
    ("a.xls", "application/vnd.ms-excel", b"\xd0\xcf\x11\xe0", None),
    ("a.heic", "image/heic", b"\x00\x00\x00\x18ftypheic", None),
    ("a.zip", "application/zip", b"PK\x03\x04", None),
])
def test_detect(name, mime, data, kind):
    assert files.detect(name, mime, data) == kind


def test_pdf_text():
    got = files.extract("pdf", s.pdf_text("FATURA EXEMPLO", "Total R$ 137,42"))
    assert "FATURA EXEMPLO" in got.text and "137,42" in got.text and not got.images


def test_pdf_with_password_from_env_list():
    data = s.pdf_encrypted("segredo9", "Extrato protegido de exemplo")
    got = files.extract("pdf", data, passwords=("errada", "segredo9"))
    assert "Extrato protegido" in got.text


def test_pdf_password_unknown_warns_without_asking_in_chat():
    data = s.pdf_encrypted("segredo9", "Extrato protegido de exemplo")
    with pytest.raises(files.FileError) as err:
        files.extract("pdf", data, passwords=("errada",))
    msg = str(err.value)
    assert "FIN_PDF_SENHAS" in msg and "Não mande a senha" in msg
    assert "errada" not in msg and "segredo9" not in msg


def test_pdf_scanned_sends_the_embedded_jpeg():
    got = files.extract("pdf", s.pdf_scanned())
    assert got.text == "" and [(i.media_type, i.data) for i in got.images] == [("image/jpeg", s.JPEG)]


def test_pdf_without_text_or_image_warns():
    with pytest.raises(files.FileError, match="não tem texto"):
        files.extract("pdf", s.pdf_text(" "))


def test_broken_pdf_warns_without_content_in_logs(caplog):
    with caplog.at_level(logging.WARNING), pytest.raises(files.FileError, match="Não consegui ler"):
        files.extract("pdf", b"%PDF-1.4 CONTEUDOSECRETO lixo")
    assert "CONTEUDOSECRETO" not in caplog.text


def test_csv_semicolon_latin1():
    data = "Data;Descrição;Valor\n03/11/2026;PÃO;-4,50\n".encode("cp1252")
    got = files.extract("csv", data)
    assert got.text.splitlines() == ["Data | Descrição | Valor", "03/11/2026 | PÃO | -4,50"]


def test_csv_row_limit_is_noted():
    got = files.extract("csv", b"a,b\n" * 2000)
    assert len(got.text.splitlines()) == files.MAX_ROWS and got.notes


def test_xlsx_values():
    from datetime import date
    got = files.extract("xlsx", s.xlsx([["Data", "Valor"], [date(2026, 11, 3), -4.5], [None, 10.0]]))
    assert "Plan1" in got.text and "2026-11-03 | -4,50" in got.text and " | 10" in got.text


def test_xlsx_huge_when_unzipped_is_refused():
    with pytest.raises(files.FileError, match="grande demais"):
        files.extract("xlsx", s.zip_bomb(files.MAX_UNZIPPED + 1))


def test_xlsx_broken():
    with pytest.raises(files.FileError):
        files.extract("xlsx", b"nao e zip")


def test_txt_and_binary_disguised_as_txt():
    assert files.extract("txt", "olá".encode("utf-8")).text == "olá"
    with pytest.raises(files.FileError):
        files.extract("txt", b"\x00\x01\x02")


def test_image_by_magic_bytes_and_size_limit():
    got = files.extract("image", s.PNG)
    assert got.images[0].media_type == "image/png"
    with pytest.raises(files.FileError, match="como foto"):
        files.extract("image", s.PNG + b"0" * files.MAX_IMAGE_BYTES)


@pytest.mark.parametrize("raw", [
    "4111 1111 1111 1111", "4111.1111.1111.1111", "4111-1111-1111-1111", "4111111111111111",
    "**** **** **** 1234", "XXXX.XXXX.XXXX.1234", "•••• 1234", "final 1234", "Final: 1234",
    "12345-6", "98765-X", "123.456.789-09", "12345678909", "fulano@exemplo.com",
])
def test_mask_document_hides_identifiers(raw):
    out = mask_document(f"antes {raw} depois")
    assert raw not in out and "1234" not in out and "1111" not in out
    assert out.startswith("antes ") and out.endswith(" depois")


@pytest.mark.parametrize("raw", [
    "R$ 1.234,56", "saldo final 1234,56", "-4,50", "2026-11-03", "03/11/2026", "12/2026", "R$ 137,42",
])
def test_mask_document_keeps_values_and_dates(raw):
    assert mask_document(f"a {raw} b") == f"a {raw} b"


def test_pdf_passwords_from_env():
    assert load_pdf_passwords({"FIN_PDF_SENHAS": " 123 ; abc,, "}) == ("123", "abc")
    assert load_pdf_passwords({}) == ()
