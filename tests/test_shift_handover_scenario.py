from datetime import datetime, timedelta
import time

from fastapi.testclient import TestClient

from app.database import _connect, reset_demo_data
from app.main import app
from app.services import (
    employee_by_user_id,
    user_by_username,
)
from app.timezones import DEFAULT_TIMEZONE, UTC, get_timezone


def test_chief_guard_handover_and_missed_report_notification(monkeypatch) -> None:
    reset_demo_data()
    now = datetime.now(get_timezone(DEFAULT_TIMEZONE)).replace(second=0, microsecond=0)
    shift_start = now - timedelta(hours=2)
    shift_end = now + timedelta(hours=4)
    guard_user = user_by_username("guard1")
    replacement_user = user_by_username("guard2")
    guard_employee = employee_by_user_id(guard_user["id"])
    replacement_employee = employee_by_user_id(replacement_user["id"])

    with _connect() as conn:
        post = conn.execute(
            "SELECT id, inventory FROM posts ORDER BY id LIMIT 1"
        ).fetchone()
        conn.execute(
            "UPDATE posts SET report_interval_hours = 1, patrol_interval_hours = 1 WHERE id = ?",
            (post["id"],),
        )
    monkeypatch.setattr(
        "app.main.notification_monitor_settings",
        lambda: (10, 15, 10, 5),
    )

    with (
        TestClient(app, base_url="https://testserver", follow_redirects=False) as chief_client,
        TestClient(app, base_url="https://testserver", follow_redirects=False) as guard_client,
    ):
        chief_login = chief_client.post(
            "/login",
            data={"username": "chief", "password": "chief123"},
        )
        guard_login = guard_client.post(
            "/login",
            data={"username": "guard1", "password": "guard123"},
        )
        assert chief_login.status_code == 302
        assert guard_login.status_code == 302

        assigned = chief_client.post(
            "/schedule/add",
            data={
                "post_id": post["id"],
                "employee_id": guard_employee["id"],
                "start_date": shift_start.strftime("%d.%m.%Y"),
                "start_time": shift_start.strftime("%H:%M"),
                "end_date": shift_end.strftime("%d.%m.%Y"),
                "end_time": shift_end.strftime("%H:%M"),
            },
        )
        assert assigned.status_code == 303
        with _connect() as conn:
            shift = conn.execute(
                """
                SELECT id FROM shifts
                WHERE post_id = ? AND employee_id = ?
                ORDER BY id DESC LIMIT 1
                """,
                (post["id"], guard_employee["id"]),
            ).fetchone()
        shift_id = shift["id"]

        check_in = guard_client.post(
            f"/guard/shift/{shift_id}/check-in",
            files={"photo": ("check-in.jpg", b"demo-photo-bytes", "image/jpeg")},
        )
        inventory_items = [item.strip("'\" ") for item in post["inventory"].strip("[]").split(",")]
        inventory = guard_client.post(
            f"/guard/shift/{shift_id}/inventory",
            data=[("present_items", item) for item in inventory_items],
        )
        assert check_in.status_code == 303
        assert inventory.status_code == 303

        with _connect() as conn:
            check_in_event = conn.execute(
                "SELECT id FROM shift_events WHERE shift_id = ? AND event_type = 'check_in'",
                (shift_id,),
            ).fetchone()
            old_check_in = (
                shift_start.astimezone(UTC) + timedelta(minutes=3)
            ).isoformat(timespec="seconds")
            conn.execute(
                "UPDATE shift_events SET occurred_at = ? WHERE id = ?",
                (old_check_in, check_in_event["id"]),
            )
        deadline = time.monotonic() + 10
        missed_report_alert = None
        while time.monotonic() < deadline:
            with _connect() as conn:
                missed_report_alert = conn.execute(
                    """
                    SELECT id FROM notifications
                    WHERE user_id = (SELECT id FROM users WHERE username = 'chief')
                      AND dedupe_key LIKE ?
                    LIMIT 1
                    """,
                    (f"shift:{shift_id}:report:%",),
                ).fetchone()
            if missed_report_alert:
                break
            time.sleep(0.1)
        assert missed_report_alert is not None

        report = guard_client.post(f"/guard/shift/{shift_id}/report")
        patrol = guard_client.post(f"/guard/shift/{shift_id}/patrol")
        handover = guard_client.post(
            f"/guard/shift/{shift_id}/handover",
            data={
                "handover_mode": "передал",
                "replacement_employee_id": replacement_employee["id"],
            },
        )
        assert report.status_code == 303
        assert patrol.status_code == 303
        assert handover.status_code == 303

        with _connect() as conn:
            event_types = {
                row["event_type"]
                for row in conn.execute(
                    "SELECT event_type FROM shift_events WHERE shift_id = ?",
                    (shift_id,),
                ).fetchall()
            }
            chief = conn.execute(
                "SELECT id FROM users WHERE username = 'chief'"
            ).fetchone()
            alerts = conn.execute(
                """
                SELECT title, message FROM notifications
                WHERE user_id = ? AND title = 'Пропущен: доклад «всё в порядке»'
                """,
                (chief["id"],),
            ).fetchall()
            handover_row = conn.execute(
                """
                SELECT details FROM shift_events
                WHERE shift_id = ? AND event_type = 'handover'
                ORDER BY id DESC LIMIT 1
                """,
                (shift_id,),
            ).fetchone()

    assert {"check_in", "inventory", "report", "patrol", "handover"} <= event_types
    assert len(alerts) == 1
    assert "после последнего действия прошло больше" in alerts[0]["message"]
    assert replacement_employee["full_name"] in handover_row["details"]
