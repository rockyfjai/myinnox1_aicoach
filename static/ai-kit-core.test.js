const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const A = require("./ai-kit-core.js");
const IO = require("./program-io-core.js");
const ACT = require("./activity-core.js");

const act = (id, name, o = {}) => Object.assign({
  id, name, actionNo: "LM" + id, actionType: 3, picUrl: "p" + id + ".png", videoUrl: "v" + id + ".mp4", muscleParts: "1,4",
  muscleGroups: "1,2", countType: 1, sideWeight: "5", custom: false, consume: 10, trainingPoint: "tp", reqParts: null,
  breathTip: "bt", level: 2, sideNum: 1,
}, o);
const LIB = [
  act(210, "Arm Circles", { actionType: 2, countType: 2, sideNum: 0, level: 1 }),
  act(305, "Bench Press", { sideNum: 2, sideWeight: "7.5" }),
  act(311, "Cable Row", { muscleParts: "3", sideNum: 1 }),
  act(320, "Push-Up", { sideNum: 0, level: 1 }),          // reps, no load
  act(330, "Plank", { sideNum: 0, countType: 2 }),         // seconds, no load
  act(402, "Hamstring Stretch", { actionType: 1, countType: 2, sideNum: 0, level: 1, muscleParts: "5" }),
  act(9001, "My | Custom\nMove", { custom: true, sideNum: 1 }),
];
const FIX = JSON.parse(fs.readFileSync(path.join(__dirname, "../qa/fixtures/action-list-real.json"), "utf8"));
const REAL = Array.isArray(FIX) ? FIX : FIX.data;

const file = (routines, extra = {}) => JSON.stringify({ format: "myinnox1-routines", formatVersion: 1, routines, ...extra });
const okRoutine = (o = {}) => ({ name: "Push A", main: [{ actionId: 305, sets: 4, reps: 8 }], ...o });
const parse = (routines, extra, opts) => A.parseRoutines(file(routines, extra), LIB, opts);
const codes = (r) => r.errors.map((e) => e.code);

// ---------- library export ----------
test("libraryForAI: counts, language, names instead of codes, stable order, no URLs", () => {
  const lib = A.libraryForAI(LIB.slice().reverse(), { lang: "de", now: Date.UTC(2026, 10, 6, 10) });
  assert.equal(lib.format, "myinnox1-library");
  assert.equal(lib.formatVersion, 1);
  assert.equal(lib.language, "de");
  assert.equal(lib.exportedAt, "2026-11-06T10:00:00.000Z");
  assert.deepEqual(lib.actions.map((a) => a.id), [210, 305, 311, 320, 330, 402, 9001]);
  assert.deepEqual(lib.actions[1], { id: 305, name: "Bench Press", type: "strength", level: "intermediate", bodyParts: ["chest", "arm"], load: "combined", measure: "reps", custom: false });
  assert.deepEqual(lib.actions[0], { id: 210, name: "Arm Circles", type: "warmup", level: "beginner", bodyParts: ["chest", "arm"], load: "none", measure: "seconds", custom: false });
  assert.equal(lib.actions[5].type, "stretch");
  const text = JSON.stringify(lib);
  assert.ok(!/png|mp4|trainingPoint|breathTip|sideWeight/.test(text));
});

test("libraryForAI: custom filter", () => {
  assert.equal(A.libraryForAI(LIB, { includeCustom: false }).actions.length, 6);
  assert.equal(A.libraryForAI(LIB, { includeCustom: true }).actions.length, 7);
  assert.equal(A.libraryForAI(LIB).actions.length, 7); // default on
  assert.ok(A.libraryForAI(LIB, { includeCustom: false }).actions.every((a) => !a.custom));
});

test("libraryTable: one row per action, pipes and newlines in names neutralised", () => {
  const rows = A.libraryTable(A.libraryForAI(LIB).actions).split("\n");
  assert.equal(rows[0], "id | name | type | level | parts | load | measure");
  assert.equal(rows.length, 8);
  assert.equal(rows[2], "305 | Bench Press | strength | intermediate | chest,arm | combined | reps");
  assert.equal(rows[7], "9001 | My Custom Move | strength | intermediate | chest,arm | per_side | reps");
});

test("filenames", () => {
  assert.equal(A.libraryFilename("fr", Date.UTC(2026, 10, 6)), "myinnox1-library-fr-2026-11-06.json");
  assert.equal(A.guideFilename(Date.UTC(2026, 10, 6)), "myinnox1-routines-guide-2026-11-06.md");
});

// ---------- prompt ----------
test("prompt: slimmed library ids appear once as table rows, ends with the history section, carries the version", () => {
  for (const lib of [LIB, REAL]) {
    const prompt = A.buildPrompt(lib, { lang: "en" });
    const entries = A.libraryForAI(lib).actions.filter((e) => !(e.type === "strength" && e.load === "none"));
    const warmCount = entries.filter((e) => e.type === "warmup").length;
    const stretchCount = entries.filter((e) => e.type === "stretch").length;
    assert.ok(prompt.split("\n").filter((l) => l.includes(" | warmup | ")).length <= Math.min(8, warmCount));
    assert.ok(prompt.split("\n").filter((l) => l.includes(" | stretch | ")).length <= Math.min(8, stretchCount));
    const isPromptStrength = (x) => {
      const nl = String(x.name || "").toLowerCase();
      return x.type === "strength" && x.load !== "none" && ![509, 646, 575, 602].includes(x.id)
        && !["mat ", "double loop", "single loop"].some((p) => nl.startsWith(p))
        && !["alternating", "hip thrust", "lying fly", "lying rope crunch"].some((p) => nl.includes(p));
    };
    for (const e of entries.filter(isPromptStrength)) {
      const n = prompt.split("\n").filter((l) => l.startsWith(e.id + " | ")).length;
      assert.equal(n, 1, `id ${e.id}`);
    }
    assert.ok(prompt.endsWith("No relevant loaded strength exercise history was found."));
    assert.ok(!prompt.endsWith("My goal: "));
    assert.ok(prompt.startsWith("# MyInnoX1 routine builder\n"));
    assert.ok(!prompt.includes("prompt version"));
    assert.ok(!prompt.includes("{{"));
  }
});

test("prompt: custom actions can be left out", () => {
  const p = A.buildPrompt(LIB, { includeCustom: false });
  assert.ok(!/^9001 \|/m.test(p));
});

test("prompt includes selected goal, days, split preference, notes, history and flexible AI names", () => {
  const p = A.buildPrompt(LIB, {
    trainingGoal: "fat_loss", daysPerWeek: 4, splitStyle: "upper_lower", customNotes: "Avoid overhead work; prefer Mon/Tue/Thu/Sat.",
    performanceHistory: { exercises: [{ actionId: 305, name: "Bench Press", side_mode: "combined", history: [
      { date: "2026-01-01", sets: [{ load_per_cable_kg: 20, reps: 10 }] },
      { date: "2026-01-08", sets: [{ load_per_cable_kg: 20, reps: 11 }] },
      { date: "2026-01-15", sets: [{ load_per_cable_kg: 20, reps: 12 }] },
    ] }] },
  });
  assert.match(p, /Training days per week: 4\. Create exactly 4 distinct routines/);
  assert.match(p, /Fat Loss & Muscle Retention/);
  assert.match(p, /Upper \/ Lower split/);
  assert.match(p, /Avoid overhead work/);
  assert.match(p, /305 \| Bench Press \| combined \| Standard \| Peak: 20kg x 12 \(2026-01-15\)/);
  assert.doesNotMatch(p, /PLATEAU ALERT/);
  assert.match(p, /Prefix every routine name with exactly "\[AI\] "/);
  assert.match(p, /moderately increase weightKg \(\+1\.5-2\.5 kg/);
  assert.match(p, /Keep isolation movements such as face pulls and lateral raises in Standard \(mode 0\)/);
  assert.match(p, /Reserve Eccentric \(mode 1\) and Chains \(mode 2\) strictly for compound exercises/);
  assert.ok(p.includes("## User Performance History\n305 | Bench Press"));
  assert.ok(!p.endsWith("My goal: "));
  assert.ok(!p.endsWith("My goal:"));
});

test("summarizeHistory filters noise, combines same-date sessions and only flags flat recent load", () => {
  const lines = A.summarizeHistory({ exercises: [
    { actionId: 1, name: "Reserved", side_mode: "combined", history: [] },
    { actionId: 2, name: "", side_mode: "combined", history: [] },
    { actionId: 3, name: "Bodyweight", side_mode: "none", history: [{ date: "2026-01-01", sets: [{ load_per_cable_kg: 10, reps: 10 }] }] },
    { actionId: 4, name: "No load", side_mode: "per-side", history: [{ date: "2026-01-01", sets: [{ load_per_cable_kg: 0, reps: 10 }] }] },
    { actionId: 5, name: "Row", side_mode: "per-side", history: [
      { date: "2026-01-01", sets: [{ load_per_cable_kg: 20, reps: 10 }] },
      { date: "2026-01-08", sets: [{ load_per_cable_kg: 20, reps: 8 }] },
      { date: "2026-01-08", sets: [{ load_per_cable_kg: 18, reps: 10 }] },
      { date: "2026-01-15", sets: [{ load_per_cable_kg: 20, reps: 10 }] },
    ] },
    { actionId: 6, name: "Progressing", side_mode: "combined", history: [
      { date: "2026-01-01", sets: [{ load_per_cable_kg: 15, reps: 10 }] },
      { date: "2026-01-08", sets: [{ load_per_cable_kg: 20, reps: 8 }] },
      { date: "2026-01-15", sets: [{ load_per_cable_kg: 22, reps: 8 }] },
    ] },
    { actionId: 7, name: "Recovering", side_mode: "per-side", history: [
      { date: "2026-01-01", sets: [{ load_per_cable_kg: 20, reps: 8 }] },
      { date: "2026-01-08", sets: [{ load_per_cable_kg: 15, reps: 10 }] },
      { date: "2026-01-15", sets: [{ load_per_cable_kg: 20, reps: 10 }] },
    ] },
  ] });
  assert.equal(lines.length, 3);
  assert.match(lines[0], /Latest \(2026-01-15\): 10x20kg/);
  assert.doesNotMatch(lines[0], /PLATEAU ALERT/);
  assert.doesNotMatch(lines[1], /PLATEAU ALERT/);
  assert.doesNotMatch(lines[2], /PLATEAU ALERT/);
});

test("summarizeHistory tracks peaks, latest sets, and plateaus independently per action and mode", () => {
  const dates = ["2026-11-01", "2026-11-08", "2026-11-15"];
  const session = (date, load, reps, mode) => ({ date, sets: [{ load_per_cable_kg: load, reps, ...(mode === undefined ? {} : { mode }) }] });
  const lines = A.summarizeHistory({ exercises: [
    { actionId: 524, name: "Bench Press (Bar)", side_mode: "combined", history: [
      session(dates[0], 20, 8), session(dates[1], 20, 9, "0"), session(dates[2], 20, 10, 0),
      session(dates[0], 25, 10, 1), session(dates[1], 27, 8, 1), session(dates[2], 27, 9, 1),
      session(dates[1], 30, 6, 2), session(dates[2], 31, 6, 2),
      session(dates[2], 32, 5, 3),
    ] },
    { actionId: 80, name: "Cable Row", side_mode: "per-side", history: [session(dates[2], 12, 12, 3)] },
  ] });
  assert.deepEqual(lines.map((line) => Number(line.split(" | ")[0])), [80, 524, 524, 524, 524]);
  assert.match(lines[1], /\| Standard \| Peak: 20kg x 10/);
  assert.doesNotMatch(lines[1], /PLATEAU ALERT/);
  assert.match(lines[2], /\| Eccentric \| Peak: 27kg x 9/);
  assert.doesNotMatch(lines[2], /PLATEAU ALERT/);
  assert.match(lines[3], /\| Chains \| Peak: 31kg x 6/);
  assert.doesNotMatch(lines[3], /PLATEAU ALERT/);
  assert.match(lines[4], /\| Speed \| Peak: 32kg x 5/);
  assert.doesNotMatch(lines[4], /PLATEAU ALERT/);
  assert.match(A.buildPrompt(LIB, { performanceHistory: { exercises: [{ actionId: 524, name: "Bench", side_mode: "combined", history: [session(dates[2], 20, 10)] }] } }), /tracks a specific exercise and resistance mode .* independently/);
});

test("raw extData powerMode becomes separate Eccentric and Chains history lines", () => {
  const fixture = JSON.parse(fs.readFileSync(path.join(__dirname, "..", "qa", "fixtures", "record-detail-22401.json"), "utf8"));
  const raw = fixture.data.extData[0];
  const rows = [
    { ...raw, id: 1, sort: 1, powerMode: 1, modeParam: '{"kgLX1":240,"kgLX2":200}', weight: 250, count: 10 },
    { ...raw, id: 2, sort: 2, powerMode: 2, modeParam: '{"kgTL1":170,"kgTL2":230,"kgTL3":500}', weight: 275, count: 8 },
  ];
  const group = ACT.groupSets(rows)[0];
  assert.deepEqual(group.sets.map((set) => set.mode), [1, 2]);
  assert.deepEqual(group.sets.map((set) => set.modeParam), [rows[0].modeParam, rows[1].modeParam]);
  const lines = A.summarizeHistory({ exercises: [{
    actionId: group.actionId, name: group.actionName, side_mode: "combined",
    history: [{ date: "2026-11-23", sets: group.sets.map((set) => ({ load_per_cable_kg: set.weightKg, reps: set.count, mode: set.mode, modeParam: set.modeParam })) }],
  }] });
  assert.equal(lines.length, 2);
  assert.match(lines[0], /\| Eccentric \| Peak: 25kg x 10/);
  assert.match(lines[1], /\| Chains \| Peak: 27\.5kg x 8/);
});

test("alternating and banned movements are permanently excluded from library and history", () => {
  const lines = A.summarizeHistory({ exercises: [
    { actionId: 515, name: "Alternating Bench Press", side_mode: "per_side", history: [{ date: "2026-11-20", sets: [{ load_per_cable_kg: 15, reps: 10 }] }] },
    { actionId: 675, name: "Seated Alternating Leg Extension", side_mode: "per_side", history: [{ date: "2026-11-20", sets: [{ load_per_cable_kg: 20, reps: 24 }] }] },
    { actionId: 509, name: "Belt Hip Thrust", side_mode: "combined", history: [{ date: "2026-11-20", sets: [{ load_per_cable_kg: 40, reps: 10 }] }] },
  ] });
  assert.equal(lines.length, 0);

  const prompt = A.buildPrompt(LIB);
  assert.doesNotMatch(prompt, /actionId 675/);
  assert.doesNotMatch(prompt, /Alternating Bench Press/);
});

test("prompt defines 5-8 distinct exercises by unique actionId with ramp-up, drop-set, and top-set rules", () => {
  const prompt = A.buildPrompt(LIB);
  assert.match(prompt, /5–8 distinct exercises \(unique `actionId`s\) per routine/);
  assert.match(prompt, /still counts as \*\*1 exercise\*\*/);
  assert.match(prompt, /\*\*Goal-Driven Multi-Step Calibration:\*\*/);
  assert.match(prompt, /Fat Loss & Muscle Retention:/);
  assert.match(prompt, /Hypertrophy \/ Muscle Gain:/);
  assert.match(prompt, /Strength \/ Power:/);
  assert.match(prompt, /\*\*Ramp-Up Warm-Up Step:\*\*/);
  assert.match(prompt, /\*\*Drop Set Finisher \(3-Step Structure\):\*\*/);
  assert.match(prompt, /3 consecutive steps.*Final Top-Set Trigger Step.*restSeconds: 0/);
  assert.match(prompt, /evaluate progression strictly on \*\*Top Working Sets\*\*/);
  assert.match(prompt, /never combine a resistance mode switch with a weight jump/i);
});

test("body composition prompt reports latest deltas, segment values, and asymmetry alerts", () => {
  const previous = A.snapshotFromValues("2026-01-01", { weightKg: 70, bodyFatPct: 20, skeletalMuscleKg: 30 }, {
    rightArm: { muscleKg: 1.8 }, leftArm: { muscleKg: 1.5 }, rightLeg: { muscleKg: 5.2 }, leftLeg: { muscleKg: 5.0 },
  });
  const latest = A.snapshotFromValues("2026-02-01", { weightKg: 69, bodyFatPct: 19, skeletalMuscleKg: 29.6 }, {
    rightArm: { muscleKg: 1.9, fatKg: 0.3 }, leftArm: { muscleKg: 1.6 }, rightLeg: { muscleKg: 5.2 }, leftLeg: { muscleKg: 4.9 },
  });
  const status = A.bodyCompositionStatus([previous], latest);
  assert.match(status.section, /Overall \(2026-02-01\): Weight 69\.00 kg \(-1\.00 kg\) \| Body Fat 19\.0% \(-1\.0%\) \| Skeletal Muscle 29\.60 kg \(-0\.40 kg\)/);
  assert.match(status.section, /Segments: Right Arm Muscle 1\.90kg \(\+0\.10kg\) \/ Fat 0\.30kg/);
  assert.match(status.section, /\[ASYMMETRY ALERT: Left Arm lags by 0\.30kg \(17\.1%\) - include unilateral isolation work\]/);
  assert.match(status.section, /\[ASYMMETRY ALERT: Left Leg lags by 0\.30kg \(5\.9%\) - include unilateral isolation work\]/);
  assert.doesNotMatch(status.section, /\[RECOVERY ALERT\]/);
  assert.doesNotMatch(status.section, /\[RECOMP \/ FAT LOSS ON TRACK\]/);
  assert.equal(status.snapshotCount, 2);
  const prompt = A.buildPrompt(LIB, { bodySnapshots: [previous], currentBodySnapshot: latest });
  assert.match(prompt, /## Body Composition Status/);
  assert.doesNotMatch(prompt, /\[RECOVERY ALERT\]/);
  assert.doesNotMatch(prompt, /\[RECOMP \/ FAT LOSS ON TRACK\]/);
  assert.match(prompt, /order the weaker\/smaller side first/);
  assert.ok(!prompt.endsWith("My goal:"));
});

test("body snapshot upsert replaces the same date and omits empty metric history", () => {
  const first = A.snapshotFromValues("2026-01-01", { weightKg: 70 });
  const replacement = A.snapshotFromValues("2026-01-01", { weightKg: 69.5 });
  const rows = A.upsertBodySnapshot([first], replacement);
  assert.equal(rows.length, 1);
  assert.equal(rows[0].overall.weightKg, 69.5);
  assert.equal(A.snapshotFromValues("2026-01-02", {}, {}), null);
  assert.equal(A.bodyCompositionStatus([], null).section, "");
});

test("prompt: its own example parses against the library (drift guard)", () => {
  for (const lib of [LIB, REAL, REAL.filter((a) => !a.custom).slice(0, 12)]) {
    const prompt = A.buildPrompt(lib);
    const r = A.parseRoutines(prompt, lib); // also proves extraction from chatty text with a fence
    assert.equal(r.fatal, null);
    assert.deepEqual(r.errors, [], A.errorsForAI(r.errors));
    assert.ok(r.programs.length >= 2);
    assert.ok(r.programs.every((p) => p.program.mainStepList.length > 0));
    const exampleSteps = r.programs[0].program.mainStepList;
    assert.ok(exampleSteps.some((s) => s.mode === 1 && s.modeParam === '{"kgLX1":240,"kgLX2":200}'));
    assert.ok(exampleSteps.some((s) => s.mode === 0 && s.modeParam === "{}"));
    assert.ok(r.schedule.length >= 2);
  }
});

test("guide: no library table, mentions the file name", () => {
  const g = A.buildGuide(LIB, { lang: "es", now: Date.UTC(2026, 10, 6) });
  assert.ok(g.includes("myinnox1-library-es-2026-11-06.json"));
  assert.ok(!/^305 \|/m.test(g));
  assert.ok(!g.includes("My goal:"));
  assert.ok(A.parseRoutines(g, LIB).errors.length === 0);
});

// ---------- extractJson ----------
test("extractJson: plain, fenced, chatty, braces in strings, stray braces first", () => {
  const o = { format: "x", a: "}{" };
  assert.deepEqual(A.extractJson(JSON.stringify(o)), o);
  assert.deepEqual(A.extractJson("Sure!\n```json\n" + JSON.stringify(o, null, 2) + "\n```\nHope it helps {really}"), o);
  assert.deepEqual(A.extractJson("see {not json} then " + JSON.stringify(o)), o);
  assert.deepEqual(A.extractJson("﻿" + JSON.stringify(o)), o);
  assert.equal(A.extractJson("no braces"), null);
  assert.equal(A.extractJson('{"a": '), null);
  assert.equal(A.extractJson(null), null);
});

// ---------- parseRoutines ----------
test("valid file: hydrated programs, schedule, no errors", () => {
  const r = A.parseRoutines(file([
    okRoutine({ description: "d", level: "advanced", warmUp: [{ actionId: 210, sets: 1, seconds: 30 }], cooldown: [{ actionId: 402, sets: 1, seconds: 30 }] }),
    { name: "Pull A", main: [{ actionId: 311, sets: 3, reps: 12, restSeconds: 60, weightKg: 12.5 }] },
  ], { schedule: [{ weekday: "mon", routine: "Push A" }, { weekday: "wed", routine: "pull a" }] }), LIB);
  assert.equal(r.fatal, null);
  assert.deepEqual(r.errors, []);
  const p = r.programs[0].program;
  assert.equal(p.name, "Push A");
  assert.equal(p.description, "d");
  assert.equal(p.level, 3);
  assert.deepEqual([p.warmUpStepList[0].stage, p.mainStepList[0].stage, p.relaxStepList[0].stage], [1, 2, 3]);
  assert.equal(r.programs[1].program.level, 1);
  assert.equal(r.programs[1].program.mainStepList[0].sideWeight, 125);
  assert.deepEqual(r.schedule, [{ weekday: "mon", routine: "Push A" }, { weekday: "wed", routine: "Pull A" }]);
  // goes through the existing save path
  const body = IO.toSaveBody(p);
  assert.equal(body.mainStepList[0].actionLibraryId, 305);
  assert.equal(body.mainStepList[0].sort, 1);
});

test("fatal: wrong format, newer version, empty, too many, not JSON, no library", () => {
  const f = (txt, lib = LIB) => A.parseRoutines(txt, lib).fatal;
  assert.equal(f("hello").code, "no-json");
  assert.equal(f(JSON.stringify({ format: "myinnox1-program", formatVersion: 1, programs: [] })).code, "wrong-format");
  assert.equal(f(JSON.stringify({ routines: [] })).code, "wrong-format");
  assert.equal(f(JSON.stringify({ format: "myinnox1-routines", routines: [] })).code, "wrong-format");
  assert.deepEqual(f(JSON.stringify({ format: "myinnox1-routines", formatVersion: 3, routines: [] })), { code: "newer-version", version: 3 });
  assert.equal(f(JSON.stringify({ format: "myinnox1-routines", formatVersion: 1, routines: [] })).code, "no-routines");
  assert.equal(f(JSON.stringify({ format: "myinnox1-routines", formatVersion: 1, routines: {} })).code, "no-routines");
  const eight = Array.from({ length: 8 }, (_, i) => okRoutine({ name: "R" + i }));
  assert.equal(f(file(eight)).code, "too-many-routines");
  assert.equal(f(file([okRoutine()]), []).code, "library-unavailable");
  assert.equal(A.parseRoutines(file(Array.from({ length: 7 }, (_, i) => okRoutine({ name: "R" + i }))), LIB).fatal, null);
});

test("routine rules: name, duplicates, level, description, main, list types", () => {
  assert.deepEqual(codes(parse([okRoutine({ name: "  " })])), ["no-name"]);
  assert.deepEqual(codes(parse([okRoutine({ name: undefined })])), ["no-name"]);
  assert.deepEqual(codes(parse([okRoutine(), okRoutine({ name: " push a " })])), ["duplicate-name"]);
  assert.deepEqual(codes(parse([okRoutine({ level: "expert" })])), ["bad-level"]);
  assert.deepEqual(codes(parse([okRoutine({ level: 2 })])), ["bad-level"]);
  assert.deepEqual(codes(parse([okRoutine({ description: 5 })])), ["bad-text"]);
  assert.deepEqual(codes(parse([okRoutine({ main: [] })])), ["no-main"]);
  assert.deepEqual(codes(parse([okRoutine({ main: undefined })])), ["no-main"]);
  assert.deepEqual(codes(parse([okRoutine({ warmUp: "stretch" })])), ["list-not-array"]);
  assert.deepEqual(codes(parse([okRoutine({ cooldown: {} })])), ["list-not-array"]);
  assert.deepEqual(codes(parse(["x"])), ["routine-not-object"]);
  assert.deepEqual(codes(parse([okRoutine({ warmUp: null, cooldown: null, level: null })])), []);
});

const stepCodes = (step, extra) => codes(parse([okRoutine({ main: [step] , ...extra })]));
test("step rules: actionId", () => {
  assert.deepEqual(stepCodes({ actionId: 999, sets: 3, reps: 8 }), ["unknown-action"]);
  assert.deepEqual(stepCodes({ actionId: "305", sets: 3, reps: 8 }), ["bad-action-id"]);
  assert.deepEqual(stepCodes({ actionId: 305.5, sets: 3, reps: 8 }), ["bad-action-id"]);
  assert.deepEqual(stepCodes({ sets: 3, reps: 8 }), ["bad-action-id"]);
  assert.deepEqual(stepCodes(7), ["step-not-object"]);
  assert.deepEqual(stepCodes(null), ["step-not-object"]);
  assert.deepEqual(stepCodes({ actionId: 9001, sets: 3, reps: 8 }), []); // custom ids are in the list passed in
});

test("step rules: sets 1-10, reps 1-100, seconds 5-600, rest 0-300 (boundaries)", () => {
  const ok = (s) => assert.deepEqual(stepCodes(s), [], JSON.stringify(s));
  const bad = (s, f) => { const r = parse([okRoutine({ main: [s] })]); assert.deepEqual(codes(r), ["bad-int"], JSON.stringify(s)); assert.equal(r.errors[0].field, f); };
  ok({ actionId: 305, sets: 1, reps: 1 });
  ok({ actionId: 305, sets: 10, reps: 100, restSeconds: 300 });
  ok({ actionId: 305, sets: 3, reps: 8, restSeconds: 0 });
  ok({ actionId: 330, sets: 3, seconds: 5 });
  ok({ actionId: 330, sets: 3, seconds: 600 });
  bad({ actionId: 305, sets: 0, reps: 8 }, "sets");
  bad({ actionId: 305, sets: 11, reps: 8 }, "sets");
  bad({ actionId: 305, sets: 2.5, reps: 8 }, "sets");
  bad({ actionId: 305, sets: "3", reps: 8 }, "sets");
  bad({ actionId: 305, reps: 8 }, "sets");
  bad({ actionId: 305, sets: 3, reps: 0 }, "reps");
  bad({ actionId: 305, sets: 3, reps: 101 }, "reps");
  bad({ actionId: 305, sets: 3, reps: 8.5 }, "reps");
  bad({ actionId: 305, sets: 3, reps: "8" }, "reps");
  bad({ actionId: 330, sets: 3, seconds: 4 }, "seconds");
  bad({ actionId: 330, sets: 3, seconds: 601 }, "seconds");
  bad({ actionId: 305, sets: 3, reps: 8, restSeconds: 301 }, "restSeconds");
  bad({ actionId: 305, sets: 3, reps: 8, restSeconds: -1 }, "restSeconds");
  bad({ actionId: 305, sets: 3, reps: 8, restSeconds: 1.5 }, "restSeconds");
});

test("step rules: reps vs seconds must match the action's measure", () => {
  assert.deepEqual(stepCodes({ actionId: 305, sets: 3 }), ["reps-required"]);
  assert.deepEqual(stepCodes({ actionId: 305, sets: 3, seconds: 30 }), ["reps-required", "seconds-forbidden"]);
  assert.deepEqual(stepCodes({ actionId: 305, sets: 3, reps: 8, seconds: 30 }), ["seconds-forbidden"]);
  assert.deepEqual(stepCodes({ actionId: 330, sets: 3 }), ["seconds-required"]);
  assert.deepEqual(stepCodes({ actionId: 330, sets: 3, reps: 10 }), ["seconds-required", "reps-forbidden"]);
  assert.deepEqual(stepCodes({ actionId: 330, sets: 3, seconds: 30, reps: 10 }), ["reps-forbidden"]);
  assert.deepEqual(stepCodes({ actionId: 305, sets: 3, reps: 8, seconds: null }), []); // null = absent
});

test("step rules: weightKg", () => {
  const w = (weightKg) => stepCodes({ actionId: 305, sets: 3, reps: 8, weightKg });
  assert.deepEqual(w(0), []);
  assert.deepEqual(w(12.5), []);
  assert.deepEqual(w(0.1), []);
  assert.deepEqual(w(20), []);
  assert.deepEqual(w(null), []);
  assert.deepEqual(w(-1), ["bad-weight"]);
  assert.deepEqual(w(12.25), ["bad-weight"]);
  assert.deepEqual(w("20"), ["bad-weight"]);
  assert.deepEqual(w(301), ["bad-weight"]);
});

test("weight on a load:none action is a warning, not an error, and is not applied", () => {
  const r = parse([okRoutine({ main: [{ actionId: 320, sets: 3, reps: 10, weightKg: 30 }] })]);
  assert.deepEqual(r.errors, []);
  assert.deepEqual(r.warnings.map((w) => w.code), ["weight-ignored"]);
  assert.equal(r.programs[0].program.mainStepList[0].sideWeight, 300); // explicit weightKg maps to tenths even though load:none ignores it
});

test("unknown fields are ignored", () => {
  assert.deepEqual(stepCodes({ actionId: 305, sets: 3, reps: 8, tempo: "3-1-1", note: "x" }), []);
});

test("errors name routine, list and step", () => {
  const r = parse([okRoutine({ name: "Legs A", main: [{ actionId: 305, sets: 3, reps: 8 }, { actionId: 305, sets: 3, reps: 8 }, { actionId: 999, sets: 3, reps: 8 }] })]);
  assert.equal(A.errorText(r.errors[0]), "Legs A / main / step 3: actionId 999 is not in your library.");
  const r2 = parse([okRoutine({ warmUp: [{ actionId: 210, sets: 1 }] })]);
  assert.equal(A.errorText(r2.errors[0]), "Push A / warmUp / step 1: seconds is required because this action is counted in seconds.");
  assert.equal(A.errorText({ code: "no-main", routine: "R", list: "main" }), 'R / main: "main" needs at least one step.');
});

test("all problems are reported in one go (not just the first)", () => {
  const r = parse([okRoutine({ main: [{ actionId: 999, sets: 0, reps: 8 }, { actionId: 305, sets: 3 }] })]);
  assert.deepEqual(codes(r), ["unknown-action", "bad-int", "reps-required"]);
});

test("skipBad: bad steps are dropped and reported; routine blocked only when nothing is left", () => {
  const routines = [okRoutine({ main: [{ actionId: 305, sets: 3, reps: 8 }, { actionId: 999, sets: 3, reps: 8 }] }), { name: "All bad", main: [{ actionId: 999, sets: 1, reps: 1 }] }];
  const strict = parse(routines);
  assert.equal(strict.errors.length, 2);
  const lenient = parse(routines, {}, { skipBad: true });
  assert.deepEqual(lenient.programs[0].errors, []);
  assert.equal(lenient.programs[0].program.mainStepList.length, 1);
  assert.deepEqual(lenient.programs[0].warnings.map((w) => [w.code, w.skipped]), [["unknown-action", true]]);
  assert.match(A.errorText(lenient.programs[0].warnings[0]), /Skipped step/);
  assert.deepEqual(lenient.programs[1].errors.map((e) => e.code), ["no-main"]);
  // routine-level errors are never skipped
  assert.deepEqual(codes(parse([okRoutine({ level: "x" })], {}, { skipBad: true })), ["bad-level"]);
});

test("schedule: valid, missing routine, bad weekday, not a list; does not block routines", () => {
  const ok = parse([okRoutine()], { schedule: [{ weekday: "sun", routine: "Push A" }] });
  assert.deepEqual(ok.errors, []);
  const miss = parse([okRoutine()], { schedule: [{ weekday: "mon", routine: "Nope" }, { weekday: "monday", routine: "Push A" }, "x"] });
  assert.deepEqual(codes(miss), ["schedule-unknown-routine", "bad-weekday", "bad-weekday"]);
  assert.equal(A.errorText(miss.errors[0]), 'schedule[1]: schedule refers to "Nope", which is not a routine name in this file.');
  assert.deepEqual(miss.programs[0].errors, []);
  assert.deepEqual(codes(parse([okRoutine()], { schedule: {} })), ["schedule-not-array"]);
  assert.deepEqual(parse([okRoutine()]).schedule, []);
});

test("chatty and fenced input", () => {
  const txt = "Here is your plan!\n```json\n" + file([okRoutine()]) + "\n```\nLet me know if you want changes.";
  const r = A.parseRoutines(txt, LIB);
  assert.equal(r.fatal, null);
  assert.equal(r.programs.length, 1);
});

test("errorsForAI: plain text list, skips warnings/skipped, empty when nothing to report", () => {
  const r = parse([okRoutine({ main: [{ actionId: 999, sets: 3, reps: 8 }, { actionId: 320, sets: 1, reps: 1, weightKg: 5 }] })]);
  const txt = A.errorsForAI(r.errors);
  assert.match(txt, /^The myinnox1-routines JSON could not be imported/);
  assert.match(txt, /- Push A \/ main \/ step 1: actionId 999 is not in your library\./);
  assert.ok(!/weightKg is ignored/.test(txt));
  assert.equal(A.errorsForAI([]), "");
  assert.match(A.errorsForAI([], { code: "no-json" }), /No JSON object was found/);
});

// ---------- hydration ----------
function realAddStep(a) {
  const src = fs.readFileSync(path.join(__dirname, "app.js"), "utf8");
  const m = /function addStepFromAction\(a\) \{[\s\S]*?\n\}\n/.exec(src);
  assert.ok(m, "addStepFromAction not found in app.js");
  const ctx = { currentCourse: { mainStepList: [] }, renderStepsTable() {}, Number, Math, Object };
  vm.createContext(ctx);
  vm.runInContext(m[0] + "\naddStepFromAction(__a);", Object.assign(ctx, { __a: a }));
  return JSON.parse(JSON.stringify(ctx.currentCourse.mainStepList[0])); // out of the vm realm
}

test("hydrateStep defaults omitted weight to 10 kg, preserving explicit step weight", () => {
  for (const a of LIB.concat(REAL.slice(0, 60))) {
    const mine = A.hydrateStep({ actionId: a.id }, a, { sort: 1, stage: 2 });
    assert.equal(mine.sideWeight, 100, `action ${a.id}`);
    assert.deepEqual([mine.mode, mine.modeParam], [0, "{}"]);
  }
});

test("hydrateStep: user values, kg -> tenths rounding, stages", () => {
  const a = LIB[1]; // combined, library default 7.5 kg
  const h = (weightKg) => A.hydrateStep({ actionId: 305, sets: 4, reps: 9, restSeconds: 90, weightKg }, a, { stage: 2, sort: 3 });
  assert.equal(h(12.5).sideWeight, 125);
  assert.equal(h(0.1).sideWeight, 1);
  assert.equal(h(0).sideWeight, 0);
  assert.equal(h(20).sideWeight, 200);
  assert.equal(h(0.3).sideWeight, 3); // 0.3 * 10 = 3.0000000000000004
  assert.equal(h(1.1).sideWeight, 11);
  assert.equal(h(undefined).sideWeight, 100); // requested routines default: 10 kg
  const s = h(5);
  assert.deepEqual([s.groupNum, s.count, s.restTime, s.sort, s.stage, s.mode, s.modeParam], [4, 9, 90, 3, 2, 0, "{}"]);
  const t = A.hydrateStep({ actionId: 330, sets: 2, seconds: 45 }, LIB[4], { stage: 3 });
  assert.deepEqual([t.count, t.countType, t.restTime, t.stage], [45, 2, 30, 3]);
});

test("routine imports map digital resistance modes and parameter defaults", () => {
  const a = LIB[1];
  const h = (step) => A.hydrateStep({ actionId: 305, sets: 3, reps: 8, ...step }, a);
  assert.deepEqual([h({ mode: 0 }).mode, h({ mode: 0 }).modeParam], [0, "{}"]);
  assert.deepEqual([h({ mode: 1, weightKg: 27.5 }).mode, JSON.parse(h({ mode: 1, weightKg: 27.5 }).modeParam)], [1, { kgLX1: 330, kgLX2: 275 }]);
  assert.deepEqual(JSON.parse(h({ mode: 2, weightKg: 27.5 }).modeParam), { kgTL1: 234, kgTL2: 316, kgTL3: 500 });
  assert.deepEqual(JSON.parse(h({ mode: 1 }).modeParam), { kgLX1: 120, kgLX2: 100 });
  assert.deepEqual(JSON.parse(h({ mode: 2 }).modeParam), { kgTL1: 85, kgTL2: 115, kgTL3: 500 });
  assert.deepEqual(JSON.parse(h({ mode: 1, weightKg: 27.5, modeParam: "" }).modeParam), { kgLX1: 330, kgLX2: 275 });
  assert.deepEqual(JSON.parse(h({ mode: 1, weightKg: 27.5, modeParam: { kgLX1: 140, kgLX2: 100 } }).modeParam), { kgLX1: 330, kgLX2: 275 });
  assert.deepEqual(JSON.parse(h({ mode: 2, weightKg: 27.5, modeParam: '{"kgTL1":100,"kgTL2":150,"kgTL3":420}' }).modeParam), { kgTL1: 234, kgTL2: 316, kgTL3: 420 });
  assert.deepEqual(JSON.parse(h({ mode: 3 }).modeParam), { kgSD1: 500 });
  assert.equal(h({ mode: 1, modeParam: '{"kgLX1":200,"kgLX2":90}' }).modeParam, '{"kgLX1":200,"kgLX2":90}');
  assert.equal(h({ mode: 2, modeParam: { kgTL1: 80 } }).modeParam, '{"kgTL1":80}');
  const prompt = A.buildPrompt(LIB);
  assert.match(prompt, /actual loads in kg \* 10 units, not percentages/);
  assert.match(prompt, /Omit modeParam whenever weightKg is provided/);
  assert.doesNotMatch(prompt, /"kgLX1": 240, "kgLX2": 200/);
});

test("routine importer accepts v1 and v2 and validates mode fields", () => {
  const legacy = parse([okRoutine({ main: [{ actionId: 305, sets: 2, reps: 8 }] })]);
  assert.equal(legacy.fatal, null);
  assert.deepEqual([legacy.programs[0].program.mainStepList[0].mode, legacy.programs[0].program.mainStepList[0].modeParam], [0, "{}"]);
  assert.equal(A.parseRoutines(file([okRoutine()], { formatVersion: 2 }), LIB).fatal, null);
  const invalidMode = parse([okRoutine({ main: [{ actionId: 305, sets: 2, reps: 8, mode: 4 }] })]);
  assert.deepEqual(codes(invalidMode), ["bad-int"]);
  const invalidParam = parse([okRoutine({ main: [{ actionId: 305, sets: 2, reps: 8, modeParam: "{bad" }] })]);
  assert.deepEqual(codes(invalidParam), ["bad-text"]);
  const emptyParam = parse([okRoutine({ main: [{ actionId: 305, sets: 2, reps: 8, weightKg: 27.5, mode: 1, modeParam: "" }] })]);
  assert.deepEqual([emptyParam.fatal, JSON.parse(emptyParam.programs[0].program.mainStepList[0].modeParam)], [null, { kgLX1: 330, kgLX2: 275 }]);
});

test("kg stays kg regardless of the account unit: stored value is tenths of kg only", () => {
  const r = parse([okRoutine({ main: [{ actionId: 305, sets: 3, reps: 8, weightKg: 22.5 }] })]);
  assert.equal(r.programs[0].program.mainStepList[0].sideWeight, 225);
});

test("real library: every action can be used in a minimal valid step", () => {
  const steps = REAL.map((a) => {
    const timed = a.countType === 2;
    return { actionId: a.id, sets: 1, ...(timed ? { seconds: 30 } : { reps: 10 }) };
  });
  const chunks = [];
  for (let i = 0; i < steps.length; i += 40) chunks.push(steps.slice(i, i + 40));
  const r = A.parseRoutines(file(chunks.map((c, i) => ({ name: "R" + i, main: c }))), REAL);
  assert.deepEqual(r.errors, []);
});

test("ProgramIOCore.parseImport dispatches by format; program format is unchanged", () => {
  const rt = IO.parseImport(file([okRoutine()]), { library: LIB });
  assert.equal(rt.fatal, null);
  assert.equal(rt.kind, "routines");
  assert.equal(rt.programs[0].name, "Push A");
  assert.deepEqual(rt.programs[0].errors, []);
  assert.equal(IO.parseImport(file([okRoutine()])).fatal.code, "library-unavailable");
  // tolerant extraction only when asked
  assert.equal(IO.parseImport("hi " + file([okRoutine()]), { library: LIB }).fatal.code, "bad-json");
  assert.equal(IO.parseImport("hi " + file([okRoutine()]), { library: LIB, tolerant: true }).fatal, null);
  const prog = JSON.stringify({ format: "myinnox1-program", formatVersion: 1, programs: [] });
  assert.equal(IO.parseImport(prog).fatal.code, "no-programs");
  assert.equal(IO.parseImport(prog).kind, undefined);
});

// ---------- diagnosis of malformed JSON ----------
const wrapped = (body) => "Here it is:\n```json\n" + body + "\n```\n";
test("malformed JSON is diagnosed, not mistaken for 'no JSON' or a wrong format", () => {
  const good = JSON.stringify({ format: "myinnox1-routines", formatVersion: 1, routines: [okRoutine()] }, null, 2);
  const cases = {
    "trailing comma": good.replace(/\n\s*\]\s*\n\}$/, ",\n  ]\n}").replace('"reps": 8', '"reps": 8,'),
    "comment": good.replace('"sets": 4', '// four sets\n"sets": 4'),
    "smart quotes": good.replace(/"/g, (m, off) => (off % 2 ? "”" : "“")),
    "truncated": good.slice(0, good.length - 30),
  };
  for (const [name, body] of Object.entries(cases)) {
    const r = A.parseRoutines(wrapped(body), LIB);
    assert.equal(r.fatal && r.fatal.code, "invalid-json", name);
    assert.ok(r.fatal.detail && r.fatal.detail.length > 3, name);
    const txt = A.errorsForAI([], r.fatal);
    assert.match(txt, /not valid JSON/, name);
    assert.match(txt, /trailing commas|commas/, name);
  }
  assert.equal(A.parseRoutines("no braces here", LIB).fatal.code, "no-json");
});

test("a nested object is only used when it carries a format key", () => {
  const inner = '{"actionId": 1, "sets": 1, "reps": 1}';
  assert.equal(A.extractJson(`{"routines": [ ${inner}, ], "x": 1}`), null);
  assert.deepEqual(A.extractJson(`{"routines": [ ${inner} // c\n ]}`), null);
  const nested = A.extractJson('{"broken": [1,], "inner": {"format": "myinnox1-routines", "a": 1}}');
  assert.equal(nested.format, "myinnox1-routines");
  // a top-level valid object without "format" is still returned (-> wrong-format, not no-json)
  assert.equal(A.parseRoutines('{"routines": []}', LIB).fatal.code, "wrong-format");
  const p = IO.parseImport("x {bad,} y", { library: LIB, tolerant: true });
  assert.equal(p.fatal.code, "invalid-json");
  assert.equal(IO.parseImport("no json", { library: LIB, tolerant: true }).fatal.code, "no-json");
});

test("extractJson stays fast on pathological input", () => {
  for (const txt of ["{".repeat(100000), '{"a":'.repeat(20000), '{"'.repeat(50000), "}".repeat(100000) + "{"]) {
    const t0 = process.hrtime.bigint();
    A.findJson(txt);
    const ms = Number(process.hrtime.bigint() - t0) / 1e6;
    assert.ok(ms < 200, `${txt.slice(0, 8)}... took ${ms}ms`);
  }
  // realistic chatty input still works
  const chatty = "Sure {as you wish}!\n```json\n" + file([okRoutine()]) + "\n```\nbye {x";
  assert.equal(A.extractJson(chatty).format, "myinnox1-routines");
});

// ---------- prompt <-> parser drift guards ----------
test("prompt states every numeric rule from LIMITS and every field the parser reads", () => {
  const p = A.buildPrompt(LIB);
  const L = A.LIMITS;
  for (const [k, [lo, hi]] of Object.entries({ sets: L.sets, reps: L.reps, seconds: L.seconds, restSeconds: L.restSeconds })) {
    assert.ok(p.includes(`- ${k}: whole number ${lo}-${hi}`), k);
  }
  assert.ok(p.includes(`${L.routines[0]} to ${L.routines[1]} items`));
  assert.ok(p.includes(`at most ${L.nameLength} characters`));
  assert.ok(p.includes(`at most ${L.descriptionLength} characters`));
  assert.ok(p.includes(`${L.weightKg[0]} to ${L.weightKg[1]}`));
  for (const f of ["format", "formatVersion", "routines", "schedule", "name", "description", "level", "warmUp", "main", "cooldown", "actionId", "sets", "reps", "seconds", "restSeconds", "weightKg", "mode", "modeParam", "weekday"]) {
    assert.ok(p.includes(`"${f}"`) || p.includes(`${f}:`), f);
  }
  for (const w of A.WEEKDAYS) assert.ok(p.includes(`"${w}"`), w);
  for (const l of A.LEVELS) assert.ok(p.includes(l), l);
});

test("the parser enforces exactly the LIMITS the prompt states (boundaries)", () => {
  const L = A.LIMITS;
  const reps = (n) => codes(parse([okRoutine({ main: [{ actionId: 305, sets: 1, reps: n }] })]));
  const secs = (n) => codes(parse([okRoutine({ main: [{ actionId: 330, sets: 1, seconds: n }] })]));
  const sets = (n) => codes(parse([okRoutine({ main: [{ actionId: 305, sets: n, reps: 5 }] })]));
  const rest = (n) => codes(parse([okRoutine({ main: [{ actionId: 305, sets: 1, reps: 5, restSeconds: n }] })]));
  const wt = (n) => codes(parse([okRoutine({ main: [{ actionId: 305, sets: 1, reps: 5, weightKg: n }] })]));
  for (const [fn, [lo, hi]] of [[reps, L.reps], [secs, L.seconds], [sets, L.sets], [rest, L.restSeconds], [wt, L.weightKg]]) {
    assert.deepEqual(fn(lo), []); assert.deepEqual(fn(hi), []);
    assert.equal(fn(lo - 1).length, 1); assert.equal(fn(hi + 1).length, 1);
  }
  const many = (n) => A.parseRoutines(file(Array.from({ length: n }, (_, i) => okRoutine({ name: "R" + i }))), LIB).fatal;
  assert.equal(many(L.routines[1]), null);
  assert.equal(many(L.routines[1] + 1).code, "too-many-routines");
});

test("routine name and description length caps", () => {
  const L = A.LIMITS;
  assert.deepEqual(codes(parse([okRoutine({ name: "n".repeat(L.nameLength) })])), []);
  const r = parse([okRoutine({ name: "n".repeat(L.nameLength + 1) })]);
  assert.deepEqual(codes(r), ["name-too-long"]);
  assert.match(A.errorText(r.errors[0]), /longer than 60 characters/);
  assert.deepEqual(codes(parse([okRoutine({ description: "d".repeat(L.descriptionLength) })])), []);
  assert.deepEqual(codes(parse([okRoutine({ description: "d".repeat(L.descriptionLength + 1) })])), ["description-too-long"]);
});

// ---------- round 2: truncated replies, stray objects, code-point caps ----------
test("truncated reply mid-step is invalid-json, not wrong-format", () => {
  const full = '{"format":"myinnox1-routines","formatVersion":1,"routines":[{"name":"A","main":[{"actionId":502,"sets":3,"reps":10},{"actionId":517,"sets":3,"reps":10}]}]}';
  const cut = "```json\n" + full.slice(0, full.length - 30);
  const r = A.parseRoutines(cut, LIB);
  assert.equal(r.fatal.code, "invalid-json");
  assert.match(r.fatal.detail, /cut off/);
  assert.match(A.errorsForAI([], r.fatal), /not valid JSON/);
  assert.equal(IO.parseImport(cut, { library: LIB, tolerant: true }).fatal.code, "invalid-json");
  // stray valid object before an invalid answer
  const bad = file([okRoutine()]).replace('"reps":8}', '"reps":8,}');
  assert.equal(A.parseRoutines('{"note":1}\n' + bad, LIB).fatal.code, "invalid-json");
});

test("fragments never win, but real answers still do", () => {
  assert.equal(A.parseRoutines('{"x":{"format":"other"}}', LIB).fatal.code, "wrong-format");
  assert.equal(A.parseRoutines('{"routines": []}', LIB).fatal.code, "wrong-format");
  assert.equal(A.parseRoutines("Sure {as asked}:\n```json\n" + file([okRoutine()]) + "\n```", LIB).fatal, null);
  assert.equal(A.parseRoutines('{"note":1}\n' + file([okRoutine()]), LIB).fatal, null);
});

test("name and description caps count characters, not UTF-16 units; shown names are truncated", () => {
  const L = A.LIMITS;
  assert.deepEqual(codes(parse([okRoutine({ name: "\u{1F4AA}".repeat(L.nameLength) })])), []);
  const long = "\u{1F4AA}".repeat(L.nameLength + 1);
  const r = parse([okRoutine({ name: long })]);
  assert.deepEqual(codes(r), ["name-too-long"]);
  assert.ok(Array.from(r.errors[0].routine).length <= 41);
  assert.ok(!A.errorText(r.errors[0]).includes(long));
  assert.deepEqual(codes(parse([okRoutine({ description: "\u{1F4AA}".repeat(L.descriptionLength) })])), []);
  assert.deepEqual(codes(parse([okRoutine({ description: "\u{1F4AA}".repeat(L.descriptionLength + 1) })])), ["description-too-long"]);
});

test("summarizeHistory injects verified telemetry micro-metrics and physiological alerts", () => {
  const history = {
    exercises: [
      { actionId: 305, name: "Bench Press", side_mode: "combined", history: [{ date: "2026-12-06", sets: [{ load_per_cable_kg: 20, reps: 12, mode: 0 }] }] },
      { actionId: 310, name: "Lat Pulldown", side_mode: "combined", history: [{ date: "2026-12-06", sets: [{ load_per_cable_kg: 25, reps: 10, mode: 0 }] }] },
      { actionId: 315, name: "Single Arm Row", side_mode: "per_side", history: [{ date: "2026-12-06", sets: [{ load_per_cable_kg: 15, reps: 12, mode: 0 }] }] },
      { actionId: 320, name: "Seated Row", side_mode: "combined", history: [{ date: "2026-12-06", sets: [{ load_per_cable_kg: 35, reps: 10, mode: 0 }] }] },
    ],
  };
  const cleanSessions = [
    {
      session_id: "2026-12-06_220000",
      date: "2026-12-06",
      sets: [
        { actionId: 305, action_name: "Bench Press", mode: 0, reps: 12, max_rom_l: 480, max_rom_r: 475, rom_dropoff_pct: -4.2, avg_vel: 410, velocity_loss_pct: 18.4, best_rep_mcv: 780, min_rep_mcv: 636, tut_sec: 32, rest_since_prev_sec: 95 },
        { actionId: 310, action_name: "Lat Pulldown", mode: 0, reps: 10, max_rom_l: 500, max_rom_r: 420, rom_dropoff_pct: -24.0, avg_vel: 300, tut_sec: 28, rest_since_prev_sec: 60 },
        { actionId: 315, action_name: "Single Arm Row", mode: 0, reps: 12, max_rom_l: 450, max_rom_r: 12, is_unilateral: true, active_side: "L", rom_dropoff_pct: -5.0, avg_vel: 380, tut_sec: 30, rest_since_prev_sec: 60 },
        { actionId: 320, action_name: "Seated Row", mode: 0, reps: 10, max_rom_l: 520, max_rom_r: 494, pause_count: 2, max_pause_sec: 2.4, total_pause_sec: 4.1, rom_dropoff_pct: -4.0, avg_vel: 400, tut_sec: 40, rest_since_prev_sec: 137 },
      ],
    },
  ];
  const lines = A.summarizeHistory(history, cleanSessions);
  assert.equal(lines.length, 4);
  assert.match(lines[0], /Max ROM 480\/475mm/);
  assert.match(lines[0], /ROM Drop-off -4\.2%/);
  assert.match(lines[0], /VL 18\.4% \(MCV 780→636mm\/s\)/);
  assert.match(lines[0], /Avg Vel 410mm\/s/);
  assert.match(lines[0], /TUT 32s, Actual Rest 95s/);
  assert.match(lines[1], /L\/R ROM diff 16\.0%/);
  assert.doesNotMatch(lines[2], /L\/R ROM diff/);
  assert.match(lines[3], /Intra-Set Pauses: 2 \(max 2\.4s\)/);
  assert.doesNotMatch(lines[0], /READY TO PROGRESS|EFFECTIVE STIMULUS|RECOVERY ALERT|REST-PAUSE DETECTED/);
  assert.doesNotMatch(lines[1], /READY TO PROGRESS|EFFECTIVE STIMULUS|RECOVERY ALERT|REST-PAUSE DETECTED/);
  assert.doesNotMatch(lines[3], /READY TO PROGRESS|EFFECTIVE STIMULUS|RECOVERY ALERT|REST-PAUSE DETECTED/);
});

test("Chains ROM calibration emits suggested kgTL3, ROM note, and partial modeParam hydration", () => {
  const history = {
    exercises: [{
      actionId: 305,
      name: "Bench Press",
      side_mode: "per-side",
      history: [{ date: "2026-12-12", sets: [{ load_per_cable_kg: 20, reps: 10, mode: 2, modeParam: '{"kgTL1":170,"kgTL2":230,"kgTL3":500}' }] }],
    }],
  };
  const cleanSessions = [{
    session_id: "2026-12-12_100000",
    date: "2026-12-12",
    sets: [{ actionId: 305, action_name: "Bench Press", mode: 2, reps: 10, max_rom_l: 342, max_rom_r: 338, rom_dropoff_pct: -4.0, avg_vel: 390, tut_sec: 28, rest_since_prev_sec: 90 }],
  }];
  const lines = A.summarizeHistory(history, cleanSessions);
  assert.match(lines[0], /\[Actual Max ROM: 342mm -> set kgTL3: 340\]/);
  assert.match(lines[0], /\[Chains ROM note:/);
  assert.match(A.PROMPT_TEXT, /STRICT Double Progression/);

  const action = { id: 305, name: "Bench Press", type: "strength", load: "per_side", measure: "reps", sideNum: 1, countType: 1 };
  const hydrated = A.hydrateStep({ actionId: 305, sets: 3, reps: 11, weightKg: 20, mode: 2, modeParam: { kgTL3: 340 } }, action);
  assert.deepEqual(JSON.parse(hydrated.modeParam), { kgTL1: 170, kgTL2: 230, kgTL3: 340 });
});

test("buildPrompt supports Progress-Only mode (no Library, no First-ask) and rebuildSplit=true", () => {
  const actions = [
    { id: 10, name: "Bench Press", actionType: 3, level: 1, sideNum: 1, countType: 1, bodyParts: ["Chest"] },
    { id: 20, name: "Cable Row", actionType: 3, level: 1, sideNum: 2, countType: 1, bodyParts: ["Back"] },
  ];
  const currentPlans = [{ name: "[AI] Day 1 - Upper", main: [{ actionId: 10, sets: 3, reps: 10, weightKg: 30, mode: 0 }] }];
  const pProg = A.buildPrompt(actions, { trainingGoal: "fat_loss", daysPerWeek: 5, currentPlans });
  assert.doesNotMatch(pProg, /## First, ask what you need/);
  assert.doesNotMatch(pProg, /## Library/);
  assert.doesNotMatch(pProg, /library table/i);
  assert.doesNotMatch(pProg, /from the library/i);
  assert.doesNotMatch(pProg, /pick from library/i);
  assert.doesNotMatch(pProg, /Match the library level/i);
  assert.match(pProg, /PROGRESS-ONLY/);
  assert.match(pProg, /## Current Active Routines \(Baseline\)/);
  assert.match(pProg, /Use only actionIds present in ## Current Active Routines \(Baseline\)/);
  assert.match(pProg, /VL < 20-25%/);

  const pRebuild = A.buildPrompt(actions, { trainingGoal: "fat_loss", daysPerWeek: 5, currentPlans, rebuildSplit: true });
  assert.match(pRebuild, /## Library/);
  assert.match(pRebuild, /from the library table/);
  assert.match(pRebuild, /20 \| Cable Row/);
});

test("buildPrompt supports Single-Day mode filtering baseline & history to target weekday", () => {
  const actions = [
    { id: 10, name: "Bench Press", actionType: 3, level: 1, sideNum: 1, countType: 1, bodyParts: ["Chest"] },
    { id: 20, name: "Cable Row", actionType: 3, level: 1, sideNum: 2, countType: 1, bodyParts: ["Back"] },
  ];
  const currentPlans = [
    { name: "[AI] Mon - Push", main: [{ actionId: 10, sets: 3, reps: 10, weightKg: 30, mode: 0 }] },
    { name: "[AI] Tue - Pull", main: [{ actionId: 20, sets: 3, reps: 10, weightKg: 40, mode: 0 }] },
  ];
  const performanceHistory = {
    exercises: [
      { actionId: 10, name: "Bench Press", side_mode: "per_side", history: [{ date: "2026-12-22", sets: [{ load_per_cable_kg: 30, reps: 10, mode: 0 }] }] },
      { actionId: 20, name: "Cable Row", side_mode: "combined", history: [{ date: "2026-12-22", sets: [{ load_per_cable_kg: 40, reps: 10, mode: 0 }] }] },
    ],
  };
  const pSingle = A.buildPrompt(actions, {
    trainingGoal: "fat_loss",
    daysPerWeek: 5,
    currentPlans,
    performanceHistory,
    singleDay: true,
    targetWeekday: "tue",
  });
  assert.doesNotMatch(pSingle, /## Library/);
  assert.match(pSingle, /SINGLE-DAY \(TUE/);
  assert.match(pSingle, /\[AI\] Tue - Pull/);
  assert.doesNotMatch(pSingle, /\[AI\] Mon - Push/);
  assert.match(pSingle, /20 \| Cable Row/);
  assert.doesNotMatch(pSingle, /10 \| Bench Press/);
  assert.match(pSingle, /\[Prescribed Default: 3x10 @ 40kg\]/);
  assert.match(pSingle, /Default `reps` Baseline Lock/);
});

test("detectLastCompletedDay and pickSingleDayPlan support last_completed and next_day", () => {
  const actions = [
    { id: 10, name: "Bench Press", actionType: 3, level: 1, sideNum: 1, countType: 1, bodyParts: ["Chest"] },
    { id: 20, name: "Cable Row", actionType: 3, level: 1, sideNum: 2, countType: 1, bodyParts: ["Back"] },
    { id: 30, name: "Lat Pulldown", actionType: 3, level: 1, sideNum: 2, countType: 1, bodyParts: ["Back"] },
  ];
  const currentPlans = [
    { name: "[AI] Day 1 - Chest", main: [{ actionId: 10, sets: 3, reps: 9, weightKg: 30, mode: 0 }] },
    { name: "[AI] Day 2 - Upper Pull", main: [
      { actionId: 20, sets: 3, reps: 11, weightKg: 40, mode: 0 },
      { actionId: 30, sets: 3, reps: 10, weightKg: 35, mode: 0 },
    ] },
  ];
  const performanceHistory = {
    exercises: [
      { actionId: 10, name: "Bench Press", side_mode: "per_side", history: [{ date: "2026-12-20", sets: [{ load_per_cable_kg: 30, reps: 9, mode: 0 }] }] },
      { actionId: 20, name: "Cable Row", side_mode: "combined", history: [{ date: "2026-12-22", sets: [{ load_per_cable_kg: 40, reps: 11, mode: 0 }] }] },
      { actionId: 30, name: "Lat Pulldown", side_mode: "combined", history: [{ date: "2026-12-22", sets: [{ load_per_cable_kg: 35, reps: 10, mode: 0 }] }] },
    ],
  };
  const detected = A.detectLastCompletedDay(currentPlans, performanceHistory);
  assert.ok(detected);
  assert.equal(detected.plan.name, "[AI] Day 2 - Upper Pull");
  assert.equal(detected.date, "2026-12-22");
  assert.equal(A.pickSingleDayPlan(currentPlans, "next_day", performanceHistory).name, "[AI] Day 1 - Chest");

  const pSame = A.buildPrompt(actions, {
    trainingGoal: "fat_loss",
    daysPerWeek: 5,
    currentPlans,
    performanceHistory,
    singleDay: true,
    targetWeekday: "last_completed",
  });
  assert.match(pSame, /\[AI\] Day 2 - Upper Pull/);
  assert.doesNotMatch(pSame, /\[AI\] Day 1 - Chest/);
  assert.match(pSame, /\[Prescribed Default: 3x11 @ 40kg\]/);
});
