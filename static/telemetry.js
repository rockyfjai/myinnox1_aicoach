/* Telemetry Tab, Dual-Track Sequence Alignment & Live ADB Status Pill */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const t = (k, v) => (window.I18N ? window.I18N.t(k, v) : k);
  const MODE_LABELS = { 0: "Standard", 1: "Eccentric", 2: "Chains", 3: "Speed" };

  let sessions = [];
  let selectedSessionId = null;
  let expandedSetId = null;
  const setDetailCache = new Map();
  const trimDrafts = new Map(); // set_id -> [start_s, end_s]
  const matchCache = new Map(); // session_id -> { sets, available_actions, confidence }
  let libraryActions = [];
  let lastStatus = null;
  let pollTimer = null;
  let tickTimer = null;

  function authHeaders() {
    try {
      const tok = localStorage.getItem("innodigym_token");
      return tok ? { Authorization: `Bearer ${tok}` } : {};
    } catch (_) {
      return {};
    }
  }

  function shiftIsoDate(dateStr, deltaDays) {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(dateStr || ""));
    if (!m) return dateStr;
    const d = new Date(Date.UTC(+m[1], +m[2] - 1, +m[3] + deltaDays));
    return d.toISOString().slice(0, 10);
  }

  async function fetchCloudWorkoutsForDate(dateStr) {
    if (typeof window.api !== "function") return null;
    const startTime = `${shiftIsoDate(dateStr, -1)} 00:00:00`;
    const endTime = `${shiftIsoDate(dateStr, 1)} 23:59:59`;
    const listRes = await window.api(
      `/sport/record/list?startTime=${encodeURIComponent(startTime)}&endTime=${encodeURIComponent(endTime)}&page=1&size=50`
    );
    const rawData = listRes && listRes.data;
    const rows = Array.isArray(rawData)
      ? rawData
      : (rawData && (rawData.records || rawData.list || rawData.rows)) || [];
    const workouts = [];
    for (const r of rows) {
      const rid = r && (r.sportRecordId ?? r.recordId);
      if (!rid) continue;
      const detRes = await window.api(`/sport/record/detail?recordId=${encodeURIComponent(rid)}`);
      if (detRes && detRes.data && typeof detRes.data === "object") {
        workouts.push(detRes.data);
      }
    }
    return workouts;
  }

  function fmtDur(sec) {
    if (sec == null || !Number.isFinite(Number(sec))) return "--";
    const s = Math.max(0, Math.round(Number(sec)));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    if (h > 0) return `${h}h ${String(m).padStart(2, "0")}m`;
    return `${String(m).padStart(2, "0")}m ${String(r).padStart(2, "0")}s`;
  }

  function fmtMmSs(sec) {
    const s = Math.max(0, Math.floor(sec));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return `${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
  }

  function esc(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function updateHeaderPill() {
    const pill = $("adb-status-pill");
    const txt = $("adb-pill-text");
    const restEl = $("adb-pill-rest");
    if (!pill || !txt || !restEl) return;

    if (!lastStatus) {
      pill.classList.remove("is-live");
      pill.classList.add("is-waiting");
      txt.textContent = t("ADB: Standby");
      restEl.hidden = true;
      return;
    }

    const isLive = lastStatus.status === "attached";
    pill.classList.toggle("is-live", isLive);
    pill.classList.toggle("is-waiting", !isLive);
    txt.textContent = t(isLive ? "ADB: Live" : "ADB: Standby");
    pill.title = t("ADB {ip} · Today: {n} sets", { ip: lastStatus.device_ip || "", n: lastStatus.today_sets || 0 });

    if (isLive && lastStatus.last_set_end_time) {
      const endMs = Date.parse(lastStatus.last_set_end_time);
      if (Number.isFinite(endMs)) {
        const elapsedSec = (Date.now() - endMs) / 1000;
        if (elapsedSec >= 0 && elapsedSec <= 900) {
          restEl.textContent = `${t("Rest")} ${fmtMmSs(elapsedSec)}`;
          restEl.hidden = false;
          return;
        }
      }
    }
    restEl.hidden = true;
  }

  async function pollStatus() {
    try {
      const res = await fetch("/api/telemetry/status", { cache: "no-store" });
      if (!res.ok) return;
      lastStatus = await res.json();
      updateHeaderPill();
    } catch (e) {
      lastStatus = null;
      updateHeaderPill();
    }
  }

  function startHeaderPolling() {
    if (pollTimer) return;
    pollStatus();
    pollTimer = setInterval(pollStatus, 5000);
    tickTimer = setInterval(updateHeaderPill, 1000);
  }

  async function ensureLibraryActions() {
    if (libraryActions.length) return libraryActions;
    try {
      if (typeof window.getActionLibrary === "function") {
        const lib = await window.getActionLibrary();
        if (Array.isArray(lib)) {
          libraryActions = lib.map((a) => ({ actionId: a.id, action_name: a.name })).filter((a) => a.action_name);
        }
      }
    } catch (_) { /* optional when logged out */ }
    return libraryActions;
  }

  async function matchSession(sess, force) {
    if (!sess) return;
    if (!force && (sess.approved || matchCache.has(sess.session_id))) return;
    const mb = $("tel-match-btn");
    if (force && mb) { mb.disabled = true; mb.textContent = t("Matching…"); }
    try {
      let historyWorkouts = null;
      try {
        historyWorkouts = await fetchCloudWorkoutsForDate(sess.date);
      } catch (cloudErr) {
        if (force && typeof window.toast === "function") {
          window.toast(t("Auto-Match cloud fetch failed: {msg}", { msg: cloudErr.message }), true);
        }
        return;
      }
      const res = await fetch(`/api/telemetry/sessions/${encodeURIComponent(sess.session_id)}/match`, {
        method: "POST",
        headers: { "Content-Type": "application/json", ...authHeaders() },
        body: JSON.stringify(Array.isArray(historyWorkouts) ? { history_workouts: historyWorkouts } : {}),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      matchCache.set(sess.session_id, data);
      if (Array.isArray(data.sets)) {
        const byId = new Map(data.sets.map((s) => [s.set_id, s]));
        sess.sets = sess.sets.map((s) => {
          const m = byId.get(s.set_id);
          return m ? { ...s, ...m } : s;
        });
      }
      if (force && typeof window.toast === "function") {
        if (data.cloud_error) {
          window.toast(t("Auto-Match failed: {msg}", { msg: data.cloud_error }), true);
        } else if (!data.cloud_set_count) {
          window.toast(t("No cloud history found for {date} (±1d)", { date: sess.date }), true);
        } else {
          window.toast(t("Matched {matched}/{total} sets", { matched: data.matched_count || 0, total: sess.sets.length }));
        }
      }
    } catch (e) {
      if (force && typeof window.toast === "function") {
        window.toast(t("Auto-Match error: {msg}", { msg: e.message }), true);
      }
    } finally {
      if (force && mb) { mb.disabled = false; mb.textContent = t("Auto-Match History"); }
    }
  }

  async function loadSessions() {
    const container = $("tab-telemetry");
    if (!container) return;
    try {
      const [res] = await Promise.all([
        fetch("/api/telemetry/sessions", { cache: "no-store" }),
        ensureLibraryActions(),
      ]);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      sessions = await res.json();
      if (!Array.isArray(sessions)) sessions = [];
      if (!sessions.some((s) => s.session_id === selectedSessionId)) {
        selectedSessionId = sessions.length ? sessions[0].session_id : null;
      }
      const cur = sessions.find((s) => s.session_id === selectedSessionId);
      if (cur && !cur.approved) await matchSession(cur, false);
      render();
    } catch (e) {
      container.innerHTML = `<div class="tel-root"><div class="tel-empty">${esc(t("Telemetry service unavailable ({msg}).", { msg: e.message }))}</div></div>`;
    }
  }

  async function approveCurrentSession(sess) {
    if (!sess) return;
    const btn = $("tel-approve-btn");
    if (btn) { btn.disabled = true; btn.textContent = t("Approving…"); }
    try {
      const res = await fetch(`/api/telemetry/sessions/${encodeURIComponent(sess.session_id)}/approve`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          session_id: sess.session_id,
          date: sess.date,
          start_time: sess.start_time,
          end_time: sess.end_time,
          total_session_sec: sess.total_session_sec,
          total_tut_sec: sess.total_tut_sec,
          avg_rest_sec: sess.avg_rest_sec,
          sets: sess.sets,
        }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      sess.approved = true;
      sess.sets.forEach((s) => { s.confidence = "high"; });
      if (window.AICoachUI && typeof window.AICoachUI.refreshTelemetry === "function") {
        window.AICoachUI.refreshTelemetry();
      }
      render();
    } catch (e) {
      alert(t("Could not approve session: {msg}", { msg: e.message }));
      if (btn) { btn.disabled = false; btn.textContent = t("Approve for AI Coach"); }
    }
  }

  function getTrimBounds(setId, detail, s) {
    const samples = detail && Array.isArray(detail.samples) ? detail.samples : [];
    const maxT = samples.length ? Math.max(0.1, Number(samples[samples.length - 1][0]) || 0.1) : 1.0;
    if (trimDrafts.has(setId)) {
      const d = trimDrafts.get(setId);
      return [Math.max(0, Math.min(maxT, Number(d[0]) || 0)), Math.max(0.1, Math.min(maxT, Number(d[1]) || maxT)), maxT];
    }
    const mr = (detail && Array.isArray(detail.manual_range) && detail.manual_range.length >= 2)
      ? detail.manual_range
      : (s && Array.isArray(s.manual_range) && s.manual_range.length >= 2 ? s.manual_range : null);
    const ar = detail && Array.isArray(detail.auto_range) && detail.auto_range.length >= 2 ? detail.auto_range : null;
    const src = mr || ar || [0, maxT];
    const start = Math.max(0, Math.min(maxT, Number(src[0]) || 0));
    const end = Math.max(start + 0.1, Math.min(maxT, Number(src[1]) || maxT));
    return [Number(start.toFixed(1)), Number(end.toFixed(1)), maxT];
  }

  async function applySetTrim(setId, manualRange) {
    const applyBtn = document.querySelector(`[data-trim-apply="${CSS.escape(setId)}"]`);
    const resetBtn = document.querySelector(`[data-trim-reset="${CSS.escape(setId)}"]`);
    if (applyBtn) { applyBtn.disabled = true; applyBtn.textContent = t("Applying…"); }
    if (resetBtn) resetBtn.disabled = true;
    try {
      const res = await fetch(`/api/telemetry/sets/${encodeURIComponent(setId)}/trim`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(manualRange ? { manual_range: manualRange } : { reset: true, manual_range: null }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
      setDetailCache.set(setId, data);
      trimDrafts.delete(setId);
      const syncFields = [
        "manual_range", "auto_range", "raw_duration_s", "reps", "filtered_artifact_reps",
        "tut_sec", "max_rom_l", "max_rom_r", "is_unilateral", "active_side",
        "pause_count", "max_pause_sec", "total_pause_sec", "rom_dropoff_pct",
        "avg_vel", "peak_vel", "velocity_loss_pct", "best_rep_mcv", "min_rep_mcv",
        "last_rep_mcv", "best_mcv_mm_s", "last_mcv_mm_s", "avg_concentric_sec", "avg_eccentric_sec",
      ];
      sessions.forEach((sess) => {
        (sess.sets || []).forEach((item) => {
          if (item && item.set_id === setId) {
            syncFields.forEach((k) => {
              if (data[k] !== undefined) item[k] = data[k];
            });
          }
        });
      });
      render();
    } catch (e) {
      alert(t("Could not apply trim: {msg}", { msg: e.message }));
      if (applyBtn) { applyBtn.disabled = false; applyBtn.textContent = t("Apply Trim"); }
      if (resetBtn) resetBtn.disabled = false;
    }
  }

  async function saveSetReps(setId, manualReps) {
    const saveBtn = document.querySelector(`[data-reps-save="${CSS.escape(setId)}"]`);
    const syncBtn = document.querySelector(`[data-sync-reps="${CSS.escape(setId)}"]`);
    if (saveBtn) saveBtn.disabled = true;
    if (syncBtn) syncBtn.disabled = true;
    try {
      const res = await fetch(`/api/telemetry/sets/${encodeURIComponent(setId)}/reps`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(manualReps == null ? { reset: true, manual_reps: null } : { manual_reps: Number(manualReps) }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
      if (setDetailCache.has(setId)) {
        const cached = setDetailCache.get(setId) || {};
        setDetailCache.set(setId, { ...cached, reps: data.reps, manual_reps: data.manual_reps, auto_reps: data.auto_reps });
      }
      sessions.forEach((sess) => {
        (sess.sets || []).forEach((item) => {
          if (item && item.set_id === setId) {
            item.reps = data.reps;
            item.manual_reps = data.manual_reps;
            if (data.auto_reps !== undefined) item.auto_reps = data.auto_reps;
          }
        });
        const mc = matchCache.get(sess.session_id);
        if (mc && Array.isArray(mc.sets)) {
          mc.sets.forEach((item) => {
            if (item && item.set_id === setId) {
              item.reps = data.reps;
              item.manual_reps = data.manual_reps;
            }
          });
        }
      });
      render();
      if (typeof window.toast === "function") {
        window.toast(data.manual_reps != null
          ? t("Saved reps: {n}", { n: data.reps })
          : t("Restored auto reps: {n}", { n: data.reps }));
      }
    } catch (e) {
      alert(t("Could not save reps: {msg}", { msg: e.message }));
      if (saveBtn) saveBtn.disabled = false;
      if (syncBtn) syncBtn.disabled = false;
    }
  }

  function drawWaveformChart(canvas, detail, trimRange) {
    if (!canvas || !detail || !Array.isArray(detail.samples) || !detail.samples.length) return;
    const dpr = window.devicePixelRatio || 1;
    const rect = canvas.getBoundingClientRect();
    const w = Math.max(300, Math.floor(rect.width));
    const h = Math.max(180, Math.floor(rect.height));
    canvas.width = w * dpr;
    canvas.height = h * dpr;
    const ctx = canvas.getContext("2d");
    ctx.scale(dpr, dpr);

    const pad = { top: 14, right: 52, bottom: 26, left: 48 };
    const pw = w - pad.left - pad.right;
    const ph = h - pad.top - pad.bottom;

    ctx.fillStyle = "#0B111A";
    ctx.fillRect(0, 0, w, h);

    const samples = detail.samples;
    const maxT = Math.max(0.1, samples[samples.length - 1][0]);
    const posVals = samples.map((s) => Math.max(s[1], s[2]));
    const velVals = samples.map((s) => Math.max(Math.abs(s[3]), Math.abs(s[4])));
    const maxPos = Math.max(100, Math.ceil(Math.max(...posVals) / 100) * 100);
    const maxVel = Math.max(100, Math.ceil(Math.max(...velVals) / 100) * 100);

    ctx.strokeStyle = "#1E2D3D";
    ctx.lineWidth = 1;
    ctx.font = "11px system-ui, sans-serif";
    for (let i = 0; i <= 4; i++) {
      const y = pad.top + (ph * i) / 4;
      ctx.beginPath();
      ctx.moveTo(pad.left, y);
      ctx.lineTo(pad.left + pw, y);
      ctx.stroke();

      ctx.fillStyle = "#8B9BB4";
      ctx.textAlign = "right";
      ctx.fillText(`${Math.round(maxPos * (1 - i / 4))}`, pad.left - 6, y + 4);

      ctx.fillStyle = "#38BDF8";
      ctx.textAlign = "left";
      ctx.fillText(`${Math.round(maxVel * (1 - i / 4))}`, pad.left + pw + 6, y + 4);
    }

    ctx.fillStyle = "#8B9BB4";
    ctx.textAlign = "center";
    for (let i = 0; i <= 4; i++) {
      const x = pad.left + (pw * i) / 4;
      ctx.fillText(`${((maxT * i) / 4).toFixed(1)}s`, x, h - 7);
    }

    const xFor = (t) => pad.left + (t / maxT) * pw;
    const yPosFor = (p) => pad.top + ph - (p / maxPos) * ph;
    const yVelFor = (v) => pad.top + ph - (v / maxVel) * ph;

    const grad = ctx.createLinearGradient(0, pad.top, 0, pad.top + ph);
    grad.addColorStop(0, "rgba(29, 233, 182, 0.28)");
    grad.addColorStop(1, "rgba(29, 233, 182, 0.0)");

    ctx.beginPath();
    samples.forEach((s, idx) => {
      const x = xFor(s[0]);
      const y = yPosFor(Math.max(s[1], s[2]));
      if (idx === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.strokeStyle = "#1DE9B6";
    ctx.lineWidth = 2;
    ctx.stroke();

    ctx.lineTo(xFor(samples[samples.length - 1][0]), pad.top + ph);
    ctx.lineTo(xFor(samples[0][0]), pad.top + ph);
    ctx.closePath();
    ctx.fillStyle = grad;
    ctx.fill();

    ctx.save();
    ctx.setLineDash([4, 4]);
    ctx.beginPath();
    samples.forEach((s, idx) => {
      const x = xFor(s[0]);
      const y = yVelFor(Math.max(Math.abs(s[3]), Math.abs(s[4])));
      if (idx === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.strokeStyle = "#38BDF8";
    ctx.lineWidth = 1.5;
    ctx.stroke();
    ctx.restore();

    if (Array.isArray(trimRange) && trimRange.length >= 2) {
      const rStart = Math.max(0, Math.min(maxT, Number(trimRange[0]) || 0));
      const rEnd = Math.max(rStart, Math.min(maxT, Number(trimRange[1]) || maxT));
      const x1 = xFor(rStart);
      const x2 = xFor(rEnd);

      ctx.save();
      ctx.fillStyle = "rgba(239, 68, 68, 0.22)";
      if (x1 > pad.left) ctx.fillRect(pad.left, pad.top, x1 - pad.left, ph);
      if (x2 < pad.left + pw) ctx.fillRect(x2, pad.top, pad.left + pw - x2, ph);

      ctx.fillStyle = "rgba(29, 233, 182, 0.05)";
      if (x2 > x1) ctx.fillRect(x1, pad.top, x2 - x1, ph);

      ctx.strokeStyle = "#F59E0B";
      ctx.lineWidth = 1.5;
      ctx.setLineDash([4, 3]);
      [x1, x2].forEach((bx) => {
        ctx.beginPath();
        ctx.moveTo(bx, pad.top);
        ctx.lineTo(bx, pad.top + ph);
        ctx.stroke();
      });

      ctx.setLineDash([]);
      ctx.fillStyle = "#FBBF24";
      ctx.font = "bold 10px system-ui, sans-serif";
      ctx.textAlign = "left";
      ctx.fillText(`${rStart.toFixed(1)}s`, Math.min(x1 + 3, pad.left + pw - 36), pad.top + 11);
      ctx.textAlign = "right";
      ctx.fillText(`${rEnd.toFixed(1)}s`, Math.max(x2 - 3, pad.left + 36), pad.top + 11);
      ctx.restore();
    }
  }

  async function toggleExpand(setId) {
    if (expandedSetId === setId) {
      expandedSetId = null;
      render();
      return;
    }
    expandedSetId = setId;
    if (!setDetailCache.has(setId)) {
      try {
        const res = await fetch(`/api/telemetry/sets/${encodeURIComponent(setId)}`, { cache: "no-store" });
        if (res.ok) setDetailCache.set(setId, await res.json());
      } catch (e) { /* ignore */ }
    }
    render();
  }

  async function deleteSet(setId) {
    if (!confirm(t("Delete telemetry set {id}? This removes the CSV & JSON files permanently.", { id: setId }))) return;
    try {
      const res = await fetch(`/api/telemetry/sets/${encodeURIComponent(setId)}`, { method: "DELETE" });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      setDetailCache.delete(setId);
      if (expandedSetId === setId) expandedSetId = null;
      await loadSessions();
      await pollStatus();
    } catch (e) {
      alert(t("Could not delete set: {msg}", { msg: e.message }));
    }
  }

  function actionOptionsFor(sess, currentName, currentId) {
    const m = matchCache.get(sess.session_id);
    const pool = new Map();
    const add = (a) => {
      if (!a || !a.action_name) return;
      const key = String(a.actionId != null ? a.actionId : a.action_name);
      if (!pool.has(key)) pool.set(key, a);
    };
    if (m && Array.isArray(m.available_actions)) m.available_actions.forEach(add);
    sess.sets.forEach((s) => { if (s.action_name) add({ actionId: s.actionId, action_name: s.action_name, weight_kg: s.weight_kg, mode: s.mode }); });
    libraryActions.forEach(add);
    if (currentName) add({ actionId: currentId, action_name: currentName });

    const list = [...pool.values()];
    return `<option value="">${esc(t("-- Select Exercise --"))}</option>` + list.map((a) => {
      const sel = (currentId != null && a.actionId != null && String(a.actionId) === String(currentId)) || (currentName && a.action_name === currentName);
      return `<option value="${esc(a.action_name)}" data-aid="${esc(a.actionId != null ? a.actionId : "")}" ${sel ? "selected" : ""}>${esc(a.action_name)}</option>`;
    }).join("");
  }

  function render() {
    const container = $("tab-telemetry");
    if (!container) return;

    if (!sessions.length) {
      container.innerHTML = `
        <div class="tel-root">
          <div class="tel-toolbar">
            <div class="tel-select-wrap">
              <span class="tel-select-label">${esc(t("Session"))}</span>
              <select class="tel-select" disabled><option>${esc(t("No telemetry sessions recorded yet"))}</option></select>
            </div>
            <div class="tel-actions">
              <button type="button" class="tel-ghost-btn" id="tel-refresh-btn">${esc(t("Refresh"))}</button>
            </div>
          </div>
          <div class="tel-empty">
            ${esc(t("No workout telemetry sets found yet. When the Innodigym X1 Pro is active on wireless ADB, sets will appear here automatically."))}
          </div>
        </div>`;
      const rb = $("tel-refresh-btn");
      if (rb) rb.addEventListener("click", loadSessions);
      return;
    }

    const sess = sessions.find((s) => s.session_id === selectedSessionId) || sessions[0];
    selectedSessionId = sess.session_id;

    const optionsHtml = sessions.map((s) => {
      const endShort = Number(s.end_day_offset || 0) > 0 ? `${s.end_time.slice(0, 5)} (+${s.end_day_offset})` : s.end_time.slice(0, 5);
      const label = `${s.date}  ${s.start_time.slice(0, 5)} – ${endShort} (${s.set_count} Sets)${s.approved ? " ✓" : ""}`;
      return `<option value="${esc(s.session_id)}" ${s.session_id === sess.session_id ? "selected" : ""}>${esc(label)}</option>`;
    }).join("");

    const setsHtml = sess.sets.map((s, idx) => {
      const parts = [];
      if (idx > 0 && s.rest_since_prev_sec != null) {
        const r = Number(s.rest_since_prev_sec);
        const cls = r < 60 ? "is-short" : (r > 180 ? "is-long" : "");
        const tag = r < 60 ? ` · ${t("Short / Dense")}` : (r > 180 ? ` · ${t("Long Rest")}` : "");
        parts.push(`<div class="tel-rest-divider"><span class="tel-rest-pill ${cls}">⏱ ${esc(t("Rest"))} ${esc(fmtDur(r))}${esc(tag)}</span></div>`);
      }

      const maxL = Number(s.max_rom_l || 0);
      const maxR = Number(s.max_rom_r || 0);
      const isUni = Boolean(s.is_unilateral || (maxL >= 80 && maxR < 35) || (maxR >= 80 && maxL < 35));
      const activeSide = s.active_side || (maxL >= maxR ? "L" : "R");
      const activeRom = activeSide === "L" ? maxL : maxR;
      const maxSide = Math.max(maxL, maxR);
      const imbalance = !isUni && maxSide > 0 && (Math.abs(maxL - maxR) / maxSide) > 0.10;
      const dropPct = Number(s.rom_dropoff_pct || 0);
      const dropCls = dropPct < -5 ? "is-warn" : "is-ok";
      const isExpanded = expandedSetId === s.set_id;
      const detail = isExpanded ? setDetailCache.get(s.set_id) : null;

      const isIgnored = Boolean(s.ignored || s.confidence === "noise");
      const isMismatch = !isIgnored && (s.confidence === "mismatch" || s.confidence === "uncertain");
      const conf = isIgnored ? "noise" : (isMismatch ? "mismatch" : (s.confidence === "high" || sess.approved ? "high" : "review"));
      const confLabel = t(
        isIgnored ? "Noise / Ignored"
          : (isMismatch ? "Mismatch / Uncertain"
            : (conf === "high" ? "Matched" : (s.confidence === "unmatched" ? "Unmatched" : "Review")))
      );
      const startDisp = s.start_time_display || (Number(s.day_offset || 0) > 0 ? `${s.start_time} (+${s.day_offset})` : s.start_time);
      const endDisp = s.end_time_display || (Number(s.end_day_offset || 0) > 0 ? `${s.end_time} (+${s.end_day_offset})` : s.end_time);
      const curWeight = Number(s.weight_kg || 0);
      const pauseCount = Number(s.pause_count || 0);
      const maxPause = Number(s.max_pause_sec || 0);
      const bestMcv = Number(s.best_rep_mcv || s.best_mcv_mm_s || 0);
      const minMcv = Number(s.min_rep_mcv || 0);
      const vlPct = s.velocity_loss_pct != null ? Number(s.velocity_loss_pct) : null;
      const mcvLabel = bestMcv > 0 && minMcv > 0 ? `${bestMcv} / ${minMcv} mm/s` : "--";
      const vlLabel = vlPct != null && Number.isFinite(vlPct) ? `${vlPct.toFixed(1)}%` : "--";
      const vlCls = vlPct != null && vlPct > 35 ? "is-warn" : "";

      parts.push(`
        <div class="tel-set-card ${isIgnored ? "is-ignored" : ""}" data-set-id="${esc(s.set_id)}">
          <div class="tel-set-head">
            <div class="tel-set-head-left">
              <span class="tel-set-badge">${esc(t("Set #{n}", { n: idx + 1 }))}</span>
              <span class="tel-set-time">${esc(startDisp)} → ${esc(endDisp)}</span>
              <span class="tel-tut-badge">${esc(Math.round(Number(s.tut_sec || 0)))}s TUT</span>
              ${isUni ? `<span class="tel-uni-badge">${esc(t("Unilateral ({side})", { side: activeSide }))}</span>` : ""}
              ${s.is_drop_set ? `<span class="tel-pause-badge" title="${esc(s.drop_detail || "")}">${esc(t("Drop Set"))}${s.drop_detail ? ` (${esc(s.drop_detail)})` : ""}</span>` : ""}
              ${pauseCount > 0 ? `<span class="tel-pause-badge">⏸ ${esc(t("{n} Pause(s) (max {s}s)", { n: pauseCount, s: maxPause.toFixed(1) }))}</span>` : ""}
              ${Number(s.filtered_artifact_reps || 0) > 0 ? `<span class="tel-pause-badge">🛡 ${esc(t("Filtered {n} artifact peak(s)", { n: Number(s.filtered_artifact_reps) }))}</span>` : ""}
              ${Array.isArray(s.manual_range) && s.manual_range.length >= 2 ? `<span class="tel-trim-badge">✂ ${esc(t("Manual Trim"))} (${Number(s.manual_range[0]).toFixed(1)}–${Number(s.manual_range[1]).toFixed(1)}s)</span>` : ""}
              ${s.manual_reps != null ? `<span class="tel-trim-badge">✎ ${esc(t("Manual Reps"))} (${Number(s.manual_reps)})</span>` : ""}
              <span class="tel-conf-badge is-${conf}" ${s.mismatch_reason ? `title="${esc(s.mismatch_reason)}"` : ""}>${esc(confLabel)}</span>
            </div>
            <div class="tel-set-head-right">
              ${(() => {
                const officialReps = s.cloud_reps != null && Number(s.cloud_reps) > 0 ? Number(s.cloud_reps) : null;
                const telReps = s.telemetry_reps != null ? Number(s.telemetry_reps) : Number(s.reps || 0);
                const hasRepDiff = officialReps != null && (telReps !== officialReps || Number(s.reps || 0) !== officialReps) && Number(s.manual_reps) !== officialReps;
                return `
                  ${hasRepDiff ? `<span class="tel-reps-diff-hint" title="${esc(t("Telemetry: {t} vs Official: {o}", { t: telReps, o: officialReps }))}">⚠ ${telReps}≠${officialReps}</span><button type="button" class="tel-sync-reps-btn" data-sync-reps="${esc(s.set_id)}" data-official-reps="${officialReps}">${esc(t("Sync Official Reps ({n})", { n: officialReps }))}</button>` : ""}
                  <span class="tel-reps-editor">
                    <input type="number" min="0" max="200" step="1" class="tel-reps-input" data-reps-input="${esc(s.set_id)}" value="${Number(s.reps || 0)}" aria-label="${esc(t("Reps"))}">
                    <span class="tel-reps-unit">${esc(t("reps"))}</span>
                    <button type="button" class="tel-ghost-btn tel-reps-save-btn" data-reps-save="${esc(s.set_id)}">${esc(t("Save Reps"))}</button>
                    ${s.manual_reps != null ? `<button type="button" class="tel-ghost-btn tel-reps-reset-btn" data-reps-reset="${esc(s.set_id)}" title="${esc(t("Reset Auto"))}">↺</button>` : ""}
                  </span>`;
              })()}
              <button type="button" class="tel-del-btn" data-del-id="${esc(s.set_id)}" title="${esc(t("Delete set"))}" aria-label="${esc(t("Delete set"))}">
                <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/></svg>
              </button>
            </div>
          </div>
          <div class="tel-map-bar">
            <select class="tel-map-select" data-map-idx="${idx}" aria-label="${esc(t("Exercise name"))}">${actionOptionsFor(sess, s.action_name, s.actionId)}</select>
            <label class="tel-weight-wrap" title="${esc(t("Weight (kg)"))}">
              <input type="number" step="0.5" min="0" class="tel-map-weight" data-map-idx="${idx}" value="${curWeight}" aria-label="${esc(t("Weight (kg)"))}">
              <span>kg</span>
            </label>
          </div>
          <div class="tel-metrics-grid">
            <div class="tel-metric">
              <div class="tel-metric-label">${esc(isUni ? t("Max ROM ({side})", { side: activeSide }) : t("Max ROM (L / R)"))}</div>
              <div class="tel-metric-val">${isUni ? `${activeRom} mm` : `${maxL} / ${maxR} mm`} ${imbalance ? `<span class="tel-imbalance-tag">${esc(t("Imbalance"))}</span>` : ""}</div>
            </div>
            <div class="tel-metric">
              <div class="tel-metric-label">${esc(t("ROM Drop-off"))}</div>
              <div class="tel-metric-val ${dropCls}">${dropPct >= 0 ? "+" : ""}${dropPct.toFixed(1)}%</div>
            </div>
            <div class="tel-metric">
              <div class="tel-metric-label">${esc(t("Avg Concentric Vel"))}</div>
              <div class="tel-metric-val is-vel">${Number(s.avg_vel || 0).toFixed(0)} mm/s</div>
            </div>
            <div class="tel-metric">
              <div class="tel-metric-label">${esc(t("Peak Velocity"))}</div>
              <div class="tel-metric-val is-vel">${Number(s.peak_vel || 0).toFixed(0)} mm/s</div>
            </div>
            <div class="tel-metric">
              <div class="tel-metric-label">${esc(t("Best / Min MCV"))}</div>
              <div class="tel-metric-val is-vel">${esc(mcvLabel)}</div>
            </div>
            <div class="tel-metric">
              <div class="tel-metric-label">${esc(t("Velocity Loss (VL)"))}</div>
              <div class="tel-metric-val ${vlCls}">${esc(vlLabel)}</div>
            </div>
          </div>
          ${isExpanded ? `
          <div class="tel-chart-drawer">
            <div class="tel-chart-header">
              <div class="tel-chart-legend">
                <span class="tel-legend-item"><span class="tel-legend-swatch pos"></span>${esc(t("Displacement (mm)"))}</span>
                <span class="tel-legend-item"><span class="tel-legend-swatch vel"></span>${esc(t("Velocity (mm/s)"))}</span>
              </div>
              <div class="tel-actions">
                <a class="tel-ghost-btn" href="/api/telemetry/export?set_id=${encodeURIComponent(s.set_id)}&format=csv" download>${esc(t("Set CSV"))}</a>
                <a class="tel-ghost-btn" href="/api/telemetry/export?set_id=${encodeURIComponent(s.set_id)}&format=json" download>${esc(t("Set JSON"))}</a>
              </div>
            </div>
            <div class="tel-canvas-wrap">
              ${detail && detail.samples && detail.samples.length
                ? `<canvas class="tel-canvas" data-canvas-id="${esc(s.set_id)}"></canvas>`
                : `<p class="meta">${esc(t("Loading waveform samples…"))}</p>`}
            </div>
            ${detail && detail.samples && detail.samples.length ? (() => {
              const [tStart, tEnd, tMax] = getTrimBounds(s.set_id, detail, s);
              const hasManual = Boolean((detail && detail.manual_range) || s.manual_range);
              return `
            <div class="tel-trim-bar" data-trim-set="${esc(s.set_id)}">
              <div class="tel-trim-fields">
                <label class="tel-trim-field">
                  <span>${esc(t("Start (s)"))}</span>
                  <input type="range" class="tel-trim-range" data-trim-role="start-slider" min="0" max="${tMax.toFixed(1)}" step="0.1" value="${tStart.toFixed(1)}">
                  <input type="number" class="tel-trim-num" data-trim-role="start-num" min="0" max="${tMax.toFixed(1)}" step="0.1" value="${tStart.toFixed(1)}">
                </label>
                <label class="tel-trim-field">
                  <span>${esc(t("End (s)"))}</span>
                  <input type="range" class="tel-trim-range" data-trim-role="end-slider" min="0.1" max="${tMax.toFixed(1)}" step="0.1" value="${tEnd.toFixed(1)}">
                  <input type="number" class="tel-trim-num" data-trim-role="end-num" min="0.1" max="${tMax.toFixed(1)}" step="0.1" value="${tEnd.toFixed(1)}">
                </label>
              </div>
              <div class="tel-trim-actions">
                <button type="button" class="tel-primary-btn tel-trim-btn" data-trim-apply="${esc(s.set_id)}">${esc(t("Apply Trim"))}</button>
                <button type="button" class="tel-ghost-btn tel-trim-btn" data-trim-reset="${esc(s.set_id)}" ${hasManual ? "" : 'title="Auto"'}>${esc(t("Reset Auto"))}</button>
              </div>
            </div>`;
            })() : ""}
          </div>` : ""}
        </div>`);

      return parts.join("");
    }).join("");

    const hasIgnored = sess.sets.some((s) => s.ignored || s.confidence === "noise");

    container.innerHTML = `
      <div class="tel-root">
        <div class="tel-toolbar">
          <div class="tel-select-wrap">
            <span class="tel-select-label">${esc(t("Session"))}</span>
            <select id="tel-session-select" class="tel-select">${optionsHtml}</select>
          </div>
          <div class="tel-actions">
            <button type="button" class="tel-ghost-btn" id="tel-match-btn">${esc(t("Auto-Match History"))}</button>
            ${hasIgnored ? `<button type="button" class="tel-ghost-btn" id="tel-clean-noise-btn">${esc(t("Clean Ignored Noise"))}</button>` : ""}
            <button type="button" class="tel-primary-btn ${sess.approved ? "is-approved" : ""}" id="tel-approve-btn">${esc(t(sess.approved ? "✓ Approved" : "Approve for AI Coach"))}</button>
            <button type="button" class="tel-ghost-btn" id="tel-autopilot-btn">${esc(t("Run Auto-Pipeline Now"))}</button>
            <button type="button" class="tel-ghost-btn" id="tel-goto-ai-btn">${esc(t("Go to AI Coach"))}</button>
            <a class="tel-ghost-btn" href="/api/telemetry/export?session_id=${encodeURIComponent(sess.session_id)}&format=csv" download>${esc(t("Export CSV"))}</a>
            <a class="tel-ghost-btn" href="/api/telemetry/export?session_id=${encodeURIComponent(sess.session_id)}&format=json" download>${esc(t("Export JSON"))}</a>
          </div>
        </div>
        <div id="tel-ap-progress" class="ap-progress-card" hidden></div>

        <section class="tel-hero">
          <div class="tel-hero-eyebrow">${esc(sess.date)} · ${esc(sess.start_time)} – ${esc(sess.end_time_display || (Number(sess.end_day_offset || 0) > 0 ? `${sess.end_time} (+${sess.end_day_offset})` : sess.end_time))}</div>
          <div class="tel-hero-main">${esc(t("{n} sets", { n: sess.set_count }))} · ${esc(fmtDur(sess.total_tut_sec))} TUT</div>
          <div class="tel-hero-grid">
            <div class="tel-hero-stat">
              <div class="tel-hero-stat-label">${esc(t("Total Session Time"))}</div>
              <div class="tel-hero-stat-val">${esc(fmtDur(sess.total_session_sec))}</div>
            </div>
            <div class="tel-hero-stat">
              <div class="tel-hero-stat-label">${esc(t("Avg Rest Time"))}</div>
              <div class="tel-hero-stat-val">${esc(fmtDur(sess.avg_rest_sec))}</div>
            </div>
            <div class="tel-hero-stat">
              <div class="tel-hero-stat-label">${esc(t("Avg ROM Drop-off"))}</div>
              <div class="tel-hero-stat-val">${Number(sess.avg_rom_dropoff_pct || 0) >= 0 ? "+" : ""}${Number(sess.avg_rom_dropoff_pct || 0).toFixed(1)}%</div>
            </div>
          </div>
        </section>

        <div class="tel-timeline">${setsHtml}</div>
      </div>`;

    const sel = $("tel-session-select");
    if (sel) {
      sel.addEventListener("change", async () => {
        selectedSessionId = sel.value;
        expandedSetId = null;
        const nextSess = sessions.find((s) => s.session_id === selectedSessionId);
        if (nextSess && !nextSess.approved) await matchSession(nextSess, false);
        render();
      });
    }
    const mb = $("tel-match-btn");
    if (mb) mb.addEventListener("click", async () => { await matchSession(sess, true); render(); });
    const cnb = $("tel-clean-noise-btn");
    if (cnb) cnb.addEventListener("click", async () => {
      const noiseSets = sess.sets.filter((s) => s.ignored || s.confidence === "noise");
      if (!noiseSets.length) return;
      if (!confirm(t("Delete {n} ignored noise segment(s) from disk?", { n: noiseSets.length }))) return;
      cnb.disabled = true;
      for (const ns of noiseSets) {
        await fetch(`/api/telemetry/sets/${encodeURIComponent(ns.set_id)}`, { method: "DELETE" }).catch(() => {});
        setDetailCache.delete(ns.set_id);
      }
      await loadSessions();
      await pollStatus();
    });
    const ab = $("tel-approve-btn");
    if (ab) ab.addEventListener("click", () => approveCurrentSession(sess));
    const apb = $("tel-autopilot-btn");
    const apCard = $("tel-ap-progress");
    let apPollId = null;

    function renderTelApProgress(st) {
      if (!apCard || !st || st.step === "idle") {
        if (apCard) apCard.hidden = true;
        return;
      }
      apCard.hidden = false;
      const isDone = !st.running && st.step === "completed";
      const isErr = !st.running && st.step === "failed";
      apCard.className = `ap-progress-card${isDone ? " is-done" : ""}${isErr ? " is-error" : ""}`;
      const pct = Math.max(0, Math.min(100, Number(st.progress || 0)));
      const modelStr = st.active_model ? ` · ${esc(st.active_model)}` : "";
      const rawElapsed = Number(st.elapsed_sec);
      const elapsedStr = st.elapsed_sec != null && Number.isFinite(rawElapsed) && rawElapsed >= 0 && rawElapsed <= 86400
        ? `${rawElapsed.toFixed(0)}s`
        : "";
      apCard.innerHTML = `
        <div class="ap-progress-head">
          <span class="ap-progress-title">${esc(t(isDone ? "Auto-Pipeline Completed" : (isErr ? "Auto-Pipeline Failed" : "Auto-Pipeline Running")))} (${pct}%)</span>
          <span class="ap-progress-meta">${elapsedStr}${modelStr}</span>
        </div>
        <div class="ap-progress-bar-track"><div class="ap-progress-bar-fill" style="width:${pct}%"></div></div>
        <div class="ap-progress-msg">${esc(st.message || st.error || "")}</div>
      `;
    }

    async function pollTelAutopilot(notifyOnFinish) {
      try {
        const res = await fetch("/api/autopilot/status", { cache: "no-store" });
        if (!res.ok) return;
        const st = await res.json();
        renderTelApProgress(st);
        if (st.running) {
          if (apb) { apb.disabled = true; apb.textContent = t("Running Pipeline…"); }
          if (!apPollId) apPollId = setInterval(() => pollTelAutopilot(true), 1000);
        } else {
          if (apPollId) { clearInterval(apPollId); apPollId = null; }
          if (apb) { apb.disabled = false; apb.textContent = t("Run Auto-Pipeline Now"); }
          if (notifyOnFinish && st.step === "completed") {
            if (typeof window.toast === "function") window.toast(t("Auto-Pipeline updated {n} [AI] plans!", { n: (st.saved_routines || []).length }));
            if (window.PlannerUI && window.PlannerUI._state && window.PlannerUI._state.lib) {
              window.PlannerUI._state.lib.custom = null;
            }
            if (typeof window.loadPrograms === "function") window.loadPrograms();
            await loadSessions();
          } else if (notifyOnFinish && st.step === "failed") {
            if (typeof window.toast === "function") window.toast(t("Auto-Pipeline failed: {msg}", { msg: st.error || t("Unknown error") }), true);
          }
        }
      } catch (_) {}
    }

    pollTelAutopilot(false);

    if (apb) apb.addEventListener("click", async () => {
      apb.disabled = true;
      apb.textContent = t("Running Pipeline…");
      try {
        const res = await fetch(`/api/telemetry/sessions/${encodeURIComponent(sess.session_id)}/auto-pipeline`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ force: true, ui_lang: window.I18N ? window.I18N.lang : "en" }),
        });
        const data = await res.json();
        if (!res.ok || (!data.ok && !data.accepted)) {
          const msg = data.errors ? data.errors.join("; ") : (data.error || data.reason || `HTTP ${res.status}`);
          if (typeof window.toast === "function") window.toast(t("Auto-Pipeline failed: {msg}", { msg }), true);
          apb.disabled = false;
          apb.textContent = t("Run Auto-Pipeline Now");
          return;
        }
        if (data.status) renderTelApProgress(data.status);
        if (!apPollId) apPollId = setInterval(() => pollTelAutopilot(true), 1000);
      } catch (e) {
        if (typeof window.toast === "function") window.toast(t("Auto-Pipeline error: {msg}", { msg: e.message }), true);
        apb.disabled = false;
        apb.textContent = t("Run Auto-Pipeline Now");
      }
    });
    const gb = $("tel-goto-ai-btn");
    if (gb) gb.addEventListener("click", () => {
      document.querySelector('.tab-btn[data-tab="actions"]')?.click();
      $("mv-seg-ai")?.click();
    });

    container.querySelectorAll(".tel-map-select").forEach((el) => {
      el.addEventListener("change", () => {
        const i = Number(el.dataset.mapIdx);
        const opt = el.options[el.selectedIndex];
        sess.sets[i].action_name = el.value;
        sess.sets[i].actionId = opt && opt.dataset.aid ? Number(opt.dataset.aid) : null;
        sess.approved = false;
      });
    });
    container.querySelectorAll(".tel-map-weight").forEach((el) => {
      el.addEventListener("change", () => {
        const i = Number(el.dataset.mapIdx);
        sess.sets[i].weight_kg = Number(el.value) || 0;
        sess.approved = false;
      });
    });

    container.querySelectorAll(".tel-del-btn").forEach((btn) => {
      btn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        deleteSet(btn.dataset.delId);
      });
    });

    container.querySelectorAll(".tel-reps-editor, .tel-reps-input, .tel-reps-save-btn, .tel-reps-reset-btn, .tel-sync-reps-btn").forEach((el) => {
      el.addEventListener("click", (ev) => ev.stopPropagation());
    });
    container.querySelectorAll("[data-reps-save]").forEach((btn) => {
      btn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        const sid = btn.dataset.repsSave;
        const inp = container.querySelector(`[data-reps-input="${CSS.escape(sid)}"]`);
        const val = parseInt(inp ? inp.value : "0", 10);
        if (Number.isFinite(val) && val >= 0) saveSetReps(sid, val);
      });
    });
    container.querySelectorAll("[data-reps-reset]").forEach((btn) => {
      btn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        saveSetReps(btn.dataset.repsReset, null);
      });
    });
    container.querySelectorAll("[data-sync-reps]").forEach((btn) => {
      btn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        const official = parseInt(btn.dataset.officialReps || "0", 10);
        if (Number.isFinite(official) && official > 0) saveSetReps(btn.dataset.syncReps, official);
      });
    });

    container.querySelectorAll(".tel-set-card").forEach((card) => {
      const head = card.querySelector(".tel-set-head");
      const grid = card.querySelector(".tel-metrics-grid");
      const sid = card.dataset.setId;
      [head, grid].forEach((el) => {
        if (el) el.addEventListener("click", () => toggleExpand(sid));
      });
    });

    if (expandedSetId) {
      const canvas = container.querySelector(`canvas[data-canvas-id="${CSS.escape(expandedSetId)}"]`);
      const detail = setDetailCache.get(expandedSetId);
      const curSet = (sess.sets || []).find((x) => x.set_id === expandedSetId);
      if (canvas && detail) {
        const [tStart, tEnd] = getTrimBounds(expandedSetId, detail, curSet);
        drawWaveformChart(canvas, detail, [tStart, tEnd]);
      }
      const trimBar = container.querySelector(`.tel-trim-bar[data-trim-set="${CSS.escape(expandedSetId)}"]`);
      if (trimBar && detail) {
        const startSlider = trimBar.querySelector('[data-trim-role="start-slider"]');
        const startNum = trimBar.querySelector('[data-trim-role="start-num"]');
        const endSlider = trimBar.querySelector('[data-trim-role="end-slider"]');
        const endNum = trimBar.querySelector('[data-trim-role="end-num"]');
        const maxT = detail.samples && detail.samples.length ? Math.max(0.1, Number(detail.samples[detail.samples.length - 1][0]) || 0.1) : 1.0;

        const syncAndRedraw = (sourceRole) => {
          let sv = parseFloat(sourceRole.startsWith("start") ? (sourceRole === "start-slider" ? startSlider.value : startNum.value) : startNum.value);
          let ev = parseFloat(sourceRole.startsWith("end") ? (sourceRole === "end-slider" ? endSlider.value : endNum.value) : endNum.value);
          if (!Number.isFinite(sv)) sv = 0;
          if (!Number.isFinite(ev)) ev = maxT;
          sv = Math.max(0, Math.min(maxT - 0.1, sv));
          ev = Math.max(0.1, Math.min(maxT, ev));
          if (sv >= ev) {
            if (sourceRole.startsWith("start")) ev = Math.min(maxT, Number((sv + 0.1).toFixed(1)));
            else sv = Math.max(0, Number((ev - 0.1).toFixed(1)));
          }
          startSlider.value = sv.toFixed(1);
          startNum.value = sv.toFixed(1);
          endSlider.value = ev.toFixed(1);
          endNum.value = ev.toFixed(1);
          trimDrafts.set(expandedSetId, [sv, ev]);
          if (canvas) drawWaveformChart(canvas, detail, [sv, ev]);
        };

        if (startSlider) startSlider.addEventListener("input", () => syncAndRedraw("start-slider"));
        if (startNum) startNum.addEventListener("change", () => syncAndRedraw("start-num"));
        if (endSlider) endSlider.addEventListener("input", () => syncAndRedraw("end-slider"));
        if (endNum) endNum.addEventListener("change", () => syncAndRedraw("end-num"));

        const applyBtn = trimBar.querySelector(`[data-trim-apply="${CSS.escape(expandedSetId)}"]`);
        const resetBtn = trimBar.querySelector(`[data-trim-reset="${CSS.escape(expandedSetId)}"]`);
        if (applyBtn) {
          applyBtn.addEventListener("click", (e) => {
            e.stopPropagation();
            const sv = parseFloat(startNum ? startNum.value : "0") || 0;
            const ev = parseFloat(endNum ? endNum.value : String(maxT)) || maxT;
            applySetTrim(expandedSetId, [Number(sv.toFixed(2)), Number(ev.toFixed(2))]);
          });
        }
        if (resetBtn) {
          resetBtn.addEventListener("click", (e) => {
            e.stopPropagation();
            applySetTrim(expandedSetId, null);
          });
        }
      }
    }
  }

  startHeaderPolling();

  if (window.I18N && Array.isArray(window.I18N.onChange)) {
    window.I18N.onChange.push(() => {
      updateHeaderPill();
      render();
    });
  }

  window.TelemetryUI = {
    show: () => { loadSessions(); pollStatus(); },
    reload: loadSessions,
  };
})();
