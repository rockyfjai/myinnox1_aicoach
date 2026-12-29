/* AI Coach workspace: live prompt preview, Exercise Progress history, and local body-composition snapshots. */
(() => {
  const K = window.AIKitCore;
  const root = $("ai-coach");
  if (!K || !root) return;

  const METRICS_KEY = "myinnox1_body_metrics";
  const NOTES_KEY = "myinnox1_ai_coach_custom_notes";
  const PREFERENCES_KEY = "myinnox1_ai_coach_preferences";
  let historyData = null, historyPromise = null, actionPromise = null, telemetryPromise = null, verifiedTelemetry = [], plansPromise = null, currentPlansData = [], previewToken = 0, bodyTouched = false, preferencesTouched = false, metricsServerAvailable = false, metricsSyncPromise = Promise.resolve();
  let bodySnapshots = loadSnapshots();

  const status = (msg, isErr) => {
    const el = $("ai-status"); el.textContent = msg; el.className = "meta" + (isErr ? " err" : "");
  };
  const readPreferencesFromUI = () => ({
    trainingGoal: $("ai-goal").value, daysPerWeek: Number($("ai-days").value), splitPreference: $("ai-split").value,
    customNotes: $("ai-notes").value.slice(0, 500), includeCustomActions: $("ai-custom").checked,
  });
  function localPreferences() {
    try {
      const saved = JSON.parse(localStorage.getItem(PREFERENCES_KEY) || "null");
      if (saved && typeof saved === "object") return { ...saved, customNotes: typeof saved.customNotes === "string" ? saved.customNotes : localStorage.getItem(NOTES_KEY) || "" };
    } catch (_) { /* fall back to the legacy notes key */ }
    try { return { customNotes: String(localStorage.getItem(NOTES_KEY) || "").slice(0, 500) }; } catch (_) { return { customNotes: "" }; }
  }
  function applyPreferences(settings) {
    if (["fat_loss", "hypertrophy", "strength", "custom"].includes(settings.trainingGoal)) $("ai-goal").value = settings.trainingGoal;
    if ([3, 4, 5, 6].includes(Number(settings.daysPerWeek))) $("ai-days").value = String(settings.daysPerWeek);
    if (["auto", "ppl_upper", "upper_lower", "full_body"].includes(settings.splitPreference)) $("ai-split").value = settings.splitPreference;
    if (typeof settings.customNotes === "string") $("ai-notes").value = settings.customNotes.slice(0, 500);
    if (typeof settings.includeCustomActions === "boolean") $("ai-custom").checked = settings.includeCustomActions;
  }
  async function loadPreferences() {
    try {
      const response = await fetch("/api/ai-coach-settings", { cache: "no-store" });
      if (!response.ok) throw new Error(`Settings API returned ${response.status}`);
      const settings = await response.json();
      if (!settings || typeof settings.customNotes !== "string") throw new Error("Invalid AI Coach settings");
      if (!preferencesTouched) applyPreferences(settings);
      try { localStorage.setItem(PREFERENCES_KEY, JSON.stringify(settings)); localStorage.setItem(NOTES_KEY, settings.customNotes.slice(0, 500)); } catch (_) { /* server remains authoritative */ }
    } catch (_) {
      if (!preferencesTouched) applyPreferences(localPreferences());
    }
    if (!preferencesTouched) updatePromptPreview().catch(() => {});
  }
  async function savePreferences() {
    const button = $("ai-notes-save"), indicator = $("ai-notes-save-status"), settingsToSave = readPreferencesFromUI();
    button.disabled = true; indicator.textContent = "Saving…";
    let saved = false, serverSaved = false;
    try {
      const response = await fetch("/api/ai-coach-settings", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(settingsToSave),
      });
      if (!response.ok) throw new Error(`Settings API returned ${response.status}`);
      const settings = await response.json();
      if (!settings || typeof settings.customNotes !== "string" || typeof settings.includeCustomActions !== "boolean") throw new Error("Invalid AI Coach settings");
      serverSaved = true; saved = true;
    } catch (_) { /* use local storage for static deployments or an offline server */ }
    try { localStorage.setItem(PREFERENCES_KEY, JSON.stringify(settingsToSave)); localStorage.setItem(NOTES_KEY, settingsToSave.customNotes); saved = true; } catch (_) { /* persistence may still have succeeded on the server */ }
    preferencesTouched = false;
    indicator.textContent = saved ? (serverSaved ? "Saved ✓" : "Saved ✓ (this device)") : "Could not save preferences";
    button.disabled = false;
  }
  const todayISO = () => {
    const d = new Date();
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  };
  function loadSnapshots() {
    try {
      const raw = JSON.parse(localStorage.getItem(METRICS_KEY) || "[]");
      return normalizeSnapshots(raw);
    } catch (_) { return []; }
  }
  function normalizeSnapshots(rows) {
    return Array.isArray(rows) ? rows.map((s) => K.snapshotFromValues(s.date, s.overall, s.segments, s.circumferences)).filter(Boolean).sort((a, b) => a.date.localeCompare(b.date)) : [];
  }
  async function requestSnapshots(method = "GET", snapshotOrDate = null) {
    const url = snapshotOrDate && method === "DELETE" ? `/api/body-metrics/${encodeURIComponent(snapshotOrDate)}` : "/api/body-metrics";
    const response = await fetch(url, {
      method, cache: "no-store",
      ...(method === "POST" ? { headers: { "Content-Type": "application/json" }, body: JSON.stringify(snapshotOrDate) } : {}),
    });
    if (!response.ok) throw new Error(`Body metrics API returned ${response.status}`);
    const data = await response.json();
    if (!Array.isArray(data)) throw new Error("Body metrics API returned an invalid list");
    return normalizeSnapshots(data);
  }
  async function syncSnapshots() {
    const legacy = loadSnapshots();
    try {
      let saved = await requestSnapshots();
      if (!saved.length && legacy.length) {
        for (const snapshot of legacy) await requestSnapshots("POST", snapshot);
        saved = await requestSnapshots();
      }
      metricsServerAvailable = true;
      bodySnapshots = saved;
      try { localStorage.removeItem(METRICS_KEY); } catch (_) { /* server copy is authoritative */ }
    } catch (_) {
      metricsServerAvailable = false;
      bodySnapshots = legacy;
    }
    if (!bodyTouched) prefillLatest();
    renderSnapshotHistory();
    updateIncludedStatus();
    updatePromptPreview().catch(() => {});
    if (metricsServerAvailable) {
      fetch("/api/body-composition", { cache: "no-store" })
        .then((r) => (r.ok ? r.json() : []))
        .then((hist) => {
          if (Array.isArray(hist) && hist.length) {
            const last = hist[hist.length - 1];
            renderFitdaysPreview(last, last.tags);
          }
        })
        .catch(() => {});
    }
  }
  function readBodySnapshot(dateOverride) {
    const snapDate = /^\d{4}-\d{2}-\d{2}$/.test(String(dateOverride || "")) ? dateOverride : todayISO();
    const overall = {
      weightKg: $("ai-body-weight").value, bodyFatPct: $("ai-body-fat").value, skeletalMuscleKg: $("ai-body-muscle").value,
    };
    const circumferences = {
      waistCm: $("ai-circ-waist").value, chestCm: $("ai-circ-chest").value,
      armLeftCm: $("ai-circ-arm-left").value, armRightCm: $("ai-circ-arm-right").value,
      thighLeftCm: $("ai-circ-thigh-left").value, thighRightCm: $("ai-circ-thigh-right").value,
    };
    const segments = {};
    for (const [key] of K.BODY_SEGMENTS) segments[key] = { muscleKg: null, fatKg: null };
    root.querySelectorAll("[data-segment][data-metric]").forEach((input) => {
      segments[input.dataset.segment][input.dataset.metric] = input.value;
    });
    return K.snapshotFromValues(snapDate, overall, segments, circumferences) || {
      date: snapDate, overall: { weightKg: null, bodyFatPct: null, skeletalMuscleKg: null }, segments,
      circumferences: { waistCm: null, chestCm: null, armLeftCm: null, armRightCm: null, thighLeftCm: null, thighRightCm: null },
    };
  }
  const currentBodySnapshot = () => bodyTouched ? readBodySnapshot() : null;
  function prefillLatest() {
    const latest = bodySnapshots[bodySnapshots.length - 1];
    $("ai-body-weight").value = latest ? (latest.overall.weightKg ?? "") : "";
    $("ai-body-fat").value = latest ? (latest.overall.bodyFatPct ?? "") : "";
    $("ai-body-muscle").value = latest ? (latest.overall.skeletalMuscleKg ?? "") : "";
    for (const [key] of K.BODY_SEGMENTS) for (const metric of ["muscleKg", "fatKg"]) {
      const input = root.querySelector(`[data-segment="${key}"][data-metric="${metric}"]`);
      input.value = latest ? (latest.segments[key][metric] ?? "") : "";
    }
    for (const [key, id] of [["waistCm", "ai-circ-waist"], ["chestCm", "ai-circ-chest"], ["armLeftCm", "ai-circ-arm-left"], ["armRightCm", "ai-circ-arm-right"], ["thighLeftCm", "ai-circ-thigh-left"], ["thighRightCm", "ai-circ-thigh-right"]]) $(id).value = latest ? (latest.circumferences[key] ?? "") : "";
  }
  function options() {
    const rebuildEl = $("ai-rebuild-split");
    const singleDayEl = $("ai-single-day");
    const wdEl = $("ai-target-weekday");
    return {
      lang: I18N.lang, includeCustom: $("ai-custom").checked,
      trainingGoal: $("ai-goal").value, daysPerWeek: Number($("ai-days").value), splitStyle: $("ai-split").value,
      customNotes: $("ai-notes").value, performanceHistory: historyData,
      verifiedTelemetry,
      currentPlans: currentPlansData,
      rebuildSplit: Boolean(rebuildEl && rebuildEl.checked),
      singleDay: Boolean(singleDayEl && singleDayEl.checked),
      targetWeekday: (wdEl && wdEl.value) || "",
      bodySnapshots, currentBodySnapshot: currentBodySnapshot(),
    };
  }
  async function actions() {
    if (!actionPromise) actionPromise = getPickableActions().catch((e) => { actionPromise = null; throw e; });
    const list = await actionPromise;
    if (!list.length) throw new Error(t("The movement library is empty."));
    return list;
  }
  async function performanceHistory() {
    if (historyData) return historyData;
    if (!historyPromise) historyPromise = (async () => {
      if (!window.ExerciseProgressUI || typeof ExerciseProgressUI.exportAll !== "function") throw new Error("Exercise history is not available.");
      historyData = await ExerciseProgressUI.exportAll();
      return historyData;
    })().catch((e) => { historyPromise = null; throw e; });
    return historyPromise;
  }
  async function loadVerifiedTelemetry() {
    if (telemetryPromise) return telemetryPromise;
    telemetryPromise = fetch("/api/telemetry/clean-log", { cache: "no-store" })
      .then((r) => (r && r.ok ? r.json() : []))
      .then((rows) => { verifiedTelemetry = Array.isArray(rows) ? rows : []; return verifiedTelemetry; })
      .catch(() => { verifiedTelemetry = []; return verifiedTelemetry; });
    return telemetryPromise;
  }
  function updateIncludedStatus() {
    const exerciseCount = historyData ? K.summarizeHistory(historyData, verifiedTelemetry).length : 0;
    const body = K.bodyCompositionStatus(bodySnapshots, currentBodySnapshot());
    $("ai-included-status").textContent = t("{exercises} recorded exercises · {snapshots} body metrics snapshots · {telemetry} verified telemetry sessions", {
      exercises: exerciseCount,
      snapshots: body.snapshotCount,
      telemetry: verifiedTelemetry.length,
    });
  }
  async function loadCurrentAIPlans() {
    if (plansPromise) return plansPromise;
    if (typeof api !== "function") { currentPlansData = []; return currentPlansData; }
    const compactSteps = (raw) => (Array.isArray(raw) ? raw : []).map((st) => {
      if (!st || typeof st !== "object") return null;
      const aid = st.actionId != null ? st.actionId : st.actionLibraryId;
      if (aid == null) return null;
      const ct = Number(st.countType || 1);
      const val = Number(st.count != null ? st.count : (ct === 2 ? st.seconds : (st.reps || 10)));
      const rawSw = Number(st.sideWeight || 0);
      const wKg = rawSw > 0 ? Math.round((rawSw / 10) * 10) / 10 : Math.round(Number(st.weightKg || 0) * 10) / 10;
      const item = {
        actionId: aid,
        name: String(st.actionName || st.name || `Action ${aid}`).trim(),
        sets: Number(st.sets != null ? st.sets : (st.groupNum || 3)),
        restSeconds: Number(st.restTime != null ? st.restTime : (st.restSeconds || st.rest || 60)),
        weightKg: wKg,
        mode: Number(st.mode || 0),
      };
      if (ct === 2) item.seconds = val; else item.reps = val;
      return item;
    }).filter(Boolean);
    plansPromise = (async () => {
      try {
        const res = await api("/course/custom/list");
        const aiList = (Array.isArray(res && res.data) ? res.data : []).filter((p) => p && String(p.name || "").startsWith("[AI] "));
        const details = await Promise.all(aiList.map((p) => api(`/course/custom/detail?id=${p.id}`).then((r) => r && r.data).catch(() => null)));
        currentPlansData = details.filter(Boolean).map((p) => {
          const main = compactSteps(p.mainStepList || p.main);
          if (!main.length) return null;
          return {
            name: String(p.name || "").trim(),
            description: String(p.description || "").slice(0, 160),
            warmUp: compactSteps(p.warmUpStepList || p.warmUp),
            main,
            cooldown: compactSteps(p.relaxStepList || p.cooldown),
          };
        }).filter(Boolean);
      } catch (_) {
        currentPlansData = [];
      }
      syncTargetWeekdayOptions();
      return currentPlansData;
    })();
    return plansPromise;
  }
  function syncTargetWeekdayOptions() {
    const sel = $("ai-target-weekday");
    if (!sel) return;
    const prev = sel.value || "last_completed";
    sel.querySelectorAll('option[data-plan-option="1"]').forEach((o) => o.remove());
    (Array.isArray(currentPlansData) ? currentPlansData : []).forEach((p, idx) => {
      const opt = document.createElement("option");
      opt.value = `plan:${idx}`;
      opt.textContent = p && p.name ? p.name : `Routine ${idx + 1}`;
      opt.setAttribute("data-plan-option", "1");
      sel.appendChild(opt);
    });
    if (Array.from(sel.options).some((o) => o.value === prev)) sel.value = prev;
    else sel.value = "last_completed";
    updateSingleDayStatus();
  }
  function updateSingleDayStatus() {
    const el = $("ai-single-day-status");
    const singleEl = $("ai-single-day");
    const sel = $("ai-target-weekday");
    if (!el) return;
    if (!singleEl || !singleEl.checked || !Array.isArray(currentPlansData) || !currentPlansData.length) {
      el.hidden = true;
      el.textContent = "";
      return;
    }
    const mode = (sel && sel.value) || "last_completed";
    const detected = K.detectLastCompletedDay(currentPlansData, historyData);
    const chosen = K.pickSingleDayPlan(currentPlansData, mode, historyData);
    if (!chosen) {
      el.hidden = true;
      return;
    }
    const isSameDay = detected && detected.plan && detected.plan.name === chosen.name;
    if (detected && detected.plan) {
      el.textContent = `Last completed: ${detected.plan.name} (${detected.date}) → Updating: ${chosen.name}${isSameDay ? " (Post-workout tune-up)" : ""}`;
    } else {
      el.textContent = `Updating: ${chosen.name}`;
    }
    el.hidden = false;
  }
  async function updatePromptPreview() {
    const token = ++previewToken, preview = $("ai-prompt-preview");
    preview.value = t("Loading your movement library and workout history…");
    try {
      const [list] = await Promise.all([actions(), performanceHistory(), loadVerifiedTelemetry(), loadCurrentAIPlans()]);
      const text = K.buildPrompt(list, options());
      if (token === previewToken) {
        preview.value = text;
        updateIncludedStatus();
        updateSingleDayStatus();
        status(t("Prompt updated with your selections, workout history, body metrics, and verified telemetry."));
      }
      return text;
    } catch (e) {
      if (token === previewToken) {
        preview.value = "";
        $("ai-included-status").textContent = t("History unavailable");
        status(t("Could not prepare the export: {msg}", { msg: e.message }), true);
      }
      throw e;
    }
  }
  async function writeClipboard(text) {
    if (navigator.clipboard && window.isSecureContext) {
      try { await navigator.clipboard.writeText(text); return true; } catch (_) { /* fallback below */ }
    }
    const ta = document.createElement("textarea");
    ta.value = text; ta.setAttribute("readonly", ""); ta.style.cssText = "position:fixed;top:0;left:0;opacity:0";
    document.body.appendChild(ta); ta.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch (_) { ok = false; }
    ta.remove(); return ok;
  }
  function download(filename, text, type) {
    const url = URL.createObjectURL(new Blob([text], { type }));
    const a = document.createElement("a"); a.href = url; a.download = filename;
    document.body.appendChild(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  async function saveSnapshot(dateOverride) {
    await metricsSyncPromise;
    const current = readBodySnapshot(dateOverride);
    if (!current) { $("ai-body-status").textContent = t("No measurements entered; prompt generation remains available."); return; }
    if (metricsServerAvailable) {
      try { bodySnapshots = await requestSnapshots("POST", current); }
      catch (_) { metricsServerAvailable = false; }
    }
    if (!metricsServerAvailable) {
      bodySnapshots = K.upsertBodySnapshot(bodySnapshots, current);
      try { localStorage.setItem(METRICS_KEY, JSON.stringify(bodySnapshots)); }
      catch (_) { $("ai-body-status").textContent = t("Could not save body metrics in this browser."); return; }
    }
    bodyTouched = false;
    $("ai-body-status").textContent = t(metricsServerAvailable ? "Saved to server for {date}." : "Saved on this device for {date}.", { date: current.date });
    renderSnapshotHistory();
    updateAccordionSummaries();
    updatePromptPreview().catch(() => {});
  }
  function metricMap(snapshot) {
    const m = new Map();
    const overall = [["Weight", snapshot.overall.weightKg, "kg", 2], ["Body Fat", snapshot.overall.bodyFatPct, "%", 1], ["Skeletal Muscle", snapshot.overall.skeletalMuscleKg, "kg", 2]];
    overall.forEach(([name, value, unit, digits]) => { if (value != null && value > 0) m.set(name, { value, unit, digits }); });
    for (const [key, name] of K.BODY_SEGMENTS) for (const [field, label] of [["muscleKg", "Muscle"], ["fatKg", "Fat"]]) {
      const value = snapshot.segments[key][field];
      if (value != null && value > 0) m.set(`${name} ${label}`, { value, unit: "kg", digits: 2 });
    }
    for (const [key, name] of [["waistCm", "Waist"], ["chestCm", "Chest"], ["armLeftCm", "Left Arm"], ["armRightCm", "Right Arm"], ["thighLeftCm", "Left Thigh"], ["thighRightCm", "Right Thigh"]]) {
      const value = snapshot.circumferences[key];
      if (value != null && value > 0) m.set(name, { value, unit: "cm", digits: 1 });
    }
    return m;
  }
  function renderSnapshotHistory() {
    const list = $("ai-body-history-list");
    if (!list) return;
    list.replaceChildren();
    const meaningful = bodySnapshots.filter((s) => metricMap(s).size).slice().sort((a, b) => a.date.localeCompare(b.date));
    if (!meaningful.length) {
      const empty = document.createElement("p"); empty.className = "meta"; empty.textContent = t("No saved measurements yet."); list.appendChild(empty); return;
    }
    meaningful.slice().reverse().forEach((snapshot) => {
      const row = document.createElement("article"); row.className = "ai-body-history-row";
      const prior = meaningful.filter((s) => s.date < snapshot.date).at(-1);
      const before = prior ? metricMap(prior) : new Map();
      const metrics = document.createElement("p"); metrics.className = "meta";
      metrics.textContent = [...metricMap(snapshot)].map(([name, entry]) => {
        const old = before.get(name);
        const delta = old ? entry.value - old.value : null;
        const value = `${entry.value.toFixed(entry.digits)} ${entry.unit}`;
        return `${t(name)} ${value}${delta == null ? "" : ` (${delta >= 0 ? "+" : ""}${delta.toFixed(entry.digits)} ${entry.unit})`}`;
      }).join(" · ");
      const heading = document.createElement("div"); heading.className = "ai-body-history-heading";
      const date = document.createElement("strong"); date.textContent = snapshot.date;
      const remove = document.createElement("button"); remove.type = "button"; remove.className = "secondary"; remove.dataset.deleteSnapshot = snapshot.date; remove.textContent = t("Delete");
      heading.append(date, remove); row.append(heading, metrics); list.appendChild(row);
    });
  }
  async function deleteSnapshot(snapshotDate) {
    await metricsSyncPromise;
    if (metricsServerAvailable) {
      try { bodySnapshots = await requestSnapshots("DELETE", snapshotDate); }
      catch (_) { metricsServerAvailable = false; bodySnapshots = bodySnapshots.filter((s) => s.date !== snapshotDate); }
    } else bodySnapshots = bodySnapshots.filter((s) => s.date !== snapshotDate);
    if (!metricsServerAvailable) {
      try { localStorage.setItem(METRICS_KEY, JSON.stringify(bodySnapshots)); } catch (_) { /* in-memory view remains updated */ }
    }
    bodyTouched = false;
    prefillLatest(); renderSnapshotHistory(); updatePromptPreview().catch(() => {});
  }
  function setActiveZone(zone) {
    root.querySelectorAll("[data-zone-card]").forEach((card) => card.classList.toggle("is-active", card.dataset.zoneCard === zone));
    root.querySelectorAll("[data-zone]").forEach((shape) => shape.classList.toggle("is-active", shape.dataset.zone === zone));
  }
  function bindBodyMap() {
    root.querySelectorAll("[data-zone]").forEach((shape) => {
      shape.addEventListener("click", () => setActiveZone(shape.dataset.zone));
      shape.addEventListener("focus", () => setActiveZone(shape.dataset.zone));
      shape.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") { e.preventDefault(); setActiveZone(shape.dataset.zone); }
      });
    });
    root.querySelectorAll("[data-zone-card]").forEach((card) => {
      card.addEventListener("focusin", () => setActiveZone(card.dataset.zoneCard));
      card.addEventListener("mouseenter", () => setActiveZone(card.dataset.zoneCard));
    });
  }

  let prefAutoSaveTimer = null;
  function schedulePrefAutoSave() {
    clearTimeout(prefAutoSaveTimer);
    prefAutoSaveTimer = setTimeout(() => { savePreferences().catch(() => {}); }, 600);
  }
  if ($("ai-target-weekday")) {
    $("ai-target-weekday").value = "last_completed";
  }
  ["ai-goal", "ai-days", "ai-split", "ai-custom", "ai-rebuild-split", "ai-single-day", "ai-target-weekday"].forEach((id) => {
    const el = $(id);
    if (el) el.addEventListener("change", () => {
      updateSingleDayStatus();
    if (id === "ai-single-day" && el.checked && $("ai-rebuild-split")) $("ai-rebuild-split").checked = false;
    if (id === "ai-rebuild-split" && el.checked && $("ai-single-day")) $("ai-single-day").checked = false;
    preferencesTouched = true;
    $("ai-notes-save-status").textContent = "Saving…";
    updatePromptPreview().catch(() => {});
    schedulePrefAutoSave();
    });
  });
  $("ai-notes").addEventListener("input", () => {
    preferencesTouched = true;
    $("ai-notes-save-status").textContent = "Saving…";
    updatePromptPreview().catch(() => {});
    schedulePrefAutoSave();
  });
  $("ai-notes-save").addEventListener("click", () => savePreferences().catch(() => {
    $("ai-notes-save-status").textContent = "Could not save preferences";
    $("ai-notes-save").disabled = false;
  }));
  root.querySelectorAll("input[type=number]").forEach((input) => input.addEventListener("input", () => {
    bodyTouched = true;
    $("ai-body-status").textContent = "Unsaved changes";
    updatePromptPreview().catch(() => {});
  }));
  $("ai-save-snapshot").addEventListener("click", () => saveSnapshot().catch(() => {}));
  $("ai-body-history-list").addEventListener("click", (event) => {
    const button = event.target.closest("[data-delete-snapshot]");
    if (button && window.confirm(`Delete body measurements for ${button.dataset.deleteSnapshot}?`)) deleteSnapshot(button.dataset.deleteSnapshot);
  });
  $("ai-copy").addEventListener("click", async (e) => {
    const button = e.currentTarget; button.disabled = true;
    try {
      const text = await updatePromptPreview();
      if (await writeClipboard(text)) { status("Prompt copied."); toast("Prompt copied."); }
      else {
        const fallback = $("ai-fallback"); fallback.hidden = false;
        const area = $("ai-fallback-text"); area.value = text; area.focus(); area.select();
        status("Clipboard access is blocked. Copy the selected text below.", true);
      }
    } catch (_) { /* status already explains the failure */ }
    finally { button.disabled = false; }
  });
  $("ai-dl-lib").addEventListener("click", async (e) => {
    const b = e.currentTarget; b.disabled = true;
    try { const o = options(), file = K.libraryFilename(o.lang); download(file, JSON.stringify(K.libraryForAI(await actions(), o), null, 2), "application/json"); status(t("Exported {file}", { file })); }
    catch (err) { status(t("Could not prepare the export: {msg}", { msg: err.message }), true); }
    finally { b.disabled = false; }
  });
  $("ai-dl-guide").addEventListener("click", async (e) => {
    const b = e.currentTarget; b.disabled = true;
    try { const o = options(), file = K.guideFilename(); download(file, K.buildGuide(await actions(), o), "text/markdown"); status(t("Exported {file}", { file })); }
    catch (err) { status(t("Could not prepare the export: {msg}", { msg: err.message }), true); }
    finally { b.disabled = false; }
  });

  const LLM_KEY = "myinnox1_local_llm";
  const llmUrlEl = $("ai-llm-url"), llmModelEl = $("ai-llm-model");
  const llmGenBtn = $("ai-llm-generate"), llmImportBtn = $("ai-llm-import");
  const llmStatusEl = $("ai-llm-status"), llmOutEl = $("ai-llm-output");
  if (llmUrlEl && llmModelEl) {
    try {
      const saved = JSON.parse(localStorage.getItem(LLM_KEY) || "{}");
      llmUrlEl.value = saved.url || "http://localhost:11434/v1/chat/completions";
      llmModelEl.value = saved.model || "qwen2.5:14b";
    } catch (_) {
      llmUrlEl.value = "http://localhost:11434/v1/chat/completions";
      llmModelEl.value = "qwen2.5:14b";
    }
    const saveLlmCfg = () => {
      try { localStorage.setItem(LLM_KEY, JSON.stringify({ url: llmUrlEl.value.trim(), model: llmModelEl.value.trim() })); } catch (_) {}
    };
    llmUrlEl.addEventListener("change", saveLlmCfg);
    llmModelEl.addEventListener("change", saveLlmCfg);
  }
  if (llmGenBtn) {
    llmGenBtn.addEventListener("click", async () => {
      const endpoint = (llmUrlEl && llmUrlEl.value.trim()) || "http://localhost:11434/v1/chat/completions";
      const model = (llmModelEl && llmModelEl.value.trim()) || "qwen2.5:14b";
      llmGenBtn.disabled = true;
      if (llmImportBtn) llmImportBtn.hidden = true;
      if (llmStatusEl) llmStatusEl.textContent = `Sending prompt to ${model}…`;
      try {
        const promptText = await updatePromptPreview();
        const res = await fetch(endpoint, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ model, messages: [{ role: "user", content: promptText }], temperature: 0.2 }),
        });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        const content = (data.choices && data.choices[0] && data.choices[0].message && data.choices[0].message.content) || data.response || "";
        if (!content) throw new Error("Empty response from Local LLM.");
        if (llmOutEl) { llmOutEl.value = content; llmOutEl.hidden = false; }
        if (llmImportBtn) llmImportBtn.hidden = false;
        if (llmStatusEl) llmStatusEl.textContent = "Plan generated! Click 'Import Plan to MyInnoX1' to validate and save.";
      } catch (err) {
        if (llmStatusEl) llmStatusEl.textContent = `Local LLM unavailable (${err.message}). Make sure Ollama/LM Studio is running with CORS enabled, or use Copy Prompt.`;
      } finally {
        llmGenBtn.disabled = false;
      }
    });
  }
  if (llmImportBtn) {
    llmImportBtn.addEventListener("click", async () => {
      const text = llmOutEl ? llmOutEl.value : "";
      if (!text) return;
      if (window.ProgramIO && typeof window.ProgramIO.importText === "function") {
        await window.ProgramIO.importText(text, llmImportBtn);
      } else {
        alert("Program importer is not ready.");
      }
    });
  }

  const ACCORDION_KEY = "myinnox1_ai_accordion_state";
  function updateAccordionSummaries() {
    const prefsEl = $("ai-prefs-summary");
    if (prefsEl) {
      const gMap = { fat_loss: t("Fat Loss"), hypertrophy: t("Hypertrophy"), strength: t("Strength"), custom: t("Custom") };
      const sMap = { auto: t("Auto"), ppl_upper: t("PPL+Upper"), upper_lower: t("Upper/Lower"), full_body: t("Full Body") };
      const g = gMap[$("ai-goal").value] || t("Custom");
      const d = t("{n}d/wk", { n: $("ai-days").value });
      const s = sMap[$("ai-split").value] || t("Auto");
      prefsEl.textContent = `${g} · ${d} · ${s}`;
    }
    const bodyEl = $("ai-body-summary");
    if (bodyEl) {
      const latest = bodySnapshots[bodySnapshots.length - 1];
      if (!latest) {
        bodyEl.textContent = t("No snapshot");
      } else {
        const parts = [];
        if (latest.overall.weightKg != null) parts.push(`${Number(latest.overall.weightKg).toFixed(1)} kg`);
        if (latest.overall.bodyFatPct != null) parts.push(`${Number(latest.overall.bodyFatPct).toFixed(1)}% ${t("BF")}`);
        if (latest.overall.skeletalMuscleKg != null) parts.push(`${Number(latest.overall.skeletalMuscleKg).toFixed(1)} kg SMM`);
        bodyEl.textContent = parts.length ? parts.join(" · ") : latest.date;
      }
    }
  }
  function bindAccordions() {
    const cards = [$("ai-card-prefs"), $("ai-card-body"), $("ai-card-autopilot")].filter(Boolean);
    try {
      const saved = JSON.parse(localStorage.getItem(ACCORDION_KEY) || "{}");
      cards.forEach((c) => { if (typeof saved[c.id] === "boolean") c.open = saved[c.id]; });
    } catch (_) {}
    cards.forEach((c) => c.addEventListener("toggle", () => {
      try {
        const state = JSON.parse(localStorage.getItem(ACCORDION_KEY) || "{}");
        state[c.id] = c.open;
        localStorage.setItem(ACCORDION_KEY, JSON.stringify(state));
      } catch (_) {}
    }));
    ["ai-goal", "ai-days", "ai-split"].forEach((id) => {
      const el = $(id);
      if (el) el.addEventListener("change", updateAccordionSummaries);
    });
    updateAccordionSummaries();
  }

  let lastFitdaysRecord = null;
  let lastFitdaysTags = null;
  function renderFitdaysPreview(record, tags) {
    lastFitdaysRecord = record || null;
    lastFitdaysTags = tags || null;
    const box = $("ai-fitdays-preview");
    if (!box) return;
    if (!record || typeof record !== "object") {
      box.hidden = true;
      box.innerHTML = "";
      return;
    }
    const overallDefs = [
      ["Weight", record.weight_kg, "kg", 2],
      ["Body Fat", record.body_fat_pct, "%", 1],
      ["Fat Mass", record.fat_mass_kg, "kg", 2],
      ["Skeletal Muscle", record.skeletal_muscle_kg, "kg", 2],
      ["Muscle Mass", record.muscle_mass_kg, "kg", 2],
      ["Lean Body Mass", record.lean_body_mass_kg, "kg", 2],
      ["BMR", record.bmr_kcal, "kcal", 0],
      ["Visceral Fat", record.visceral_fat, "", 1],
      ["WHR", record.whr, "", 2],
    ];
    const overallHtml = overallDefs
      .filter(([, v]) => v != null && Number.isFinite(Number(v)))
      .map(([label, v, unit, d]) => {
        return `<div class="ai-fitdays-stat"><span>${escapeHtml(t(label))}</span><strong>${Number(v).toFixed(d)}${unit ? ` ${unit}` : ""}</strong></div>`;
      })
      .join("");

    const segs = record.segments || {};
    const segDefs = [
      ["left_arm", "Left Arm"],
      ["right_arm", "Right Arm"],
      ["trunk", "Trunk"],
      ["left_leg", "Left Leg"],
      ["right_leg", "Right Leg"],
    ];
    const mLbl = t("Muscle");
    const fLbl = t("Fat");
    const segHtml = segDefs
      .map(([key, label]) => {
        const s = segs[key] || {};
        if (s.muscle_kg == null && s.fat_kg == null) return "";
        const mTxt = s.muscle_kg != null ? `${mLbl} ${Number(s.muscle_kg).toFixed(2)}kg` : "";
        const fTxt = s.fat_kg != null ? `${fLbl} ${Number(s.fat_kg).toFixed(2)}kg` : "";
        return `<div class="ai-fitdays-seg"><span>${escapeHtml(t(label))}</span><strong>${escapeHtml([mTxt, fTxt].filter(Boolean).join(" / "))}</strong></div>`;
      })
      .filter(Boolean)
      .join("");

    const tagList = Array.isArray(tags) ? tags : (Array.isArray(record.tags) ? record.tags : []);
    const tagsHtml = tagList.length
      ? `<div class="ai-fitdays-tags">${tagList.map((tg) => `<span class="ai-fitdays-tag">${escapeHtml(tg.split("]")[0] + "]")}</span>`).join("")}</div>`
      : "";

    if (!overallHtml && !segHtml) {
      box.hidden = true;
      box.innerHTML = "";
      return;
    }
    box.hidden = false;
    box.innerHTML = `
      <div class="ai-fitdays-head">
        <strong>${escapeHtml(t("Fitdays+ Body Composition"))}</strong>
        <span class="meta">${escapeHtml(record.measured_at || record.date || "")}</span>
      </div>
      ${tagsHtml}
      ${overallHtml ? `<div class="ai-fitdays-overall">${overallHtml}</div>` : ""}
      ${segHtml ? `<div class="ai-fitdays-segments">${segHtml}</div>` : ""}
    `;
  }

  const fitdaysBtn = $("ai-fitdays-upload");
  const fitdaysFile = $("ai-fitdays-file");
  if (fitdaysBtn && fitdaysFile) {
    fitdaysBtn.addEventListener("click", () => fitdaysFile.click());
    fitdaysFile.addEventListener("change", async () => {
      const file = fitdaysFile.files && fitdaysFile.files[0];
      if (!file) return;
      const origLabel = fitdaysBtn.textContent;
      fitdaysBtn.disabled = true;
      fitdaysBtn.textContent = t("⏳ Parsing Fitdays+ Report…");
      $("ai-body-status").textContent = t("⏳ Parsing Fitdays+ screenshot via Gemini…");
      try {
        const fd = new FormData();
        fd.append("image", file);
        const res = await fetch("/api/body-composition/ocr", { method: "POST", body: fd });
        const data = await res.json();
        if (!res.ok || !data.ok) {
          throw new Error(data.error || `HTTP ${res.status}`);
        }
        metricsServerAvailable = true;
        bodySnapshots = normalizeSnapshots(data.snapshots || []);
        bodyTouched = false;
        prefillLatest();
        renderFitdaysPreview(data.record, data.tags);
        renderSnapshotHistory();
        updateAccordionSummaries();
        updateIncludedStatus();
        updatePromptPreview().catch(() => {});
        const rec = data.record || {};
        const parts = [];
        if (rec.weight_kg != null) parts.push(`${t("Weight")} ${rec.weight_kg} kg`);
        if (rec.body_fat_pct != null) parts.push(`${t("Body Fat")} ${rec.body_fat_pct}%`);
        if (rec.skeletal_muscle_kg != null) parts.push(`${t("Skeletal Muscle")} ${rec.skeletal_muscle_kg} kg`);
        const tags = Array.isArray(data.tags) && data.tags.length ? ` · ${data.tags.map((tg) => tg.split("]")[0] + "]").join(" ")}` : "";
        const msg = t("Imported Fitdays+ ({date}){summary}{tags}", {
          date: rec.date || todayISO(),
          summary: parts.length ? `: ${parts.join(" · ")}` : "",
          tags,
        });
        $("ai-body-status").textContent = msg;
        if (typeof toast === "function") toast(msg);
      } catch (e) {
        const errMsg = t("Fitdays+ parse failed: {msg}", { msg: e.message });
        $("ai-body-status").textContent = errMsg;
        if (typeof toast === "function") toast(errMsg, true);
      } finally {
        fitdaysBtn.disabled = false;
        fitdaysBtn.textContent = origLabel;
        fitdaysFile.value = "";
      }
    });
  }

  const copyTplBtn = $("ai-copy-json-tpl");
  const toggleImportBtn = $("ai-toggle-json-import");
  const importBox = $("ai-json-import-box");
  const importText = $("ai-json-import-text");
  const importApplyBtn = $("ai-json-import-apply");
  if (copyTplBtn) {
    copyTplBtn.addEventListener("click", async () => {
      const tpl = {
        date: todayISO(),
        weight_kg: 77.0,
        body_fat_pct: 20.2,
        skeletal_muscle_kg: 35.0,
        left_arm: { muscle_kg: 3.5, fat_kg: 0.8, circumference_cm: 34.0 },
        right_arm: { muscle_kg: 3.5, fat_kg: 0.9, circumference_cm: 34.0 },
        left_leg: { muscle_kg: 10.1, fat_kg: 2.5, thigh_cm: 56.0 },
        right_leg: { muscle_kg: 10.1, fat_kg: 2.5, thigh_cm: 56.0 },
        trunk: { muscle_kg: 26.8, fat_kg: 9.0, chest_cm: 102.0, waist_cm: 86.0 },
      };
      const payload = `Please extract all body composition and circumference measurements from the attached report image(s) and reply with ONLY valid JSON matching this template (use null for any missing value):\n\`\`\`json\n${JSON.stringify(tpl, null, 2)}\n\`\`\``;
      if (await writeClipboard(payload)) {
        $("ai-body-status").textContent = "Template Copied!";
        if (typeof toast === "function") toast("Template Copied!");
      } else {
        $("ai-body-status").textContent = "Clipboard access blocked.";
      }
    });
  }
  if (toggleImportBtn && importBox) {
    toggleImportBtn.addEventListener("click", () => {
      importBox.hidden = !importBox.hidden;
      if (!importBox.hidden && importText) importText.focus();
    });
  }
  if (importApplyBtn && importText) {
    importApplyBtn.addEventListener("click", async () => {
      const found = K.findJson(importText.value || "");
      if (!found || !found.value || typeof found.value !== "object") {
        $("ai-body-status").textContent = "Could not find valid JSON in the pasted text.";
        return;
      }
      const d = found.value;
      const setNum = (el, v) => {
        if (el && v != null && v !== "" && Number.isFinite(Number(v)) && Number(v) > 0) el.value = String(Number(v));
      };
      const setSeg = (seg, metric, v) => setNum(root.querySelector(`[data-segment="${seg}"][data-metric="${metric}"]`), v);

      setNum($("ai-body-weight"), d.weight_kg ?? d.weightKg);
      setNum($("ai-body-fat"), d.body_fat_pct ?? d.bodyFatPct);
      setNum($("ai-body-muscle"), d.skeletal_muscle_kg ?? d.skeletalMuscleKg);

      const la = d.left_arm || d.leftArm || {};
      const ra = d.right_arm || d.rightArm || {};
      const ll = d.left_leg || d.leftLeg || {};
      const rl = d.right_leg || d.rightLeg || {};
      const tr = d.trunk || {};

      setSeg("leftArm", "muscleKg", la.muscle_kg ?? la.muscleKg);
      setSeg("leftArm", "fatKg", la.fat_kg ?? la.fatKg);
      setNum($("ai-circ-arm-left"), la.circumference_cm ?? la.armLeftCm ?? d.arm_left_cm);

      setSeg("rightArm", "muscleKg", ra.muscle_kg ?? ra.muscleKg);
      setSeg("rightArm", "fatKg", ra.fat_kg ?? ra.fatKg);
      setNum($("ai-circ-arm-right"), ra.circumference_cm ?? ra.armRightCm ?? d.arm_right_cm);

      setSeg("leftLeg", "muscleKg", ll.muscle_kg ?? ll.muscleKg);
      setSeg("leftLeg", "fatKg", ll.fat_kg ?? ll.fatKg);
      setNum($("ai-circ-thigh-left"), ll.thigh_cm ?? ll.circumference_cm ?? ll.thighLeftCm ?? d.thigh_left_cm);

      setSeg("rightLeg", "muscleKg", rl.muscle_kg ?? rl.muscleKg);
      setSeg("rightLeg", "fatKg", rl.fat_kg ?? rl.fatKg);
      setNum($("ai-circ-thigh-right"), rl.thigh_cm ?? rl.circumference_cm ?? rl.thighRightCm ?? d.thigh_right_cm);

      setSeg("trunk", "muscleKg", tr.muscle_kg ?? tr.muscleKg);
      setSeg("trunk", "fatKg", tr.fat_kg ?? tr.fatKg);
      setNum($("ai-circ-chest"), tr.chest_cm ?? d.chest_cm ?? d.chestCm);
      setNum($("ai-circ-waist"), tr.waist_cm ?? d.waist_cm ?? d.waistCm);

      bodyTouched = true;
      const snapDate = /^\d{4}-\d{2}-\d{2}$/.test(String(d.date || "").trim()) ? String(d.date).trim() : todayISO();
      await saveSnapshot(snapDate);
      if (importBox) importBox.hidden = true;
      importText.value = "";
    });
  }

  const apEnabled = $("ai-ap-enabled"), apProvider = $("ai-ap-provider"), apModel = $("ai-ap-model"),
    apEndpoint = $("ai-ap-endpoint"), apKey = $("ai-ap-key"), apWebhook = $("ai-ap-webhook"),
    apSave = $("ai-ap-save"), apTest = $("ai-ap-test"), apStatus = $("ai-ap-status"), apSummary = $("ai-autopilot-summary");
  const apProgress = $("ai-ap-progress");
  let apPollTimer = null;

  function renderApProgressCard(st) {
    if (!apProgress || !st || st.step === "idle") {
      if (apProgress) apProgress.hidden = true;
      return;
    }
    apProgress.hidden = false;
    const isStale = Boolean(st.running && Number(st.elapsed_sec || 0) > 600);
    const isDone = !st.running && st.step === "completed";
    const isErr = (!st.running && st.step === "failed") || isStale;
    apProgress.className = `ap-progress-card${isDone ? " is-done" : ""}${isErr ? " is-error" : ""}`;
    const pct = Math.max(0, Math.min(100, Number(st.progress || 0)));
    const modelStr = st.active_model ? ` · ${st.active_model}` : "";
    const rawElapsed = Number(st.elapsed_sec);
    const elapsedStr = st.elapsed_sec != null && Number.isFinite(rawElapsed) && rawElapsed >= 0 && rawElapsed <= 86400
      ? `${rawElapsed.toFixed(0)}s`
      : "";
    const statusMsg = isStale
      ? t("⚠️ Stale background task detected (timed out). Please re-trigger or wait for auto-reset.")
      : (st.message || st.error || "");
    apProgress.innerHTML = `
      <div class="ap-progress-head">
        <span class="ap-progress-title">${escapeHtml(t(isDone ? "Auto-Pipeline Completed" : (isErr ? "Auto-Pipeline Failed" : "Auto-Pipeline Running")))} (${pct}%)</span>
        <span class="ap-progress-meta">${elapsedStr}${modelStr}</span>
      </div>
      <div class="ap-progress-bar-track"><div class="ap-progress-bar-fill" style="width:${pct}%"></div></div>
      <div class="ap-progress-msg">${escapeHtml(statusMsg)}</div>
    `;
  }

  async function pollAutopilotStatusOnce() {
    if (!apProgress) return;
    try {
      const res = await fetch("/api/autopilot/status", { cache: "no-store" });
      if (!res.ok) return;
      const st = await res.json();
      renderApProgressCard(st);
      const isStale = Boolean(st.running && Number(st.elapsed_sec || 0) > 600);
      if (st.running && !isStale) {
        if (!apPollTimer) apPollTimer = setInterval(pollAutopilotStatusOnce, 1000);
      } else if (apPollTimer) {
        clearInterval(apPollTimer);
        apPollTimer = null;
        if (st.step === "completed") {
          if (window.PlannerUI && window.PlannerUI._state && window.PlannerUI._state.lib) {
            window.PlannerUI._state.lib.custom = null;
          }
          if (typeof window.loadPrograms === "function") window.loadPrograms();
          updatePromptPreview().catch(() => {});
        }
      }
    } catch (_) {}
  }
  function updateAutopilotSummary() {
    if (!apSummary || !apEnabled || !apProvider) return;
    const p = apProvider.value === "gemini" ? "Gemini" : t("Custom LLM");
    apSummary.textContent = `${p} · ${t(apEnabled.checked ? "Enabled" : "Paused")}`;
  }
  async function loadAutopilotConfig() {
    if (!apEnabled) return;
    try {
      const res = await fetch("/api/autopilot/config", { cache: "no-store" });
      if (!res.ok) return;
      const cfg = await res.json();
      apEnabled.checked = cfg.enabled !== false;
      apProvider.value = cfg.provider === "custom" ? "custom" : "gemini";
      apModel.value = cfg.model || "gemini-2.5-pro";
      apEndpoint.value = cfg.endpoint || "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions";
      apKey.value = cfg.apiKey || "";
      apWebhook.value = cfg.webhookUrl || "";
      if ($("ai-ap-local-url")) $("ai-ap-local-url").value = cfg.localFallbackUrl || "";
      if ($("ai-ap-local-model")) $("ai-ap-local-model").value = cfg.localFallbackModel || "";
      updateAutopilotSummary();
    } catch (_) {}
  }
  if (apProvider) {
    apProvider.addEventListener("change", () => {
      if (apProvider.value === "gemini") {
        apEndpoint.value = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions";
        if (!apModel.value || apModel.value === "qwen2.5:14b" || apModel.value === "gemini-3.5-flash-lite" || apModel.value === "gemini-2.5-flash" || apModel.value === "gemini-4-hydrogen") {
          apModel.value = "gemini-2.5-pro";
        }
      } else {
        if (apEndpoint.value.includes("generativelanguage.googleapis.com")) {
          apEndpoint.value = "http://localhost:1234/v1/chat/completions";
        }
      }
      updateAutopilotSummary();
    });
  }
  if (apEnabled) apEnabled.addEventListener("change", updateAutopilotSummary);
  if (apSave) {
    apSave.addEventListener("click", async () => {
      apSave.disabled = true;
      try {
        const res = await fetch("/api/autopilot/config", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            enabled: apEnabled.checked,
            provider: apProvider.value,
            model: apModel.value.trim(),
            endpoint: apEndpoint.value.trim(),
            apiKey: apKey.value.trim(),
            webhookUrl: apWebhook.value.trim(),
            localFallbackUrl: ($("ai-ap-local-url") && $("ai-ap-local-url").value.trim()) || "",
            localFallbackModel: ($("ai-ap-local-model") && $("ai-ap-local-model").value.trim()) || "",
          }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
        apKey.value = data.apiKey || "";
        updateAutopilotSummary();
        if (apStatus) apStatus.textContent = t("Auto-Pilot settings saved.");
        if (typeof toast === "function") toast(t("Auto-Pilot settings saved."));
      } catch (e) {
        if (apStatus) apStatus.textContent = t("Could not save: {msg}", { msg: e.message });
      } finally {
        apSave.disabled = false;
      }
    });
  }
  if (apTest) {
    apTest.addEventListener("click", async () => {
      apTest.disabled = true;
      if (apStatus) apStatus.textContent = t("Testing API connection…");
      try {
        const res = await fetch("/api/autopilot/test", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            endpoint: apEndpoint.value.trim(),
            model: apModel.value.trim(),
            apiKey: apKey.value.trim(),
          }),
        });
        const data = await res.json();
        if (data.ok) {
          if (apStatus) apStatus.textContent = t("Connected! Reply: {reply}", { reply: data.reply });
          if (typeof toast === "function") toast(t("Gemini / LLM API connected!"));
        } else {
          if (apStatus) apStatus.textContent = t("Test failed: {msg}", { msg: data.error });
          if (typeof toast === "function") toast(t("API Test failed: {msg}", { msg: data.error }), true);
        }
      } catch (e) {
        if (apStatus) apStatus.textContent = t("Test failed: {msg}", { msg: e.message });
      } finally {
        apTest.disabled = false;
      }
    });
  }

  if (window.I18N && Array.isArray(I18N.onChange)) {
    I18N.onChange.push(() => {
      updateAccordionSummaries();
      updateAutopilotSummary();
      updateIncludedStatus();
      renderSnapshotHistory();
      if (lastFitdaysRecord) renderFitdaysPreview(lastFitdaysRecord, lastFitdaysTags);
      pollAutopilotStatusOnce();
    });
  }

  prefillLatest();
  renderSnapshotHistory();
  bindBodyMap();
  bindAccordions();
  loadAutopilotConfig();
  metricsSyncPromise = syncSnapshots().then(() => updateAccordionSummaries());
  loadPreferences().then(() => updateAccordionSummaries());
  window.AICoachUI = {
    show: () => { updatePromptPreview().catch(() => {}); pollAutopilotStatusOnce(); },
    refresh: () => updatePromptPreview().catch(() => {}),
    refreshTelemetry: () => { telemetryPromise = null; updatePromptPreview().catch(() => {}); },
    relang: () => { actionPromise = null; historyPromise = null; historyData = null; },
    snapshots: () => bodySnapshots.slice(),
  };
})();
