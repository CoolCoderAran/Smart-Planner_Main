/* JavaScript twin of tests/unit/test_planner_nlp.py: runs the same fixtures against static/planner_nlp.js.
 * No dependencies:   node tests/unit/js/planner_nlp.test.js   (pytest runs it too)              */
const path = require("path");
const PlannerNLP = require(path.join(__dirname, "..", "..", "..", "static", "planner_nlp.js"));
const F = require(path.join(__dirname, "..", "..", "fixtures", "planner_nlp_cases.json"));
const EMPTY = { mode: "task", priority: null, due_date: null, due_time: null, estimated_minutes: null, subject: null,
    tags: [], recurrence: null, depends_on: [], rule_text: null, warnings: 0 };
let pass = 0, fail = 0;
for (const c of F.cases) {
    const ctx = Object.assign({}, F.context, c.context || {});
    const got = PlannerNLP.parse(c.text, { today: ctx.today, nowMinutes: ctx.now_minutes, semesterStart: ctx.semester_start,
        courses: ctx.courses, tasks: ctx.tasks });
    const want = Object.assign({}, EMPTY, c.expect);
    const cmp = Object.assign({}, got, { warnings: got.warnings.length });
    const picked = {}; Object.keys(want).forEach(k => { picked[k] = cmp[k]; });
    const ok = JSON.stringify(picked) === JSON.stringify(want)
        && got.spans.every(s => c.text.slice(s.start, s.end) === s.text);
    ok ? pass++ : fail++;
    console.log((ok ? "PASS " : "FAIL ") + c.text + (ok ? "" : "\n   want " + JSON.stringify(want) + "\n   got  " + JSON.stringify(picked)));
}
const ok = PlannerNLP.nextOccurrence("weekly:mon,fri", "2027-01-06") === "2027-01-08";
ok ? pass++ : fail++; console.log((ok ? "PASS" : "FAIL") + " nextOccurrence");
console.log(`\n${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
