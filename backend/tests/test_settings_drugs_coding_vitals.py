"""Admin settings, drug knowledge base, ICD coding and vitals."""
from __future__ import annotations

import datetime as dt
import json

import pytest

from app.config import settings
from app.database import utcnow
from app.models import (
    APPT_COMPLETED,
    APPT_CONFIRMED,
    SLOT_BOOKED,
    AppSetting,
    Appointment,
    AuditLog,
    Diagnosis,
    Drug,
    DrugInteraction,
    EmailOutbox,
    IcdCode,
    PatientProfile,
    Slot,
    Vitals,
)
from app.services import booking, drugdb, prescribing, runtime_settings as rs, vitals as vsvc

H = dt.timedelta


def _past_confirmed(db, doctor, patient, **profile):
    when = utcnow() - H(minutes=10)
    slot = Slot(doctor_id=doctor.id, start_time=when, end_time=when + H(minutes=30), status=SLOT_BOOKED)
    db.add(slot); db.commit()
    appt = Appointment(slot_id=slot.id, doctor_id=doctor.id, patient_id=patient.id, status=APPT_CONFIRMED,
                       scheduled_start=when, scheduled_end=when + H(minutes=30), symptoms="cough")
    db.add(appt)
    if profile:
        db.add(PatientProfile(user_id=patient.id, **profile))
    db.commit(); db.refresh(appt)
    return appt


class _Rx:
    def __init__(self, name, dosage="500 mg", frequency="twice daily"):
        self.medication_name, self.dosage, self.frequency = name, dosage, frequency


# ================================================================== admin settings
def test_settings_page_api_is_admin_only_and_never_lists_secrets(client, users, auth):
    assert client.get("/api/admin/settings", headers=auth(users())).status_code == 403
    r = client.get("/api/admin/settings", headers=auth(users(role="admin")))
    assert r.status_code == 200
    keys = {i["key"] for g in r.json()["groups"].values() for i in g}
    assert "HOLD_MINUTES" in keys and "REQUIRE_SUMMARY_APPROVAL" in keys
    assert not keys & {"SECRET_KEY", "GEMINI_API_KEY", "DATABASE_URL", "COOKIE_SECURE", "ENV", "RAZORPAY_KEY_SECRET"}


def test_change_applies_immediately_persists_and_is_audited(client, db, users, auth, make_doctor, make_slot):
    admin = users(role="admin")
    r = client.put("/api/admin/settings", json={"values": {"HOLD_MINUTES": 3, "EMAIL_FROM_NAME": " Sunrise Clinic "}},
                   headers=auth(admin))
    assert r.status_code == 200 and {c["key"] for c in r.json()["changed"]} == {"HOLD_MINUTES", "EMAIL_FROM_NAME"}
    assert settings.HOLD_MINUTES == 3 and settings.EMAIL_FROM_NAME == "Sunrise Clinic"
    assert json.loads(db.get(AppSetting, "HOLD_MINUTES").value_json) == 3
    audit = db.query(AuditLog).filter_by(action="update_setting").all()
    assert any("HOLD_MINUTES: 10 -> 3" in (a.detail or "") for a in audit)

    # the new rule is actually used by the booking engine
    d, p = make_doctor(), users()
    appt = booking.hold_slot(db, p.id, make_slot(d.id, utcnow() + H(days=3)).id)
    slot = db.get(Slot, appt.slot_id)
    assert slot.hold_expires_at - utcnow() < H(minutes=3, seconds=5)


def test_validation_is_all_or_nothing_and_rejects_unknown_keys(client, db, users, auth):
    h = auth(users(role="admin"))
    r = client.put("/api/admin/settings", json={"values": {"HOLD_MINUTES": 20, "CANCEL_CUTOFF_HOURS": 999}}, headers=h)
    assert r.status_code == 422 and "Late-cancellation" in r.json()["detail"]
    assert settings.HOLD_MINUTES == 10 and db.get(AppSetting, "HOLD_MINUTES") is None   # nothing applied
    for bad in ({"SECRET_KEY": "x"}, {"DATABASE_URL": "sqlite://"}, {"COOKIE_SECURE": False}, {"GEMINI_API_KEY": "k"}):
        r = client.put("/api/admin/settings", json={"values": bad}, headers=h)
        assert r.status_code == 422 and "not an editable setting" in r.json()["detail"]
    assert client.put("/api/admin/settings", json={"values": {"HOLD_MINUTES": "soon"}}, headers=h).status_code == 422
    assert client.put("/api/admin/settings", json={"values": {"HOLD_MINUTES": 5.5}}, headers=h).status_code == 422


def test_reset_restores_the_environment_default(client, db, users, auth):
    h = auth(users(role="admin"))
    client.put("/api/admin/settings", json={"values": {"NO_SHOW_GRACE_MINUTES": 30}}, headers=h)
    assert settings.NO_SHOW_GRACE_MINUTES == 30
    assert client.delete("/api/admin/settings/NO_SHOW_GRACE_MINUTES", headers=h).status_code == 200
    assert settings.NO_SHOW_GRACE_MINUTES == 15 and db.get(AppSetting, "NO_SHOW_GRACE_MINUTES") is None
    assert client.delete("/api/admin/settings/SECRET_KEY", headers=h).status_code == 422
    # setting a value back to its default also drops the override row
    client.put("/api/admin/settings", json={"values": {"NO_SHOW_GRACE_MINUTES": 30}}, headers=h)
    client.put("/api/admin/settings", json={"values": {"NO_SHOW_GRACE_MINUTES": 15}}, headers=h)
    assert db.get(AppSetting, "NO_SHOW_GRACE_MINUTES") is None


def test_other_processes_pick_changes_up_and_untouched_keys_are_left_alone(db, monkeypatch):
    # simulate "another worker saved a setting": a row exists, this process has not seen it yet
    db.add(AppSetting(key="MAX_ACTIVE_APPOINTMENTS", value_json="2")); db.commit()
    monkeypatch.setattr(settings, "HOLD_MINUTES", 7)                 # env-level value of an untouched key
    rs.sync_from_db(db)
    assert settings.MAX_ACTIVE_APPOINTMENTS == 2 and settings.HOLD_MINUTES == 7
    # the other worker resets it -> this process falls back to the default
    db.query(AppSetting).delete(); db.commit()
    rs.sync_from_db(db)
    assert settings.MAX_ACTIVE_APPOINTMENTS == 5
    # a corrupt row can never break the app
    db.add(AppSetting(key="HOLD_MINUTES", value_json="not json")); db.commit()
    rs.sync_from_db(db)
    assert settings.HOLD_MINUTES == 10


def test_payments_cannot_be_enabled_with_mock_provider_in_production(client, users, auth, monkeypatch):
    monkeypatch.setattr(settings, "ENV", "production")
    monkeypatch.setattr(settings, "PAYMENT_PROVIDER", "mock")
    r = client.put("/api/admin/settings", json={"values": {"PAYMENTS_ENABLED": True}}, headers=auth(users(role="admin")))
    assert r.status_code == 422 and "mock provider" in r.json()["detail"]


def test_settings_page_renders_for_admin_only(client, users):
    from app.security import create_access_token

    client.cookies.set("hcv_access", create_access_token(users(role="admin")))
    assert client.get("/admin/settings").status_code == 200
    client.cookies.set("hcv_access", create_access_token(users()))
    assert client.get("/admin/settings", follow_redirects=False).status_code == 303


# ================================================================== drug knowledge base
def test_seed_is_idempotent_and_db_backed(db):
    first = drugdb.seed_reference_data(db)
    assert first["drugs_added"] >= 120 and first["icd_codes_added"] >= 200 and first["interaction_rules_added"] >= 35
    again = drugdb.seed_reference_data(db)
    assert again == {"drugs_added": 0, "interaction_rules_added": 0, "icd_codes_added": 0}
    assert drugdb.index(db).by_key["paracetamol"].id is not None            # served from the database now
    # admin edits survive a re-seed
    db.query(Drug).filter_by(name_key="paracetamol").one().max_daily_mg = 3000; db.commit()
    drugdb.seed_reference_data(db); drugdb.clear_cache()
    assert drugdb.index(db).by_key["paracetamol"].max_daily_mg == 3000


@pytest.mark.parametrize("typed,generic", [
    ("Dolo 650", "paracetamol"), ("crocin tablet", "paracetamol"), ("Augmentin 625 Duo", "amoxicillin + clavulanic acid"),
    ("Tab. Pantocid 40", "pantoprazole"), ("AMOXICILLIN 500mg capsule", "amoxicillin"),
    ("Combiflam", "ibuprofen + paracetamol"), ("paracetamol ibuprofen", "ibuprofen + paracetamol"),
    ("Glycomet GP", "metformin"),
])
def test_brand_and_formulation_resolution(db, typed, generic):
    assert drugdb.index(db).resolve(typed).generic == generic


def test_unknown_names_do_not_resolve_to_something_wrong(db):
    assert drugdb.index(db).resolve("magnesium hydroxide") is None
    assert drugdb.index(db).resolve("zzqx") is None


def test_brand_allergy_and_brand_duplicates(db, users, make_doctor):
    d, p = make_doctor(), users()
    appt = _past_confirmed(db, d, p, allergies="Augmentin")                 # allergic to a BRAND
    f = prescribing.check(db, appt, [_Rx("Amoxicillin")])
    assert f[0].kind == "allergy" and f[0].level == "block"

    appt2 = _past_confirmed(db, d, users())
    f = prescribing.check(db, appt2, [_Rx("Dolo 650", "650 mg"), _Rx("Crocin", "500 mg")])
    assert [x.kind for x in f] == ["duplicate"] and "same medicine" in f[0].message


def test_daily_ceiling_check(db, users, make_doctor):
    d = make_doctor()
    appt = _past_confirmed(db, d, users())
    ok = prescribing.check(db, appt, [_Rx("Paracetamol", "1000 mg", "every 6 hours")])           # 4 g
    assert ok == []
    over = prescribing.check(db, appt, [_Rx("Paracetamol", "1000 mg", "every 4 hours")])         # 6 g
    assert over[0].kind == "max_dose" and over[0].level == "warn" and "4000" in over[0].message
    assert prescribing.check(db, appt, [_Rx("Paracetamol", "1 g", "four times daily")]) == []     # unit conversion
    assert prescribing.check(db, appt, [_Rx("Paracetamol", "1000 mg", "as needed")]) == []        # PRN unknown -> silent
    combo = prescribing.check(db, appt, [_Rx("Combiflam", "400 mg", "four times daily")])
    assert all(f.kind != "max_dose" for f in combo)                                              # no single ceiling for combos


def test_unknown_drug_is_reported_not_silently_passed(db, users, make_doctor):
    appt = _past_confirmed(db, make_doctor(), users())
    f = prescribing.check(db, appt, [_Rx("Zorbitol-X")])
    assert [(x.level, x.kind) for x in f] == [("info", "unknown_drug")]


def test_interaction_severity_maps_to_block_or_warn(db, users, make_doctor):
    appt = _past_confirmed(db, make_doctor(), users(), current_medications="Levothyroxine 50 mcg")
    f = prescribing.check(db, appt, [_Rx("Calcium carbonate")])
    assert f[0].kind == "interaction" and f[0].level == "warn"                                   # moderate
    appt2 = _past_confirmed(db, make_doctor(), users(), current_medications="Isosorbide mononitrate")
    f2 = prescribing.check(db, appt2, [_Rx("Sildenafil", "50 mg", "once daily")])
    assert f2[0].level == "block"                                                                 # contraindicated


def test_search_endpoints_and_roles(client, db, users, make_doctor, auth):
    doc = make_doctor()
    r = client.get("/api/reference/drugs?q=dol", headers=auth(doc.user))
    assert r.status_code == 200 and r.json()[0]["generic_name"] == "paracetamol" and r.json()[0]["matched_brand"] == "Dolo"
    r = client.get("/api/reference/drugs?q=amox", headers=auth(doc.user)).json()
    assert {x["generic_name"] for x in r} >= {"amoxicillin", "amoxicillin + clavulanic acid"}
    assert client.get("/api/reference/drugs?q=a", headers=auth(doc.user)).json() == []            # too short: nothing
    assert client.get("/api/reference/drugs?q=dol", headers=auth(users())).status_code == 403
    assert client.get("/api/reference/icd?q=dol", headers=auth(users(role="staff"))).status_code == 403


def test_csv_import_extends_the_database_and_changes_the_checks(client, db, users, make_doctor, auth):
    admin = users(role="admin")
    csv_text = ("generic_name,classes,brands,atc_code,max_daily_mg,forms\n"
                "zorbitol,penicillin|antibiotic,Zorbi|Zorbitex,J01CA99,2000,tablet:250 mg|500 mg\n"
                ",nothing,,,,\n")
    r = client.post("/api/admin/reference/import-drugs", headers=auth(admin),
                    files={"file": ("d.csv", csv_text.encode(), "text/csv")})
    assert r.status_code == 200 and r.json() == {"added": 1, "updated": 0, "skipped": 1}
    d, p = make_doctor(), users()
    appt = _past_confirmed(db, d, p, allergies="penicillin")
    f = prescribing.check(db, appt, [_Rx("Zorbitex 250")])                                       # imported BRAND, imported class
    assert f[0].kind == "allergy"
    assert client.get("/api/reference/drugs?q=zorbi", headers=auth(d.user)).json()[0]["forms"][0]["strengths"] == ["250 mg", "500 mg"]
    assert client.post("/api/admin/reference/import-drugs", headers=auth(users()), files={"file": ("d.csv", b"x", "text/csv")}).status_code == 403
    assert client.post("/api/admin/reference/import-drugs", headers=auth(admin),
                       files={"file": ("d.csv", b"\xff\xfe", "text/csv")}).status_code == 400


def test_admin_added_interaction_rule_is_enforced(client, db, users, make_doctor, auth):
    admin = users(role="admin")
    r = client.post("/api/admin/reference/interactions", headers=auth(admin),
                    json={"a": "paracetamol", "b": "domperidone", "severity": "major", "message": "Clinic rule: do not combine."})
    assert r.status_code == 201
    appt = _past_confirmed(db, make_doctor(), users())
    f = prescribing.check(db, appt, [_Rx("Paracetamol"), _Rx("Domperidone", "10 mg", "twice daily")])
    assert f[0].kind == "interaction" and f[0].level == "block" and "Clinic rule" in f[0].message
    bad = client.post("/api/admin/reference/interactions", headers=auth(admin),
                      json={"a": "x", "b": "y", "severity": "whatever", "message": "nope nope"})
    assert bad.status_code == 422


def test_reference_summary_and_seed_endpoint(client, db, users, auth):
    admin = users(role="admin")
    client.post("/api/admin/reference/seed", headers=auth(admin))
    s = client.get("/api/admin/reference/summary", headers=auth(admin)).json()
    assert s["drugs"] >= 120 and s["icd_codes"] >= 200 and "Starter set" in s["note"]


# ================================================================== ICD coding
def _complete(client, auth, doctor, appt, **body):
    payload = {"doctor_notes": "Review in a week.", "prescriptions": [], **body}
    return client.post(f"/api/visits/appointments/{appt.id}/complete", json=payload, headers=auth(doctor.user))


def test_icd_search(client, db, users, make_doctor, auth):
    drugdb.seed_reference_data(db)
    doc = make_doctor()
    by_code = client.get("/api/reference/icd?q=J06", headers=auth(doc.user)).json()
    assert by_code[0]["code"] == "J06.9"
    by_title = client.get("/api/reference/icd?q=hypertension", headers=auth(doc.user)).json()
    assert "I10" in {x["code"] for x in by_title}


def test_diagnoses_saved_atomically_and_released_with_the_summary(client, db, users, make_doctor, auth):
    drugdb.seed_reference_data(db)
    d, p = make_doctor(), users()
    appt = _past_confirmed(db, d, p)
    r = _complete(client, auth, d, appt, diagnoses=[{"code": "j069"}, {"code": "R50.9", "primary": True}, {"code": "J06.9"}])
    assert r.status_code == 200, r.text
    dx = r.json()["diagnoses"]
    assert [x["code"] for x in dx] == ["J06.9", "R50.9"]                       # normalised, de-duplicated
    assert dx[1]["primary"] is True and dx[0]["primary"] is False and dx[1]["title"] == "Fever, unspecified"

    mine = client.get("/api/appointments/mine", headers=auth(p)).json()[0]
    assert mine["diagnoses"] == []                                              # draft not released yet
    client.post(f"/api/visits/appointments/{appt.id}/summary/approve", json={}, headers=auth(d.user))
    mine = client.get("/api/appointments/mine", headers=auth(p)).json()[0]
    assert {x["code"] for x in mine["diagnoses"]} == {"J06.9", "R50.9"}
    assert "Fever, unspecified (R50.9)" in client.get(f"/print/prescription/{appt.id}", headers=auth(d.user)).text
    assert {x["code"] for x in client.get("/api/profile/export", headers=auth(p)).json()["diagnoses"]} == {"J06.9", "R50.9"}


def test_bad_codes_reject_the_whole_completion(client, db, users, make_doctor, auth):
    drugdb.seed_reference_data(db)
    d, p = make_doctor(), users()
    appt = _past_confirmed(db, d, p)
    assert _complete(client, auth, d, appt, diagnoses=[{"code": "not-a-code"}]).status_code == 422
    r = _complete(client, auth, d, appt, diagnoses=[{"code": "Q99.9"}])         # well-formed but not loaded, no title
    assert r.status_code == 422 and "add a short title" in r.json()["detail"]
    db.expire_all()
    assert db.get(Appointment, appt.id).status == APPT_CONFIRMED and db.query(Diagnosis).count() == 0
    ok = _complete(client, auth, d, appt, diagnoses=[{"code": "Q99.9", "title": "Custom condition"}])
    assert ok.status_code == 200 and ok.json()["diagnoses"][0]["title"] == "Custom condition"


def test_icd_csv_import(client, db, users, auth):
    admin = users(role="admin")
    text = "code,title,chapter\nE119,Type 2 diabetes mellitus without complications,Endocrine\nbad,Nope,\nZ99.9,Dependence on other enabling machines and devices,\n"
    r = client.post("/api/admin/reference/import-icd", headers=auth(admin), files={"file": ("i.csv", text.encode(), "text/csv")})
    # the app seeds the starter list at startup, so E11.9 already exists -> counted as an update
    assert r.json() == {"added": 1, "updated": 1, "skipped": 1}
    assert db.get(IcdCode, "E11.9") is not None and db.get(IcdCode, "Z99.9") is not None   # E119 -> E11.9


def test_clinical_analytics_block(client, db, users, make_doctor, auth):
    drugdb.seed_reference_data(db)
    d, p = make_doctor(), users()
    appt = _past_confirmed(db, d, p)
    _complete(client, auth, d, appt, diagnoses=[{"code": "J06.9", "primary": True}])
    a = client.get("/api/admin/analytics", headers=auth(users(role="admin"))).json()
    assert a["clinical"]["top_primary_diagnoses"][0] == {"code": "J06.9", "title": "Acute upper respiratory infection, unspecified", "count": 1}


# ================================================================== vitals
def test_vitals_evaluation_thresholds():
    sev, flags = vsvc.evaluate({"spo2": 88, "bp_systolic": 185, "bp_diastolic": 125, "temperature_c": 38.4}, 40)
    assert sev == "critical" and {f["name"] for f in flags} == {"spo2", "bp", "temperature"}
    assert vsvc.evaluate({"bp_systolic": 118, "bp_diastolic": 76, "pulse": 72, "spo2": 98, "temperature_c": 36.8}, 30) == ("normal", [])
    assert vsvc.evaluate({"bp_systolic": 150, "bp_diastolic": 95}, 50)[0] == "abnormal"
    # children: only temperature / SpO2 / glucose are judged (adult BP and pulse ranges would mislead)
    sev, flags = vsvc.evaluate({"bp_systolic": 85, "bp_diastolic": 50, "pulse": 120, "spo2": 97}, 6)
    assert (sev, flags) == ("normal", [])
    assert vsvc.evaluate({"glucose_mg_dl": 45}, 30)[0] == "critical"
    assert vsvc.bmi(70, 175) == 22.9 and vsvc.bmi(None, 175) is None


def test_vitals_input_validation(client, db, users, make_doctor, auth):
    d, p = make_doctor(), users()
    appt = _past_confirmed(db, d, p)
    url, h = f"/api/visits/appointments/{appt.id}/vitals", auth(d.user)
    assert client.post(url, json={}, headers=h).status_code == 422                                   # nothing entered
    assert client.post(url, json={"bp_systolic": 120}, headers=h).status_code == 422                 # half a BP
    assert client.post(url, json={"bp_systolic": 90, "bp_diastolic": 95}, headers=h).status_code == 422
    assert client.post(url, json={"spo2": 140}, headers=h).status_code == 422                        # impossible
    assert client.post(url, json={"temperature_c": 98.6}, headers=h).status_code == 422              # Fahrenheit typed into Celsius


def test_staff_records_vitals_critical_alerts_the_doctor_once(client, db, users, make_doctor, auth):
    d, p, staff = make_doctor(), users(), users(role="staff")
    appt = _past_confirmed(db, d, p)
    r = client.post(f"/api/visits/appointments/{appt.id}/vitals", headers=auth(staff),
                    json={"spo2": 86, "pulse": 118, "temperature_c": 37.2})
    assert r.status_code == 201 and r.json()["severity"] == "critical"
    mail = db.query(EmailOutbox).filter_by(kind="critical_vitals").all()
    assert len(mail) == 1 and "SpO2 86%" in mail[0].body_text and mail[0].to_email == d.user.email
    # the desk board shows it
    row = [x for x in client.get("/api/staff/today", headers=auth(staff)).json() if x["appointment_id"] == appt.id][0]
    assert row["vitals_severity"] == "critical"
    # the doctor sees it in the schedule and brief
    assert client.get("/api/visits/schedule", headers=auth(d.user)).json()[0]["vitals_severity"] == "critical"
    brief = client.get(f"/api/visits/appointments/{appt.id}/brief", headers=auth(d.user)).json()
    assert brief["vitals"][0]["spo2"] == 86 and brief["vitals"][0]["source"] == "clinic"


def test_vitals_access_rules(client, db, users, make_doctor, auth):
    d, other, p = make_doctor(), make_doctor(), users()
    appt = _past_confirmed(db, d, p)
    url = f"/api/visits/appointments/{appt.id}/vitals"
    assert client.post(url, headers=auth(p), json={"pulse": 70}).status_code == 403                  # patient cannot use clinic route
    assert client.post(url, headers=auth(other.user), json={"pulse": 70}).status_code == 403         # not their appointment
    assert client.get(url, headers=auth(other.user)).status_code == 403
    assert client.post(url, headers=auth(d.user), json={"pulse": 70}).status_code == 201
    # after completion, clinic vitals are closed
    _complete(client, auth, d, appt)
    assert client.post(url, headers=auth(d.user), json={"pulse": 71}).status_code == 409


def test_patient_self_report_is_labelled_and_urgent_values_get_advice(client, db, users, make_doctor, make_slot, auth):
    d, p, stranger = make_doctor(), users(), users()
    appt = booking.hold_slot(db, p.id, make_slot(d.id, utcnow() + H(days=2)).id)
    url = f"/api/appointments/{appt.id}/vitals"
    r = client.post(url, headers=auth(p), json={"bp_systolic": 150, "bp_diastolic": 96, "pulse": 80})
    assert r.status_code == 201 and r.json()["source"] == "patient" and r.json()["severity"] == "abnormal" and "advice" not in r.json()
    crit = client.post(url, headers=auth(p), json={"spo2": 85})
    assert crit.json()["severity"] == "critical" and "urgent medical care" in crit.json()["advice"]
    assert db.query(EmailOutbox).filter_by(kind="critical_vitals").count() == 1                      # doctor told
    assert client.post(url, headers=auth(stranger), json={"pulse": 70}).status_code == 403
    series = client.get("/api/profile/vitals", headers=auth(p)).json()
    assert [v["source"] for v in series] == ["patient", "patient"]


def test_previous_vitals_appear_in_the_brief(client, db, users, make_doctor, auth):
    d, p = make_doctor(), users()
    old = _past_confirmed(db, d, p)
    client.post(f"/api/visits/appointments/{old.id}/vitals", headers=auth(d.user), json={"weight_kg": 82, "height_cm": 175})
    _complete(client, auth, d, old)
    cur = _past_confirmed(db, d, p)
    client.post(f"/api/visits/appointments/{cur.id}/vitals", headers=auth(d.user), json={"weight_kg": 79})
    brief = client.get(f"/api/visits/appointments/{cur.id}/brief", headers=auth(d.user)).json()
    assert brief["vitals"][0]["weight_kg"] == 79 and brief["previous_vitals"]["weight_kg"] == 82
    assert brief["previous_vitals"]["bmi"] == 26.8
