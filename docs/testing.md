# Testing

```bash
cd backend
pip install -r requirements.txt
pytest                                        # the whole suite, ~1 minute, no external services
PYTHONPATH=. python tools/e2e_journey.py      # 68-check journey through the real cookie + CSRF path
alembic check                                 # models and migrations agree
```

Everything runs on a throw-away SQLite file with no Redis, no API keys and tasks executed inline, so a clean checkout can verify itself.

## 1. What the suite proves

| File | Tests | What it proves |
|---|---:|---|
| `test_booking_concurrency.py`, `test_availability.py`, `test_idempotency.py`, `test_leave.py` | 7 | Two simultaneous holds → exactly one `201` and one `409` (threaded); retries replay; leave cancels, blocks and notifies |
| `test_rbac.py`, `test_outbox.py`, `test_visit_complete.py`, `test_llm_fallback.py` | 12 | Role guards, dead-letter outbox, completion contract, AI fallback shape |
| `test_ai_safety.py` | 24 | Sanitising, negation-aware triage, urgency can only be raised, invented dose/medicine/diagnosis rejected, timeout really times out, breaker, approval flow, **atomic completion** (a failure mid-way leaves nothing saved) |
| `test_triage_eval.py` | 2 | 30 labelled cases: **zero** under-triage allowed, ≥ 90 % in band |
| `test_workflow.py` | 20 | Overlap and active-booking limits, teleconsult, late cancel, no-show, waitlist offer → fulfilment → lapse, follow-up lifecycle, profile/family, reminders, timeline, brief, audit |
| `test_security_and_ai_helpers.py` | 18 | Token revocation, deactivation, lockout, single-use reset, production guard, security headers, specialty recommender, grounded Q&A, translation guard |
| `test_payments_docs_print.py` | 13 | Payment gate, forged signatures, idempotent orders, webhook HMAC, refund policy, upload sniffing/limits/access, printable Rx escaping, metrics |
| `test_realworld_gaps.py` | 23 | Typo/Hinglish/Devanagari triage set, prescribing safety + override, consent, history sharing, data export/deletion, dose-time preferences, one-tap links, partial-day blocks, walk-ins, invoices, nudges, **RBAC matrix** |
| `test_settings_drugs_coding_vitals.py` | 36 | Admin settings (bounds, all-or-nothing, secrets rejected, multi-process sync), drug resolution/allergy/interaction/max-dose/duplicates, CSV import, ICD coding, vitals validation/flags/alerts |
| `test_pages.py` | 11 | Every server-rendered page renders for the right role and redirects others |
| `test_docs.py` | 21 | Generated docs are current, every setting is documented, every endpoint has a description, every doc link and anchor resolves, production seeding creates only the admin |
| `test_regressions.py` | 40 | One test per defect found in review, each written to fail before its fix: calendar OAuth state not usable as a login, weak production secret refused, stale cancel / reschedule cannot free another patient's slot, hold limit, simultaneous completion saves one prescription, medicine frequency parsing (unfamiliar wording schedules nothing, weekly reminders a week apart), an outbox row is sent once, the AI timeout returns on time, losing a booking race with Redis up is a 409 not a 500 |
| **Total** | **227** | |

## 2. Three kinds of evidence

1. **Behaviour tests** (above) — fast, deterministic, run on every change.
2. **The RBAC matrix** (`test_realworld_gaps.py`):
   - *Every* endpoint (from the live OpenAPI) must refuse an anonymous caller.
   - 32 endpoints have exact per-role expectations, so a guard that quietly disappears fails the build. The measured result for all endpoints is in the [API reference](api-reference.md).
3. **End-to-end journey** (`tools/e2e_journey.py`) — drives the app the way the browser does (form login, session cookie, `X-CSRF-Token`) across patient → doctor → admin → cancel/reschedule → leave cascade, and checks the JSON contracts `app.js` depends on. It caught real contract bugs the Bearer-token tests could not.

## 3. AI evaluation

- **In CI:** the deterministic safety layer is evaluated on `tests/eval/triage_cases.py` — 30 English cases plus a 28-case robustness set (typos, Hinglish, Devanagari, adversarial negation, prompt-injection attempts). The robustness set was written and run *before* the rules were tuned (first pass 24/28 with 4 dangerous under-triages, then fixed).
- **Against a live model:** `PYTHONPATH=. python -m tools.eval_llm` (needs an API key) scores the provider *plus* the safety layer on the same cases and prints: how many cases the model alone under-triaged, how many remain after the rules, and how often the rules had to escalate it.
- **Caveat:** the case sets are author-written. They show the rules are sound; they are not a clinical validation. No test in this repository calls a real LLM.

## 4. Docs are tested too

`test_docs.py` fails when:
- `docs/api-reference.md` or `docs/configuration.md` differ from what the code now generates;
- a setting exists without a description (or a description names a setting that no longer exists);
- any relative link or `#anchor` in `README.md`, `ARCHITECTURE.md`, `DESIGN.md` or `docs/*.md` points at something that does not exist;
- a setting is missing from `backend/.env.example`;
- `DESIGN.md` exceeds its 800-word limit;
- a count the README states (settings, tables) no longer matches the code;

Fix by running `PYTHONPATH=. python -m tools.gen_api_docs` and `python -m tools.gen_config_docs`, then commit the result.

## 5. Adding a test

- Fixtures (`tests/conftest.py`): `client` (starts the app), `db`, `users(role=…)`, `make_doctor(...)`, `make_slot(...)`, `auth(user)` (Bearer headers), `clinic_slot_time(days_ahead, hour)`. Each test gets a fresh schema.
- Process-global state is reset automatically between tests: the AI circuit breaker, admin setting overrides and the drug-lookup cache.
- Prefer testing through the HTTP API for behaviour and directly through a service for rules that are easier to enumerate (triage, thresholds).
- When you add an endpoint, add it to `_ALLOWED` in the RBAC matrix if it is role-restricted; the anonymous sweep covers it automatically.

## 6. Not covered

- **Real-browser UI behaviour.** Pages are checked for rendering and the JavaScript for syntax, and the journey harness exercises the same endpoints the UI calls — but no automated test clicks through the interface. Do a manual pass of each role before a release.
- **A live AI provider, SMTP/Twilio/Razorpay/Google** — their adapters are exercised only through fakes and the console/mock backends.
- **Load testing.** Concurrency *correctness* is tested; throughput is not.
- **Clinical validity** of rules, thresholds and drug data (see [clinical-safety.md](clinical-safety.md#7-limits-and-what-to-do-before-real-clinical-use)).
