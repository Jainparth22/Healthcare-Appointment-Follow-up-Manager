"use strict";
/* Feature layer: profile & family, follow-ups, waitlist, payments, doctor
 * approval/brief/check-in, AI helpers, front desk, analytics, audit.
 * Loaded after app.js; reuses its globals (api, esc, toast, errText, uuid,
 * fmtDateTime, fmtTime) and plugs in through the window.* hooks app.js calls.
 */

const money = paise => "₹" + (paise / 100).toFixed(paise % 100 ? 2 : 0);
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

async function upload(url, formData) {
  // multipart: let the browser set the boundary; only add the CSRF header.
  try {
    const res = await fetch(url, { method: "POST", body: formData, credentials: "same-origin",
      headers: { "X-CSRF-Token": getCookie("hcv_csrf") } });
    const text = await res.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch (_) { data = { detail: text }; }
    return { ok: res.ok, status: res.status, data };
  } catch (e) { return { ok: false, status: 0, data: { detail: "Network error" } }; }
}

// ======================================================= BOOKING extras
window.initBookExtras = async function (state) {
  const box = $("#step-extras");
  if (!box) return;
  box.classList.remove("hidden");
  const [deps, doc] = await Promise.all([api("GET", "/api/profile/dependents"), api("GET", `/api/doctors/${state.doctorId}`)]);
  if (deps.ok) {
    const sel = $("#bk-dependent");
    deps.data.forEach(d => { const o = document.createElement("option"); o.value = d.id; o.textContent = `${d.full_name} (${d.relation})`; sel.appendChild(o); });
  }
  if (doc.ok) {
    state.fee = doc.data.consultation_fee || 0;
    if (doc.data.teleconsult_enabled) $("#bk-tele-opt").hidden = false;
    $("#bk-fee").textContent = state.fee ? `Consultation fee: ${money(state.fee)} (paid when you confirm)` : "";
  }
  const prof = await api("GET", "/api/profile");
  if (prof.ok && prof.data.ai_consent_required) {
    const wrap = $("#bk-consent-wrap"), box = $("#bk-consent");
    wrap.classList.remove("hidden");
    box.checked = !!prof.data.ai_consent;
    box.onchange = async () => {
      const r = await api("PUT", "/api/profile", { body: { ai_consent: box.checked } });
      if (!r.ok) { box.checked = !box.checked; toast(errText(r), "error"); }
    };
  }
  const fu = new URLSearchParams(location.search).get("follow_up");
  if (fu) { state.followUpId = parseInt(fu, 10); toast("Booking your follow-up visit", "success"); }
  window._bookState = state;
};

window.bookExtras = function () {
  const dep = $("#bk-dependent") && $("#bk-dependent").value;
  const out = { visit_type: ($("#bk-visit-type") && $("#bk-visit-type").value) || "in_person" };
  if (dep) out.dependent_id = parseInt(dep, 10);
  if (window._bookState && window._bookState.followUpId) out.follow_up_id = window._bookState.followUpId;
  return out;
};

window.bookIntake = function () {
  const num = id => { const v = parseInt(($("#" + id) || {}).value, 10); return Number.isFinite(v) ? v : undefined; };
  const txt = id => (($("#" + id) || {}).value || "").trim() || undefined;
  const i = {
    duration_days: num("in-days"), severity: num("in-sev"),
    current_medications: txt("in-meds"), allergies: txt("in-allergies"),
    worsening: $("#in-worse") && $("#in-worse").checked ? true : undefined,
    pregnant: $("#in-preg") && $("#in-preg").checked ? true : undefined,
  };
  return Object.values(i).some(v => v !== undefined) ? i : undefined;
};

window.startPayment = async function (state, retryConfirm) {
  // Payment step: the server decides whether it is needed (HTTP 402 on confirm).
  $("#step-previsit").classList.add("hidden");
  const step = $("#step-pay");
  step.classList.remove("hidden");
  $("#pay-amount").textContent = state.fee ? money(state.fee) : "the consultation fee";
  const btn = $("#pay-btn");
  btn.disabled = false;
  btn.onclick = async () => {
    btn.disabled = true; btn.textContent = "Processing…";
    const order = await api("POST", `/api/payments/appointments/${state.appointmentId}/order`);
    if (!order.ok) { btn.disabled = false; btn.textContent = "Pay & confirm"; return toast(errText(order), "error"); }
    let verified;
    if (order.data.provider === "mock") {
      verified = await api("POST", `/api/payments/appointments/${state.appointmentId}/mock-pay`);
    } else {
      verified = await new Promise(resolve => {
        const open = () => new Razorpay({
          key: order.data.key_id, order_id: order.data.order_id, amount: order.data.amount, currency: order.data.currency,
          name: "CityClinic", handler: async resp => resolve(await api("POST", "/api/payments/verify",
            { body: { order_id: resp.razorpay_order_id, payment_id: resp.razorpay_payment_id, signature: resp.razorpay_signature } })),
          modal: { ondismiss: () => resolve({ ok: false, data: { detail: "Payment cancelled" } }) },
        }).open();
        if (window.Razorpay) return open();
        const sc = document.createElement("script"); sc.src = "https://checkout.razorpay.com/v1/checkout.js"; sc.onload = open;
        sc.onerror = () => resolve({ ok: false, data: { detail: "Could not load the payment window" } });
        document.head.appendChild(sc);
      });
    }
    btn.disabled = false; btn.textContent = "Pay & confirm";
    if (!verified.ok) return toast(errText(verified), "error");
    step.classList.add("hidden");
    $("#step-previsit").classList.remove("hidden");
    retryConfirm();
  };
};

window.onNoSlots = function (state) {
  const box = $("#wl-box");
  if (!box) return;
  box.classList.remove("hidden");
  $("#wl-join").onclick = async () => {
    const from = new Date(), to = new Date(Date.now() + 14 * 86400000);
    const r = await api("POST", "/api/waitlist", { body: { doctor_id: parseInt(state.doctorId, 10),
      date_from: from.toISOString().slice(0, 10), date_to: to.toISOString().slice(0, 10) } });
    toast(r.ok ? "You're on the waitlist. We'll hold a slot for you if one opens." : errText(r), r.ok ? "success" : "error");
  };
};
window.onSlotsFound = function () { const b = $("#wl-box"); if (b) b.classList.add("hidden"); };

// ======================================================= PATIENT appointment extras
window.apptExtrasHtml = function (a) {
  const out = [];
  if (a.meeting_url && ["holding", "confirmed"].includes(a.status))
    out.push(`<div class="body"><a class="btn" href="${esc(a.meeting_url)}" target="_blank" rel="noopener">Join video visit</a></div>`);
  if (a.status === "completed" && a.postvisit_pending)
    out.push(`<div class="alert">Your doctor is reviewing your visit summary and will release it shortly.</div>`);
  if (a.status === "cancelled" && a.late_cancel)
    out.push(`<div class="muted">Cancelled close to the appointment time.</div>`);
  if (a.postvisit) {
    const tr = a.postvisit_translation;
    if (tr) out.push(`<details class="body"><summary><strong>Summary in your language</strong></summary>
      <p>${esc(tr.summary_text)}</p>${(tr.follow_up_steps || []).length ? `<ul class="tight">${tr.follow_up_steps.map(s => `<li>${esc(s)}</li>`).join("")}</ul>` : ""}
      ${(tr.warning_signs || []).length ? `<strong>Warning signs</strong><ul class="tight">${tr.warning_signs.map(s => `<li>${esc(s)}</li>`).join("")}</ul>` : ""}
      <p class="muted" style="font-size:12px">Translated automatically; the English text above is the version your doctor approved.</p></details>`);
    if ((a.postvisit.warning_signs || []).length)
      out.push(`<div class="body"><strong>When to seek urgent help</strong><ul class="tight">${a.postvisit.warning_signs.map(s => `<li>${esc(s)}</li>`).join("")}</ul></div>`);
    out.push(`<p class="muted" style="font-size:12px">${esc(a.postvisit.disclaimer || "")}</p>`);
    out.push(`<div class="body"><a class="btn-ghost" href="/print/prescription/${a.id}" target="_blank" rel="noopener">Print prescription</a></div>`);
    out.push(`<div class="body"><strong>Ask about this visit</strong>
      <div class="row" style="margin-top:6px"><input class="ask-q" maxlength="500" placeholder="e.g. Can I take the tablet after food?">
      <button class="btn-ghost ask-btn" data-id="${a.id}" type="button">Ask</button></div><div class="ask-a" style="margin-top:8px"></div></div>`);
  }
  out.push(`<div class="body"><button class="btn-ghost tl-btn" data-id="${a.id}" type="button">History</button><div class="tl-box"></div></div>`);
  return out.join("");
};

window.wireApptExtras = function (root) {
  $$(".tl-btn", root).forEach(b => b.onclick = async () => {
    const box = b.parentElement.querySelector(".tl-box");
    if (box.dataset.open) { box.innerHTML = ""; delete box.dataset.open; return; }
    const r = await api("GET", `/api/appointments/${b.dataset.id}/timeline`);
    if (!r.ok) return toast(errText(r), "error");
    const label = { held: "Slot held", confirmed: "Confirmed", symptoms_submitted: "Symptoms submitted", rescheduled: "Rescheduled",
      cancelled: "Cancelled", hold_expired: "Hold expired", checked_in: "Checked in", no_show: "Marked no-show", completed: "Visit completed",
      summary_approved: "Summary released", summary_amended: "Notes corrected", cancelled_by_leave: "Cancelled (doctor on leave)", paid: "Payment received",
      waitlist_offered: "Slot offered from waitlist" };
    box.innerHTML = `<ul class="tight">${r.data.events.map(e => `<li>${esc(label[e.type] || e.type)} <span class="muted">· ${fmtDateTime(e.at)}</span></li>`).join("")}</ul>`;
    box.dataset.open = "1";
  });
  $$(".ask-btn", root).forEach(b => b.onclick = async () => {
    const wrap = b.closest(".body"), q = $(".ask-q", wrap), out = $(".ask-a", wrap);
    if (!q.value.trim()) return;
    b.disabled = true; out.innerHTML = '<span class="muted">Thinking…</span>';
    const r = await api("POST", "/api/ai/ask", { body: { appointment_id: parseInt(b.dataset.id, 10), question: q.value.trim() } });
    b.disabled = false;
    if (!r.ok) { out.innerHTML = `<div class="alert error">${esc(errText(r))}</div>`; return; }
    out.innerHTML = `<div class="alert ${r.data.emergency ? "error" : ""}">${esc(r.data.answer)}</div>
      <p class="muted" style="font-size:12px">${esc(r.data.disclaimer)}</p>`;
  });
};

// ======================================================= DOCTOR extras
window.renderApproval = function (box, data, onDone) {
  const pv = data.postvisit;
  const issues = (pv.validation_issues || []).length
    ? `<div class="alert error">The AI draft was rejected and replaced by a safe fallback: ${pv.validation_issues.map(esc).join("; ")}</div>` : "";
  box.innerHTML = `${issues}
    <strong>Draft for the patient ${data.source === "ok" ? "(AI)" : "(offline fallback)"}</strong>
    <textarea class="ap-text" rows="5" style="width:100%">${esc(pv.summary_text)}</textarea>
    <label>Follow-up steps (one per line)<textarea class="ap-steps" rows="3">${esc((pv.follow_up_steps || []).join("\n"))}</textarea></label>
    <label>Warning signs (one per line)<textarea class="ap-warn" rows="2">${esc((pv.warning_signs || []).join("\n"))}</textarea></label>
    <strong>Medication schedule (from your prescription)</strong>
    <ul class="tight">${(pv.medication_schedule || []).map(m => `<li>${esc(m)}</li>`).join("") || "<li class='muted'>none</li>"}</ul>
    <button class="btn ap-approve" type="button">Approve &amp; send to patient</button>`;
  const lines = t => t.split("\n").map(x => x.trim()).filter(Boolean);
  $(".ap-approve", box).onclick = async e => {
    e.target.disabled = true;
    const r = await api("POST", `/api/visits/appointments/${data.appointment_id}/summary/approve`, { body: {
      summary_text: $(".ap-text", box).value.trim(), follow_up_steps: lines($(".ap-steps", box).value), warning_signs: lines($(".ap-warn", box).value) } });
    if (!r.ok) { e.target.disabled = false; return toast(errText(r), "error"); }
    toast("Summary approved and sent to the patient", "success");
    box.innerHTML = '<div class="alert success">Approved and released to the patient.</div>';
    if (onDone) onDone();
    if (window._reloadApprovals) window._reloadApprovals();
  };
};

window.showSafetyFindings = function (panel, id, findings, retry) {
  const out = panel.querySelector(".complete-result");
  const blocking = findings.some(f => f.level === "block");
  out.innerHTML = `<div class="alert error"><strong>Prescription safety check</strong>
    <ul class="tight">${findings.map(f => `<li><strong>${esc(f.level === "block" ? "STOP" : "Note")}</strong> - ${esc(f.medication)}: ${esc(f.message)}</li>`).join("")}</ul></div>
    ${blocking ? `<label>Reason for prescribing anyway (recorded in the audit log)
      <input class="ov-reason" maxlength="500" placeholder="e.g. tolerated amoxicillin before; allergy was a mild rash"></label>
      <button class="btn btn-danger ov-go" type="button">Prescribe anyway</button>` : ""}
    <p class="muted" style="font-size:12px">Advisory check - not an exhaustive drug database. Your clinical judgement prevails.</p>`;
  const go = out.querySelector(".ov-go");
  if (go) go.onclick = () => {
    const reason = out.querySelector(".ov-reason").value.trim();
    if (reason.length < 5) return toast("Please give a short reason", "error");
    retry(reason);
  };
};

window.wireScheduleExtras = function (box) {
  $$(".brief-btn", box).forEach(b => b.onclick = async () => {
    const panel = b.closest(".item").querySelector(".brief-panel");
    const nowHidden = panel.classList.toggle("hidden");
    if (nowHidden || panel.dataset.loaded) return;
    const r = await api("GET", `/api/visits/appointments/${b.dataset.id}/brief`);
    if (!r.ok) { panel.classList.add("hidden"); return toast(errText(r), "error"); }
    const p = r.data.patient, h = r.data.history || [];
    panel.innerHTML = `<div class="body" style="margin-top:8px">
      <strong>${esc(p.name || "")}</strong> <span class="muted">${p.age != null ? p.age + " y" : ""} ${esc(p.sex || "")} ${p.is_dependent ? "· family member" : ""}</span>
      ${p.allergies ? `<p class="alert error" style="padding:6px 10px">Allergies: ${esc(p.allergies)}</p>` : ""}
      ${p.conditions ? `<p><strong>Conditions:</strong> ${esc(p.conditions)}</p>` : ""}
      ${p.current_medications ? `<p><strong>Takes:</strong> ${esc(p.current_medications)}</p>` : ""}
      ${r.data.intake ? `<p><strong>Intake:</strong> ${esc(r.data.intake)}</p>` : ""}
      ${p.no_show_count ? `<p class="muted">Previous no-shows: ${p.no_show_count}</p>` : ""}
      ${r.data.follow_up_visit ? `<p class="tag">Follow-up visit</p>` : ""}
      <strong>Previous visits</strong>
      ${h.length ? `<ul class="tight">${h.map(v => `<li>${fmtDateTime(v.date)} · ${esc(v.doctor || "")}: ${esc(v.notes)}${v.medications.length ? ` <span class="muted">(${esc(v.medications.join(", "))})</span>` : ""}</li>`).join("")}</ul>` : '<p class="muted">None on record.</p>'}
    </div>`;
    panel.dataset.loaded = "1";
  });
  $$(".checkin-btn", box).forEach(b => b.onclick = async () => {
    const r = await api("POST", `/api/staff/appointments/${b.dataset.id}/check-in`);
    if (!r.ok) return toast(errText(r), "error");
    b.disabled = true; b.textContent = "Checked in";
  });
  $$(".noshow-btn", box).forEach(b => b.onclick = async () => {
    if (!confirm("Mark this patient as a no-show?")) return;
    const r = await api("POST", `/api/staff/appointments/${b.dataset.id}/no-show`);
    if (!r.ok) return toast(errText(r), "error");
    toast("Marked as no-show", "success");
    if (window._reloadSchedule) window._reloadSchedule();
  });
};

window.initDoctorExtras = function (reloadSchedule) {
  window._reloadSchedule = reloadSchedule;
  async function loadApprovals() {
    const list = $("#approvals-list");
    const r = await api("GET", "/api/visits/pending-approvals");
    if (!r.ok) { list.innerHTML = `<p class="alert error">${esc(errText(r))}</p>`; return; }
    if (!r.data.length) { list.innerHTML = '<p class="muted">Nothing waiting. 🎉</p>'; return; }
    list.innerHTML = r.data.map(x => `<div class="item" data-ap="${x.appointment_id}"><div class="row space-between"><strong>${esc(x.patient_name)}</strong>
      <span class="meta">${fmtDateTime(x.scheduled_start)}</span></div><div class="ap-box"></div></div>`).join("");
    r.data.forEach(x => window.renderApproval($(`[data-ap="${x.appointment_id}"] .ap-box`), x, null));
  }
  window._reloadApprovals = loadApprovals;
  $("#refresh-approvals").onclick = loadApprovals;
  loadApprovals();
  (async () => {
    const list = $("#followups-list");
    const r = await api("GET", "/api/doctor/followups");
    if (!r.ok) { list.innerHTML = `<p class="alert error">${esc(errText(r))}</p>`; return; }
    list.innerHTML = r.data.length ? r.data.map(f => `<div class="item"><div class="row space-between"><div><strong>${esc(f.patient_name)}</strong>
      <div class="meta">Due ${esc(f.due_date)} · ${f.reminders_sent} reminder(s) sent${f.reason ? " · " + esc(f.reason) : ""}</div></div>
      ${f.overdue ? '<span class="badge cancelled">overdue</span>' : '<span class="badge holding">pending</span>'}</div></div>`).join("")
      : '<p class="muted">No pending follow-ups.</p>';
  })();
};

// ======================================================= PATIENT overview / recommend
window.initOverviewExtras = async function () {
  const [fu, rm] = await Promise.all([api("GET", "/api/followups"), api("GET", "/api/reminders/mine")]);
  const fbox = $("#ov-followups"), dbox = $("#ov-doses");
  if (fu.ok && fbox) {
    const open = fu.data.filter(f => f.status === "pending");
    fbox.innerHTML = open.length ? open.map(f => `<div class="item"><div class="row space-between"><div><strong>Follow-up with ${esc(f.doctor_name)}</strong>
      <div class="meta">Due ${esc(f.due_date)}${f.reason ? " · " + esc(f.reason) : ""}</div></div>
      <a class="btn" href="/patient/book/${f.doctor_id}?follow_up=${f.id}">${f.overdue ? "Book now (overdue)" : "Book"}</a></div></div>`).join("") : "";
  }
  if (rm.ok && dbox) {
    const now = Date.now();
    const due = rm.data.doses.filter(d => new Date(d.scheduled_at) <= now && !d.taken).slice(-4);
    const adh = rm.data.adherence_14d;
    dbox.innerHTML = (adh != null ? `<p class="muted">Medicine adherence (14 days): <strong>${Math.round(adh * 100)}%</strong></p>` : "") +
      due.map(d => `<div class="item"><div class="row space-between"><div><strong>${esc(d.medication || "Medicine")}</strong> ${esc(d.dosage || "")}
        <div class="meta">${fmtDateTime(d.scheduled_at)}</div></div><button class="btn-ghost taken-btn" data-id="${d.id}" type="button">Taken</button></div></div>`).join("");
    $$(".taken-btn", dbox).forEach(b => b.onclick = async () => {
      const r = await api("POST", `/api/reminders/${b.dataset.id}/ack`);
      if (r.ok) { b.closest(".item").remove(); toast("Marked as taken", "success"); }
    });
  }
};

window.initRecommend = function () {
  const go = async () => {
    const t = $("#rec-text").value.trim(), out = $("#rec-result");
    if (!t) return;
    out.innerHTML = '<span class="muted">Thinking…</span>';
    const r = await api("POST", "/api/ai/recommend", { body: { symptoms: t } });
    if (!r.ok) { out.innerHTML = `<div class="alert error">${esc(errText(r))}</div>`; return; }
    out.innerHTML = (r.data.emergency ? `<div class="alert error" style="font-weight:600">This could be an emergency. Call your local emergency number or go to the nearest emergency department now.</div>` : "") +
      `<p>Suggested: <strong>${r.data.specialties.map(esc).join(", ")}</strong></p>` +
      (r.data.doctors.length ? r.data.doctors.map(d => `<div class="item"><div class="row space-between"><div><strong>${esc(d.full_name)}</strong><div class="meta">${esc(d.specialisation)}</div></div>
        <a class="btn" href="/patient/book/${d.id}">Book</a></div></div>`).join("") : '<p class="muted">No matching doctor is listed yet; try the search below.</p>') +
      `<p class="muted" style="font-size:12px">${esc(r.data.note)}</p>`;
  };
  $("#rec-btn").onclick = go;
  $("#rec-text").addEventListener("keydown", e => { if (e.key === "Enter") go(); });
};

// ======================================================= PAGES
window.PAGE_INITS = {
  "p-profile": async function () {
    const f = $("#profile-form");
    const load = async () => {
      const r = await api("GET", "/api/profile");
      if (!r.ok) return toast(errText(r), "error");
      Object.entries(r.data).forEach(([k, v]) => {
        const el = f.elements[k];
        if (!el || v == null) return;
        if (el.type === "checkbox") el.checked = !!v; else el.value = v;
      });
      Object.entries(r.data.dose_prefs || {}).forEach(([slot, t]) => { if (f.elements["dose_" + slot]) f.elements["dose_" + slot].value = t; });
      $("#profile-meta").textContent = r.data.no_show_count ? `${r.data.no_show_count} missed appointment(s) on record` : "";
    };
    f.onsubmit = async e => {
      e.preventDefault();
      const body = {};
      const prefs = {};
      Array.from(f.elements).forEach(el => {
        if (!el.name) return;
        if (el.name.startsWith("dose_")) { if (el.value) prefs[el.name.slice(5)] = el.value; return; }
        body[el.name] = el.type === "checkbox" ? el.checked : (el.value === "" ? null : el.value);
      });
      Object.keys(body).forEach(k => body[k] === null && delete body[k]);
      body.dose_prefs = prefs;
      const r = await api("PUT", "/api/profile", { body });
      toast(r.ok ? "Profile saved" : errText(r), r.ok ? "success" : "error");
    };
    const loadDeps = async () => {
      const r = await api("GET", "/api/profile/dependents");
      $("#dep-list").innerHTML = r.ok && r.data.length ? r.data.map(d => `<div class="item"><div class="row space-between"><div><strong>${esc(d.full_name)}</strong>
        <div class="meta">${esc(d.relation)}${d.date_of_birth ? " · born " + esc(d.date_of_birth) : ""}</div></div>
        <button class="btn-ghost btn-danger dep-del" data-id="${d.id}" type="button">Remove</button></div></div>`).join("") : '<p class="muted">None added.</p>';
      $$(".dep-del").forEach(b => b.onclick = async () => { if (!confirm("Remove this family member?")) return; await api("DELETE", `/api/profile/dependents/${b.dataset.id}`); loadDeps(); });
    };
    $("#dep-form").onsubmit = async e => {
      e.preventDefault();
      const fd = new FormData(e.target), body = {};
      fd.forEach((v, k) => { if (v !== "") body[k] = v; });
      const r = await api("POST", "/api/profile/dependents", { body });
      if (!r.ok) return toast(errText(r), "error");
      e.target.reset(); loadDeps();
    };
    const loadDocs = async () => {
      const r = await api("GET", "/api/documents");
      $("#doc-list").innerHTML = r.ok && r.data.length ? r.data.map(d => `<div class="item"><div class="row space-between"><div>
        <a href="/api/documents/${d.id}/download" target="_blank" rel="noopener">${esc(d.filename)}</a><div class="meta">${Math.round(d.size_bytes / 1024)} KB · ${fmtDateTime(d.created_at)}</div></div>
        <button class="btn-ghost btn-danger doc-del" data-id="${d.id}" type="button">Delete</button></div></div>`).join("") : '<p class="muted">No documents.</p>';
      $$(".doc-del").forEach(b => b.onclick = async () => { if (!confirm("Delete this document?")) return; await api("DELETE", `/api/documents/${b.dataset.id}`); loadDocs(); });
    };
    $("#doc-form").onsubmit = async e => {
      e.preventDefault();
      const r = await upload("/api/documents", new FormData(e.target));
      if (!r.ok) return toast(errText(r), "error");
      e.target.reset(); loadDocs(); toast("Uploaded", "success");
    };
    const loadWl = async () => {
      const r = await api("GET", "/api/waitlist");
      $("#wl-list").innerHTML = r.ok && r.data.length ? r.data.map(w => `<div class="item"><div class="row space-between"><div><strong>${esc(w.doctor_name)}</strong>
        <div class="meta">${esc(w.date_from)} → ${esc(w.date_to)} · ${esc(w.status)}</div></div>
        <button class="btn-ghost wl-del" data-id="${w.id}" type="button">Leave</button></div></div>`).join("") : '<p class="muted">You are not on any waitlist.</p>';
      $$(".wl-del").forEach(b => b.onclick = async () => { await api("DELETE", `/api/waitlist/${b.dataset.id}`); loadWl(); });
    };
    $("#pw-form").onsubmit = async e => {
      e.preventDefault();
      const fd = new FormData(e.target);
      const r = await api("POST", "/api/auth/change-password", { body: { current_password: fd.get("current_password"), new_password: fd.get("new_password") } });
      toast(r.ok ? "Password changed" : errText(r), r.ok ? "success" : "error");
      if (r.ok) e.target.reset();
    };
    $("#del-form").onsubmit = async e => {
      e.preventDefault();
      if (!confirm("This closes your account and cannot be undone. Continue?")) return;
      const fd = new FormData(e.target);
      const r = await api("POST", "/api/profile/delete-account", { body: { password: fd.get("password"), confirm: fd.get("confirm") } });
      if (!r.ok) return toast(errText(r), "error");
      alert("Your account has been closed."); location.href = "/";
    };
    $("#logout-all").onclick = async () => {
      if (!confirm("Sign out of every device, including this one?")) return;
      const r = await api("POST", "/api/auth/logout-all");
      if (r.ok) location.href = "/";
    };
    load(); loadDeps(); loadDocs(); loadWl();
  },

  staff: function () {
    const load = async () => {
      const box = $("#today-list");
      const r = await api("GET", "/api/staff/today");
      if (!r.ok) { box.innerHTML = `<p class="alert error">${esc(errText(r))}</p>`; return; }
      box.innerHTML = r.data.length ? r.data.map(a => `<div class="item"><div class="row space-between"><div>
        ${a.token ? `<span class="badge confirmed" title="queue token">#${a.token}</span> ` : ""}<strong>${esc(a.patient_name)}</strong> → Dr. ${esc(a.doctor_name)}${a.visit_type === "teleconsult" ? " · video" : ""}
        <div class="meta">${fmtTime(a.start)} ${a.urgency ? `· <span class="urgency ${esc(a.urgency)}">${esc(a.urgency)}</span>` : ""}</div></div>
        <div class="row" style="gap:6px"><span class="badge ${esc(a.status)}">${esc(a.status)}</span>
        ${a.vitals_severity && a.vitals_severity !== "normal" ? `<span class="badge ${a.vitals_severity === "critical" ? "cancelled" : "holding"}">vitals ${esc(a.vitals_severity)}</span>` : ""}
        ${a.status === "confirmed" ? `<button class="btn-ghost vit" data-id="${a.appointment_id}" type="button">Vitals</button><button class="btn checkin" data-id="${a.appointment_id}" type="button" ${a.checked_in ? "disabled" : ""}>${a.checked_in ? "Checked in" : "Check in"}</button>
        <button class="btn-ghost btn-danger noshow" data-id="${a.appointment_id}" type="button">No-show</button>` : ""}</div></div></div>`).join("")
        : '<p class="muted">No appointments today.</p>';
      $$(".vit", box).forEach(b => b.onclick = () => {
        const item = b.closest(".item");
        let panel = item.querySelector(".vit-panel");
        if (!panel) { panel = document.createElement("div"); panel.className = "vit-panel"; item.appendChild(panel); }
        window.openVitalsForm(panel, b.dataset.id, { onSaved: () => setTimeout(load, 800) });
      });
      $$(".checkin", box).forEach(b => b.onclick = async () => { const x = await api("POST", `/api/staff/appointments/${b.dataset.id}/check-in`); if (!x.ok) toast(errText(x), "error"); load(); });
      $$(".noshow", box).forEach(b => b.onclick = async () => { if (!confirm("Mark as no-show?")) return; const x = await api("POST", `/api/staff/appointments/${b.dataset.id}/no-show`); if (!x.ok) toast(errText(x), "error"); load(); });
    };
    $("#refresh-today").onclick = load; load();
    // ---- walk-in booking
    let chosen = null;
    const dsel = $("#wi-doctor"), slots = $("#wi-slots"), submit = $("#wi-submit");
    $("#wi-date").value = new Date().toISOString().slice(0, 10);
    api("GET", "/api/doctors").then(r => { if (r.ok) dsel.innerHTML = r.data.map(d => `<option value="${d.id}">Dr. ${esc(d.full_name)} - ${esc(d.specialisation)}</option>`).join(""); });
    $("#wi-fetch").onclick = async () => {
      chosen = null; submit.disabled = true;
      const r = await api("GET", `/api/staff/doctors/${dsel.value}/slots?date=${$("#wi-date").value}`);
      if (!r.ok) return toast(errText(r), "error");
      slots.innerHTML = r.data.length ? "" : '<p class="muted">No free slots.</p>';
      r.data.forEach(sl => {
        const b = document.createElement("button");
        b.type = "button"; b.className = "slot"; b.textContent = fmtTime(sl.start_time);
        b.onclick = () => { $$(".slot", slots).forEach(x => x.classList.remove("selected")); b.classList.add("selected"); chosen = sl.id; submit.disabled = false; };
        slots.appendChild(b);
      });
    };
    $("#walkin-form").onsubmit = async e => {
      e.preventDefault();
      if (!chosen) return toast("Pick a slot first", "error");
      const f = e.target, body = { slot_id: chosen, full_name: f.full_name.value.trim(), check_in: f.check_in.checked };
      ["phone", "email", "symptoms"].forEach(k => { if (f[k].value.trim()) body[k] = f[k].value.trim(); });
      const r = await api("POST", "/api/staff/walk-in", { body });
      if (!r.ok) return toast(errText(r), "error");
      toast(r.data.new_account ? "Booked (new patient record created)" : "Booked", "success");
      f.reset(); slots.innerHTML = ""; chosen = null; submit.disabled = true; load();
    };
  },

  forgot: function () {
    $("#forgot-form").onsubmit = async e => {
      e.preventDefault();
      const r = await api("POST", "/api/auth/forgot", { body: { email: new FormData(e.target).get("email") } });
      const m = $("#forgot-msg"); m.classList.remove("hidden"); m.textContent = r.ok ? r.data.detail : errText(r);
    };
  },

  reset: function () {
    $("#reset-form").onsubmit = async e => {
      e.preventDefault();
      const token = new URLSearchParams(location.search).get("token") || "";
      const r = await api("POST", "/api/auth/reset", { body: { token, new_password: new FormData(e.target).get("new_password") } });
      const m = $("#reset-msg"); m.classList.remove("hidden", "error", "success");
      m.classList.add(r.ok ? "success" : "error"); m.textContent = r.ok ? r.data.detail : errText(r);
    };
  },
};

// ======================================================= ADMIN extras
window.initAdminExtras = function () {
  const pct = v => v == null ? "–" : Math.round(v * 100) + "%";
  async function loadAnalytics() {
    const box = $("#analytics-body");
    const r = await api("GET", "/api/admin/analytics?days=30");
    if (!r.ok) { box.innerHTML = `<p class="alert error">${esc(errText(r))}</p>`; return; }
    const a = r.data, ap = a.appointments, ai = a.ai;
    const tile = (label, val, hint) => `<div class="ov-card"><strong>${val}</strong><small>${label}${hint ? " · " + hint : ""}</small></div>`;
    box.innerHTML = `<div class="ov-grid">
      ${tile("Appointments", ap.created)}${tile("No-show rate", pct(ap.no_show_rate))}
      ${tile("Cancellation rate", pct(ap.cancellation_rate), ap.late_cancellations + " late")}
      ${tile("AI fallback rate", pct(ai.fallback_rate), ai.summaries + " summaries")}
      ${tile("Urgency raised by safety rules", ai.urgency_escalations_by_rules)}
      ${tile("Drafts awaiting approval", ai.pending_doctor_approval)}
      ${tile("Dead-letter messages", a.notifications.dead_letters, "oldest pending " + a.notifications.oldest_pending_minutes + " min")}
      ${tile("Follow-up conversion", pct(a.follow_ups.conversion), a.follow_ups.overdue + " overdue")}</div>
      <table><thead><tr><th>Doctor</th><th>Specialisation</th><th>Slots (14 d)</th><th>Utilisation</th></tr></thead><tbody>
      ${a.doctors.map(d => `<tr><td>${esc(d.name)}</td><td>${esc(d.specialisation)}</td><td>${d.slots_next_14d}</td><td>${pct(d.utilisation)}</td></tr>`).join("")}</tbody></table>`;
  }
  async function loadAudit() {
    const r = await api("GET", "/api/admin/audit?limit=50");
    const tb = $("#audit-table tbody");
    if (!r.ok) { tb.innerHTML = `<tr><td colspan="5">${esc(errText(r))}</td></tr>`; return; }
    tb.innerHTML = r.data.map(x => `<tr><td>${fmtDateTime(x.at)}</td><td>${esc(x.actor_role || "")} #${x.actor_id ?? "-"}</td><td>${esc(x.action)}</td>
      <td>${esc(x.resource)} #${x.resource_id ?? "-"}</td><td>${x.patient_id ?? "-"}</td></tr>`).join("") || '<tr><td colspan="5">Nothing yet.</td></tr>';
  }
  $("#refresh-analytics").onclick = loadAnalytics; $("#refresh-audit").onclick = loadAudit;
  $("#staff-form").onsubmit = async e => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const r = await api("POST", "/api/admin/staff", { body: Object.fromEntries(fd.entries()) });
    toast(r.ok ? "Staff account created" : errText(r), r.ok ? "success" : "error");
    if (r.ok) e.target.reset();
  };
  loadAnalytics(); loadAudit();
};


// ======================================================= VITALS (doctor / staff / patient)
const VITAL_FIELDS = [
  ["bp_systolic", "BP systolic", "mmHg"], ["bp_diastolic", "BP diastolic", "mmHg"], ["pulse", "Pulse", "/min"],
  ["temperature_c", "Temp", "°C"], ["spo2", "SpO₂", "%"], ["resp_rate", "Resp. rate", "/min"],
  ["weight_kg", "Weight", "kg"], ["height_cm", "Height", "cm"], ["glucose_mg_dl", "Glucose", "mg/dL"],
];

function vitalsFormHtml() {
  return `<div class="body" style="margin-top:8px"><div class="grid-2" style="gap:10px">${VITAL_FIELDS.map(([k, label, unit]) =>
    `<label>${label} <small class="muted">${unit}</small><input data-v="${k}" type="number" step="any"></label>`).join("")}</div>
    <label>Notes<input data-v="notes" maxlength="500"></label>
    <button class="btn v-save" type="button">Save readings</button><div class="v-out" style="margin-top:8px"></div></div>`;
}

function vitalsSummaryHtml(v) {
  const bits = [];
  if (v.bp_systolic != null) bits.push(`BP ${v.bp_systolic}/${v.bp_diastolic}`);
  if (v.pulse != null) bits.push(`pulse ${v.pulse}`);
  if (v.temperature_c != null) bits.push(`${v.temperature_c} °C`);
  if (v.spo2 != null) bits.push(`SpO₂ ${v.spo2}%`);
  if (v.resp_rate != null) bits.push(`RR ${v.resp_rate}`);
  if (v.weight_kg != null) bits.push(`${v.weight_kg} kg`);
  if (v.bmi != null) bits.push(`BMI ${v.bmi}`);
  if (v.glucose_mg_dl != null) bits.push(`glucose ${v.glucose_mg_dl}`);
  const cls = v.severity === "critical" ? "cancelled" : v.severity === "abnormal" ? "holding" : "confirmed";
  return `<div><span class="badge ${cls}">${esc(v.severity)}</span> ${esc(bits.join(" · "))}
    <span class="muted">· ${esc(v.source)} · ${fmtDateTime(v.recorded_at)}</span>
    ${(v.flags || []).map(f => `<div class="${f.level === "critical" ? "alert error" : "muted"}" style="padding:2px 8px">${esc(f.message)}</div>`).join("")}</div>`;
}

window.openVitalsForm = async function (box, apptId, opts = {}) {
  const base = opts.self ? `/api/appointments/${apptId}/vitals` : `/api/visits/appointments/${apptId}/vitals`;
  box.classList.remove("hidden");
  const existing = opts.self ? [] : await api("GET", base).then(r => r.ok ? r.data : []);
  box.innerHTML = (existing.length ? `<div class="body" style="margin-top:8px"><strong>Recorded</strong>${existing.map(vitalsSummaryHtml).join("")}</div>` : "") + vitalsFormHtml();
  $(".v-save", box).onclick = async e => {
    const body = {};
    $$("[data-v]", box).forEach(el => {
      if (el.value === "") return;
      body[el.dataset.v] = el.dataset.v === "notes" ? el.value : Number(el.value);
    });
    e.target.disabled = true;
    const r = await api("POST", base, { body });
    e.target.disabled = false;
    if (!r.ok) return toast(errText(r), "error");
    $(".v-out", box).innerHTML = vitalsSummaryHtml(r.data) + (r.data.advice ? `<div class="alert error">${esc(r.data.advice)}</div>` : "");
    $$("[data-v]", box).forEach(el => (el.value = ""));
    toast(r.data.severity === "critical" ? "Saved - CRITICAL values flagged" : "Readings saved", r.data.severity === "critical" ? "error" : "success");
    if (opts.onSaved) opts.onSaved(r.data);
  };
};

// doctor schedule: Vitals button
const _prevWireSchedule = window.wireScheduleExtras;
window.wireScheduleExtras = function (box) {
  _prevWireSchedule(box);
  $$(".vitals-btn", box).forEach(b => b.onclick = () => {
    const panel = b.closest(".item").querySelector(".vitals-panel");
    if (!panel.classList.contains("hidden")) { panel.classList.add("hidden"); return; }
    window.openVitalsForm(panel, b.dataset.id, { onSaved: () => window._reloadSchedule && setTimeout(window._reloadSchedule, 600) });
  });
};

// patient: diagnoses + readings on the appointment card
const _prevApptExtras = window.apptExtrasHtml;
window.apptExtrasHtml = function (a) {
  let html = _prevApptExtras(a);
  if ((a.diagnoses || []).length)
    html += `<div class="body"><strong>Diagnosis</strong><ul class="tight">${a.diagnoses.map(d => `<li>${esc(d.title)} <span class="muted">(${esc(d.code)})</span></li>`).join("")}</ul></div>`;
  if ((a.vitals || []).length)
    html += `<div class="body"><strong>Readings</strong>${a.vitals.map(vitalsSummaryHtml).join("")}</div>`;
  if (["holding", "confirmed"].includes(a.status))
    html += `<div class="body"><button class="btn-ghost my-vitals-btn" data-id="${a.id}" type="button">Add my home readings</button><div class="my-vitals-box hidden"></div></div>`;
  return html;
};
const _prevWireAppt = window.wireApptExtras;
window.wireApptExtras = function (root) {
  _prevWireAppt(root);
  $$(".my-vitals-btn", root).forEach(b => b.onclick = () =>
    window.openVitalsForm(b.parentElement.querySelector(".my-vitals-box"), b.dataset.id, { self: true }));
};

// ======================================================= drug autocomplete + ICD picker (complete-visit form)
let _drugTimer = null;
window.wireCompleteExtras = function (panel) {
  const dl = $("#drug-list");
  // --- medication autocomplete + strengths
  panel.addEventListener("input", e => {
    if (!e.target.classList.contains("med-input")) return;
    clearTimeout(_drugTimer);
    const q = e.target.value.trim();
    if (q.length < 2) return;
    _drugTimer = setTimeout(async () => {
      const r = await api("GET", "/api/reference/drugs?q=" + encodeURIComponent(q));
      if (!r.ok || !dl) return;
      dl.innerHTML = r.data.map(d => `<option value="${esc(d.matched_brand || d.generic_name)}">${esc(d.generic_name)}${d.matched_brand ? " (" + esc(d.matched_brand) + ")" : ""}${d.combination ? " - combination" : ""}</option>`).join("");
      panel._drugs = r.data;
    }, 200);
  });
  panel.addEventListener("change", e => {
    if (!e.target.classList.contains("med-input")) return;
    const typed = e.target.value.trim().toLowerCase();
    const d = (panel._drugs || []).find(x => (x.matched_brand || x.generic_name).toLowerCase() === typed || x.generic_name.toLowerCase() === typed);
    const dose = e.target.closest(".presc-row").querySelector(".dose-input");
    if (!d || !dose) return;
    const strengths = (d.forms || []).flatMap(f => f.strengths);
    if (strengths.length) {
      const id = "dl-" + Math.random().toString(36).slice(2, 8);
      const list = document.createElement("datalist"); list.id = id;
      list.innerHTML = strengths.map(s => `<option value="${esc(s)}">`).join("");
      dose.parentElement.appendChild(list); dose.setAttribute("list", id);
      dose.placeholder = strengths[0];
    }
    if (d.max_daily_mg) dose.title = `Usual adult maximum: ${d.max_daily_mg} mg/day`;
  });
  // --- ICD picker
  const q = $(".dx-q", panel), results = $(".dx-results", panel), chosen = $(".dx-chosen", panel);
  panel._dx = [];
  const draw = () => {
    chosen.innerHTML = panel._dx.map((d, i) => `<span class="tag">${d.primary ? "★ " : ""}${esc(d.code)} ${esc(d.title)}
      <a href="#" data-i="${i}" class="dx-star" title="make primary">★</a> <a href="#" data-i="${i}" class="dx-del" title="remove">×</a></span>`).join("");
    $$(".dx-del", chosen).forEach(a => a.onclick = ev => { ev.preventDefault(); panel._dx.splice(+a.dataset.i, 1); draw(); });
    $$(".dx-star", chosen).forEach(a => a.onclick = ev => { ev.preventDefault(); panel._dx.forEach((d, j) => d.primary = j === +a.dataset.i); draw(); });
  };
  let t = null;
  q.addEventListener("input", () => {
    clearTimeout(t);
    if (q.value.trim().length < 2) { results.innerHTML = ""; return; }
    t = setTimeout(async () => {
      const r = await api("GET", "/api/reference/icd?q=" + encodeURIComponent(q.value.trim()));
      if (!r.ok) return;
      results.innerHTML = r.data.map(x => `<div class="item dx-pick" data-code="${esc(x.code)}" data-title="${esc(x.title)}" style="cursor:pointer;padding:6px 10px">
        <strong>${esc(x.code)}</strong> ${esc(x.title)}</div>`).join("") ||
        `<div class="muted">No match in the loaded list. If you know the code, type it and press Enter to add it with your own title.</div>`;
      $$(".dx-pick", results).forEach(el => el.onclick = () => {
        if (!panel._dx.some(d => d.code === el.dataset.code)) panel._dx.push({ code: el.dataset.code, title: el.dataset.title, primary: panel._dx.length === 0 });
        q.value = ""; results.innerHTML = ""; draw();
      });
    }, 200);
  });
  q.addEventListener("keydown", ev => {
    if (ev.key !== "Enter") return;
    ev.preventDefault();
    const code = q.value.trim().toUpperCase();
    if (!/^[A-Z]\d{2}(\.\d{1,4})?$/.test(code)) return toast("Enter a valid ICD-10 code like J06.9", "error");
    const title = prompt(`Short title for ${code} (not found in the loaded list):`);
    if (!title) return;
    panel._dx.push({ code, title, primary: panel._dx.length === 0 }); q.value = ""; results.innerHTML = ""; draw();
  });
};
window.collectDiagnoses = panel => (panel._dx || []).map(d => ({ code: d.code, title: d.title, primary: !!d.primary }));

// ======================================================= more pages
Object.assign(window.PAGE_INITS, {
  "admin-settings": async function () {
    const box = $("#settings-groups");
    let current = {};
    const field = it => {
      const id = "set-" + it.key;
      const hint = [it.help, it.min != null ? `Allowed: ${it.min}–${it.max}` : "", it.overridden ? `Default: ${it.default}` : ""].filter(Boolean).join(" · ");
      let input;
      if (it.kind === "bool") input = `<input type="checkbox" id="${id}" data-key="${it.key}" ${it.value ? "checked" : ""}>`;
      else if (it.kind === "int" || it.kind === "float") input = `<input type="number" id="${id}" data-key="${it.key}" value="${esc(it.value)}" ${it.min != null ? `min="${it.min}" max="${it.max}"` : ""} step="${it.kind === "int" ? 1 : "any"}">`;
      else input = `<input id="${id}" data-key="${it.key}" value="${esc(it.value)}" maxlength="${it.max_len}">`;
      return `<div class="item" style="padding:12px 14px"><div class="row space-between" style="gap:14px;align-items:flex-start">
        <label for="${id}" style="flex:1"><strong>${esc(it.label)}</strong>${it.overridden ? ' <span class="tag">changed</span>' : ""}
          <div class="muted" style="font-size:12px;margin-top:2px">${esc(hint)}</div></label>
        <div style="min-width:180px;text-align:right">${input}${it.overridden ? `<div><a href="#" class="set-reset" data-key="${it.key}">reset to default</a></div>` : ""}</div></div></div>`;
    };
    const load = async () => {
      const r = await api("GET", "/api/admin/settings");
      if (!r.ok) { box.innerHTML = `<p class="alert error">${esc(errText(r))}</p>`; return; }
      current = {};
      box.innerHTML = Object.entries(r.data.groups).map(([g, items]) => {
        items.forEach(i => current[i.key] = i.value);
        return `<section class="ov-card" style="margin-bottom:16px"><h3>${esc(g)}</h3><div class="list">${items.map(field).join("")}</div></section>`;
      }).join("");
      $$(".set-reset", box).forEach(a => a.onclick = async ev => {
        ev.preventDefault();
        const x = await api("DELETE", "/api/admin/settings/" + a.dataset.key);
        toast(x.ok ? "Reset to default" : errText(x), x.ok ? "success" : "error"); load();
      });
    };
    $("#save-settings").onclick = async () => {
      const values = {};
      $$("[data-key]", box).forEach(el => {
        const v = el.type === "checkbox" ? el.checked : el.type === "number" ? Number(el.value) : el.value;
        if (v !== current[el.dataset.key]) values[el.dataset.key] = v;
      });
      if (!Object.keys(values).length) return toast("No changes to save");
      if ("REQUIRE_SUMMARY_APPROVAL" in values && values.REQUIRE_SUMMARY_APPROVAL === false &&
          !confirm("Turning this off releases AI-written summaries to patients WITHOUT a doctor reviewing them. Continue?")) return;
      if ("REQUIRE_AI_CONSENT" in values && values.REQUIRE_AI_CONSENT === false &&
          !confirm("Turning this off sends every patient's symptoms to the external AI service without asking them. Continue?")) return;
      const r = await api("PUT", "/api/admin/settings", { body: { values } });
      if (!r.ok) return toast(errText(r), "error");
      toast(`Saved ${r.data.changed.length} change(s)`, "success"); load();
    };
    load();
  },

  "admin-reference": function () {
    const fmt = o => Object.entries(o || {}).map(([k, v]) => `${esc(k)}: ${v}`).join(", ") || "-";
    const summary = async () => {
      const r = await api("GET", "/api/admin/reference/summary");
      if (!r.ok) return;
      const d = r.data;
      $("#ref-summary").innerHTML = `<p><strong>${d.drugs}</strong> drugs <span class="muted">(${fmt(d.drugs_by_source)})</span><br>
        <strong>${d.interaction_rules}</strong> interaction rules<br><strong>${d.icd_codes}</strong> ICD-10 codes <span class="muted">(${fmt(d.icd_by_source)})</span></p>
        <p class="muted">${esc(d.note)}</p>`;
    };
    $("#ref-seed").onclick = async () => { const r = await api("POST", "/api/admin/reference/seed"); toast(r.ok ? "Starter data checked" : errText(r), r.ok ? "success" : "error"); summary(); };
    const search = async () => {
      const q = $("#ref-q").value.trim(); if (q.length < 2) return;
      const r = await api("GET", "/api/reference/drugs?q=" + encodeURIComponent(q));
      $("#ref-results").innerHTML = r.ok && r.data.length ? r.data.map(d => `<div class="item"><strong>${esc(d.generic_name)}</strong>
        ${d.matched_brand ? `<span class="muted"> (${esc(d.matched_brand)})</span>` : ""}
        <div class="meta">${d.classes.map(esc).join(", ")}${d.max_daily_mg ? ` · max ${d.max_daily_mg} mg/day` : ""}${d.combination ? " · combination" : ""}</div>
        <div class="meta">${(d.forms || []).map(f => esc(f.form) + ": " + f.strengths.map(esc).join(" / ")).join(" · ")}</div></div>`).join("") : '<p class="muted">Nothing found.</p>';
    };
    $("#ref-search").onclick = search; $("#ref-q").addEventListener("keydown", e => e.key === "Enter" && search());
    const importer = (formSel, url) => $(formSel).onsubmit = async e => {
      e.preventDefault();
      const r = await upload(url, new FormData(e.target));
      if (!r.ok) return toast(errText(r), "error");
      toast(`Imported: ${r.data.added} added, ${r.data.updated} updated, ${r.data.skipped} skipped`, "success");
      e.target.reset(); summary();
    };
    importer("#imp-drugs", "/api/admin/reference/import-drugs");
    importer("#imp-icd", "/api/admin/reference/import-icd");
    $("#rule-form").onsubmit = async e => {
      e.preventDefault();
      const r = await api("POST", "/api/admin/reference/interactions", { body: Object.fromEntries(new FormData(e.target).entries()) });
      toast(r.ok ? "Rule saved" : errText(r), r.ok ? "success" : "error");
      if (r.ok) { e.target.reset(); summary(); }
    };
    summary();
  },
});
