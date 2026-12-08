import hashlib
import os
import subprocess
import sys
from pathlib import Path

from app.database import (
    _connect,
    is_legacy_password_hash,
    password_hash,
    reset_demo_data,
    verify_password_hash,
)
from app.services import verify_password


def _check_app_configuration(tmp_path, settings: dict[str, str], script: str):
    env = os.environ.copy()
    env.update(settings)
    env["DATABASE_PATH"] = str(tmp_path / "session-config.sqlite")
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_argon2id_hashes_use_unique_salts_and_verify_passwords() -> None:
    first_hash = password_hash("same-password")
    second_hash = password_hash("same-password")

    assert first_hash.startswith("$argon2id$")
    assert first_hash != second_hash
    assert verify_password_hash("same-password", first_hash)
    assert not verify_password_hash("wrong-password", first_hash)


def test_legacy_sha256_hash_is_upgraded_after_successful_login() -> None:
    reset_demo_data()
    legacy_password = "legacy-account-password"
    legacy_hash = hashlib.sha256(legacy_password.encode("utf-8")).hexdigest()
    with _connect() as conn:
        conn.execute(
            "INSERT INTO users (username, password_hash, full_name, roles) "
            "VALUES (?, ?, ?, ?)",
            ("legacy-account", legacy_hash, "Синтетический пользователь", "guard"),
        )

    assert verify_password("legacy-account", legacy_password)
    assert not verify_password("legacy-account", "incorrect-password")
    with _connect() as conn:
        upgraded_hash = conn.execute(
            "SELECT password_hash FROM users WHERE username = ?",
            ("legacy-account",),
        ).fetchone()["password_hash"]

    assert upgraded_hash.startswith("$argon2id$")
    assert not is_legacy_password_hash(upgraded_hash)


def test_development_secret_is_random_and_production_requires_secure_settings(tmp_path) -> None:
    development = _check_app_configuration(
        tmp_path,
        {"APP_ENV": "development", "APP_SECRET": "", "COOKIE_SECURE": ""},
        "import app.main as app; "
        "assert app.APP_SECRET != 'development-only-secret'; "
        "assert len(app.APP_SECRET) >= 32; "
        "assert not app.COOKIE_SECURE",
    )
    assert development.returncode == 0, development.stderr

    production = _check_app_configuration(
        tmp_path,
        {
            "APP_ENV": "production",
            "APP_SECRET": "a" * 48,
            "COOKIE_SECURE": "true",
        },
        "from app.main import app\n"
        "from fastapi.testclient import TestClient\n"
        "with TestClient(app, base_url='https://testserver', follow_redirects=False) as client:\n"
        "    response = client.post('/login', data={'username': 'admin', 'password': 'admin123'})\n"
        "    cookie = response.headers['set-cookie'].lower()\n"
        "    assert 'secure' in cookie and 'httponly' in cookie",
    )
    assert production.returncode == 0, production.stderr

    for settings in (
        {"APP_ENV": "production", "APP_SECRET": "", "COOKIE_SECURE": "true"},
        {"APP_ENV": "production", "APP_SECRET": "a" * 48, "COOKIE_SECURE": "false"},
    ):
        rejected = _check_app_configuration(
            tmp_path,
            settings,
            "import app.main",
        )
        assert rejected.returncode != 0
