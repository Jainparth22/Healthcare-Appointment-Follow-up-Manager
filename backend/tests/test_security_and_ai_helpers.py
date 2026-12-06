"""Security hardening (revocation, lockout, reset, prod guard) and AI helpers."""
from __future__ import annotations

import datetime as dt

import pytest

from app.config import production_problems, settings
from app.database import utcnow
from app.models import ROLE_ADMIN, APPT_CONFIRMED, SLOT_BOOKED, Appointment, Slot, User
from app.services.llm import assistant
from app.services.llm.safety import assess_urgency

H = dt.timedelta


# ------------------------------------------------------------------ sessions
def test_logout_all_revokes_existing_tokens(client, db, users, auth):
    u = users()
    headers = auth(u)
    assert client.get("/api/auth/me", headers=headers).status_code == 200
    assert client.post("/api/auth/logout-all", headers=headers).status_code == 200
    assert client.get("/api/auth/me", headers=headers).status_code == 401  # old token dead


def test_deactivated_user_is_locked_out_immediately(client, db, users, auth):
    admin, victim = users(role=ROLE_ADMIN), users()
    vh = auth(victim)
    assert client.get("/api/auth/me", headers=vh).status_code == 200
    r = client.patch(f"/api/admin/users/{victim.id}/active", json={"active": False}, headers=auth(admin))
    assert r.status_code == 200
    assert client.get("/api/auth/me", headers=vh).status_code == 401
    # cannot deactivate yourself
    assert client.patch(f"/api/admin/users/{admin.id}/active", json={"active": False},
                        headers=auth(admin)).status_code == 409


def test_account_lockout_after_repeated_failures(client, db, users):
    u = users(password="password123")
    for _ in range(5):
        assert client.post("/api/auth/login", json={"email": u.email, "password": "wrong-pass"}).status_code == 401
    # even the CORRECT password is refused while locked
    r = client.post("/api/auth/login", json={"email": u.email, "password": "password123"})
    assert r.status_code == 401 and "Too many" in r.json()["detail"]
    db.expire_all()
    db.get(User, u.id).locked_until = utcnow() - H(seconds=1)
    db.commit()
    assert client.post("/api/auth/login", json={"email": u.email, "password": "password123"}).status_code == 200


def test_password_reset_is_single_use_and_revokes_sessions(client, db, users, auth):
    from app.services.accounts import create_reset_token

    u = users(password="password123")
    old = auth(u)
    token = create_reset_token(u)
    assert client.post("/api/auth/reset", json={"token": token, "new_password": "brand-new-pass"}).status_code == 200
    # token cannot be replayed
    assert client.post("/api/auth/reset", json={"token": token, "new_password": "another-pass1"}).status_code == 401
    # old session revoked, new password works
    assert client.get("/api/auth/me", headers=old).status_code == 401
    assert client.post("/api/auth/login", json={"email": u.email, "password": "brand-new-pass"}).status_code == 200


def test_reset_token_cannot_be_used_as_a_session(client, db, users):
    from app.services.accounts import create_reset_token

    u = users()
    r = client.get("/api/auth/me", headers={"Authorization": f"Bearer {create_reset_token(u)}"})
    assert r.status_code == 401


def test_forgot_does_not_reveal_whether_account_exists(client, db, users):
    u = users()
    a = client.post("/api/auth/forgot", json={"email": u.email})
    b = client.post("/api/auth/forgot", json={"email": "nobody@nowhere.test"})
    assert a.status_code == b.status_code == 200 and a.json() == b.json()


def test_change_password_requires_current_password(client, db, users, auth):
    u = users(password="password123")
    h = auth(u)
    bad = client.post("/api/auth/change-password",
                      json={"current_password": "nope-nope", "new_password": "newpassword1"}, headers=h)
    assert bad.status_code == 400
    ok = client.post("/api/auth/change-password",
                     json={"current_password": "password123", "new_password": "newpassword1"}, headers=h)
    assert ok.status_code == 200


def test_production_guard_flags_unsafe_defaults():
    class S:
        SECRET_KEY = "dev-secret-change-me-in-production"
        DEBUG = True
        COOKIE_SECURE = False
        SEED_ADMIN_PASSWORD = "admin12345"
        is_sqlite = True

    assert len(production_problems(S())) == 5

    class Good(S):
        SECRET_KEY = "x" * 40
        DEBUG = False
        COOKIE_SECURE = True
        SEED_ADMIN_PASSWORD = "a-real-secret-123"
        is_sqlite = False

    assert production_problems(Good()) == []


def test_security_headers_present(client):
    r = client.get("/healthz")
    assert r.headers["X-Content-Type-Options"] == "nosniff" and r.headers["X-Frame-Options"] == "DENY"


# ------------------------------------------------------------------- admin
def test_staff_creation_audit_and_analytics(client, db, users, make_doctor, auth):
    admin = users(role=ROLE_ADMIN)
    h = auth(admin)
    r = client.post("/api/admin/staff", json={"email": "desk@clinic.test", "password": "deskpass123",
                                               "full_name": "Front Desk"}, headers=h)
    assert r.status_code == 201 and r.json()["role"] == "staff"
    assert client.get("/api/admin/audit", headers=auth(users())).status_code == 403

    d, p = make_doctor(), users()
    when = utcnow() + H(days=2)
    slot = Slot(doctor_id=d.id, start_time=when, end_time=when + H(minutes=30), status=SLOT_BOOKED)
    db.add(slot); db.commit()
    db.add(Appointment(slot_id=slot.id, doctor_id=d.id, patient_id=p.id, status=APPT_CONFIRMED,
                       scheduled_start=when, scheduled_end=when + H(minutes=30)))
    db.commit()
    a = client.get("/api/admin/analytics?days=7", headers=h).json()
    assert a["appointments"]["created"] == 1 and a["appointments"]["by_status"]["confirmed"] == 1
    assert {"ai", "follow_ups", "waitlist", "notifications", "doctors"} <= set(a)


# ------------------------------------------------------------- AI helpers
def test_specialty_recommendation_and_emergency_flag():
    r = assistant.recommend_specialties("itchy rash on my arms for two weeks")
    assert r["specialties"][0] == "Dermatology" and r["emergency"] is False
    r = assistant.recommend_specialties("crushing chest pain and palpitations")
    assert r["specialties"][0] == "Cardiology" and r["emergency"] is True
    assert assistant.recommend_specialties("hello")["specialties"] == ["General Medicine"]


def test_recommend_endpoint_matches_real_doctors(client, db, users, make_doctor, auth):
    derm = make_doctor(specialisation="Dermatology")
    make_doctor(specialisation="Cardiology")
    r = client.post("/api/ai/recommend", json={"symptoms": "acne and skin rash"}, headers=auth(users()))
    assert r.status_code == 200 and [d["id"] for d in r.json()["doctors"]] == [derm.id]


class _FakeLLM:
    name, model = "fake", "fake-1"

    def __init__(self, reply):
        self.reply = reply

    def available(self):
        return True

    def complete_text(self, prompt, system):
        return self.reply


RECORD = "Summary: Viral fever.\nMedicines: Paracetamol 500 mg twice daily for 3 days\nFollow-up: Review in a week"


def test_ask_emergency_never_reaches_the_llm(monkeypatch):
    def boom():
        raise AssertionError("LLM must not be called for an emergency")

    monkeypatch.setattr(assistant, "get_provider", boom)
    r = assistant.answer_question("I have crushing chest pain right now, can I still take my tablet?", RECORD)
    assert r["emergency"] is True and "emergency" in r["answer"].lower()


def test_ask_grounded_answer_passes_and_invented_dose_is_rejected(monkeypatch):
    monkeypatch.setattr(assistant, "get_provider", lambda: _FakeLLM("Take Paracetamol 500 mg twice a day for 3 days."))
    ok = assistant.answer_question("How do I take my medicine?", RECORD)
    assert ok["grounded"] is True

    monkeypatch.setattr(assistant, "get_provider", lambda: _FakeLLM("You can take 1000 mg at once."))
    bad = assistant.answer_question("Can I take more?", RECORD)
    assert bad["grounded"] is False and bad["answer"] == assistant.SAFE_REFUSAL


def test_ask_without_llm_falls_back_safely():
    r = assistant.answer_question("What should I eat?", RECORD)  # no API key in tests
    assert r["answer"] == assistant.SAFE_REFUSAL and r["source"] == "fallback"


def test_ask_endpoint_requires_released_summary_and_ownership(client, db, users, make_doctor, auth):
    d, p = make_doctor(), users()
    when = utcnow() - H(minutes=10)
    slot = Slot(doctor_id=d.id, start_time=when, end_time=when + H(minutes=30), status=SLOT_BOOKED)
    db.add(slot); db.commit()
    appt = Appointment(slot_id=slot.id, doctor_id=d.id, patient_id=p.id, status=APPT_CONFIRMED,
                       scheduled_start=when, scheduled_end=when + H(minutes=30))
    db.add(appt); db.commit()

    body = {"appointment_id": appt.id, "question": "when is my follow up?"}
    # not completed yet -> 409
    assert client.post("/api/ai/ask", json=body, headers=auth(p)).status_code == 409
    client.post(f"/api/visits/appointments/{appt.id}/complete",
                json={"doctor_notes": "Viral fever. Review in one week."}, headers=auth(d.user))
    # completed but still a pending draft -> still 409
    assert client.post("/api/ai/ask", json=body, headers=auth(p)).status_code == 409
    client.post(f"/api/visits/appointments/{appt.id}/summary/approve", json={}, headers=auth(d.user))
    r = client.post("/api/ai/ask", json=body, headers=auth(p))
    assert r.status_code == 200 and r.json()["disclaimer"]
    # someone else's appointment
    assert client.post("/api/ai/ask", json=body, headers=auth(users())).status_code == 403


def test_draft_notes_falls_back_to_the_doctors_own_words(client, db, make_doctor, auth):
    d = make_doctor()
    r = client.post("/api/ai/draft-notes", json={"shorthand": "c/o fever x3d, T 101F, throat red, adv rest"},
                    headers=auth(d.user))
    assert r.status_code == 200 and r.json()["source"] == "fallback" and "fever" in r.json()["draft"]


def test_translation_rejects_invented_numbers(monkeypatch):
    from app.schemas import PostVisitDraft

    class T(_FakeLLM):
        def __init__(self, out):
            super().__init__("")
            self.out = out

        def postvisit(self, prompt, system):
            return self.out

    src = PostVisitDraft(summary_text="Rest for 3 days.", follow_up_steps=["Return in 7 days"], warning_signs=[])
    good = PostVisitDraft(summary_text="3 din aaram karein.", follow_up_steps=["7 din mein wapas aayein"], warning_signs=[])
    bad = PostVisitDraft(summary_text="30 din aaram karein.", follow_up_steps=["7 din mein wapas aayein"], warning_signs=[])
    monkeypatch.setattr(assistant, "get_provider", lambda: T(good))
    assert assistant.translate_postvisit(src, "hi") == good
    monkeypatch.setattr(assistant, "get_provider", lambda: T(bad))
    assert assistant.translate_postvisit(src, "hi") is None
    assert assistant.translate_postvisit(src, "xx") is None  # unsupported language
