/* Patient portal (Milestone 5: booking, cancellation and refunds on top of search).
 * Live endpoints: patient/profile, doctors, doctors/filters, doctors/{id}, doctors/{id}/slots.
 * Milestone 5: POST appointments, GET appointments, POST appointments/{id}/cancel, GET patient/refunds.
 */
(() => {
  const { api, toast, esc, $, errorMessage, time12, money, isoDateIn, addDays, prettyDate, withBusy, initials } = MS;
  const page = $("#page").dataset.page;
  const EP = {
    doctors: "doctors",
    appointments: "appointments",
    profile: "patient/profile",
    refunds: "patient/refunds",
    waitlists: "patient/waitlists",
  };

  const pick = (o, ...keys) => { for (const k of keys) if (o && o[k] != null && o[k] !== "") return o[k]; return null; };
  const photoOf = (d) => pick(d, "photo_url", "photoUrl", "photo");
  const avatarHtml = (d, name) => `<div class="avatar" style="position:relative;overflow:hidden;border-radius:50%">${esc(initials(name))}${photoOf(d) ? `<img src="${esc(photoOf(d))}" alt="" loading="lazy" style="position:absolute;inset:0;width:100%;height:100%;object-fit:cover;border-radius:50%" onerror="this.remove()">` : ""}</div>`;
  const listOf = (d) => (Array.isArray(d) ? d : d?.items || d?.doctors || d?.appointments || d?.slots || []);
  const ICON_CAL = '<rect x="3" y="5" width="18" height="16" rx="2.5"/><path d="M3 10h18M8 3v4M16 3v4"/>';
  const ICON_SEARCH = '<circle cx="11" cy="11" r="7"/><path d="M21 21l-4.3-4.3"/>';
  const empty = (icon, title, text, action = "") => `<div class="empty"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">${icon}</svg><h3>${esc(title)}</h3><p>${esc(text)}</p>${action}</div>`;
  const unavailable = (what) => empty(ICON_CAL, `${what} isn't switched on yet`, "This part of MediSlot is still being connected on the server. Nothing is wrong with your account — check back soon.");
  const problem = (r) => (r.data?.notAvailable ? unavailable("This feature") : `<div class="card-body"><div class="alert alert-error" role="alert">${esc(errorMessage(r))}</div></div>`);

  const startOf = (a) => pick(a, "slotStart", "slot_start", "startTime", "start_time", "start");
  const fmtWhen = (iso) => {
    if (!iso) return "Time to be confirmed";
    const d = String(iso);
    return `${prettyDate(d.slice(0, 10), { year: undefined })} · ${time12(d.slice(11, 16))}`;
  };
  const isOpen = (a) => ["CONFIRMED", "BOOKED"].includes(String(a.status || "CONFIRMED"));
  const isUpcoming = (a) => isOpen(a) && (!startOf(a) || new Date(startOf(a)).getTime() >= Date.now());
  const refundLine = (a) => (a.refund ? `<small class="muted">Refund: ${esc(money(a.refund.amount))} (${esc(a.refund.percent)}%)</small>` : "");
  const apptCard = (a, full = false) => {
    const status = String(pick(a, "status") || "CONFIRMED");
    const cls = (status === "CONFIRMED" || status === "BOOKED") ? "badge-blue" : status === "COMPLETED" ? "badge-green" : status === "NO_SHOW" ? "badge-amber" : "badge-grey";
    return `<div class="tl-row" style="grid-template-columns:1fr auto"><div class="tl-body"><strong>${esc(pick(a, "doctorName", "doctor_name") || "Appointment")}</strong><span>${esc(fmtWhen(startOf(a)))}${pick(a, "consultationType", "consultation_type") ? " · " + esc(pick(a, "consultationType", "consultation_type")) : ""}</span></div><span style="display:flex;gap:8px;align-items:center"><span class="badge ${cls}">${esc(status.replace(/_/g, " ").toLowerCase().replace(/^./, (c) => c.toUpperCase()))}</span>${full ? `<button class="btn btn-ghost btn-sm" type="button" data-details="${esc(a.appointment_id)}">View details</button>` : ""}${full && isUpcoming(a) ? `<button class="btn btn-ghost btn-sm" type="button" data-resched="${esc(a.appointment_id)}">Reschedule</button>` : ""}${isUpcoming(a) ? `<button class="btn btn-ghost btn-sm" type="button" data-cancel="${esc(a.appointment_id)}">Cancel</button>` : ""}</span></div>`
      .replace("</span></div><span", "</span>" + refundLine(a) + "</div><span");
  };

  const pages = {};

  pages.overview = async () => {
    const r = await api("GET", EP.appointments);
    if (!r.ok) {
      $("#next-appt").innerHTML = problem(r);
      return;
    }
    const all = listOf(r.data);
    const up = all.filter((a) => isUpcoming(a));
    $("#st-up").textContent = up.length;
    $("#st-past").textContent = all.length - up.length;
    up.sort((a, b) => String(startOf(a)).localeCompare(String(startOf(b))));
    $("#next-appt").innerHTML = up.length ? `<div class="timeline">${apptCard(up[0])}</div>` : empty(ICON_CAL, "No upcoming appointments", "Find a doctor and book your first visit.", '<a class="btn btn-primary btn-sm" href="/patient/doctors">Find a doctor</a>');
  };

    pages.appointments = async () => {
    // History and Refunds have their own pages, so hide those cards here.
    $("#history")?.closest(".card")?.remove();
    $("#refunds")?.closest(".card")?.remove();

    const r = await api("GET", EP.appointments);
    if (!r.ok) { $("#upcoming").innerHTML = problem(r); return; }
    const all = listOf(r.data);
    const up = all.filter((a) => isUpcoming(a)).sort((a, b) => String(startOf(a)).localeCompare(String(startOf(b))));
    $("#upcoming").innerHTML = up.length ? `<div class="timeline">${up.map((a) => apptCard(a, true)).join("")}</div>` : empty(ICON_CAL, "No upcoming appointments", "Book a time with a doctor and it will show up here.", '<a class="btn btn-primary btn-sm" href="/patient/doctors">Find a doctor</a>');
    const render = () => pages.appointments();
    const rs = { appt: null, from: null, slots: [], chosen: null };
    const rsDlg = $("#rs-dlg"), rsTz = "Asia/Kolkata";
    const rsDay = (iso) => prettyDate(iso, { year: undefined });
    async function rsLoad() {
      const body = $("#rs-body");
      body.innerHTML = '<div class="skeleton"></div><div class="skeleton" style="width:60%"></div>';
      rs.chosen = null; $("#rs-confirm").disabled = true; $("#rs-pick").textContent = "";
      const to = addDays(rs.from, 6);
      const r = await api("GET", `${EP.doctors}/${rs.appt.doctor_id}/slots`, undefined, { from: rs.from, to });
      const bar = `<div class="range-bar"><button class="btn btn-ghost btn-sm" type="button" data-range="-7">← Earlier</button><input class="input" id="rs-from" type="date" value="${esc(rs.from)}" min="${esc(isoDateIn(rsTz))}" aria-label="From date"><span class="muted">to ${esc(prettyDate(to, { weekday: undefined, year: undefined }))}</span><button class="btn btn-ghost btn-sm" type="button" data-range="7">Later →</button></div>`;
      if (!r.ok) { body.innerHTML = bar + problem(r); return; }
      rs.slots = (r.data.items || []).filter((s) => s.seats_free > 0 && String(s.slot_id) !== String(rs.appt.slot_id));
      const byDay = {};
      rs.slots.forEach((s, i) => (byDay[s.date || s.slot_start.slice(0, 10)] ||= []).push([s, i]));
      body.innerHTML = bar + (rs.slots.length ? Object.keys(byDay).sort().map((day) => `<div class="slot-day"><div class="slot-day-head"><strong>${esc(rsDay(day))}</strong></div><div class="slot-pick" role="group" aria-label="Slots on ${esc(rsDay(day))}">${byDay[day].map(([s, i]) => `<button type="button" data-s="${i}" aria-pressed="false" title="${esc(s.consultation_type)} · ${esc(s.duration_minutes)} min"><span>${esc(time12(s.slot_start.slice(11, 16)))}</span><small>${esc(s.consultation_type || "Consultation")}</small></button>`).join("")}</div></div>`).join("")
        : empty(ICON_CAL, "No free slots in this range", "Try the next week."));
    }
    const rsShift = (from) => { rs.from = from < isoDateIn(rsTz) ? isoDateIn(rsTz) : from; rsLoad(); };
    rsDlg.onclick = (e) => {
      const r = e.target.closest("button[data-range]");
      if (r) return rsShift(addDays(rs.from, +r.dataset.range));
      const b = e.target.closest("button[data-s]"); if (!b) return;
      rs.chosen = rs.slots[+b.dataset.s];
      rsDlg.querySelectorAll("[data-s]").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
      $("#rs-pick").textContent = `Selected: ${fmtWhen(rs.chosen.slot_start)} · ${rs.chosen.consultation_type || "Consultation"}`;
      $("#rs-confirm").disabled = false;
    };
    rsDlg.onchange = (e) => { if (e.target.id === "rs-from" && e.target.value) rsShift(e.target.value); };
    $("#rs-close").onclick = () => rsDlg.close();
    $("#rs-confirm").onclick = (e) => withBusy(e.currentTarget, async () => {
      if (!rs.chosen) return;
      const r = await api("PATCH", `${EP.appointments}/${encodeURIComponent(rs.appt.appointment_id)}`, { slot_id: rs.chosen.slot_id });
      if (r.ok && r.data?.code === "RESCHEDULE_PENDING") { toast("Reschedule is still processing. Refresh in a moment.", "error"); rsDlg.close(); render(); return; }
      if (!r.ok) { toast(errorMessage(r, "Could not reschedule."), "error"); if (r.status === 409) rsLoad(); return; }
      toast("Appointment rescheduled."); rsDlg.close(); render();
    });
    const dtDlg = $("#dt-dlg");
    const longWhen = (iso) => { if (!iso) return null; const d = String(iso); return `${prettyDate(d.slice(0, 10))} · ${time12(d.slice(11, 16))}`; };
    const minutesBetween = (a, b) => { const m = Math.round((new Date(b) - new Date(a)) / 60000); return Number.isFinite(m) && m > 0 ? m : null; };
    const kv = (title, rows) => { rows = rows.filter(([, v]) => v != null && v !== ""); return rows.length ? `<section class="kv-group"><h3>${esc(title)}</h3><dl class="kv">${rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${v}</dd>`).join("")}</dl></section>` : ""; };
    const showDetails = (a) => {
      const status = String(a.status || "CONFIRMED");
      const cls = isOpen(a) ? "badge-blue" : status === "COMPLETED" ? "badge-green" : status === "NO_SHOW" ? "badge-amber" : "badge-grey";
      const dur = minutesBetween(a.slot_start, a.slot_end);
      const end = a.slot_end ? time12(String(a.slot_end).slice(11, 16)) : null;
      const refund = a.refund ? `${money(a.refund.amount)} (${a.refund.percent}%)` : null;
      $("#dt-sub").innerHTML = `Appointment #${esc(a.appointment_id)} <span class="badge ${cls}" style="margin-left:6px">${esc(status.replace(/_/g, " ").toLowerCase().replace(/^./, (c) => c.toUpperCase()))}</span>`;
      $("#dt-body").innerHTML =
        kv("Visit", [["Date", esc(prettyDate(String(a.slot_start).slice(0, 10)))], ["Time", esc(time12(String(a.slot_start).slice(11, 16))) + (end ? ` – ${esc(end)}` : "") + " IST"], ["Duration", dur ? `${dur} minutes` : null], ["Consultation type", esc(a.consultation_type)]]) +
        kv("Doctor", [["Name", esc(a.doctor_name)]]) +
        kv("Location", [["Hospital", esc(a.hospital_name)], ["Address", esc(a.hospital_address)]]) +
        kv("Payment", [["Consultation fee", esc(money(a.fee))], ["Refund", esc(refund)]]) +
        kv("Booking", [["Booked on", esc(longWhen(a.booked_at))], ["Times rescheduled", esc(a.reschedules_used)], ["Cancelled on", esc(longWhen(a.cancelled_at))], ["Cancellation reason", esc(a.cancel_reason)]]);
      dtDlg.showModal();
    };
    $("#dt-close").onclick = () => dtDlg.close();
    document.body.onclick = async (e) => {
      const db = e.target.closest("button[data-details]");
      if (db) { const a = all.find((x) => String(x.appointment_id) === db.dataset.details); if (a) showDetails(a); return; }
      const rb = e.target.closest("button[data-resched]");
      if (rb) {
        const a = all.find((x) => String(x.appointment_id) === rb.dataset.resched); if (!a) return;
        rs.appt = a; rs.from = isoDateIn(rsTz);
        $("#rs-meta").textContent = `${a.doctor_name || "Doctor"} · currently ${fmtWhen(startOf(a))}`;
        rsDlg.showModal(); rsLoad(); return;
      }
      const b = e.target.closest("button[data-cancel]");
      if (!b || !window.confirm("Cancel this appointment? Your refund depends on how close it is to the start time.")) return;
      await withBusy(b, async () => {
        const c = await api("DELETE", `${EP.appointments}/${encodeURIComponent(b.dataset.cancel)}`);
        if (!c.ok) { toast(errorMessage(c, "Could not cancel."), "error"); return; }
        const rf = c.data.appointment?.refund;
        toast(rf ? `Cancelled. Refund: ${money(rf.amount)} (${rf.percent}%). See Refunds in the sidebar.` : "Cancelled.");
        render();
      });
    };
  };
  /* ---------------------------------------------------------------- doctor search */
  pages.doctors = () => {
    const form = $("#search-form"), out = $("#results"), pager = $("#pager"), dlg = $("#doc-dlg");
    const state = { page: 1, docs: [] };
    const PAGE_SIZE = 9;
    const tz = "Asia/Kolkata";
    const fmtDay = (iso) => prettyDate(iso, { year: undefined });
    const seatLabel = (n) => (Number(n) > 0 ? `${Number(n)} seat${Number(n) === 1 ? "" : "s"} free` : "Join waitlist");
    const isMine = (s) => dlgState.mine.has(String(s.slot_id));
    const chipLabel = (s) => (isMine(s) ? "Full" : seatLabel(s.seats_free));
    const dayLabel = (n) => (Number(n) > 0 ? seatLabel(n) : "All slots full");

    // Offer only specialisations / cities that exist (the API matches specialisation exactly).
    (async () => {
      const r = await api("GET", `${EP.doctors}/filters`);
      if (!r.ok) return;
      const spec = $("#q-spec");
      (r.data.specializations || []).forEach((s) => spec.insertAdjacentHTML("beforeend", `<option>${esc(s)}</option>`));
      $("#city-list").innerHTML = (r.data.cities || []).map((c) => `<option value="${esc(c)}"></option>`).join("");
    })();

    const filters = () => Object.fromEntries([...new FormData(form)].map(([k, v]) => [k, String(v).trim()]).filter(([, v]) => v));

    async function search(page = 1) {
      state.page = page;
      await withBusy($("button[type=submit]", form), async () => {
        out.innerHTML = '<div class="card"><div class="skel-block"><div class="skeleton"></div><div class="skeleton" style="width:70%"></div></div></div>';
        pager.innerHTML = "";
        const r = await api("GET", EP.doctors, undefined, { ...filters(), page, page_size: PAGE_SIZE });
        if (!r.ok) { out.innerHTML = `<div class="card">${problem(r)}</div>`; return; }
        const { items, total, total_pages: pages_, has_next: hasNext } = r.data;
        state.docs = items;
        if (!items.length) {
          out.innerHTML = `<div class="card">${empty(ICON_SEARCH, "No doctors found", "Try a broader name or hospital, or clear some filters.")}</div>`;
          return;
        }
        out.innerHTML = `<div class="pcards">${items.map((d, i) => {
          const name = d.full_name || "Doctor";
          const fee = d.fee_from != null ? `From ${money(d.fee_from)}` : "Fee on request";
          const next = d.next_available ? `Next free: ${esc(fmtWhen(d.next_available))}` : "No open slots right now";
          return `<article class="pcard"><header>${avatarHtml(d, name)}<div><h3>${esc(name)}</h3><span class="muted">${esc(d.specialization || "")}${d.experience_years ? " · " + esc(d.experience_years) + (+d.experience_years === 1 ? " yr" : " yrs") : ""}</span></div></header>
            <div class="meta"><span>${esc(d.hospital_name || "")}</span><span>${esc(d.hospital_city || "")}</span></div>
            <div class="meta"><span>${next}</span></div>
            <footer><strong>${esc(fee)}</strong><button class="btn btn-ghost btn-sm" type="button" data-i="${i}">View profile &amp; slots</button></footer></article>`;
        }).join("")}</div>`;
        const from = (page - 1) * PAGE_SIZE + 1, to = from + items.length - 1;
        pager.innerHTML = `<span class="muted">Showing ${from}–${to} of ${total}</span>
          <span><button class="btn btn-ghost btn-sm" type="button" data-p="${page - 1}" ${page <= 1 ? "disabled" : ""}>Previous</button>
          <span class="muted" style="margin:0 10px">Page ${page} of ${pages_}</span>
          <button class="btn btn-ghost btn-sm" type="button" data-p="${page + 1}" ${hasNext ? "" : "disabled"}>Next</button></span>`;
      });
    }

    form.addEventListener("submit", (e) => { e.preventDefault(); search(1); });
    $("#clear-filters").addEventListener("click", () => { form.reset(); search(1); });
    pager.addEventListener("click", (e) => {
      const b = e.target.closest("button[data-p]");
      if (b && !b.disabled) { search(+b.dataset.p); window.scrollTo({ top: 0, behavior: "smooth" }); }
    });
    search(1);

    /* ------------------------------------------------------- profile + slot dialog */
    const dlgState = { id: null, from: null, slots: [], chosen: null, mine: new Set() };
    const body = $("#dd-body");

    const renderProfile = (p) => {
      let html = "";
      if (p.bio) html += `<p>${esc(p.bio)}</p>`;
      const facts = [
        p.qualifications?.length ? ["Qualifications", p.qualifications.join(", ")] : null,
        p.languages_spoken?.length ? ["Languages", p.languages_spoken.join(", ")] : null,
        p.hospital_address ? ["Address", p.hospital_address] : null,
      ].filter(Boolean);
      if (facts.length) html += `<dl class="kv">${facts.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}</dl>`;
      const types = p.consultation_types || [];
      html += types.length
        ? `<div><strong>Consultation types</strong><ul style="margin:6px 0 0;padding-left:18px">${types.map((t) => `<li>${esc(t.name)} — ${esc(t.duration_minutes)} min, ${money(t.fee)}</li>`).join("")}</ul></div>`
        : `<p class="muted">This doctor hasn't published consultation fees yet.</p>`;
      return html;
    };

    const rangeBar = () => {
      const to = addDays(dlgState.from, 6);
      return `<div class="range-bar"><button class="btn btn-ghost btn-sm" type="button" data-range="-7">← Earlier</button>
        <label class="sr-only" for="slot-from">From date</label>
        <input class="input" id="slot-from" type="date" value="${esc(dlgState.from)}" min="${esc(isoDateIn(tz))}">
        <span class="muted">to ${esc(prettyDate(to, { weekday: undefined, year: undefined }))}</span>
        <button class="btn btn-ghost btn-sm" type="button" data-range="7">Later →</button></div>`;
    };

    const renderSlots = (data) => {
      dlgState.slots = data.items;
      dlgState.chosen = null;
      $("#dd-book").disabled = true;
      $("#dd-pick").textContent = "";
      if (!data.items.length) {
        return empty(ICON_CAL, "No slots in this range", "Try the next week — this doctor has nothing scheduled for these dates.");
      }
      const byDay = {};
      data.items.forEach((s, i) => (byDay[s.date] ||= []).push([s, i]));
      return Object.keys(byDay).sort().map((day) => {
        const d = data.days.find((x) => x.date === day);
        return `<div class="slot-day"><div class="slot-day-head"><strong>${esc(fmtDay(day))}</strong><span class="muted">${esc(d ? dayLabel(d.free_seats) : "")}</span></div>
          <div class="slot-pick" role="group" aria-label="Slots on ${esc(fmtDay(day))}">${byDay[day].map(([s, i]) =>
              `<button type="button" data-s="${i}" aria-pressed="false" class="${Number(s.seats_free) > 0 ? "" : isMine(s) ? "is-mine" : "is-full"}" title="${isMine(s) ? "You booked this slot. " : Number(s.seats_free) > 0 ? "" : "Fully booked - join the waitlist. "}${esc(s.consultation_type)} · ${esc(s.duration_minutes)} min · ${esc(money(s.fee))}">
              <span>${esc(time12(s.slot_start.slice(11, 16)))}</span><small>${esc(s.consultation_type || "Consultation")}</small><small class="${Number(s.seats_free) > 0 || isMine(s) ? "" : "full-tag"}">${esc(chipLabel(s))}</small></button>`).join("")}</div></div>`;
      }).join("");
    };

    async function loadSlots() {
      const target = $("#slots-area");
      target.innerHTML = '<div class="skeleton"></div><div class="skeleton" style="width:60%"></div>';
      const [r, mine] = await Promise.all([
        api("GET", `${EP.doctors}/${dlgState.id}/slots`, undefined, { from: dlgState.from, to: addDays(dlgState.from, 6) }),
        api("GET", EP.appointments),
      ]);
      dlgState.mine = new Set(mine.ok ? listOf(mine.data).filter(isOpen).map((a) => String(a.slot_id)) : []);
      target.innerHTML = r.ok ? renderSlots(r.data) : problem(r);
    }

    out.addEventListener("click", async (e) => {
      const b = e.target.closest("button[data-i]"); if (!b) return;
      const d = state.docs[+b.dataset.i];
      dlgState.id = d.doctor_id;
      dlgState.from = isoDateIn(tz);
      $("#dd-name").textContent = d.full_name || "Doctor";
      $("#dd-meta").textContent = [d.specialization, d.hospital_name, d.hospital_city].filter(Boolean).join(" · ");
      body.innerHTML = '<div class="skeleton"></div><div class="skeleton" style="width:60%"></div>';
      $("#dd-book").disabled = true; $("#dd-pick").textContent = "";
      dlg.showModal();
      const prof = await api("GET", `${EP.doctors}/${d.doctor_id}`);
      body.innerHTML = (prof.ok ? renderProfile(prof.data) : problem(prof)) +
        `<div><strong>Available slots</strong><div id="range-host"></div><div id="slots-area" style="margin-top:10px"></div></div>`;
      $("#range-host").innerHTML = rangeBar();
      loadSlots();
    });

    const shift = (days) => {
      const next = addDays(dlgState.from, days);
      dlgState.from = next < isoDateIn(tz) ? isoDateIn(tz) : next;
      $("#range-host").innerHTML = rangeBar();
      loadSlots();
    };
    body.addEventListener("click", (e) => {
      const r = e.target.closest("button[data-range]");
      if (r) return shift(+r.dataset.range);
      const b = e.target.closest("button[data-s]"); if (!b) return;
      dlgState.chosen = dlgState.slots[+b.dataset.s];
      body.querySelectorAll("[data-s]").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
      const s = dlgState.chosen;
      const full = Number(s.seats_free) <= 0;
      $("#dd-pick").textContent = `Selected: ${fmtWhen(s.slot_start)} · ${s.consultation_type}${full ? " · Full" : ""}`;
      const mine = isMine(s);
      $("#dd-book").disabled = mine;
      $("#dd-book").textContent = mine ? "Booked by you" : full ? "Join waitlist" : "Book this slot";
      $("#dd-book").title = mine ? "You already hold this slot" : full ? "Join the queue for this fully booked slot" : "";
    });
    body.addEventListener("change", (e) => {
      if (e.target.id !== "slot-from" || !e.target.value) return;
      dlgState.from = e.target.value < isoDateIn(tz) ? isoDateIn(tz) : e.target.value;
      $("#range-host").innerHTML = rangeBar();
      loadSlots();
    });
    $("#dd-book").onclick = (e) => withBusy(e.currentTarget, async () => {
      const s = dlgState.chosen; if (!s) return;
      if (Number(s.seats_free) <= 0) {
        const r = await api("POST", `slots/${encodeURIComponent(s.slot_id)}/waitlist`);
        if (r.ok) {
          toast("You joined the waitlist.");
          dlg.close();
        } else {
          toast(errorMessage(r, "Could not join this waitlist."), "error");
        }
        return;
      }
      // One key per click on this slot: retries of the same click replay the same appointment.
      dlgState.keys ||= {}; const key = (dlgState.keys[s.slot_id] ||= (crypto.randomUUID ? crypto.randomUUID() : `k-${Date.now()}-${Math.random().toString(16).slice(2)}`));
      const r = await api("POST", EP.appointments, { slot_id: s.slot_id, idempotency_key: key });
      if (r.ok) { delete dlgState.keys[s.slot_id]; toast(r.data.idempotent_replay ? "Already booked: showing your original appointment." : "Appointment booked."); }
      else {
        if (r.status !== 409 || r.data?.code !== "REQUEST_IN_PROGRESS") delete dlgState.keys[s.slot_id];
        const msg = errorMessage(r, "Could not book this slot.");
        toast(/full|no seats|capacity/i.test(msg) ? "This slot just filled up. Select it again to join the waitlist." : msg, "error");
      }
      loadSlots();
    });
    $("#dd-close").onclick = () => dlg.close();
  };

  /* ---------------------------------------------------------------- patient profile */
  pages.profile = async () => {
    const form = $("#pform"), note = $("#pnote"), err = $("#perr"), submit = $("button[type=submit]", form);
    const f = (n) => $(`[name=${n}]`, form);
    const FIELDS = ["gender", "phone", "city", "address", "emergencyContact"];
    let exists = false;

    function fill(d) {
      f("fullName").value = pick(d, "fullName") || "";
      f("dateOfBirth").value = String(pick(d, "dateOfBirth") || "").slice(0, 10);
      FIELDS.forEach((n) => { f(n).value = pick(d, n) || ""; });
    }
    function mode(profileExists) {
      exists = profileExists;
      submit.firstChild.textContent = exists ? "Save changes" : "Create profile";
      $("#pdelete-card").classList.toggle("hidden", !exists);
      $("#pform-title").textContent = exists ? "Your details" : "Create your profile";
      note.classList.toggle("hidden", exists);
      if (!exists) note.textContent = "You don't have a profile yet. Add your name below to create one.";
    }

    const r = await api("GET", EP.profile);
    if (r.ok) { fill(r.data); mode(true); }
    else if (r.status === 404 && !r.data?.notAvailable) mode(false);
    else { mode(false); note.textContent = errorMessage(r); note.classList.remove("hidden"); }

    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      err.classList.add("hidden");
      const payload = { fullName: f("fullName").value.trim() };
      if (!payload.fullName) { err.textContent = "Please enter your name."; err.classList.remove("hidden"); return; }
      payload.dateOfBirth = f("dateOfBirth").value || null;
      FIELDS.forEach((n) => { payload[n] = f(n).value.trim() || null; });
      await withBusy(submit, async () => {
        const res = await api(exists ? "PUT" : "POST", EP.profile, payload);
        if (res.ok) { toast(exists ? "Profile saved." : "Profile created."); fill(res.data); mode(true); }
        else { err.textContent = errorMessage(res); err.classList.remove("hidden"); }
      });
    });

    $("#pdelete").addEventListener("click", async () => {
      if (!(await MS.confirmDialog("Delete your profile?", "Your saved details will be removed. Your login stays, so you can create a new profile later.", "Delete profile"))) return;
      const res = await api("DELETE", EP.profile);
      if (res.ok) { form.reset(); mode(false); toast("Profile deleted."); }
      else toast(errorMessage(res), "error");
    });
  };

  const paged = (el, rows, row, size = 20) => {
    let n = size;
    const draw = () => {
      el.innerHTML = `<div class="timeline">${rows.slice(0, n).map(row).join("")}</div>` +
        (rows.length > n ? `<div style="padding:12px 24px"><button class="btn btn-ghost btn-sm" type="button" data-more>Show more (${rows.length - n} left)</button></div>` : "");
      const b = el.querySelector("[data-more]");
      if (b) b.addEventListener("click", () => { n += size; draw(); });
    };
    draw();
  };
  const badgeOf = (s) => { s = String(s || ""); const c = s === "COMPLETED" ? "badge-green" : s === "NO_SHOW" ? "badge-amber" : s === "CONFIRMED" ? "badge-blue" : "badge-grey"; return `<span class="badge ${c}">${esc(s.replace(/_/g, " ").toLowerCase().replace(/^./, (x) => x.toUpperCase()))}</span>`; };
  const when = (iso) => { if (!iso) return "Time to be confirmed"; const d = String(iso); return `${prettyDate(d.slice(0, 10))} · ${time12(d.slice(11, 16))}`; };
  const day = (iso) => (iso ? prettyDate(String(iso).slice(0, 10)) : "—");
  const row = (title, sub, right) => `<div class="tl-row" style="grid-template-columns:1fr auto"><div class="tl-body"><strong>${esc(title)}</strong><span>${sub}</span></div><span style="display:flex;gap:10px;align-items:center;text-align:right">${right}</span></div>`;

  pages.history = async () => {
    const el = $("#history");
    const r = await api("GET", EP.appointments);
    if (!r.ok) { el.innerHTML = problem(r); return; }
    const past = listOf(r.data).filter((a) => !isUpcoming(a))
      .sort((a, b) => String(startOf(b)).localeCompare(String(startOf(a))) || (b.appointment_id - a.appointment_id));
    if (!past.length) { el.innerHTML = empty(ICON_CAL, "No past appointments", "Completed, no-show and cancelled visits are listed here."); return; }
    paged(el, past, (a) => row(a.doctor_name || "Appointment",
      `${esc(when(startOf(a)))}${a.consultation_type ? " · " + esc(a.consultation_type) : ""}${a.cancel_reason ? " · " + esc(a.cancel_reason) : ""}${a.refund ? `<br><small class="muted">Refund: ${esc(money(a.refund.amount))} (${esc(a.refund.percent)}%)</small>` : ""}`,
      `<strong>${esc(money(a.fee))}</strong>${badgeOf(a.status)}`));
  };

  pages.refunds = async () => {
    const el = $("#refunds");
    const r = await api("GET", EP.refunds);
    if (!r.ok) { el.innerHTML = problem(r); return; }
    const items = r.data.items || [];
    if (!items.length) { el.innerHTML = empty(ICON_CAL, "No refunds yet", "Refunds for cancelled appointments appear here."); return; }
    const tier = (f) => String(f.tier || "").replace(/_/g, " ").toLowerCase();
    paged(el, items, (f) => row(f.doctor_name || "Appointment",
      `${esc(when(f.slot_start))}${f.consultation_type ? " · " + esc(f.consultation_type) : ""} · ${esc(tier(f))} (${esc(f.percent)}%)<br><small class="muted">Refunded ${esc(day(f.created_at))}${f.reason ? " · " + esc(f.reason) : ""}</small>`,
      `<strong>${esc(money(f.amount))}</strong>`));
    el.insertAdjacentHTML("beforeend", `<p class="muted" style="margin:10px 24px">Total refunded: ${esc(money(r.data.total_refunded))}</p>`);
  };

  pages.waitlists = async () => {
    const el = $("#wl-list");
    const render = async () => {
      const r = await api("GET", EP.waitlists);
      if (!r.ok) { el.innerHTML = problem(r); return; }
      const items = r.data.items || [];
      if (!items.length) {
        el.innerHTML = empty(ICON_CAL, "No active waitlists", "Find a full slot to join its waitlist.", '<a class="btn btn-primary btn-sm" href="/patient/doctors">Find a doctor</a>');
        return;
      }
      el.innerHTML = `<div class="timeline">${items.map((item) => {
        const offer = item.offer;
        const status = String(item.status || "WAITING").replace(/_/g, " ");
        const right = offer
          ? `<button class="btn btn-teal btn-sm" type="button" data-wl-accept="${esc(offer.offer_id)}">Accept seat</button>`
          : item.status === "WAITING"
            ? `<button class="btn btn-ghost btn-sm" type="button" data-wl-leave="${esc(item.slot_id)}">Leave</button>`
            : "";
        return row(
          item.doctor_name || "Waitlisted appointment",
          `${esc(when(item.slot_start))}${item.consultation_type ? " · " + esc(item.consultation_type) : ""}<br><small class="muted">${item.position ? "Position " + item.position : esc(status)}</small>${offer ? "<br><small class=\"muted\">You have an exclusive hold. Accept before it expires.</small>" : ""}`,
          right
        );
      }).join("")}</div>`;
    };

    await render();
    el.addEventListener("click", async (e) => {
      const accept = e.target.closest("button[data-wl-accept]");
      if (accept) {
        const r = await api("POST", `waitlist-offers/${encodeURIComponent(accept.dataset.wlAccept)}/accept`);
        if (r.ok) { toast("Seat accepted and appointment booked."); await render(); }
        else toast(errorMessage(r, "Could not accept this offer."), "error");
      }
      const leave = e.target.closest("button[data-wl-leave]");
      if (leave) {
        const r = await api("DELETE", `slots/${encodeURIComponent(leave.dataset.wlLeave)}/waitlist`);
        if (r.ok) { toast("Left waitlist."); await render(); }
        else toast(errorMessage(r, "Could not leave this waitlist."), "error");
      }
    });
  };

  (pages[page] || (() => {}))();
})();