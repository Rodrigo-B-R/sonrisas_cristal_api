"""Refresh tokens, forgotten password, daycare isolation in /daycares and the connection pool."""

import pytest

import app.routers.session as session_router
from app.database import SessionLocal
from app.models import User
from app.security import reset_codes
from tests.conftest import PASSWORD

NEW_PASSWORD = "NewSecret456"


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def login_body(client, username="employee_a", password=PASSWORD):
    response = client.post("/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return response.json()


# ── Refresh tokens ───────────────────────────────────────────────────


def test_refresh_gives_a_new_pair_that_works(client):
    first = login_body(client)
    response = client.post("/refresh", json={"refreshToken": first["refreshToken"]})
    assert response.status_code == 200
    second = response.json()
    assert second["token"] != first["token"] and second["refreshToken"] != first["refreshToken"]
    assert client.get("/profile", headers=bearer(second["token"])).status_code == 200


def test_a_refresh_token_works_only_once(client, security_events):
    first = login_body(client)
    assert client.post("/refresh", json={"refreshToken": first["refreshToken"]}).status_code == 200
    again = client.post("/refresh", json={"refreshToken": first["refreshToken"]})
    assert again.status_code == 401
    assert "refresh_token_reused" in {event["event"] for event in security_events}


def test_tokens_cannot_be_swapped(client):
    """An access token is not a refresh token, and the other way around."""
    body = login_body(client)
    assert client.post("/refresh", json={"refreshToken": body["token"]}).status_code == 401
    assert client.get("/profile", headers=bearer(body["refreshToken"])).status_code == 401


def test_refresh_rejects_garbage(client):
    response = client.post("/refresh", json={"refreshToken": "garbage"})
    assert response.status_code == 401
    assert response.json() == {"error": "Invalid refresh token"}


def test_changing_the_password_closes_the_other_sessions(client):
    phone, tablet = login_body(client), login_body(client)
    changed = client.put(
        "/profile/password",
        headers=bearer(phone["token"]),
        json={"currentPassword": PASSWORD, "newPassword": NEW_PASSWORD},
    )
    assert changed.status_code == 200
    assert client.post("/refresh", json={"refreshToken": tablet["refreshToken"]}).status_code == 401
    assert client.post("/refresh", json={"refreshToken": phone["refreshToken"]}).status_code == 401
    assert login_body(client, password=NEW_PASSWORD)["refreshToken"]


def test_a_manager_reset_closes_the_sessions_of_that_person(client, login, world):
    employee = login_body(client)
    reset = client.post(f"/staff/{world['ids']['employee_a']}/password", headers=login("manager_a"))
    assert reset.status_code == 200
    assert client.post("/refresh", json={"refreshToken": employee["refreshToken"]}).status_code == 401


def test_a_terminated_person_cannot_refresh(client, world):
    body = login_body(client)
    with SessionLocal() as db:
        db.get(User, world["ids"]["employee_a"]).is_active = False
        db.commit()
    assert client.post("/refresh", json={"refreshToken": body["refreshToken"]}).status_code == 401


def test_logout_can_close_the_refresh_token_too(client):
    body = login_body(client)
    closed = client.post("/logout", headers=bearer(body["token"]), json={"refreshToken": body["refreshToken"]})
    assert closed.status_code == 200
    assert client.post("/refresh", json={"refreshToken": body["refreshToken"]}).status_code == 401


def test_logout_without_a_body_still_works(client):
    """The Android app sends an empty body."""
    body = login_body(client)
    assert client.post("/logout", headers=bearer(body["token"])).status_code == 200


# ── Forgotten password ───────────────────────────────────────────────


@pytest.fixture
def sent(monkeypatch):
    """The emails that would have been sent: [(user_id, address, name, code)]."""
    outbox = []
    monkeypatch.setattr(session_router, "send_reset_code", lambda *args: outbox.append(args))
    reset_codes._codes.clear()
    return outbox


def test_forgot_password_full_flow(client, sent, world):
    old = login_body(client)
    asked = client.post("/password/forgot", json={"username": "employee_a"})
    assert asked.status_code == 202
    (user_id, address, _name, code), = sent
    assert user_id == world["ids"]["employee_a"] and address == "employee_a@example.com"

    response = client.post("/password/reset", json={"username": "employee_a", "code": code, "newPassword": NEW_PASSWORD})
    assert response.status_code == 200
    assert login_body(client, password=NEW_PASSWORD)
    assert client.post("/login", json={"username": "employee_a", "password": PASSWORD}).status_code == 401
    # the sessions opened with the old password cannot be renewed
    assert client.post("/refresh", json={"refreshToken": old["refreshToken"]}).status_code == 401
    # and the code was spent
    again = client.post("/password/reset", json={"username": "employee_a", "code": code, "newPassword": "Other789xyz"})
    assert again.status_code == 400


def test_forgot_password_does_not_reveal_who_exists(client, sent):
    known = client.post("/password/forgot", json={"username": "employee_a"})
    unknown = client.post("/password/forgot", json={"username": "nobody"})
    assert known.status_code == unknown.status_code == 202
    assert known.json() == unknown.json()
    assert len(sent) == 1  # only the real account gets an email


def test_wrong_codes_burn_the_code(client, sent):
    client.post("/password/forgot", json={"username": "employee_a"})
    code = sent[0][3]
    for _ in range(5):
        wrong = client.post("/password/reset", json={"username": "employee_a", "code": "WRONG123", "newPassword": NEW_PASSWORD})
        assert wrong.status_code == 400
        assert wrong.json() == {"error": "Invalid or expired code"}
    # after 5 wrong tries even the right code is useless
    late = client.post("/password/reset", json={"username": "employee_a", "code": code, "newPassword": NEW_PASSWORD})
    assert late.status_code == 400


def test_a_weak_password_does_not_spend_the_code(client, sent):
    client.post("/password/forgot", json={"username": "employee_a"})
    code = sent[0][3]
    weak = client.post("/password/reset", json={"username": "employee_a", "code": code, "newPassword": "short"})
    assert weak.status_code == 400 and weak.json()["missing"]
    good = client.post("/password/reset", json={"username": "employee_a", "code": code, "newPassword": NEW_PASSWORD})
    assert good.status_code == 200


def test_a_new_code_replaces_the_old_one(client, sent):
    client.post("/password/forgot", json={"username": "employee_a"})
    client.post("/password/forgot", json={"username": "employee_a"})
    first, second = sent[0][3], sent[1][3]
    assert client.post("/password/reset", json={"username": "employee_a", "code": first, "newPassword": NEW_PASSWORD}).status_code == 400
    assert client.post("/password/reset", json={"username": "employee_a", "code": second, "newPassword": NEW_PASSWORD}).status_code == 200


def test_inactive_people_get_no_code(client, sent, world):
    with SessionLocal() as db:
        db.get(User, world["ids"]["employee_a"]).is_active = False
        db.commit()
    assert client.post("/password/forgot", json={"username": "employee_a"}).status_code == 202
    assert sent == []


def test_the_code_is_never_logged(client, sent, security_events):
    client.post("/password/forgot", json={"username": "employee_a"})
    code = sent[0][3]
    assert code not in str(security_events)


# ── /daycares: each one sees only their own (least privilege) ────────


@pytest.mark.parametrize("username", ["employee_a", "manager_a"])
def test_daycares_list_only_shows_your_own(client, login, world, username):
    daycares = client.get("/daycares", headers=login(username)).json()
    assert [daycare["id"] for daycare in daycares] == [world["daycare_a"]]


@pytest.mark.parametrize("username", ["employee_a", "manager_a"])
def test_another_daycare_answers_404(client, login, world, username):
    headers = login(username)
    assert client.get(f"/daycares/{world['daycare_a']}", headers=headers).status_code == 200
    other = client.get(f"/daycares/{world['daycare_b']}", headers=headers)
    assert other.status_code == 404
    assert other.json() == {"error": "Daycare not found"}


def test_the_director_sees_every_daycare(client, login, world):
    headers = login("director")
    assert len(client.get("/daycares", headers=headers).json()) == 2
    assert client.get(f"/daycares/{world['daycare_b']}", headers=headers).status_code == 200


# ── Connection pool ──────────────────────────────────────────────────


def test_pool_options_come_from_the_settings(monkeypatch):
    import app.database as database

    monkeypatch.setattr(database, "_is_sqlite", False)
    monkeypatch.setattr(database.settings, "db_pool_size", 7)
    monkeypatch.setattr(database.settings, "db_pgbouncer", False)
    options = database._pool_options()
    assert options["pool_size"] == 7 and options["pool_pre_ping"] is True
    assert "connect_args" not in options

    monkeypatch.setattr(database.settings, "db_pgbouncer", True)
    assert database._pool_options()["connect_args"] == {"prepare_threshold": None}
