# User guide

Task-oriented instructions for each role. For *why* things behave as they do, see [how-it-works.md](how-it-works.md).

**Try it locally** (no accounts to create): `python -m app.seed`, then sign in at `http://localhost:8000/login` with a demo account — tap a row on the login page to fill it in.

| Role | Email | Password | Lands on |
|---|---|---|---|
| Patient | `patient@clinic.test` | `patient12345` | `/patient` |
| Doctor (Dr. Anita Rao, cardiology, video visits, registration number set) | `dr.rao@clinic.test` | `doctor12345` | `/doctor` |
| Front desk | `desk@clinic.test` | `desk12345` | `/staff` |
| Admin | `admin@clinic.test` | `admin12345` | `/admin` |

> These are demo credentials. In production, change the admin password and create real accounts (the app refuses to start in production with the demo admin password).

---

## Patient

### First-time setup (2 minutes)
1. **Register** (name, email, password) or have the front desk create your account (you will get an email to set a password).
2. Open **Profile & family** (`/patient/profile`) and fill in what you can: date of birth, **allergies**, long-term conditions, current medicines. This is what lets the doctor — and the safety checks — protect you.
3. Choose your **privacy options** on the same page:
   - *Allow AI processing of my symptoms* — if off, a basic offline check is used instead of an external AI.
   - *Let other doctors see my earlier visits* — if off, only the doctor who treated you can.
4. Set **my daily routine** (morning / afternoon / evening / night times) so medicine reminders arrive when *you* take tablets, and pick how you want reminders: email, + SMS, or + WhatsApp (needs a phone number).
5. Optionally add **family members** to book for a child or parent.

### Book an appointment
1. **Find a doctor** (`/patient/doctors`). Not sure whom to see? Describe your problem under *Not sure who to see?* and you get suggested specialties and matching doctors. If it sounds like an emergency you are told to call emergency services *first*.
2. Click **Book**, choose who the visit is for (you or a family member), the type (in person or video, if offered), and a time. The slot is **held for you** (a countdown shows how long).
3. Describe your symptoms. Open *Optional details* to add how long, how bad (1–10), medicines you take, allergies. You see a **pre-visit summary** with an urgency level; **High** shows an emergency banner.
4. If the doctor has a fee and online payment is on, **pay**; then **Confirm**. You get an email (and a calendar event if Google Calendar is connected).
5. No slots? Tap **Notify me if a slot opens** — you will get a held slot by email/SMS and a few minutes to confirm it.

### Before the visit
- Add **home readings** (BP, temperature, oxygen, glucose, weight) from *My appointments → Add my home readings*. Dangerous values tell you to seek urgent care and alert the doctor.
- You can **reschedule** or **cancel**. Cancelling very close to the start is marked late (and a paid fee is not refunded); a clinic-side cancellation is always refunded.
- Video visits show a **Join video visit** button in the appointment and the reminder.

### After the visit
- Your **visit summary** appears in *My appointments* **once your doctor has reviewed and approved it**. It includes a plain-language explanation, your medicine schedule, follow-up steps, warning signs, your diagnosis, and (if you chose a language) a translation.
- **Print prescription** from the appointment.
- **Ask about this visit** — type a question; answers come only from what your doctor recorded, and emergencies are redirected to urgent care.
- **Medicine reminders** arrive at your times. Tap the one-tap link in the message (or **Taken** on the overview page) to record a dose; your 14-day adherence shows on the overview.
- **Follow-ups** your doctor requested show on the overview with a **Book** button, and you are reminded until you book.
- **History** on each appointment shows exactly what happened and when.

### Your data
- **Documents:** upload lab reports/photos (PDF, PNG, JPEG; 5 MB). Only you and doctors treating you can open them.
- **Download my data** (JSON) or **Delete my account** from the profile page. Deletion closes your login and erases documents, profile, family members and queued messages; medical records are kept *de-identified* for the legally required period.
- **Security:** change password, or **sign out of all devices**. Forgot password? Use the link on the login page.

---

## Doctor (`/doctor`)

### Your day
- **Schedule** lists holding and confirmed visits with the patient's urgency, red-flag symptoms, questions to ask, and a vitals badge (abnormal/critical).
- **Brief** opens a one-page summary: patient age/sex, allergies, conditions, current medicines, intake, **vitals now vs last visit**, previous visits (with diagnoses and medicines — limited to your own if the patient restricted sharing). Opening it is audited.
- **Vitals** — record or review BP, pulse, temperature, SpO₂, respiratory rate, weight/height, glucose. Impossible values are rejected; critical ones are flagged.
- **Check in / No-show** for your own patients.
- **Join video** for teleconsult visits.

### Completing a visit
1. Click **Complete visit** (available from 60 minutes before the start).
2. Write notes — or type shorthand and click **Tidy my shorthand with AI** (you review it).
3. **Diagnosis:** search ICD-10 by code or name and pick one or more (★ marks the primary). If a code is not in the loaded list, type it and press Enter to add your own title.
4. **Prescriptions:** start typing a drug or **brand** (e.g. *Dolo*) for suggestions and common strengths. Enter dose, frequency (*twice daily*, *1-0-1*, *every 8 hours*, *at night*, *PRN*) and days. If the system could not understand a frequency it tells you what it scheduled.
5. Optionally set **Follow-up in N days** (+ reason): the patient is reminded until booked and you are told if they never book.
6. **Save.** If the **safety check** finds an allergy or major interaction, you see what and why, and can proceed only by typing a reason (audited). Moderate findings (cross-reactivity, max daily dose, duplicates) are shown as notes. A medicine marked *not in the drug database* means checks could not run for it.
7. Review the **AI draft** shown to you: edit the summary text, follow-up steps and warning signs, check the medication schedule (generated from your prescription), and **Approve & send to patient**.

### Afterwards
- **Summaries awaiting your approval** lists drafts not yet released; you get a nudge email if one waits more than 4 hours.
- **Amend** corrects a completed visit's notes and regenerates the draft; the previously approved version stays visible to the patient until you approve the new one.
- **Pending follow-ups** shows patients who have not booked.
- **Print prescription** includes your registration number — ask the admin to set it if the printout says it is missing.

---

## Front desk (`/staff`)

- **Today's appointments** across all doctors, in queue order. A **#token** appears as patients check in (first in = 1 per doctor).
- **Check in** a patient on arrival; **Vitals** records readings (critical ones email the doctor immediately); **No-show** becomes available after the grace period.
- **Book a walk-in / phone patient:** enter name (+ phone, + optional email), choose doctor and date, **Show free slots** (includes a slot that started a few minutes ago), pick one, and **Book selected slot**. With an email the patient gets a link to set a password; with none, a record is kept at the desk. A counter payment is recorded automatically when a fee applies.

---

## Admin

### Run the clinic (`/admin`)
- **Add a doctor:** name, email, specialisation, slot length, **medical registration number** and qualifications (printed on prescriptions), consultation fee, video visits, weekly working hours. A lunch break is simply two ranges for the day.
- **Leave** (whole day) cancels that day's bookings, refunds paid ones, and emails each patient with the nearest alternative slots. **Partial-day absence** (surgery, conference) does the same for just that window (`POST /api/admin/doctors/{id}/blocks`). Removing leave or an absence reopens the slots and offers them to the waitlist.
- **Front-desk accounts**, **analytics** (bookings, no-show/cancellation rates, utilisation, AI fallback rate, follow-up conversion, revenue, top diagnoses, vitals severity) and the **audit log** are on the same page. The message outbox shows delivery and dead letters.

### Clinic settings (`/admin/settings`)
Change operational rules live — no restart, applied to all servers within ~20 seconds, every change audited with old → new value, each resettable to its default. Groups: **Clinic** (name, address, GSTIN, GST rate), **Booking** (hold time, window, limits, cancel cut-off, no-show grace), **AI & privacy** (doctor approval, consent, timeouts, nudge), **Payments**, **Notifications**. Turning off doctor approval or AI consent asks you to confirm. Secrets are not editable here. Full list: [configuration.md](configuration.md).

### Drugs, interactions & ICD codes (`/admin/reference`)
The clinic ships with a **starter set** (≈140 drugs, 42 interaction rules, ≈225 ICD-10 codes). To go further:
1. Prepare a CSV (columns are shown on the page) from your licensed/official source.
2. **Import** it — existing entries are updated, bad rows are skipped and counted.
3. Add clinic-specific **interaction rules** (use a drug name or a class such as `nsaid`). *Major* and *contraindicated* require the doctor to give a reason to proceed; *moderate* only warns.

Command-line equivalent: `python -m app.refdata --help`.
