from app import database
from app.reset_demo import main


def test_reset_demo_initializes_empty_database(tmp_path, monkeypatch) -> None:
    empty_database = tmp_path / "empty.sqlite"
    monkeypatch.setattr(database, "DB_PATH", empty_database)

    main()

    with database._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 6
        assert conn.execute("SELECT COUNT(*) FROM employees").fetchone()[0] == 40
