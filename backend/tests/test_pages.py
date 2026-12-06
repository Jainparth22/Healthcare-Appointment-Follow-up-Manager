"""Every server-rendered page renders for the right role, and role gates redirect."""
from __future__ import annotations

import pytest

from app.models import ROLE_ADMIN, ROLE_DOCTOR, ROLE_PATIENT

PATIENT_PAGES = ["/patient", "/patient/doctors", "/patient/appointments", "/patient/notifications",
                 "/patient/calendar", "/patient/profile"]


def _cookie_client(client, user):
    from app.security import create_access_token

    client.cookies.set("hcv_access", create_access_token(user))
    return client


@pytest.mark.parametrize("path", PATIENT_PAGES)
def test_patient_pages_render_with_feature_script(client, users, path):
    c = _cookie_client(client, users())
    r = c.get(path)
    assert r.status_code == 200, path
    assert "/static/features.js" in r.text and "/static/app.js" in r.text


def test_book_doctor_admin_staff_pages_render(client, users, make_doctor):
    d = make_doctor()
    assert _cookie_client(client, users()).get(f"/patient/book/{d.id}").status_code == 200
    assert 'id="step-extras"' in client.get(f"/patient/book/{d.id}").text
    client.cookies.clear()
    assert _cookie_client(client, d.user).get("/doctor").status_code == 200
    assert 'id="approvals-list"' in client.get("/doctor").text
    client.cookies.clear()
    assert _cookie_client(client, users(role=ROLE_ADMIN)).get("/admin").status_code == 200
    assert 'id="analytics-body"' in client.get("/admin").text
    client.cookies.clear()
    assert _cookie_client(client, users(role="staff")).get("/staff").status_code == 200


def test_public_auth_pages_and_role_gates(client, users):
    for p in ("/login", "/forgot-password", "/reset-password"):
        assert client.get(p).status_code == 200, p
    assert "Forgot your password?" in client.get("/login").text
    # a patient is bounced away from clinic pages; staff land on /staff
    c = _cookie_client(client, users())
    assert c.get("/staff", follow_redirects=False).status_code == 303
    assert c.get("/admin", follow_redirects=False).status_code == 303
    client.cookies.clear()
    c = _cookie_client(client, users(role="staff"))
    assert c.get("/", follow_redirects=False).headers["location"] == "/staff"
    assert c.get("/patient", follow_redirects=False).status_code == 303


def test_static_assets_served(client):
    assert client.get("/static/features.js").status_code == 200


def test_settings_and_reference_pages_render_with_their_controls(client, users):
    c = _cookie_client(client, users(role=ROLE_ADMIN))
    s = c.get("/admin/settings")
    assert s.status_code == 200 and 'id="settings-groups"' in s.text and 'id="save-settings"' in s.text
    r = c.get("/admin/reference")
    assert r.status_code == 200 and 'id="imp-drugs"' in r.text and 'id="rule-form"' in r.text
    assert "/admin/settings" in c.get("/admin").text                      # linked from the admin nav
    client.cookies.clear()
    c = _cookie_client(client, users())
    assert c.get("/admin/reference", follow_redirects=False).status_code == 303


def test_doctor_and_staff_pages_carry_the_drug_autocomplete_list(client, users, make_doctor):
    d = make_doctor()
    assert 'id="drug-list"' in _cookie_client(client, d.user).get("/doctor").text
    client.cookies.clear()
    assert 'id="drug-list"' in _cookie_client(client, users(role="staff")).get("/staff").text
