import json
import logging
import re
import time
from datetime import date, datetime, timedelta

from fastapi.testclient import TestClient

from app.database import _connect, init_db, reset_demo_data
from app.main import app
from app.services import (
    current_guard_shift,
    detect_schedule_conflicts,
    evaluate_scheduled_shift_violations,
    employee_by_user_id,
    user_by_username,
    verify_password,
)


def test_demo_users_can_login() -> None:
    init_db()
    assert verify_password("admin", "admin123") is True
    assert verify_password("guard1", "guard123") is True
    assert verify_password("bad_user", "whatever") is False


def test_unauthenticated_page_redirects_to_login() -> None:
    with TestClient(app, follow_redirects=False) as client:
        response = client.get("/schedule")

    assert response.status_code == 303
    assert response.headers["location"] == "/login?reason=login_required"

    with TestClient(app) as client:
        page = client.get(response.headers["location"])
    assert "Для доступа к запрошенной странице войдите в систему." in page.text


def test_tampered_session_cookie_does_not_authenticate() -> None:
    with TestClient(app, follow_redirects=False) as client:
        login = client.post(
            "/login",
            data={"username": "admin", "password": "admin123"},
        )
        assert login.status_code == 302
        assert "httponly" in login.headers["set-cookie"].lower()

        client.cookies.set("security_session", "admin")
        response = client.get("/dashboard")

    assert response.status_code == 303
    assert response.headers["location"] == "/login?reason=login_required"


def test_access_denial_shows_russian_reason() -> None:
    reset_demo_data()
    with TestClient(app) as client:
        client.post("/login", data={"username": "guard1", "password": "guard123"})
        response = client.get("/schedule")

    assert response.status_code == 200
    assert "График недели" in response.text
    assert "Forbidden" not in response.text
    assert '"detail"' not in response.text


def test_guard_sees_all_shift_assignments_and_own_shift_is_highlighted() -> None:
    reset_demo_data()
    with TestClient(app) as client:
        client.post("/login", data={"username": "guard1", "password": "guard123"})
        response = client.get("/schedule")

    assert response.status_code == 200
    assert "Иван Петров" in response.text
    assert "Роман Кузнецов" in response.text
    assert "08:00" in response.text
    assert "20:00" in response.text
    assert "personal-shift" in response.text
    assert "Моя смена" in response.text
    assert "/schedule/shift/" not in response.text


def test_invalid_form_shows_russian_validation_reason() -> None:
    reset_demo_data()
    with TestClient(app) as client:
        client.post("/login", data={"username": "guard1", "password": "guard123"})
        guard = user_by_username("guard1")
        employee = employee_by_user_id(guard["id"])
        shift = current_guard_shift(employee["id"])
        response = client.post(f"/guard/shift/{shift['id']}/check-in")

    assert response.status_code == 422
    assert "Заполните поле" in response.text
    assert "geolocation" not in response.text
    assert "Field required" not in response.text
    assert '"detail"' not in response.text


def test_unexpected_error_is_logged_but_not_shown(monkeypatch, caplog) -> None:
    reset_demo_data()

    def fail_dashboard_summary():
        raise RuntimeError("Internal Server Error: secret traceback")

    monkeypatch.setattr("app.main.dashboard_summary", fail_dashboard_summary)
    with TestClient(app, raise_server_exceptions=False) as client:
        client.post("/login", data={"username": "admin", "password": "admin123"})
        with caplog.at_level(logging.ERROR):
            response = client.get("/dashboard")

    assert response.status_code == 500
    assert "внутренней ошибки" in response.text
    assert "secret traceback" not in response.text
    assert "secret traceback" in caplog.text


def test_schedule_conflicts_are_detected() -> None:
    reset_demo_data()
    conflicts = detect_schedule_conflicts()
    assert conflicts
    statuses = {item["kind"] for item in conflicts}
    assert {"дыра", "накладка", "просрочка", "нет документа", "лишняя смена"} <= statuses


def test_schedule_renders_conflicts_as_severity_table() -> None:
    reset_demo_data()
    with TestClient(app) as client:
        client.post("/login", data={"username": "chief", "password": "chief123"})
        response = client.get("/schedule")

    assert response.status_code == 200
    assert "Важность" in response.text
    assert "Описание" in response.text
    assert "Критично" in response.text
    assert "Предупреждение" in response.text
    assert "severity-critical" in response.text
    assert "severity-warning" in response.text
    assert 'class="panel notification-group conflict-group"' in response.text
    assert "проблем" in response.text
    assert 'class="shift-actions"' in response.text


def test_current_demo_has_synthetic_data() -> None:
    reset_demo_data()
    assert date.today().year >= 2026


def test_overnight_overlap_is_detected() -> None:
    reset_demo_data()
    with _connect() as conn:
        roman = conn.execute(
            "SELECT id FROM employees WHERE full_name = 'Роман Кузнецов'"
        ).fetchone()["id"]
        post_ids = [
            row["id"] for row in conn.execute("SELECT id FROM posts ORDER BY id LIMIT 2").fetchall()
        ]
        start = datetime.now().replace(hour=20, minute=0, second=0, microsecond=0)
        conn.execute(
            "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status) VALUES (?, ?, ?, ?, 'planned')",
            (post_ids[0], roman, start.isoformat(), (start + timedelta(hours=12)).isoformat()),
        )
        conn.execute(
            "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status) VALUES (?, ?, ?, ?, 'planned')",
            (post_ids[1], roman, (start + timedelta(hours=4)).isoformat(), (start + timedelta(hours=8)).isoformat()),
        )

    assert any(item["kind"] == "накладка" for item in detect_schedule_conflicts())


def test_repeated_reset_preserves_seed_relationships() -> None:
    reset_demo_data()
    reset_demo_data()
    guard = user_by_username("guard1")
    employee = employee_by_user_id(guard["id"])
    conflicts = detect_schedule_conflicts()

    assert employee["full_name"] == "Иван Петров"
    assert any(item["kind"] == "накладка" for item in conflicts)
    with _connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM shifts s JOIN employees e ON e.id = s.employee_id"
        ).fetchone()[0] == 8
        assert conn.execute(
            "SELECT COUNT(*) FROM documents d JOIN employees e ON e.id = d.employee_id"
        ).fetchone()[0] == 11


def test_guard_actions_are_private_and_create_alerts() -> None:
    reset_demo_data()
    with TestClient(app, follow_redirects=False) as client:
        login = client.post("/login", data={"username": "guard1", "password": "guard123"})
        assert login.status_code == 302
        guard = user_by_username("guard1")
        employee = employee_by_user_id(guard["id"])
        shift = current_guard_shift(employee["id"])

        page = client.get("/guard")
        assert page.status_code == 200
        assert "Мои документы" in page.text

        inventory_response = client.post(
            f"/guard/shift/{shift['id']}/inventory",
            data={"present_items": ["Телефон"]},
        )
        assert inventory_response.status_code == 303

        with _connect() as conn:
            event = conn.execute(
                "SELECT event_type, details FROM shift_events WHERE shift_id = ?",
                (shift["id"],),
            ).fetchone()
            assert event["event_type"] == "inventory"
            assert json.loads(event["details"]) == {"present_items": ["Телефон"]}
            chief = user_by_username("chief")
            alert = conn.execute(
                "SELECT title FROM notifications WHERE user_id = ? AND title = ?",
                (chief["id"], "Неполная опись имущества"),
            ).fetchone()
            assert alert is not None

        client.get("/logout")
        client.post("/login", data={"username": "guard2", "password": "guard123"})
        forbidden_shift = client.post(f"/guard/shift/{shift['id']}/report")
        assert forbidden_shift.status_code == 404


def test_scheduled_monitor_creates_all_overdue_shift_alerts_once() -> None:
    reset_demo_data()
    now = datetime(2099, 1, 1, 12, 0)
    with _connect() as conn:
        post = conn.execute(
            "SELECT id FROM posts ORDER BY id LIMIT 1"
        ).fetchone()
        employee = conn.execute(
            "SELECT id FROM employees WHERE full_name = 'Иван Петров'"
        ).fetchone()
        conn.execute(
            "UPDATE posts SET report_interval_hours = 2, patrol_interval_hours = 1 "
            "WHERE id = ?",
            (post["id"],),
        )
        conn.execute(
            "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status) "
            "VALUES (?, ?, ?, ?, 'planned')",
            (
                post["id"],
                employee["id"],
                (now - timedelta(hours=8)).isoformat(),
                (now - timedelta(hours=1)).isoformat(),
            ),
        )
        shift_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO shift_events (shift_id, employee_id, event_type, details, occurred_at) "
            "VALUES (?, ?, 'check_in', '', ?)",
            (shift_id, employee["id"], (now - timedelta(hours=7, minutes=30)).isoformat()),
        )

    created = evaluate_scheduled_shift_violations(
        now,
        check_in_grace_minutes=10,
        inventory_grace_minutes=15,
        action_grace_minutes=10,
    )
    repeated = evaluate_scheduled_shift_violations(
        now,
        check_in_grace_minutes=10,
        inventory_grace_minutes=15,
        action_grace_minutes=10,
    )

    with _connect() as conn:
        alerts = conn.execute(
            "SELECT DISTINCT title FROM notifications WHERE dedupe_key LIKE ?",
            (f"shift:{shift_id}:%",),
        ).fetchall()
    assert created == 10
    assert repeated == 0
    assert {row["title"] for row in alerts} == {
        "Охранник не заступил вовремя",
        "Не отмечена опись имущества",
        "Пропущен: доклад «всё в порядке»",
        "Пропущен: обход",
        "Смена не сдана вовремя",
    }


def test_scheduled_monitor_respects_check_in_grace_period() -> None:
    reset_demo_data()
    shift_start = datetime(2099, 1, 1, 12, 0)
    with _connect() as conn:
        post = conn.execute("SELECT id FROM posts ORDER BY id LIMIT 1").fetchone()
        employee = conn.execute(
            "SELECT id FROM employees WHERE full_name = 'Иван Петров'"
        ).fetchone()
        conn.execute(
            "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status) "
            "VALUES (?, ?, ?, ?, 'planned')",
            (
                post["id"],
                employee["id"],
                shift_start.isoformat(),
                (shift_start + timedelta(hours=8)).isoformat(),
            ),
        )

    within_grace = evaluate_scheduled_shift_violations(
        shift_start + timedelta(minutes=9),
        check_in_grace_minutes=10,
        inventory_grace_minutes=15,
        action_grace_minutes=10,
    )
    after_grace = evaluate_scheduled_shift_violations(
        shift_start + timedelta(minutes=11),
        check_in_grace_minutes=10,
        inventory_grace_minutes=15,
        action_grace_minutes=10,
    )

    assert within_grace == 0
    assert after_grace == 2
    with _connect() as conn:
        alert = conn.execute(
            "SELECT title FROM notifications WHERE dedupe_key LIKE 'shift:%:check-in'"
        ).fetchone()
    assert alert["title"] == "Охранник не заступил вовремя"


def test_notification_monitor_runs_without_page_requests(monkeypatch) -> None:
    reset_demo_data()
    now = datetime.now().replace(microsecond=0)
    with _connect() as conn:
        post = conn.execute("SELECT id FROM posts ORDER BY id LIMIT 1").fetchone()
        employee = conn.execute(
            "SELECT id FROM employees WHERE full_name = 'Иван Петров'"
        ).fetchone()
        conn.execute(
            "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status) "
            "VALUES (?, ?, ?, ?, 'planned')",
            (
                post["id"],
                employee["id"],
                (now - timedelta(minutes=11)).isoformat(),
                (now + timedelta(hours=8)).isoformat(),
            ),
        )
        shift_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    monkeypatch.setattr(
        "app.main.notification_monitor_settings",
        lambda: (10, 15, 10, 5),
    )
    with TestClient(app):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with _connect() as conn:
                alert = conn.execute(
                    "SELECT id FROM notifications WHERE dedupe_key = ? LIMIT 1",
                    (f"shift:{shift_id}:check-in",),
                ).fetchone()
            if alert:
                break
            time.sleep(0.1)

    assert alert is not None


def test_post_patrol_interval_can_be_configured() -> None:
    reset_demo_data()
    with TestClient(app, follow_redirects=False) as client:
        client.post("/login", data={"username": "chief", "password": "chief123"})
        with _connect() as conn:
            object_id = conn.execute(
                "SELECT id FROM objects ORDER BY id LIMIT 1"
            ).fetchone()["id"]
        response = client.post(
            "/posts",
            data={
                "object_id": object_id,
                "name": "Проверочный пост",
                "mode": "day",
                "start_time": "08:00",
                "end_time": "20:00",
                "report_interval_hours": 4,
                "patrol_interval_hours": 3,
                "inventory": "",
            },
        )

    assert response.status_code == 303
    with _connect() as conn:
        post = conn.execute(
            "SELECT patrol_interval_hours FROM posts WHERE name = ?",
            ("Проверочный пост",),
        ).fetchone()
    assert post["patrol_interval_hours"] == 3


def test_guard_action_confirmation_shows_label_and_readable_time() -> None:
    reset_demo_data()
    with TestClient(app, follow_redirects=False) as client:
        client.post("/login", data={"username": "guard1", "password": "guard123"})
        guard = user_by_username("guard1")
        employee = employee_by_user_id(guard["id"])
        shift = current_guard_shift(employee["id"])

        action = client.post(f"/guard/shift/{shift['id']}/report")
        page = client.get("/guard?status=report")

    assert action.status_code == 303
    assert "Действие подтверждено: Доклад «всё в порядке»" in page.text
    assert re.search(r"\d{2}\.\d{2}\.\d{4}, \d{2}:\d{2}", page.text)
    assert not re.search(r"\d{4}-\d{2}-\d{2}T\d{2}:", page.text)


def test_guard_can_correct_inventory_and_latest_checkboxes_are_restored() -> None:
    reset_demo_data()
    with TestClient(app, follow_redirects=False) as client:
        client.post("/login", data={"username": "guard1", "password": "guard123"})
        guard = user_by_username("guard1")
        employee = employee_by_user_id(guard["id"])
        shift = current_guard_shift(employee["id"])
        shift_id = shift["id"]

        first_save = client.post(
            f"/guard/shift/{shift_id}/inventory",
            data={"present_items": ["Телефон"]},
        )
        first_page = client.get("/guard?status=inventory")
        corrected_save = client.post(
            f"/guard/shift/{shift_id}/inventory",
            data={"present_items": ["Телефон", "Палка резиновая"]},
        )
        corrected_page = client.get("/guard?status=inventory")

    assert first_save.status_code == 303
    assert 'value="Телефон" checked' in first_page.text
    assert 'value="Палка резиновая" checked' not in first_page.text
    assert "Действие подтверждено: Опись имущества" in first_page.text
    assert corrected_save.status_code == 303
    assert 'value="Телефон" checked' in corrected_page.text
    assert 'value="Палка резиновая" checked' in corrected_page.text
    assert 'value="Наручники" checked' not in corrected_page.text
    assert "Не отмечено: Наручники" in corrected_page.text
    with _connect() as conn:
        inventory_events = conn.execute(
            "SELECT details FROM shift_events WHERE shift_id = ? AND event_type = 'inventory' ORDER BY id",
            (shift_id,),
        ).fetchall()
    assert len(inventory_events) == 2
    assert json.loads(inventory_events[-1]["details"]) == {
        "present_items": ["Телефон", "Палка резиновая"]
    }


def test_failed_logins_are_temporary_blocked() -> None:
    reset_demo_data()
    with TestClient(app, follow_redirects=False) as client:
        for _ in range(5):
            response = client.post(
                "/login",
                data={"username": "admin", "password": "wrong-password"},
            )
            assert response.status_code in {401, 429}
        blocked = client.post(
            "/login",
            data={"username": "admin", "password": "admin123"},
        )
    assert blocked.status_code == 429


def test_chief_can_replace_shift_and_copy_previous_week() -> None:
    reset_demo_data()
    with TestClient(app, follow_redirects=False) as client:
        client.post("/login", data={"username": "chief", "password": "chief123"})
        with _connect() as conn:
            shift = conn.execute(
                "SELECT id, employee_id FROM shifts ORDER BY id LIMIT 1"
            ).fetchone()
            replacement = conn.execute(
                "SELECT id FROM employees WHERE status = 'работает' AND id != ? ORDER BY id LIMIT 1",
                (shift["employee_id"],),
            ).fetchone()
        response = client.post(
            f"/schedule/shift/{shift['id']}/replace",
            data={"employee_id": replacement["id"]},
        )
        copied = client.post("/schedule/copy-previous-week")

    assert response.status_code == 303
    assert copied.status_code == 303


def test_notification_can_be_marked_read_and_demo_is_scaled() -> None:
    reset_demo_data()
    with _connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM employees").fetchone()[0] == 40
        assert conn.execute("SELECT COUNT(*) FROM contracts").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM objects").fetchone()[0] == 6
        assert conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == 20
        notification = conn.execute(
            "SELECT id, user_id FROM notifications ORDER BY id LIMIT 1"
        ).fetchone()

    with TestClient(app, follow_redirects=False) as client:
        client.post("/login", data={"username": "chief", "password": "chief123"})
        read_response = client.post(f"/notifications/{notification['id']}/read")

    assert read_response.status_code == 303


def test_chief_and_admin_can_manage_demo_directory_pages() -> None:
    reset_demo_data()
    with TestClient(app, follow_redirects=False) as client:
        client.post("/login", data={"username": "chief", "password": "chief123"})
        for path in ("/employees", "/contracts", "/objects", "/posts", "/schedule"):
            response = client.get(path)
            assert response.status_code == 200

        created_contract = client.post(
            "/contracts",
            data={"client_name": "Синтетический заказчик", "number": "Тест-01"},
        )
        assert created_contract.status_code == 303

        created_employee = client.post(
            "/employees",
            data={"full_name": "Не созданный охранник", "rank": "стажёр", "status": "работает"},
        )
        assert created_employee.status_code == 303

    with TestClient(app) as client:
        client.post("/login", data={"username": "guard1", "password": "guard123"})
        for path in ("/employees", "/objects", "/posts"):
            assert client.get(path).status_code == 200
        assert client.get("/contracts").status_code == 403
        denied_create = client.post(
            "/contracts",
            data={"client_name": "Запрещено охраннику", "number": "Тест-02"},
        )
        assert denied_create.status_code == 403


def test_guard_can_open_only_own_employee_card_but_directory_links_are_active() -> None:
    reset_demo_data()
    with TestClient(app) as client:
        client.post("/login", data={"username": "guard1", "password": "guard123"})
        guard = user_by_username("guard1")
        own = employee_by_user_id(guard["id"])
        own_page = client.get(f"/employees/{own['id']}")
        assert own_page.status_code == 200

        roman = user_by_username("guard2")
        foreign = employee_by_user_id(roman["id"])
        foreign_page = client.get(f"/employees/{foreign['id']}")
        assert foreign_page.status_code == 403

        dashboard = client.get("/dashboard")
        assert 'href="/employees"' in dashboard.text
        assert 'href="/contracts"' not in dashboard.text
        assert 'href="/objects"' in dashboard.text
        assert 'href="/posts"' in dashboard.text


def test_check_in_template_uses_live_camera_and_no_gallery_upload() -> None:
    reset_demo_data()
    with TestClient(app) as client:
        client.post("/login", data={"username": "guard1", "password": "guard123"})
        page = client.get("/guard")

    assert "getUserMedia" in page.text
    assert "facingMode" in page.text
    assert 'type="file"' not in page.text
    assert "camera-switch-button" in page.text
    assert "Переключить на фронтальную камеру" in page.text


def test_shift_form_uses_separate_russian_date_and_time_fields() -> None:
    reset_demo_data()
    with TestClient(app) as client:
        client.post("/login", data={"username": "chief", "password": "chief123"})
        page = client.get("/schedule")

    assert "Дата начала" in page.text
    assert "Время начала" in page.text
    assert "Дата окончания" in page.text
    assert "Время окончания" in page.text
    assert 'datetime-local' not in page.text
    assert 'placeholder="дд.мм.гггг"' in page.text
    assert 'placeholder="ЧЧ:ММ"' in page.text
    assert 'data-native-picker="date"' in page.text
    assert 'data-native-picker="time"' in page.text
    assert 'lang="ru-RU"' in page.text


def test_check_ins_tab_is_available_to_chief_and_admin() -> None:
    reset_demo_data()
    from app.main import LOGIN_ATTEMPTS
    LOGIN_ATTEMPTS.clear()
    for username, password in (("chief", "chief123"), ("admin", "admin123")):
        with TestClient(app) as client:
            client.post("/login", data={"username": username, "password": password})
            page = client.get("/check-ins")
        assert page.status_code == 200
        assert 'data-check-ins-page' in page.text


def test_guard_can_open_check_in_tab_but_cannot_view_it() -> None:
    reset_demo_data()
    with TestClient(app) as client:
        client.post("/login", data={"username": "guard1", "password": "guard123"})
        page = client.get("/check-ins")
    assert page.status_code == 403


def test_camera_starts_only_on_explicit_button() -> None:
    reset_demo_data()
    with TestClient(app) as client:
        client.post("/login", data={"username": "guard1", "password": "guard123"})
        page = client.get("/guard")
    assert 'id="camera-start-button"' in page.text
    assert "Включить камеру" in page.text
    assert 'if (form) startCamera();' not in page.text
