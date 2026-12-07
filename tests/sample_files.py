"""Arquivos sintéticos para os testes (nenhum dado real)."""
import io
import zipfile

from openpyxl import Workbook
from pypdf import PdfReader, PdfWriter

PNG = b"\x89PNG\r\n\x1a\n" + b"p" * 40
JPEG = b"\xff\xd8\xff\xe0" + b"j" * 40 + b"\xff\xd9"


def _pdf(objects: list[bytes]) -> bytes:
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for n, body in enumerate(objects, 1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % n + body + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for off in offsets:
        out.write(b"%010d 00000 n \n" % off)
    out.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n"
              % (len(objects) + 1, xref))
    return out.getvalue()


def _stream(head: bytes, data: bytes) -> bytes:
    return b"<< " + head + b" /Length %d >>\nstream\n" % len(data) + data + b"\nendstream"


def pdf_text(*lines: str) -> bytes:
    ops = b"BT /F1 12 Tf 14 TL 72 720 Td " + b" ".join(
        b"(" + line.encode("latin-1") + b") Tj T*" for line in lines) + b" ET"
    return _pdf([
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R"
        b" /Resources << /Font << /F1 5 0 R >> >> >>",
        _stream(b"", ops),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ])


def pdf_scanned(jpeg: bytes = JPEG) -> bytes:
    return _pdf([
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792]"
        b" /Resources << /XObject << /Im0 4 0 R >> >> >>",
        _stream(b"/Type /XObject /Subtype /Image /Width 10 /Height 10 /ColorSpace /DeviceRGB"
                b" /BitsPerComponent 8 /Filter /DCTDecode", jpeg),
    ])


def pdf_encrypted(password: str, *lines: str) -> bytes:
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(pdf_text(*lines))))
    writer.encrypt(password, algorithm="AES-256")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def xlsx(rows: list[list], title: str = "Plan1") -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = title
    for row in rows:
        ws.append(row)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def zip_bomb(size: int) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("xl/workbook.xml", b"0" * size)
    return out.getvalue()


def ofx(acctid: str = "99887-1234", card: bool = False,
        txs: tuple = (("A1", "20261103", "-45.90", "MERCADO EXEMPLO"),
                      ("A2", "20261105", "1500.00", "SALARIO"))) -> bytes:
    body = "".join(
        f"<STMTTRN><TRNTYPE>OTHER<DTPOSTED>{day}<TRNAMT>{amount}<FITID>{fitid}"
        f"<MEMO>{memo}</STMTTRN>" for fitid, day, amount, memo in txs)
    period = "<DTSTART>20261101<DTEND>20261130"
    if card:
        stmt = ("<CREDITCARDMSGSRSV1><CCSTMTTRNRS><TRNUID>1<STATUS><CODE>0<SEVERITY>INFO</STATUS>"
                f"<CCSTMTRS><CURDEF>BRL<CCACCTFROM><ACCTID>{acctid}</CCACCTFROM>"
                f"<BANKTRANLIST>{period}{body}</BANKTRANLIST>"
                "<LEDGERBAL><BALAMT>-100.00<DTASOF>20261130</LEDGERBAL>"
                "</CCSTMTRS></CCSTMTTRNRS></CREDITCARDMSGSRSV1>")
    else:
        stmt = ("<BANKMSGSRSV1><STMTTRNRS><TRNUID>1<STATUS><CODE>0<SEVERITY>INFO</STATUS>"
                f"<STMTRS><CURDEF>BRL<BANKACCTFROM><BANKID>237<ACCTID>{acctid}<ACCTTYPE>CHECKING"
                f"</BANKACCTFROM><BANKTRANLIST>{period}{body}</BANKTRANLIST>"
                "<LEDGERBAL><BALAMT>1000.00<DTASOF>20261130</LEDGERBAL>"
                "</STMTRS></STMTTRNRS></BANKMSGSRSV1>")
    head = ("OFXHEADER:100\nDATA:OFXSGML\nVERSION:102\nSECURITY:NONE\nENCODING:USASCII\n"
            "CHARSET:1252\nCOMPRESSION:NONE\nOLDFILEUID:NONE\nNEWFILEUID:NONE\n\n")
    signon = ("<SIGNONMSGSRSV1><SONRS><STATUS><CODE>0<SEVERITY>INFO</STATUS>"
              "<DTSERVER>20261130<LANGUAGE>POR</SONRS></SIGNONMSGSRSV1>")
    return (head + "<OFX>" + signon + stmt + "</OFX>").encode("cp1252")
