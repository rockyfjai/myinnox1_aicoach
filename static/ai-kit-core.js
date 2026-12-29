/* AI kit - pure logic (no DOM). Browser global `AIKitCore`, Node module.exports.
   1. Library export for AI: names instead of numeric codes (libraryForAI, libraryTable).
   2. The prompt / format guide (one versioned constant, buildPrompt, buildGuide).
   3. Format `myinnox1-routines` v1: parseRoutines validates what an AI wrote and
      hydrates the heavy step fields from the library (hydrateStep), producing the
      same step object as addStepFromAction() in app.js. The result is a portable
      program that goes through ProgramIOCore.toSaveBody() like any other import.
   Weights in this format are plain kg whatever the account unit; they are stored
   as tenths of a kg (sideWeight = round(kg * 10)). Errors are codes + params so
   the screen can translate them; errorText() renders them in English (also what
   "Copy errors for AI" pastes back into the chat). */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.AIKitCore = api;
})(typeof self !== "undefined" ? self : this, function () {
  const FORMAT = "myinnox1-routines";
  const FORMAT_VERSION = 2;
  const LIBRARY_FORMAT = "myinnox1-library";
  const PROMPT_VERSION = 4;

  // Provisional caps (issue #10, open item 2: machine limits not confirmed).
  const LIMITS = {
    routines: [1, 7], sets: [1, 10], reps: [1, 100], seconds: [5, 600], restSeconds: [0, 300],
    weightKg: [0, 300], // upper bound is only a sanity check, not a machine limit
    nameLength: 60, descriptionLength: 300, // the editor has no limit; keeps names readable in the program list
  };
  const L = LIMITS;
  const DEFAULT_REST = 30;
  const WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
  const LEVELS = ["beginner", "intermediate", "advanced"];
  const GOALS = {
    fat_loss: "Fat Loss & Muscle Retention: 5 exercises per session (~45-50 min), high mechanical tension, Eccentric/Chains on heavy compounds, strict Double Progression.",
    hypertrophy: "Hypertrophy & Size: accumulate 8-12 RM compound / 10-16 RM isolation volume, include isolation pump work, and give extra focus to side/rear delts and arms.",
    strength: "Strength & Overload: use heavy 4-8 RM compound loads, 120-180 seconds compound rest, avoid Drop Sets, and emphasize heavy Eccentric (mode 1) and Chains (mode 2).",
    custom: "Custom Goal Only: follow the user's custom notes as the goal. If no goal is stated there, ask for the goal before designing the plan.",
  };
  const SPLITS = {
    auto: "Auto / best for goal: choose the split structure you judge most effective for the selected goal and schedule.",
    ppl_upper: "Preference: Push / Pull / Legs / Upper / Shoulders-Arms split. Adapt the split to the selected number of days and goal.",
    upper_lower: "Preference: Upper / Lower split. Adapt the split to the selected number of days and goal.",
    full_body: "Preference: Full Body split. Adapt the split to the selected number of days and goal.",
  };
  const BODY_SEGMENTS = [
    ["rightArm", "Right Arm", "arm"], ["leftArm", "Left Arm", "arm"], ["trunk", "Trunk", "trunk"],
    ["rightLeg", "Right Leg", "leg"], ["leftLeg", "Left Leg", "leg"],
  ];
  // list name in the AI format -> [program list, stage]. Stages: official programs keep
  // warm-up steps at stage 1 and stretch steps at stage 3 (see courses-core.js stepsOf);
  // main steps are stage 2 (what the editor creates). Documented in docs/ai-export-impl-notes.md.
  const LISTS = {
    warmUp: { target: "warmUpStepList", stage: 1 },
    main: { target: "mainStepList", stage: 2 },
    cooldown: { target: "relaxStepList", stage: 3 },
  };
  const TYPE_NAMES = { 1: "stretch", 2: "warmup", 3: "strength" };
  const PART_NAMES = { 1: "chest", 2: "shoulder", 3: "back", 4: "arm", 5: "hips", 6: "legs", 7: "abdomen", 8: "full-body" };
  const LOAD_NAMES = { 0: "none", 1: "per_side", 2: "combined" };

  const isObj = (v) => v !== null && typeof v === "object" && !Array.isArray(v);
  const absent = (v) => v === undefined || v === null;
  const isInt = (v, [lo, hi]) => typeof v === "number" && Number.isInteger(v) && v >= lo && v <= hi;
  const ymd = (d) => new Date(d).toISOString().slice(0, 10);

  // ---------- A. library for AI ----------
  function partsOf(a) {
    const v = a && a.muscleParts;
    const arr = Array.isArray(v) ? v : String(v == null ? "" : v).split(",");
    return arr.map((s) => PART_NAMES[String(s).trim()]).filter(Boolean);
  }

  // raw /action/list item -> compact entry. Missing level / sideNum (older fixtures) default to
  // beginner / none; the real API always sends them.
  function toAIAction(a) {
    return {
      id: a.id,
      name: String(a.name == null ? "" : a.name).replace(/\s+/g, " ").trim(),
      type: TYPE_NAMES[a.actionType] || "strength",
      level: LEVELS[(Number(a.level) || 1) - 1] || "beginner",
      bodyParts: partsOf(a),
      load: LOAD_NAMES[a.sideNum == null ? 0 : a.sideNum] || "none",
      measure: Number(a.countType) === 2 ? "seconds" : "reps",
      custom: !!a.custom,
    };
  }

  // actions: raw items (built-in + custom). Stable order by id; no URLs or long texts.
  function libraryForAI(actions, opts = {}) {
    const includeCustom = opts.includeCustom !== false;
    const seen = new Set();
    const list = (Array.isArray(actions) ? actions : [])
      .filter((a) => a && Number.isInteger(a.id) && (includeCustom || !a.custom) && !seen.has(a.id) && seen.add(a.id))
      .map(toAIAction)
      .sort((x, y) => x.id - y.id);
    const out = {
      format: LIBRARY_FORMAT, formatVersion: 1, language: opts.lang || "en",
      exportedAt: new Date(opts.now ?? Date.now()).toISOString(), actions: list,
    };
    if (Array.isArray(opts.verifiedTelemetry) && opts.verifiedTelemetry.length) {
      out.verifiedTelemetry = opts.verifiedTelemetry;
    }
    return out;
  }

  const cell = (s) => String(s).replace(/\s*[|\r\n]+\s*/g, " ").trim();
  // entries: libraryForAI(...).actions
  function libraryTable(entries) {
    const rows = entries.map((e) => [e.id, cell(e.name), e.type, e.level, e.bodyParts.join(","), e.load, e.measure].join(" | "));
    return ["id | name | type | level | parts | load | measure", ...rows].join("\n");
  }

  const libraryFilename = (lang, now = Date.now()) => `myinnox1-library-${lang || "en"}-${ymd(now)}.json`;
  const guideFilename = (now = Date.now()) => `myinnox1-routines-guide-${ymd(now)}.md`;

  // ---------- B/C. prompt ----------
  function stepFor(e, extra = {}) {
    const s = { actionId: e.id, sets: 1 };
    if (e.measure === "seconds") s.seconds = 30; else s.reps = 12;
    return Object.assign(s, extra);
  }

  // A complete example built from the actual library, so it always parses against it.
  function buildExample(entries) {
    const by = (f) => entries.filter(f);
    const warm = by((e) => e.type === "warmup")[0] || by((e) => e.type === "stretch")[0];
    const cool = by((e) => e.type === "stretch")[0] || warm;
    const strength = by((e) => e.type === "strength");
    const loaded = strength.filter((e) => e.measure === "reps" && e.load !== "none");
    const mains = [];
    if (loaded[0]) mains.push(stepFor(loaded[0], { sets: 4, reps: 8, restSeconds: 90, weightKg: 20, mode: 1 }));
    if (loaded[1]) mains.push(stepFor(loaded[1], { sets: 3, reps: 12, restSeconds: 60, weightKg: 12.5, mode: 0, modeParam: "{}" }));
    const plainReps = strength.find((e) => e.measure === "reps" && e.load === "none");
    if (plainReps) mains.push(stepFor(plainReps, { sets: 3, reps: 15 }));
    const timed = strength.find((e) => e.measure === "seconds");
    if (timed) mains.push(stepFor(timed, { sets: 3, seconds: 40, restSeconds: 45 }));
    if (!mains.length && strength[0]) mains.push(stepFor(strength[0]));
    const r1 = { name: "Upper body A", description: "Chest, back and arms. About 40 min.", level: "intermediate" };
    if (warm) r1.warmUp = [stepFor(warm, { sets: 1 })];
    r1.main = mains;
    if (cool) r1.cooldown = [stepFor(cool, { sets: 1 })];
    const r2 = { name: "Lower body A", level: "intermediate", main: strength.length ? [stepFor(strength[2] || strength[0], { sets: 3 })] : mains.slice(0, 1) };
    return {
      format: FORMAT, formatVersion: FORMAT_VERSION,
      routines: [r1, r2],
      schedule: [{ weekday: "mon", routine: r1.name }, { weekday: "thu", routine: r1.name }, { weekday: "wed", routine: r2.name }],
    };
  }

  function computeVbtFromPeaks(peaks) {
    const mcvs = (Array.isArray(peaks) ? peaks : [])
      .filter((p) => p && !p.artifact)
      .map((p) => Number(p && (p.mcv != null ? p.mcv : p.concentric_vel) || 0))
      .filter((v) => v > 0);
    if (!mcvs.length) return { vlPct: null, bestMcv: 0, minMcv: 0 };
    const bestMcv = Math.round(Math.max(...mcvs));
    const minMcv = Math.round(Math.min(...mcvs));
    if (mcvs.length < 2) return { vlPct: null, bestMcv, minMcv };
    const vlPct = bestMcv > 0 ? Math.round(Math.max(0, ((bestMcv - minMcv) / bestMcv) * 100) * 10) / 10 : null;
    return { vlPct, bestMcv, minMcv };
  }

  function summarizeTelemetry(cleanSessions) {
    const sessions = Array.isArray(cleanSessions) ? cleanSessions : [];
    const byKey = new Map();
    for (const sess of sessions) {
      if (!sess || !Array.isArray(sess.sets)) continue;
      const date = String(sess.date || "").slice(0, 10);
      for (const s of sess.sets) {
        if (!s || (!s.actionId && !s.action_name)) continue;
        const aid = s.actionId != null ? Number(s.actionId) : null;
        const name = String(s.action_name || "").trim();
        const mode = Number.isInteger(Number(s.mode)) ? Number(s.mode) : 0;
        const key = `${aid && aid > 0 ? aid : name.toLowerCase()}|${mode}`;
        if (!byKey.has(key)) byKey.set(key, []);
        byKey.get(key).push({ ...s, date });
      }
    }

    const result = new Map();
    for (const [key, rawSets] of byKey) {
      const sets = rawSets.filter((x) => Number(x.tut_sec != null ? x.tut_sec : (x.duration_s || 0)) <= 120);
      if (!sets.length) continue;
      const sorted = [...sets].sort((a, b) => String(a.date).localeCompare(String(b.date)) || String(a.start_time || "").localeCompare(String(b.start_time || "")));
      const dates = [...new Set(sorted.map((x) => x.date))];
      for (let di = 0; di < dates.length; di++) {
        const curDate = dates[di];
        const rawLatest = sorted.filter((x) => x.date === curDate);
        const nonFailed = rawLatest.filter((x, idx) => {
          const xw = Number(x.weight_kg || 0);
          const xr = Number(x.reps || 0);
          return !(xr <= 5 && xw > 0 && rawLatest.slice(idx + 1).some((y) => Number(y.weight_kg || 0) < xw - 0.1));
        });
        const baseLatest = nonFailed.length ? nonFailed : rawLatest;
        const maxWDay = Math.max(0, ...baseLatest.map((x) => Number(x.weight_kg || 0)));
        const filteredLatest = baseLatest.filter((x, idx) => !(
          baseLatest.length > 1 && maxWDay > 0 && Number(x.weight_kg || 0) > 0 && Number(x.weight_kg || 0) <= maxWDay * 0.70 &&
          baseLatest.slice(idx + 1).some((y) => Number(y.weight_kg || 0) > Number(x.weight_kg || 0))
        ));
        const latestSets = filteredLatest.length ? filteredLatest : baseLatest;
        const prevSets = sorted.filter((x) => x.date < curDate);
        const avg = (arr) => arr.length ? arr.reduce((a, b) => a + b, 0) / arr.length : 0;

        const lastSet = latestSets[latestSets.length - 1];
        const latestW = Math.round(Number(lastSet.weight_kg || 0) * 10) / 10;
        const avgVelLatest = avg(latestSets.map((x) => Number(x.avg_vel || 0)).filter((v) => v > 0));
        // Same-weight cross-day velocity comparison ONLY
        const avgVelPrev = avg(
          prevSets
            .filter((x) => latestW > 0 && Math.round(Number(x.weight_kg || 0) * 10) / 10 === latestW)
            .map((x) => Number(x.avg_vel || 0))
            .filter((v) => v > 0)
        );
        const maxL = Math.max(0, ...latestSets.map((x) => Number(x.max_rom_l || 0)).filter((v) => v <= 1000));
        const maxR = Math.max(0, ...latestSets.map((x) => Number(x.max_rom_r || 0)).filter((v) => v <= 1000));
        let rawPeakRom = Math.max(maxL, maxR);
        // Abnormal ROM protection (< 200mm): fall back to latest historical valid ROM >= 200mm
        if (rawPeakRom < 200) {
          const validHistRoms = sorted
            .filter((x) => x.date <= curDate)
            .map((x) => Math.max(Number(x.max_rom_l || 0), Number(x.max_rom_r || 0)))
            .filter((r) => r >= 200 && r <= 1000);
          rawPeakRom = validHistRoms.length ? validHistRoms[validHistRoms.length - 1] : 0;
        }
        const suggestedTl3 = rawPeakRom >= 200 ? Math.max(200, Math.min(800, Math.round((rawPeakRom * 0.99) / 10) * 10)) : null;

        let vlPct = null, bestMcv = 0, minMcv = 0;
        for (let i = latestSets.length - 1; i >= 0; i--) {
          const x = latestSets[i];
          const bv = Number(x.best_rep_mcv || x.best_mcv_mm_s || 0);
          const mv = Number(x.min_rep_mcv || x.last_rep_mcv || x.last_mcv_mm_s || 0);
          if (x.velocity_loss_pct != null && bv > 0 && mv > 0) {
            vlPct = Number(x.velocity_loss_pct);
            bestMcv = Math.round(bv);
            minMcv = Math.round(mv);
            break;
          }
          if (Number(x.reps || 0) >= 2 && Array.isArray(x.peaks) && x.peaks.length >= 2) {
            const vbt = computeVbtFromPeaks(x.peaks);
            if (vbt.vlPct != null && vbt.bestMcv > 0) {
              vlPct = vbt.vlPct;
              bestMcv = vbt.bestMcv;
              minMcv = vbt.minMcv;
              break;
            }
          }
        }

        const rests = latestSets.map((x) => x.rest_since_prev_sec).filter((r) => r != null && Number.isFinite(Number(r))).map(Number);
        const avgRest = rests.length ? Math.round(avg(rests)) : null;
        const avgTut = Math.round(avg(latestSets.map((x) => Number(x.tut_sec || 0))));
        const maxPauseCount = Math.max(0, ...latestSets.map((x) => Number(x.pause_count || 0)));
        const maxPauseSec = Math.max(0, ...latestSets.map((x) => Number(x.max_pause_sec || 0)));

        const lrNotes = [];
        const asymSet = latestSets.find((x) => {
          const l = Number(x.max_rom_l || 0), r = Number(x.max_rom_r || 0), m = Math.max(l, r);
          if (Math.min(l, r) < 50) return false;
          const isUni = Boolean(x.is_unilateral || (l >= 80 && r < 50) || (r >= 80 && l < 50));
          if (isUni) return false;
          return m > 0 && Math.abs(l - r) / m > 0.10;
        });
        if (asymSet) {
          const l = Number(asymSet.max_rom_l || 0), r = Number(asymSet.max_rom_r || 0);
          const diffPct = ((Math.abs(l - r) / Math.max(l, r)) * 100).toFixed(1);
          lrNotes.push(`(L/R ROM diff ${diffPct}%)`);
        }

        const velTxt = (avgVelPrev > 0 && latestW > 0) ? `${Math.round(avgVelLatest)}mm/s (prev @${latestW}kg: ${Math.round(avgVelPrev)}mm/s)` : `${Math.round(avgVelLatest)}mm/s`;
        const vlTxt = (vlPct != null && bestMcv > 0 && minMcv > 0) ? `, VL ${vlPct.toFixed(1)}% (MCV ${bestMcv}→${minMcv}mm/s)` : "";
        const pauseTxt = maxPauseCount > 0 ? `, Intra-Set Pauses: ${maxPauseCount} (max ${maxPauseSec.toFixed(1)}s)` : "";
        let romTxt = suggestedTl3 != null ? ` [Actual Max ROM: ${rawPeakRom}mm -> set kgTL3: ${suggestedTl3}]` : "";
        if (suggestedTl3 != null && key.endsWith("|2") && suggestedTl3 < 500) {
          const effPct = Math.round((rawPeakRom / 500) * 100);
          romTxt += ` [Chains ROM note: measured peak ROM ${rawPeakRom}mm (~${effPct}% of 500mm stroke); set kgTL3: ${suggestedTl3}]`;
        }
        const eccs = latestSets.map((x) => Number(x.avg_eccentric_sec || 0)).filter((v) => v > 0);
        const cons = latestSets.map((x) => Number(x.avg_concentric_sec || 0)).filter((v) => v > 0);
        const tempoTxt = (eccs.length && cons.length) ? `, Tempo ${avg(eccs).toFixed(1)}s↓/${avg(cons).toFixed(1)}s↑` : "";
        const perSetItems = latestSets.map((x, idx) => {
          const sr = Number(x.reps || 0);
          const sw = Math.round(Number(x.weight_kg || 0) * 10) / 10;
          const swStr = sw > 0 ? `${sw}kg` : "--";
          let svl = x.velocity_loss_pct != null ? Number(x.velocity_loss_pct) : null;
          let sbm = Math.round(Number(x.best_rep_mcv || x.best_mcv_mm_s || 0));
          let smm = Math.round(Number(x.min_rep_mcv || x.last_rep_mcv || x.last_mcv_mm_s || 0));
          if ((svl == null || sbm <= 0 || smm <= 0) && sr >= 2 && Array.isArray(x.peaks) && x.peaks.length >= 2) {
            const vbt = computeVbtFromPeaks(x.peaks);
            if (vbt.vlPct != null && vbt.bestMcv > 0) { svl = vbt.vlPct; sbm = vbt.bestMcv; smm = vbt.minMcv; }
          }
          const secc = Number(x.avg_eccentric_sec || 0);
          const scon = Number(x.avg_concentric_sec || 0);
          const sm = [];
          if (svl != null && sbm > 0 && smm > 0) sm.push(`VL ${Math.round(svl)}%, MCV ${sbm}→${smm}`);
          else if (Number(x.avg_vel || 0) > 0) sm.push(`Avg ${Math.round(Number(x.avg_vel))}`);
          if (secc > 0 && scon > 0) sm.push(`${secc.toFixed(1)}s↓/${scon.toFixed(1)}s↑`);
          return `S${idx + 1} ${sr}x${swStr}${sm.length ? ` (${sm.join(", ")})` : ""}`;
        });
        const perSetTxt = perSetItems.length ? ` | Sets: ${perSetItems.join(" | ")}` : "";
        const lrTxt = lrNotes.length ? " " + lrNotes.join(" ") : "";
        const summaryText = `Telemetry (${curDate}): Max ROM ${maxL}/${maxR}mm${lrTxt}, ROM Drop-off ${Number(lastSet.rom_dropoff_pct || 0).toFixed(1)}%${vlTxt}, Avg Vel ${velTxt}${tempoTxt}, TUT ${avgTut}s, Actual Rest ${avgRest != null ? avgRest + "s" : "--"}${pauseTxt}${perSetTxt}${romTxt}`;
        const entry = {
          date: curDate,
          max_rom_l: maxL,
          max_rom_r: maxR,
          actual_max_rom: rawPeakRom,
          suggested_tl3: suggestedTl3,
          rom_dropoff_pct: Number(lastSet.rom_dropoff_pct || 0),
          avg_vel: Math.round(avgVelLatest),
          velocity_loss_pct: vlPct,
          best_rep_mcv: bestMcv,
          min_rep_mcv: minMcv,
          tut_sec: avgTut,
          actual_rest_sec: avgRest,
          tags: [],
          summaryText,
        };
        result.set(`${key}|${curDate}`, entry);
        if (di === dates.length - 1) result.set(key, entry);
      }
    }
    return result;
  }

  // Compact progressive-overload context from ExerciseProgressUI.exportAll().
  // Accepts only loaded strength history and folds multiple workouts on the same date together.
  const EXCLUDED_PROMPT_IDS = new Set([509, 646, 575, 602]);
  const EXCLUDED_STRENGTH_PATTERNS = ["alternating", "hip thrust", "lying fly", "lying rope crunch"];
  const EXCLUDED_BW_PREFIXES = ["mat ", "double loop", "single loop"];
  function wantsExcludeAlternating(notes) {
    const n = String(notes || "").toLowerCase();
    return ["not prefer alternating", "no alternating", "avoid alternating", "dislike alternating", "exclude alternating", "不喜歡 alternating", "不要 alternating", "排除 alternating", "避免交替"].some((c) => n.includes(c));
  }
  function slimLibraryForPrompt(entries, opts = {}) {
    const exAlt = wantsExcludeAlternating(opts.customNotes);
    const warmups = [], stretches = [], strengths = [];
    for (const e of entries) {
      if (e.type === "warmup") { if (warmups.length < 8) warmups.push(e); }
      else if (e.type === "stretch") { if (stretches.length < 8) stretches.push(e); }
      else {
        const nl = String(e.name || "").toLowerCase();
        if (EXCLUDED_PROMPT_IDS.has(e.id) || e.load === "none") continue;
        if (EXCLUDED_BW_PREFIXES.some((p) => nl.startsWith(p))) continue;
        if (EXCLUDED_STRENGTH_PATTERNS.some((p) => nl.includes(p))) continue;
        if (exAlt && nl.includes("alternating")) continue;
        strengths.push(e);
      }
    }
    return [...warmups, ...stretches, ...strengths].sort((a, b) => a.id - b.id);
  }

  function summarizeHistory(payload, cleanSessions, opts = {}) {
    const exAlt = wantsExcludeAlternating(opts.customNotes);
    const rows = payload && Array.isArray(payload.exercises) ? payload.exercises : [];
    const telMap = summarizeTelemetry(cleanSessions);
    const entries = [];
    for (const ex of rows) {
      const id = Number(ex && ex.actionId);
      const name = String(ex && ex.name || "").replace(/[|\r\n]+/g, " ").trim();
      const nl = name.toLowerCase();
      if (!(id > 1) || !name || ex.side_mode === "none") continue;
      if (EXCLUDED_PROMPT_IDS.has(id) || EXCLUDED_STRENGTH_PATTERNS.some((p) => nl.includes(p))) continue;
      if (exAlt && nl.includes("alternating")) continue;
      const groups = new Map();
      for (const h of Array.isArray(ex.history) ? ex.history : []) {
        const date = String(h && h.date || "").slice(0, 10);
        if (!/^\d{4}-\d{2}-\d{2}$/.test(date)) continue;
        for (const s of Array.isArray(h.sets) ? h.sets : []) {
          const load = Number(s && s.load_per_cable_kg), reps = Number(s && s.reps);
          if (!(load > 0) || !(reps > 0)) continue;
          const rawMode = s.powerMode !== undefined ? s.powerMode : (s.mode ?? s.trainMode ?? s.train_mode ?? s.resistanceMode);
          const parsedMode = rawMode == null || rawMode === "" ? 0 : Number(rawMode);
          const mode = Number.isInteger(parsedMode) && parsedMode >= 0 && parsedMode <= 3 ? parsedMode : 0;
          if (!groups.has(mode)) groups.set(mode, new Map());
          const sessions = groups.get(mode);
          if (!sessions.has(date)) sessions.set(date, []);
          sessions.get(date).push({ load, reps });
        }
      }
      for (const [mode, sessions] of groups) {
        const ordered = [...sessions].sort((a, b) => a[0].localeCompare(b[0]));
        if (!ordered.length) continue;
        const filterFailedTrials = (sets) => {
          if (sets.length <= 1) return sets;
          const kept = sets.filter((s, i) => !(s.reps <= 5 && sets.slice(i + 1).some((s2) => s2.load < s.load - 0.1)));
          return kept.length ? kept : sets;
        };
        const cleanedOrdered = ordered.map(([date, sets]) => [date, filterFailedTrials(sets)]);
        const effAll = [];
        for (const [date, sets] of cleanedOrdered) for (const s of sets) if (s.reps >= 6) effAll.push({ ...s, date });
        const pool = effAll.length ? effAll : cleanedOrdered.flatMap(([date, sets]) => sets.map((s) => ({ ...s, date })));
        let peak = null;
        for (const s of pool) {
          if (!peak || s.load > peak.load || (s.load === peak.load && (s.reps > peak.reps || (s.reps === peak.reps && s.date > peak.date)))) peak = s;
        }
        const [latestDate, latestSets] = ordered[ordered.length - 1];
        const latestCleaned = cleanedOrdered[cleanedOrdered.length - 1][1];
        const latestEff = latestCleaned.filter((s) => s.reps >= 6);
        const baselinePool = (latestEff.length ? latestEff : latestCleaned).map((s) => s.load);
        let workingBaseline = peak.load;
        if (baselinePool.length === 1) workingBaseline = baselinePool[0];
        else if (baselinePool.length === 2) workingBaseline = baselinePool[baselinePool.length - 1];
        else if (baselinePool.length >= 3) {
          const sortedW = [...baselinePool].sort((a, b) => a - b);
          const mid = Math.floor(sortedW.length / 2);
          workingBaseline = sortedW.length % 2 ? sortedW[mid] : Math.round(((sortedW[mid - 1] + sortedW[mid]) / 2) * 10) / 10;
        }
        const latestMax = (sets) => Math.max(...sets.map((s) => s.load));
        const lastThree = ordered.slice(-3);
        let plateau = lastThree.length === 3;
        for (let i = 1; plateau && i < lastThree.length; i++) plateau = latestMax(lastThree[i][1]) <= latestMax(lastThree[i - 1][1]);
        const setsSummary = latestSets.map((s) => `${s.reps}x${s.load}kg`).join(", ");
        const modeName = ["Standard", "Eccentric", "Chains", "Speed"][mode];
        const tel = telMap.get(`${id}|${mode}|${latestDate}`) || telMap.get(`${name.toLowerCase()}|${mode}|${latestDate}`);
        let telNote = "";
        if (tel && tel.date === latestDate) {
          telNote = ` | ${tel.summaryText}`;
          if (String(ex.side_mode || "") === "per_side" || String(ex.side_mode || "") === "per-side") {
            telNote = telNote.replace(/\s*\(L\/R ROM diff [^)]+\)/g, "");
          }
        }
        entries.push({ id, mode, line: `${id} | ${name} | ${String(ex.side_mode || "unknown")} | ${modeName} | Peak: ${peak.load}kg x ${peak.reps} (${peak.date}) | Working Baseline: ${workingBaseline}kg | Latest (${latestDate}): ${setsSummary}${telNote}` });
      }
    }
    return entries.sort((a, b) => a.id - b.id || a.mode - b.mode).map((e) => e.line);
  }

  const metricValue = (v) => v === "" || v == null || !Number.isFinite(Number(v)) || Number(v) <= 0 ? null : Number(v);
  const validISODate = (v) => /^\d{4}-\d{2}-\d{2}$/.test(String(v || ""));
  function snapshotFromValues(date, overall = {}, segments = {}, circumferences = {}) {
    if (!validISODate(date)) return null;
    const o = {
      weightKg: metricValue(overall.weightKg), bodyFatPct: metricValue(overall.bodyFatPct),
      skeletalMuscleKg: metricValue(overall.skeletalMuscleKg),
    };
    const segs = {};
    for (const [key] of BODY_SEGMENTS) {
      const value = segments[key] || {};
      segs[key] = { muscleKg: metricValue(value.muscleKg), fatKg: metricValue(value.fatKg) };
    }
    const circs = {
      waistCm: metricValue(circumferences.waistCm), chestCm: metricValue(circumferences.chestCm),
      armLeftCm: metricValue(circumferences.armLeftCm ?? circumferences.armCm),
      armRightCm: metricValue(circumferences.armRightCm ?? circumferences.armCm),
      thighLeftCm: metricValue(circumferences.thighLeftCm ?? circumferences.thighCm),
      thighRightCm: metricValue(circumferences.thighRightCm ?? circumferences.thighCm),
    };
    const hasData = Object.values(o).some((v) => v != null) || Object.values(segs).some((s) => s.muscleKg != null || s.fatKg != null) || Object.values(circs).some((v) => v != null);
    return hasData ? { date: String(date), overall: o, segments: segs, circumferences: circs } : null;
  }
  function upsertBodySnapshot(snapshots, snapshot) {
    const clean = snapshot && snapshotFromValues(snapshot.date, snapshot.overall, snapshot.segments, snapshot.circumferences);
    if (!clean) return (Array.isArray(snapshots) ? snapshots : []).map((s) => snapshotFromValues(s.date, s.overall, s.segments, s.circumferences)).filter(Boolean).sort((a, b) => a.date.localeCompare(b.date));
    const rows = (Array.isArray(snapshots) ? snapshots : []).map((s) => snapshotFromValues(s.date, s.overall, s.segments, s.circumferences)).filter((s) => s && s.date !== clean.date);
    rows.push(clean);
    return rows.sort((a, b) => a.date.localeCompare(b.date));
  }
  function bodyCompositionStatus(snapshots, currentSnapshot) {
    let rows = (Array.isArray(snapshots) ? snapshots : []).map((s) => snapshotFromValues(s.date, s.overall, s.segments, s.circumferences)).filter(Boolean);
    const current = currentSnapshot && snapshotFromValues(currentSnapshot.date, currentSnapshot.overall, currentSnapshot.segments, currentSnapshot.circumferences);
    if (current) rows = rows.filter((s) => s.date !== current.date).concat(current);
    const byDate = new Map(rows.map((s) => [s.date, s]));
    rows = [...byDate.values()].sort((a, b) => a.date.localeCompare(b.date));
    if (!rows.length) return { section: "", snapshotCount: 0, snapshots: [] };
    const latest = rows[rows.length - 1];
    const latestDay = Date.parse(`${latest.date}T00:00:00Z`);
    const priorWeek = rows.filter((s) => latestDay - Date.parse(`${s.date}T00:00:00Z`) >= 7 * 86400000);
    const previous = priorWeek.length ? priorWeek[priorWeek.length - 1] : (rows.length > 1 ? rows[rows.length - 2] : null);
    const lines = ["## Body Composition Status"];
    const fmtMeasure = (value, unit, digits) => `${value.toFixed(digits)}${unit === "%" ? "%" : ` ${unit}`}`;
    const overallFields = [
      ["Weight", latest.overall.weightKg, "kg", 2], ["Body Fat", latest.overall.bodyFatPct, "%", 1],
      ["Skeletal Muscle", latest.overall.skeletalMuscleKg, "kg", 2],
    ];
    const filledOverall = overallFields.filter(([, v]) => v != null);
    const deltas = new Map();
    if (previous) {
      overallFields.forEach(([name, value], i) => {
        const prevValue = [previous.overall.weightKg, previous.overall.bodyFatPct, previous.overall.skeletalMuscleKg][i];
        if (value != null && prevValue != null) deltas.set(name, value - prevValue);
      });
    }
    const withDelta = (name, value, unit, digits, deltaUnitSpace = unit === "cm") => {
      const delta = deltas.get(name);
      const text = `${name} ${fmtMeasure(value, unit, digits)}`;
      if (delta == null) return text;
      const d = `${delta >= 0 ? "+" : ""}${delta.toFixed(digits)}${deltaUnitSpace ? ` ${unit}` : unit}`;
      return `${text} (${d})`;
    };
    if (filledOverall.length) lines.push(`Overall (${latest.date}): ${filledOverall.map(([name, value, unit, digits]) => withDelta(name, value, unit, digits, unit !== "%")).join(" | ")}`);
    const circumferenceFields = [
      ["Waist", latest.circumferences.waistCm, "waistCm"], ["Chest", latest.circumferences.chestCm, "chestCm"],
      ["Left Arm", latest.circumferences.armLeftCm, "armLeftCm"], ["Right Arm", latest.circumferences.armRightCm, "armRightCm"],
      ["Left Thigh", latest.circumferences.thighLeftCm, "thighLeftCm"], ["Right Thigh", latest.circumferences.thighRightCm, "thighRightCm"],
    ];
    const circumferenceParts = circumferenceFields.filter(([, value]) => value != null).map(([name, value, key]) => {
      const priorValue = previous && previous.circumferences[key];
      if (priorValue != null) deltas.set(key, value - priorValue);
      const delta = deltas.get(key);
      return `${name} ${value.toFixed(1)} cm${delta == null ? "" : ` (${delta >= 0 ? "+" : ""}${delta.toFixed(1)} cm)`}`;
    });
    if (circumferenceParts.length) lines.push(`Circumferences (${latest.date}): ${circumferenceParts.join(", ")}`);
    const segmentLines = [];
    for (const [key, name] of BODY_SEGMENTS) {
      const s = latest.segments[key] || {};
      if (s.muscleKg == null && s.fatKg == null) continue;
      const parts = [];
      for (const [field, label] of [["muscleKg", "Muscle"], ["fatKg", "Fat"]]) {
        const value = s[field];
        if (value == null) continue;
        const prev = previous && previous.segments[key] && previous.segments[key][field];
        const change = prev == null ? null : value - prev;
        parts.push(`${label} ${value.toFixed(2)}kg${change == null ? "" : ` (${change >= 0 ? "+" : ""}${change.toFixed(2)}kg)`}`);
      }
      segmentLines.push(`${name} ${parts.join(" / ")}`);
    }
    if (segmentLines.length) lines.push(`Segments: ${segmentLines.join("; ")}`);
    for (const [rightKey, leftKey, label] of [["rightArm", "leftArm", "Arm"], ["rightLeg", "leftLeg", "Leg"]]) {
      const right = latest.segments[rightKey].muscleKg, left = latest.segments[leftKey].muscleKg;
      const diff = right == null || left == null ? 0 : Math.round(Math.abs(left - right) * 100) / 100;
      const pct = right == null || left == null || (right + left) === 0 ? 0 : diff / ((right + left) / 2) * 100;
      if (right == null || left == null || (diff < 0.3 && pct < 5)) continue;
      const lagging = left < right ? "Left" : "Right";
      lines.push(`[ASYMMETRY ALERT: ${lagging} ${label} lags by ${diff.toFixed(2)}kg (${pct.toFixed(1)}%) - include unilateral isolation work]`);
    }
    const trunk = latest.segments.trunk || {};
    const trunkTotal = Number(trunk.muscleKg) + Number(trunk.fatKg);
    const limbFatRatios = ["rightArm", "leftArm", "rightLeg", "leftLeg"].map((key) => {
      const segment = latest.segments[key] || {};
      const total = Number(segment.muscleKg) + Number(segment.fatKg);
      return segment.muscleKg != null && segment.fatKg != null && total > 0 ? Number(segment.fatKg) / total : null;
    }).filter((value) => value != null);
    if (trunk.muscleKg != null && trunk.fatKg != null && trunkTotal > 0 && limbFatRatios.length >= 2) {
      const trunkFatRatio = Number(trunk.fatKg) / trunkTotal;
      const averageLimbFatRatio = limbFatRatios.reduce((sum, value) => sum + value, 0) / limbFatRatios.length;
      if (trunkFatRatio > averageLimbFatRatio) {
        lines.push(`[TRUNK FAT PRIORITY] Trunk fat is ${(trunkFatRatio * 100).toFixed(1)}% of trunk segment mass, above the ${(averageLimbFatRatio * 100).toFixed(1)}% average for measured limbs.`);
      }
    }
    const delta = (key) => latest["overall"][key] != null && previous && previous.overall[key] != null ? latest.overall[key] - previous.overall[key] : null;
    const limbChanges = ["armLeftCm", "armRightCm", "thighLeftCm", "thighRightCm"].map((key) => latest.circumferences[key] != null && previous && previous.circumferences[key] != null ? latest.circumferences[key] - previous.circumferences[key] : null).filter((v) => v != null);
    for (const [leftKey, rightKey, label, threshold] of [
      ["armLeftCm", "armRightCm", "Arm circumference", 1.0], ["thighLeftCm", "thighRightCm", "Thigh circumference", 1.5],
    ]) {
      const left = latest.circumferences[leftKey], right = latest.circumferences[rightKey];
      if (left != null && right != null && Math.abs(left - right) >= threshold) {
        const weaker = left < right ? "Left" : "Right";
        lines.push(`${weaker} ${label} is ${Math.abs(left - right).toFixed(1)} cm smaller (${left.toFixed(1)} vs ${right.toFixed(1)} cm).`);
      }
    }
    return { section: lines.length > 1 ? lines.join("\n") : "", snapshotCount: Math.min(rows.length, 2), snapshots: rows, latest, previous };
  }

  // The prompt text. Edit here and bump PROMPT_VERSION when the meaning changes.
  // {{LANG}} {{LIBRARY}} {{EXAMPLE}} are replaced by buildPrompt / buildGuide.
  const PROMPT_TEXT = `# MyInnoX1 routine builder

## Role
You are a strength coach. You design workout routines for the Innodigym / MyInnoX1 digital cable resistance machine. The user will import your answer into the MyInnoX1 web app, so the output must follow the format below exactly.

## How to build the week
- Create exactly the selected number of distinct routines, one for each selected training day. You may freely choose the best split and descriptive routine titles; the split style is only a preference when one is selected.
- Prefix every routine name with exactly "[AI] ". Do not hardcode the rest of the name; choose descriptive names for your split (for example "[AI] Day 1 - Push" or "[AI] Mon - Upper Body").
- Use "schedule" to assign those routines across the selected number of weekdays. Respect preferred weekdays in custom notes when possible.
{{STAGE_SOURCE_RULE}}
- **Goal-Driven Multi-Step Calibration:** Tailor the use of **Ramp-Up Warm-Up steps** and **Drop Set Finishers** to the user's selected \`Training goal\`, \`Custom notes\`, and recovery state:
{{GOAL_CALIBRATION}}
- **Ramp-Up Warm-Up Step:** Insert **1 ramp-up step** (\`1 set\`, \`10–12 reps\`, \`~55–65%\` of working \`weightKg\`, \`mode: 0\` Standard, \`restSeconds: 30–45\`) immediately before the working sets of that same \`actionId\`.
- **Drop Set Finisher (3-Step Structure):** When triggered by the goal/notes rules above (never when recovery is compromised), split the exercise into **3 consecutive steps** of the same \`actionId\` so normal working sets keep full rest and only the final transition has 0s rest: (1) **Normal Working Sets Step:** \`sets: 2\` (or \`3\`), working \`weightKg\`, normal \`restSeconds\` (e.g., \`60\`–\`90\`); (2) **Final Top-Set Trigger Step:** \`sets: 1\`, same working \`weightKg\`, **\`restSeconds: 0\`**; (3) **Drop Set Step:** \`sets: 1\`, reduced weight (\`~65–75%\` of working \`weightKg\`), \`6–10 reps\`, \`restSeconds: 60\`.
- Keep total session duration within ~45–50 minutes (typically 5–6 unique \`actionId\`s per session, with ramp-up/drop-set multi-steps used selectively where most impactful).
- Keep all raw sets in \`## User Performance History\`, and evaluate progression strictly on **Top Working Sets** (ignoring lighter ramp-up opening sets \`<= 70%\` peak and final drop sets). If top working sets fail early, lower loads or extend \`restSeconds\`; never combine a resistance mode switch with a weight jump.{{LIBRARY_LEVEL_RULE}}
- Choose a digital resistance mode for every main strength step. Standard (mode 0) keeps cable tension constant and is the default for isolation movements such as lateral raises, curls, pushdowns, flyes, face pulls and leg extensions. Eccentric (mode 1, LX / LiXin) overloads the lowering phase and suits heavy upper-body compound presses and pulls such as bench/incline presses, pulldowns and rows. Chains / Elastic (mode 2, TL / TanLi) increases resistance linearly as the cable extends and suits squats, deadlifts and overhead presses. Speed / Isokinetic (mode 3, SD / SuDu) provides accommodating resistance proportional to pulling speed; use optionally for explosive or burnout sets. Use mode 0 when no other mode is a clear fit.
- Each line in "## User Performance History" tracks a specific exercise and resistance mode (Standard, Eccentric, Chains, or Speed) independently. Prioritize the matching mode's Latest clean working-set weight (and Working Baseline) as the primary baseline when prescribing that mode, rather than jumping back to a higher historical Peak.
- **Default \`reps\` Baseline Lock:** Each exercise in \`## Current Active Routines (Baseline)\` (and tagged \`[Prescribed Default: ...]\` in history) defines its current default \`reps\` baseline in myinnox1. Always start \`reps\` calibration from that prescribed default \`reps\` (e.g., add \`+1~2 reps\` from the prescribed default when VBT shows spare capacity, or hold the prescribed default \`reps\` when fatigued/cheating) — NEVER reset down to a fixed range lower bound unless advancing \`weightKg\` in Stage 2.
- Use "## User Performance History" as the baseline for exercise loads and STRICT Double Progression (Reps First, Weight Up + Rep Reset ONLY after Top-of-Range Mastery; ideal eccentric target \`2-3s↓\`):
{{GOAL_REP_RULES}}
  - Evaluate each exercise holistically from its objective metrics (**Per-Set Breakdown, Actual Tempo s↓/s↑, ROM Drop-off %, VL%, Best/Min MCV, Intra-Set Pauses, Actual Rest**) and **Body Composition Status** (fat loss / muscle retention / trunk fat priority / L-R measurements) using 3-tier VBT Auto-Throttle & Auto-Brake:
    1. **Too Easy / RIR 3-4+ (\`VL < 20-25%\`, stable ROM, no long pauses, eccentric \`>= 1.5-2.0s↓\`):** Clear spare capacity. In **Stage 1**, actively add \`+2 reps\`; once ALL working sets hit the goal's rep-range upper bound, advance directly to **Stage 2** and moderately increase weightKg (+1.5-2.5 kg upper body, +2.5-4 kg lower body, rounded to 0.5 kg steps) and reset target reps back to the range lower bound.
    2. **Optimal Stimulus / RIR 1-2 (\`VL 25-40%\`, natural concentric slowdown on last 2-3 reps, stable ROM, final-set eccentric \`>= 1.5s↓\`):** Ideal mechanical tension zone; hold current cadence and progress steadily via Stage 1 -> Stage 2 (requiring ALL working sets at upper bound AND final-set avg eccentric \`>= 1.5s↓\` to advance weight).
    3. **Excess Fatigue / Cheating (\`VL > 45%\`, \`ROM Drop-off > 15%\`, or rushed eccentric \`< 1.5s↓\`):** Even if reps are met, load is excessive or momentum-driven. **NEVER increase weight**; either **hold weightKg to consolidate** (extend restSeconds to 90-120s, or 120-180s for Strength) OR **proactively reduce weightKg by \`-1.5 ~ 2.5 kg\`** to restore full ROM and controlled \`2-3s↓\` eccentric (remind in \`description\` to slow eccentric control, top lockout pause <= 1s). If L/R ROM difference (> 10%) appears, emphasize weak-side control. Keep isolation movements such as face pulls and lateral raises in Standard (mode 0), including when progressing their load. Reserve Eccentric (mode 1) and Chains (mode 2) strictly for compound exercises.
    4. **Mandatory Load Reduction / User-Lowered Load:** If \`[USER LOWERED LOAD: prescribed X -> actual Y]\` appears, or if the latest working sets failed to reach the goal's target rep-range lower bound, lower \`weightKg\` down to the actual lighter weight completed (or \`-1~2 kg\` further for clean form and eccentric control) and restart Double Progression from that lighter load. NEVER jump back up to an overly heavy prescribed load.
- Cross-reference "## Body Composition Status" with "## User Performance History" rather than treating them in isolation. If skeletal muscle or limb circumferences are dropping alongside stalled or regressing reps/weights in the matching exercise mode, treat it as systemic overreaching: cap isolation exercises at 2-3 sets, hold all compound loads steady with no weight jumps, and set compound restSeconds to 120. If waist or body fat is trending down while muscle/limbs hold steady, still follow Stage 1 -> Stage 2 strictly from the Latest clean working baseline and respect any \`[USER LOWERED LOAD]\` tag.
- Allocate volume from measurement trends: if an Arm or Thigh circumference is lagging or trending down while recovery is stable, add one accessory set (4 instead of 3) for that muscle group, and order the weaker/smaller side first on unilateral work. If [TRUNK FAT PRIORITY] appears, prioritize high-expenditure multi-joint compounds and mention post-workout cardio/conditioning in routine descriptions.
- Keep all JSON keys, weekdays, levels, and dropdown values in English. Write routine names and descriptions in the user's UI language (zh-HK Traditional Chinese when zh-HK, English when en). Include in each routine description (at most ${L.descriptionLength} characters) the recommended **Tempo** (\`ecc-bottom-con-top\`, e.g. \`3-1-X-0\`; top lockout pause MUST be \`<= 1\`s to prevent >1.5s auto-drop) and **Target Velocity** reference (e.g. \`>500 mm/s\`) for main lifts, plus a concise safety reminder (keep the wireless dial within reach).

## Format (JSON, format "${FORMAT}" version ${FORMAT_VERSION})
Top level: "format", "formatVersion", "coach_summary" (optional, 50-80 chars in the user's UI language: zh-HK Traditional Chinese when zh-HK, concise English when en; highlight which lift progressed from low VL% or was held/reduced due to rushed eccentric <1.5s, ROM drop, or late-set fatigue — quality over blind loading), "routines" (required), "schedule" (optional).

Rules:
- routines: ${L.routines[0]} to ${L.routines[1]} items; names must be unique in the file.
- Routine: "name" (required, at most ${L.nameLength} characters), "description" (optional text, at most ${L.descriptionLength} characters), "level" (optional: beginner | intermediate | advanced), "warmUp" (optional list), "main" (required, at least 1 step), "cooldown" (optional list).
- Step: "actionId" (required), "sets" (required), "reps" or "seconds", plus optional "restSeconds", "weightKg", "mode" (0 | 1 | 2 | 3, default 0) and "modeParam".
{{ACTION_ID_FORMAT_RULE}}
- sets: whole number ${L.sets[0]}-${L.sets[1]}.
- reps: whole number ${L.reps[0]}-${L.reps[1]}. Required when the action's measure is "reps"; NOT allowed when it is "seconds".
- seconds: whole number ${L.seconds[0]}-${L.seconds[1]}. Required when the action's measure is "seconds"; NOT allowed when it is "reps".
- restSeconds: whole number ${L.restSeconds[0]}-${L.restSeconds[1]} (rest after each set), optional, default ${DEFAULT_REST}.
- weightKg: plain kg, ${L.weightKg[0]} to ${L.weightKg[1]}, at most one decimal (for example 12.5), optional. Omit it to use the action's default. Ignored when the action's load is "none". For load "per_side" it is the weight per side; for "combined" it is the weight per cable.
- mode: integer 0, 1, 2 or 3 for Standard, Eccentric, Chains / Elastic or Speed / Isokinetic. Include it on every main strength step; omit it only to use Standard (0). Optional modeParam can be an object or JSON string. For Eccentric and Chains, kgLX1 / kgLX2 / kgTL1 / kgTL2 are actual loads in kg * 10 units, not percentages. Omit modeParam whenever weightKg is provided on Eccentric (1) and Speed (3) so the importer computes the loads from weightKg safely. For Chains (2), explicitly set "kgTL3" (200-800mm) to match "[Actual Max ROM: ...mm -> set kgTL3: ...]" from User Performance History (default 500 only if no ROM is recorded), along with "kgTL1" and "kgTL2" scaled by weightKg * 10 (0.85x / 1.15x). Speed uses kgSD1. Standard uses "{}". The Complete example below demonstrates this unit scale.
- Format versions 1 and 2 are accepted. Use formatVersion 2 for new files; version 1 files remain supported.
- schedule: optional list of { "weekday": "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun", "routine": "<exact routine name>" }.

Complete example:
\`\`\`json
{{EXAMPLE}}
\`\`\`

## Output contract
- After any questions are answered, reply with ONE JSON code block and nothing else.
{{ACTION_ID_CONTRACT_RULE}}
- If the user pastes error messages from the import, reply again with the complete corrected JSON in one code block.

{{LIBRARY}}`;

  const GOAL_CALIBRATIONS = {
    fat_loss: "  - **Fat Loss & Muscle Retention:** Prioritize high mechanical tension, Double Progression, and fatigue management. Use straight working sets by default; apply a Drop Set selectively only when an exercise has stalled across recent sessions or targets a lagging muscle group (and never when recovery is compromised).",
    hypertrophy: "  - **Hypertrophy / Muscle Gain:** Higher total volume tolerated; program Drop Set finishers selectively on final sets of isolation or secondary accessories to maximize metabolic stress (unless recovery is compromised), alongside Ramp-Up steps on primary compounds.",
    strength: "  - **Strength / Power:** Prioritize Ramp-Up Warm-Up steps before heavy main lifts and extend compound `restSeconds` to **120-180s**; avoid Drop Sets so neural fatigue does not compromise top-end load progression.",
  };
  const GOAL_REP_RULES = {
    fat_loss: "  - Target rep ranges (Fat Loss): **8-12 reps** for compound lifts; **12-16 reps** for isolation movements.",
    hypertrophy: "  - Target rep ranges (Hypertrophy): **8-12 reps** for compound lifts; **10-15 or 12-16 reps** for isolation movements.",
    strength: "  - Target rep ranges (Strength): **4-6 or 5-8 reps** for compound lifts (with **120-180s** rest); **8-12 reps** for isolation movements. Weight increases still require hitting the upper bound cleanly with controlled eccentric (`>= 1.5s↓`).",
  };
  function goalCalibrationFor(goal) {
    if (GOAL_CALIBRATIONS[goal]) return GOAL_CALIBRATIONS[goal];
    return [GOAL_CALIBRATIONS.fat_loss, GOAL_CALIBRATIONS.hypertrophy, GOAL_CALIBRATIONS.strength].join("\n");
  }
  function goalRepRulesFor(goal) {
    if (GOAL_REP_RULES[goal]) return GOAL_REP_RULES[goal];
    return [GOAL_REP_RULES.fat_loss, GOAL_REP_RULES.hypertrophy, GOAL_REP_RULES.strength].join("\n");
  }
  function libraryBlock(entries, lang) {
    return `## Library (language of names: ${lang}; one action per line)\nColumns: id | name | type (stretch, warmup, strength) | level | parts | load (none, per_side, combined) | measure (reps or seconds)\n\n${libraryTable(entries)}`;
  }
  function prefill(text, example, library, goal = "custom", progressOnly = false) {
    const stageSourceRule = progressOnly
      ? "- Keep the existing `warmUp`, `cooldown`, and `main` `actionId`s and order from `## Current Active Routines (Baseline)` unchanged."
      : `- Warm-up: pick from library actions of type "warmup" (or "stretch"). Cooldown: pick from type "stretch". Main part: type "strength" only, **5–8 distinct exercises (unique \`actionId\`s) per routine**. Splitting a single exercise into consecutive steps with the same \`actionId\` (e.g., a ramp-up warm-up step + top working sets + a drop-set finisher) still counts as **1 exercise** toward the 5–8 exercise target.`;
    const libraryLevelRule = progressOnly
      ? ""
      : '\n- Match the library level to the user\'s experience. Start loads conservative: you cannot know the user\'s strength, they adjust after importing. When unsure, leave out "weightKg".';
    const actionIdFormatRule = progressOnly
      ? "- actionId: a whole number kept strictly from ## Current Active Routines (Baseline). Never invent, add, remove, or substitute an id."
      : "- actionId: a whole number taken from the library table. Never invent an id. If no suitable action exists, choose another one.";
    const actionIdContractRule = progressOnly
      ? "- Use only actionIds present in ## Current Active Routines (Baseline). Never invent an id or a field."
      : "- Use only actionIds from the library. Never invent an id or a field.";
    return text
      .replace("{{STAGE_SOURCE_RULE}}", () => stageSourceRule)
      .replace("{{LIBRARY_LEVEL_RULE}}", () => libraryLevelRule)
      .replace("{{ACTION_ID_FORMAT_RULE}}", () => actionIdFormatRule)
      .replace("{{ACTION_ID_CONTRACT_RULE}}", () => actionIdContractRule)
      .replace("{{GOAL_CALIBRATION}}", () => goalCalibrationFor(goal))
      .replace("{{GOAL_REP_RULES}}", () => goalRepRulesFor(goal))
      .replace("{{EXAMPLE}}", () => JSON.stringify(example, null, 2).replace(/\{[^{}[\]]*\}/g, (m) => m.replace(/\s*\n\s*/g, " ")))
      .replace("{{LIBRARY}}", () => library);
  }

  const WEEKDAY_FULL = { mon: "monday", tue: "tuesday", wed: "wednesday", thu: "thursday", fri: "friday", sat: "saturday", sun: "sunday" };
  function normalizeWeekday(wd) {
    const raw = String(wd || "").trim().toLowerCase();
    if (raw === "last_completed" || raw === "same_day" || raw === "next_day" || raw.startsWith("plan:")) return raw;
    const s = raw.slice(0, 3);
    if (WEEKDAYS.includes(s)) return s;
    const jsDay = new Date().getDay();
    return ["sun", "mon", "tue", "wed", "thu", "fri", "sat"][jsDay] || "mon";
  }
  function detectLastCompletedDay(plans, performanceHistory) {
    if (!Array.isArray(plans) || !plans.length || !performanceHistory) return null;
    const rows = Array.isArray(performanceHistory)
      ? performanceHistory
      : (Array.isArray(performanceHistory.exercises) ? performanceHistory.exercises : []);
    if (!rows.length) return null;
    const dateGroups = new Map();
    const addAid = (d, aid) => {
      const ds = String(d || "").trim().slice(0, 10);
      if (!ds || !Number.isInteger(aid)) return;
      if (!dateGroups.has(ds)) dateGroups.set(ds, new Set());
      dateGroups.get(ds).add(aid);
    };
    for (const ex of rows) {
      if (!ex || typeof ex !== "object") continue;
      if (Array.isArray(ex.extData)) {
        const d = ex.startTime || ex.createTime || ex.date;
        for (const item of ex.extData) {
          const aid = Number(item && item.actionId);
          if (aid > 1) addAid(d, aid);
        }
        continue;
      }
      const aid = Number(ex.actionId);
      if (!Number.isInteger(aid)) continue;
      for (const h of (Array.isArray(ex.history) ? ex.history : [])) {
        if (h && h.date) addAid(h.date, aid);
      }
      for (const s of (Array.isArray(ex.sets) ? ex.sets : [])) {
        if (s && s.date) addAid(s.date, aid);
      }
    }
    if (!dateGroups.size) return null;
    const latestDate = Array.from(dateGroups.keys()).sort().pop();
    const latestAids = dateGroups.get(latestDate) || new Set();
    let bestPlan = null, bestIdx = 0, bestOverlap = 0;
    plans.forEach((p, idx) => {
      const mainAids = new Set((Array.isArray(p && p.main) ? p.main : []).map((s) => Number(s && s.actionId)).filter((n) => Number.isInteger(n)));
      let overlap = 0;
      for (const aid of mainAids) if (latestAids.has(aid)) overlap++;
      if (overlap > bestOverlap) {
        bestOverlap = overlap;
        bestPlan = p;
        bestIdx = idx;
      }
    });
    if (!bestPlan || bestOverlap <= 0) return null;
    return { plan: bestPlan, index: bestIdx, date: latestDate, overlap: bestOverlap };
  }
  function pickSingleDayPlan(plans, targetWeekday, performanceHistory) {
    if (!Array.isArray(plans) || !plans.length) return null;
    const wd = normalizeWeekday(targetWeekday);
    if (wd.startsWith("plan:")) {
      const idx = parseInt(wd.slice(5), 10);
      if (Number.isInteger(idx) && idx >= 0 && idx < plans.length) return plans[idx];
    }
    if (wd === "last_completed" || wd === "same_day") {
      const detected = detectLastCompletedDay(plans, performanceHistory);
      if (detected && detected.plan) return detected.plan;
      const jsDay = new Date().getDay();
      return pickSingleDayPlan(plans, ["sun", "mon", "tue", "wed", "thu", "fri", "sat"][jsDay] || "mon");
    }
    if (wd === "next_day") {
      const detected = detectLastCompletedDay(plans, performanceHistory);
      if (detected) return plans[(detected.index + 1) % plans.length];
      const jsDay = new Date().getDay();
      return pickSingleDayPlan(plans, ["sun", "mon", "tue", "wed", "thu", "fri", "sat"][jsDay] || "mon");
    }
    const wdIdx = WEEKDAYS.indexOf(wd);
    const full = WEEKDAY_FULL[wd] || wd;
    const reWd = new RegExp(`\\b(${wd}|${full})\\b`, "i");
    const reDay = new RegExp(`\\bday\\s*${wdIdx + 1}\\b`, "i");
    for (const p of plans) {
      const name = String(p && p.name || "");
      if (reWd.test(name) || reDay.test(name)) return p;
    }
    return plans[wdIdx % plans.length];
  }

  // Full prompt: instructions + user selections, performance history and whole library (or Progress-Only / Single-Day baseline when currentPlans provided & !rebuildSplit).
  function buildPrompt(actions, opts = {}) {
    const lib = libraryForAI(actions, opts);
    const slimmed = slimLibraryForPrompt(lib.actions, opts);
    const goal = GOALS[opts.trainingGoal] ? opts.trainingGoal : "custom";
    const days = [3, 4, 5, 6].includes(Number(opts.daysPerWeek)) ? Number(opts.daysPerWeek) : 5;
    const split = SPLITS[opts.splitStyle] ? opts.splitStyle : "auto";
    const notes = String(opts.customNotes || "").trim();
    const hasPlans = Array.isArray(opts.currentPlans) && opts.currentPlans.length > 0;
    const singleDayActive = Boolean(opts.singleDay) && hasPlans;
    const targetWd = singleDayActive ? normalizeWeekday(opts.targetWeekday || "last_completed") : "";
    const chosenPlan = singleDayActive ? pickSingleDayPlan(opts.currentPlans, targetWd, opts.performanceHistory) : null;
    const activePlans = singleDayActive && chosenPlan ? [chosenPlan] : (hasPlans ? opts.currentPlans : []);
    const progressOnly = singleDayActive || (hasPlans && !opts.rebuildSplit);
    const progressRule = singleDayActive && chosenPlan
      ? `\nMode: SINGLE-DAY (${targetWd.toUpperCase()}, HIGHEST PRIORITY) — Output ONLY 1 routine in "routines" (array length MUST be 1, named "${chosenPlan.name}") and 1 matching entry in "schedule" if applicable. Keep ALL warmUp/cooldown and main actionIds & order UNCHANGED; calibrate ONLY sets, reps/seconds, weightKg, restSeconds, kgTL3, description, and coach_summary.`
      : (progressOnly
        ? `\nMode: PROGRESS-ONLY (HIGHEST PRIORITY) — Keep ALL existing routine names, weekday schedule, warmUp/cooldown, and main actionId sequences & order from Current Active Routines UNCHANGED. Do NOT substitute, add, or remove exercises; calibrate ONLY sets, reps/seconds, weightKg, restSeconds, kgTL3, description, and coach_summary.`
        : "");
    const daysLine = singleDayActive && chosenPlan
      ? `Target day: ${chosenPlan.name} (${targetWd}) ONLY. Output exactly 1 routine ("${chosenPlan.name}") in "routines" (length 1).`
      : `Training days per week: ${days}. Create exactly ${days} distinct routines.`;
    const selections = `## User selections\nTraining goal: ${GOALS[goal]}\n${daysLine}\nSplit preference: ${SPLITS[split]}\nCustom notes: ${notes || "None provided."}${progressRule}`;
    let history = summarizeHistory(opts.performanceHistory, opts.verifiedTelemetry, opts);
    if (singleDayActive && chosenPlan) {
      const targetIds = new Set((Array.isArray(chosenPlan.main) ? chosenPlan.main : []).map((s) => Number(s && s.actionId)).filter((n) => Number.isInteger(n)));
      history = history.filter((line) => targetIds.has(Number(String(line).split("|")[0].trim())));
    }
    if (activePlans.length && history.length) {
      const modeNames = ["Standard", "Eccentric", "Chains / Elastic", "Speed / Isokinetic"];
      const prescribedByAidMode = new Map();
      const prescribedByAid = new Map();
      for (const p of activePlans) {
        for (const st of (Array.isArray(p && p.main) ? p.main : [])) {
          const aid = Number(st && st.actionId);
          if (!Number.isInteger(aid)) continue;
          const m = modeNames[Number(st && st.mode || 0)] || "Standard";
          prescribedByAidMode.set(`${aid}|${m}`, st);
          prescribedByAid.set(aid, st);
        }
      }
      history = history.map((line) => {
        const parts = String(line).split("|").map((x) => x.trim());
        const aid = Number(parts[0]);
        const m = parts[2] || "";
        const st = prescribedByAidMode.get(`${aid}|${m}`) || prescribedByAid.get(aid);
        if (!st || st.reps == null) return line;
        const wStr = st.weightKg != null ? ` @ ${Number(st.weightKg)}kg` : "";
        return `${line} [Prescribed Default: ${Number(st.sets || 3)}x${Number(st.reps)}${wStr}]`;
      });
    }
    const historySection = `## User Performance History\n${history.length ? history.join("\n") : "No relevant loaded strength exercise history was found."}`;
    const body = bodyCompositionStatus(opts.bodySnapshots, opts.currentBodySnapshot);
    const baselineSection = activePlans.length
      ? `\n\n## Current Active Routines (Baseline)\n${JSON.stringify(activePlans)}`
      : "";
    const libSection = progressOnly ? "" : libraryBlock(slimmed, lib.language);
    const bodyAndBaseline = `${body.section ? `\n\n${body.section}` : ""}${baselineSection}`;
    return `${prefill(PROMPT_TEXT, buildExample(slimmed.length ? slimmed : lib.actions), libSection, goal, progressOnly).trimEnd()}\n\n${selections}\n\n${historySection}${bodyAndBaseline}`;
  }

  // Instructions without the library, for people who attach the library file instead.
  function buildGuide(actions, opts = {}) {
    const lib = libraryForAI(actions, opts);
    const where = `## Library\nThe library is in the attached file ${libraryFilename(lib.language, opts.now)} (JSON). Use only ids from its "actions" list. Each action has: id, name, type (stretch, warmup, strength), level, bodyParts, load (none, per_side, combined), measure (reps or seconds), custom.`;
    return `${prefill(PROMPT_TEXT, buildExample(lib.actions), where)}\n`;
  }

  // ---------- D. JSON extraction ----------
  // Finds the JSON object in chat text. Scans balanced {...} candidates (string-aware) and returns
  // the first one that parses, preferring one with a "format" key. A candidate nested inside a
  // balanced-but-invalid one is only accepted when it carries "format" (otherwise a comment or
  // trailing comma in the outer object would surface an inner step object). Work is capped
  // (budget proportional to the text) so unbalanced input stays linear.
  // -> { value, error, hasBrace }: value null + hasBrace = "JSON found but invalid", error = parser message.
  function findJson(text) {
    const s = String(text == null ? "" : text).replace(/^\ufeff/, "");
    let first = null, error = null, failedEnd = -1, unclosed = false, budget = 8 * s.length + 10000;
    const hasBrace = s.indexOf("{") !== -1;
    for (let i = s.indexOf("{"); i !== -1 && budget > 0; i = s.indexOf("{", i + 1)) {
      let depth = 0, inStr = false, esc = false, end = -1;
      for (let j = i; j < s.length && budget-- > 0; j++) {
        const c = s[j];
        if (inStr) { if (esc) esc = false; else if (c === "\\") esc = true; else if (c === '"') inStr = false; continue; }
        if (c === '"') inStr = true;
        else if (c === "{") depth++;
        else if (c === "}" && --depth === 0) { end = j; break; }
      }
      if (end === -1) { unclosed = true; continue; }
      try {
        const v = JSON.parse(s.slice(i, end + 1));
        if (isObj(v)) {
          if ("format" in v) return { value: v, error: null, hasBrace };
          if (!first && i > failedEnd) first = v;
        }
      } catch (e) {
        if (!error) error = String(e && e.message || e).slice(0, 160);
        if (i > failedEnd) failedEnd = end;
      }
    }
    // A format-less object is only trusted when nothing else in the text failed to parse or close:
    // otherwise it is a fragment (inner step of a cut-off reply, stray object before a broken answer).
    if (first && !error && !unclosed) return { value: first, error: null, hasBrace };
    return { value: null, error: error || (hasBrace ? "unbalanced braces, the reply may be cut off" : null), hasBrace };
  }
  function extractJson(text) { return findJson(text).value; }

  // ---------- hydration ----------
  // Same object as addStepFromAction() in app.js, with the user's values filled in.
  function hydrateStep(step, a, opts = {}) {
    const wanted = step.weightKg;
    // The portable format has an explicit 10 kg fallback independent of the library's locale/default load.
    const sideWeight = Math.round((absent(wanted) ? 10 : wanted) * 10);
    const mode = absent(step.mode) ? 0 : step.mode;
    let modeParam = "{}";
    let provided = null, isEmpty = true;
    if (typeof step.modeParam === "string" && step.modeParam.trim()) {
      try { provided = JSON.parse(step.modeParam); isEmpty = !isObj(provided) || !Object.keys(provided).length; } catch (_) { /* invalid values are rejected by validation */ }
    } else if (isObj(step.modeParam)) {
      provided = step.modeParam; isEmpty = !Object.keys(provided).length;
    }
    const isLegacy = mode === 1 && provided && Number(provided.kgLX1) === 140 && Number(provided.kgLX2) === 100 && sideWeight !== 100
      || mode === 2 && provided && Number(provided.kgTL1) === 100 && Number(provided.kgTL2) === 150 && sideWeight !== 100;
    const isPartialChains = mode === 2 && provided && provided.kgTL3 != null && provided.kgTL1 == null && provided.kgTL2 == null;
    if (!isEmpty && !isLegacy && !isPartialChains) {
      // Preserve verified program-export parameters exactly when explicitly supplied.
      modeParam = typeof step.modeParam === "string" ? step.modeParam : JSON.stringify(provided);
    } else if (mode === 1) {
      modeParam = JSON.stringify({ kgLX1: Math.round(sideWeight * 1.2), kgLX2: sideWeight });
    } else if (mode === 2) {
      const rawTl3 = provided && provided.kgTL3 != null ? Number(provided.kgTL3) : (step.kgTL3 != null ? Number(step.kgTL3) : 500);
      const tl3 = Number.isFinite(rawTl3) && rawTl3 > 0 ? Math.max(200, Math.min(800, Math.round(rawTl3))) : 500;
      const baseW = absent(wanted) ? 10 : wanted;
      const tl1 = !isLegacy && provided && Number(provided.kgTL1) > 0 ? Number(provided.kgTL1) : Math.round(baseW * 8.5);
      const tl2 = !isLegacy && provided && Number(provided.kgTL2) > 0 ? Number(provided.kgTL2) : Math.round(baseW * 11.5);
      modeParam = JSON.stringify({ kgTL1: tl1, kgTL2: tl2, kgTL3: tl3 });
    } else if (mode === 3) {
      modeParam = JSON.stringify({ kgSD1: step.kgSD1 ?? 500 });
    }
    return {
      sort: opts.sort || 1,
      actionLibraryId: a.id,
      actionName: a.name,
      actionNo: a.actionNo,
      actionType: a.actionType,
      picUrl: a.picUrl,
      videoUrl: a.videoUrl,
      stage: opts.stage || 2,
      count: absent(step.reps) ? (absent(step.seconds) ? 12 : step.seconds) : step.reps,
      consume: a.consume ?? null,
      sideNum: a.sideNum ?? 0,
      countType: a.countType ?? 1,
      sideWeight,
      muscleGroups: a.muscleGroups,
      muscleParts: a.muscleParts,
      trainingPoint: a.trainingPoint,
      reqParts: a.reqParts,
      restTime: absent(step.restSeconds) ? DEFAULT_REST : step.restSeconds,
      groupNum: absent(step.sets) ? 1 : step.sets,
      mode,
      modeParam,
      breathTip: a.breathTip,
      custom: !!a.custom,
      duration: 12,
    };
  }

  // ---------- messages ----------
  // code -> English template. The screen translates the same strings with t().
  const MESSAGES = {
    "no-json": "No JSON object was found in the text.",
    "invalid-json": "A JSON object was found but it is not valid JSON ({detail}). Check for missing or trailing commas, // comments, curly quotes instead of straight quotes, and unescaped quotes, then send the complete JSON again.",
    "name-too-long": "The routine name is longer than {max} characters.",
    "description-too-long": "The description is longer than {max} characters.",
    "wrong-format": 'The file must have "format": "myinnox1-routines" and a "formatVersion" of 1 or 2.',
    "newer-version": "This file uses format version {version}, which this app does not know.",
    "no-routines": '"routines" must be a list with at least one routine.',
    "too-many-routines": '"routines" has {count} items; the maximum is {max}.',
    "library-unavailable": "The action library could not be loaded, so the routines cannot be checked.",
    "routine-not-object": "This routine is not an object.",
    "no-name": 'The routine needs a "name" (non-empty text).',
    "duplicate-name": 'The routine name "{name}" is used more than once.',
    "bad-level": '"level" must be beginner, intermediate or advanced.',
    "bad-text": '"{field}" must be text.',
    "list-not-array": "{list} must be a list of steps.",
    "no-main": '"main" needs at least one step.',
    "step-not-object": "This step is not an object.",
    "bad-action-id": "actionId must be a whole number taken from the library.",
    "unknown-action": "actionId {id} is not in your library.",
    "bad-int": "{field} must be a whole number between {min} and {max}.",
    "reps-required": "reps is required because this action is counted in reps.",
    "reps-forbidden": "reps is not allowed because this action is counted in seconds (use seconds).",
    "seconds-required": "seconds is required because this action is counted in seconds.",
    "seconds-forbidden": "seconds is not allowed because this action is counted in reps (use reps).",
    "bad-weight": "weightKg must be a number of kg between {min} and {max} with at most 1 decimal.",
    "weight-ignored": "weightKg is ignored because this action has no adjustable load.",
    "schedule-not-array": '"schedule" must be a list.',
    "bad-weekday": 'weekday must be one of mon, tue, wed, thu, fri, sat, sun.',
    "schedule-unknown-routine": 'schedule refers to "{name}", which is not a routine name in this file.',
  };
  const SKIPPED = "Skipped step";

  function messageParts(e) {
    return { template: MESSAGES[e.code] || "The file is not valid.", vars: e };
  }
  const fill = (tpl, v) => tpl.replace(/\{(\w+)\}/g, (m, k) => (v[k] != null ? v[k] : m));
  function whereText(e, stepWord = (n) => `step ${n}`) {
    if (e.list === "schedule") return e.step ? `schedule[${e.step}]` : "schedule";
    return [e.routine, e.list, e.step ? stepWord(e.step) : ""].filter((x) => x != null && x !== "").join(" / ");
  }
  function errorText(e) {
    const w = whereText(e);
    const msg = fill(messageParts(e).template, e);
    const body = e.skipped ? `${SKIPPED} (${msg})` : msg;
    return w ? `${w}: ${body}` : body;
  }

  // Plain-text list to paste back into the AI chat.
  function errorsForAI(errors, fatal) {
    const all = (fatal ? [fatal] : []).concat(errors || []).filter((e) => !e.skipped && e.severity !== "warning");
    if (!all.length) return "";
    const lines = all.map((e) => `- ${errorText(e)}`);
    return `The ${FORMAT} JSON could not be imported. Fix these problems and reply with the complete corrected JSON in one code block (same format, only actionIds from the library):\n${lines.join("\n")}\n`;
  }

  // ---------- routines parser ----------
  function libraryIndex(actions) {
    const m = new Map();
    for (const a of Array.isArray(actions) ? actions : []) if (a && Number.isInteger(a.id) && !m.has(a.id)) m.set(a.id, { raw: a, ai: toAIAction(a) });
    return m;
  }

  function checkStep(step, list, i, routine, idx, out) {
    const where = { routine, list, step: i + 1 };
    const err = (code, extra) => out.errors.push({ code, ...where, ...extra });
    if (!isObj(step)) { err("step-not-object"); return null; }
    let entry = null;
    if (!Number.isInteger(step.actionId)) err("bad-action-id");
    else if (!idx.has(step.actionId)) err("unknown-action", { id: step.actionId });
    else entry = idx.get(step.actionId);
    if (!absent(step.mode) && (!Number.isInteger(step.mode) || step.mode < 0 || step.mode > 3)) err("bad-int", { field: "mode", min: 0, max: 3 });
    if (!absent(step.modeParam)) {
      if (typeof step.modeParam === "string") {
        if (step.modeParam.trim()) try { JSON.parse(step.modeParam); } catch (_) { err("bad-text", { field: "modeParam" }); }
      } else if (!isObj(step.modeParam)) err("bad-text", { field: "modeParam" });
    }
    const [lo, hi] = LIMITS.sets;
    if (!isInt(step.sets, LIMITS.sets)) err("bad-int", { field: "sets", min: lo, max: hi });
    if (!absent(step.restSeconds) && !isInt(step.restSeconds, LIMITS.restSeconds)) err("bad-int", { field: "restSeconds", min: LIMITS.restSeconds[0], max: LIMITS.restSeconds[1] });
    for (const f of ["reps", "seconds"]) {
      if (!absent(step[f]) && !isInt(step[f], LIMITS[f])) err("bad-int", { field: f, min: LIMITS[f][0], max: LIMITS[f][1] });
    }
    let weightOk = true;
    const w = step.weightKg;
    if (!absent(w)) {
      const [wl, wh] = LIMITS.weightKg;
      weightOk = typeof w === "number" && Number.isFinite(w) && w >= wl && w <= wh && Math.abs(w * 10 - Math.round(w * 10)) < 1e-9;
      if (!weightOk) err("bad-weight", { min: wl, max: wh });
    }
    if (!entry) return null;
    const timed = entry.ai.measure === "seconds";
    if (timed) {
      if (absent(step.seconds)) err("seconds-required");
      if (!absent(step.reps)) err("reps-forbidden");
    } else {
      if (absent(step.reps)) err("reps-required");
      if (!absent(step.seconds)) err("seconds-forbidden");
    }
    if (!absent(w) && weightOk && entry.ai.load === "none") out.warnings.push({ code: "weight-ignored", severity: "warning", ...where });
    return entry;
  }

  // input: text from the AI (fences / chatter allowed) or an already parsed object.
  // actions: raw action list (built-in + custom) of the account.
  // opts.skipBad: drop steps that have problems (reported as skipped warnings) instead of blocking.
  // -> { fatal, programs: [{name, program, errors, warnings}], schedule, errors, warnings }
  //    `errors` = every blocking problem incl. schedule ones (those do not block a program).
  function parseRoutines(input, actions, opts = {}) {
    const fail = (fatal) => ({ fatal, programs: [], schedule: [], errors: [], warnings: [] });
    let data = input;
    if (typeof input === "string") {
      const f = findJson(input);
      if (f.value == null) return fail(f.hasBrace ? { code: "invalid-json", detail: f.error } : { code: "no-json" });
      data = f.value;
    }
    if (!isObj(data)) return fail({ code: "no-json" });
    if (data.format !== FORMAT) return fail({ code: "wrong-format" });
    if (typeof data.formatVersion !== "number" || !Number.isInteger(data.formatVersion) || data.formatVersion < 1) return fail({ code: "wrong-format" });
    if (data.formatVersion > FORMAT_VERSION) return fail({ code: "newer-version", version: data.formatVersion });
    if (!Array.isArray(data.routines) || !data.routines.length) return fail({ code: "no-routines" });
    if (data.routines.length > LIMITS.routines[1]) return fail({ code: "too-many-routines", count: data.routines.length, max: LIMITS.routines[1] });
    const idx = libraryIndex(actions);
    if (!idx.size) return fail({ code: "library-unavailable" });

    const names = new Set();
    const programs = data.routines.map((r, ri) => {
      const out = { errors: [], warnings: [] };
      const name = isObj(r) && typeof r.name === "string" ? r.name.trim() : "";
      const cp = (x) => Array.from(x).length;
      const shown = cp(name) > 40 ? Array.from(name).slice(0, 40).join("") + "…" : name;
      const routine = shown || `#${ri + 1}`;
      const rerr = (code, extra) => out.errors.push({ code, routine, ...extra });
      if (!isObj(r)) { rerr("routine-not-object"); return { name: "", program: r, ...out }; }
      if (cp(name) > L.nameLength) rerr("name-too-long", { max: L.nameLength });
      if (!name) rerr("no-name");
      else if (names.has(name.toLowerCase())) rerr("duplicate-name", { name: shown });
      names.add(name.toLowerCase());
      if (!absent(r.level) && !LEVELS.includes(r.level)) rerr("bad-level");
      if (!absent(r.description) && typeof r.description !== "string") rerr("bad-text", { field: "description" });
      else if (typeof r.description === "string" && cp(r.description) > L.descriptionLength) rerr("description-too-long", { max: L.descriptionLength });

      const lists = {};
      for (const l of Object.keys(LISTS)) {
        const v = r[l];
        lists[l] = [];
        if (absent(v)) { if (l === "main") rerr("no-main", { list: l }); continue; }
        if (!Array.isArray(v)) { rerr("list-not-array", { list: l }); continue; }
        if (l === "main" && !v.length) rerr("no-main", { list: l });
        const stepOut = { errors: [], warnings: [] };
        v.forEach((s, i) => {
          const before = stepOut.errors.length;
          const entry = checkStep(s, l, i, routine, idx, stepOut);
          if (stepOut.errors.length === before && entry) {
            lists[l].push(hydrateStep(s, entry.raw, { stage: LISTS[l].stage, sort: lists[l].length + 1 }));
          }
        });
        out.warnings.push(...stepOut.warnings);
        if (opts.skipBad) out.warnings.push(...stepOut.errors.map((e) => ({ ...e, skipped: true })));
        else out.errors.push(...stepOut.errors);
        if (opts.skipBad && l === "main" && v.length && !lists.main.length) rerr("no-main", { list: l });
      }
      const program = { name, description: typeof r.description === "string" ? r.description : "", level: LEVELS.indexOf(r.level) + 1 || 1 };
      for (const l of Object.keys(LISTS)) program[LISTS[l].target] = lists[l];
      return { name, program, ...out };
    });

    const schedule = [], fileErrors = [];
    if (!absent(data.schedule)) {
      if (!Array.isArray(data.schedule)) fileErrors.push({ code: "schedule-not-array", list: "schedule" });
      else {
        const known = new Set(programs.map((p) => p.name.toLowerCase()).filter(Boolean));
        data.schedule.forEach((e, i) => {
          const at = { list: "schedule", step: i + 1 };
          if (!isObj(e) || !WEEKDAYS.includes(e.weekday)) { fileErrors.push({ code: "bad-weekday", ...at }); return; }
          const rn = typeof e.routine === "string" ? e.routine.trim() : "";
          if (!rn || !known.has(rn.toLowerCase())) { fileErrors.push({ code: "schedule-unknown-routine", name: rn, ...at }); return; }
          schedule.push({ weekday: e.weekday, routine: programs.find((p) => p.name.toLowerCase() === rn.toLowerCase()).name });
        });
      }
    }
    const errors = programs.flatMap((p) => p.errors).concat(fileErrors);
    const warnings = programs.flatMap((p) => p.warnings);
    return { fatal: null, programs, schedule, fileErrors, errors, warnings };
  }

  return {
    FORMAT, FORMAT_VERSION, LIBRARY_FORMAT, PROMPT_VERSION, LIMITS, LISTS, WEEKDAYS, LEVELS, MESSAGES, SKIPPED, PROMPT_TEXT,
    libraryForAI, libraryTable, libraryFilename, guideFilename, buildExample, buildPrompt, buildGuide, detectLastCompletedDay, pickSingleDayPlan,
    extractJson, findJson, hydrateStep, parseRoutines, summarizeTelemetry, summarizeHistory, snapshotFromValues, upsertBodySnapshot, bodyCompositionStatus,
    BODY_SEGMENTS, messageParts, whereText, errorText, errorsForAI, toAIAction,
  };
});
