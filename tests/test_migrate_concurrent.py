"""migrate() roda em vários processos (sync agendado, vigia, bot): não pode falhar nem deixar a view sumir."""
import threading

from fin import db


def test_concurrent_migrate_never_fails_nor_hides_the_view(tmp_path):
    path = tmp_path / "fin.db"
    c = db.connect(path)
    db.migrate(c)
    c.close()
    errors: list[BaseException] = []
    stop = threading.Event()

    def migrator():
        try:
            for _ in range(25):
                conn = db.connect(path)
                db.migrate(conn)
                conn.close()
        except BaseException as exc:  # noqa: BLE001 - o teste quer ver qualquer falha
            errors.append(exc)

    def reader():
        conn = db.connect(path)
        try:
            while not stop.is_set():
                conn.execute("SELECT count(*) FROM v_transactions").fetchone()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            conn.close()

    r = threading.Thread(target=reader)
    ms = [threading.Thread(target=migrator) for _ in range(4)]
    r.start()
    for t in ms:
        t.start()
    for t in ms:
        t.join()
    stop.set()
    r.join()
    assert errors == []
