# Design rules

Syllabix is for high school and college students: on a phone between two classes, on a laptop late in the evening. Every page has
to answer **“What do I do now?”** at a glance. These rules come from slimming down the dashboard. They hold for every page that is
built or changed from now on.

## The rules

1. **Today comes first.** What a student opens the page for is on the first screen, also on a phone. On the dashboard: add a task,
   the one task to start with, five figures, then today's tasks and the timeline. In that order.
2. **One answer.** Only one place on a page recommends a task. On the dashboard it is “Start with this”. Which task that is, and
   why, is decided in one function: `start_with()` in `backend/dashboard_data.py`.
3. **One main button.** One filled button per page, for the thing to do next. All others are outlined or links.
4. **One button per problem.** If there is more than one way to solve something, the page picks the right one. Beside “Your week”
   there is “Plan my week”, “Rescue my week” or “Sort out last week”, never two of them.
5. **Say it once.** No task, figure or button appears twice. The task on the card isn't in the list below it.
6. **Figures stay slim.** At most five, in one row, no higher than 60 pixels, at every width. Charts belong on Analytics.
7. **No placeholders.** Nothing is shown that doesn't work yet: no “coming soon”, no button that only explains why it does nothing.
8. **Nothing takes one line.** A day without events is a sentence, not an empty grid.
9. **More on request.** Side panels start closed, and old tasks wait behind one line. What opens, opens because somebody asked.
10. **Calm.** Late tasks aren't red, and nobody is counted down or shamed. Red is for errors.
11. **At once, and back again.** A change shows immediately. Whatever deletes, completes or plans something can be undone.
12. **Plain words.** Write what a student would say to a friend, and use the same name for a thing everywhere. How it works inside
    (tree search, forgetting curves) is explained on the Quick start page, for those who want to know.
13. **For everyone.** All four themes, with colors only from the tokens in `static/hub.css`. Text has a contrast of at least 4.5:1.
    Everything works with a finger, with a keyboard and from 320 pixels on, and nothing depends on hovering.

## Words

The words on the left don't appear on any page. A test reads this table, so a new line here is checked from then on.

| Not | But |
| --- | --- |
| “Rebalance Week” | “Plan my week” |
| “Adaptive schedule” | “Your week” |
| “Deadline pressure” | “The next 3 days” |
| “Pacing advice” | “Tip” |
| “Focus velocity” | “Focus in the last 7 days”, or “Your pace” for estimates |
| “Pending tasks” | “open tasks” |
| “MCTS order” | “Planned order” |
| “Coming soon” | nothing: see rule 7 |

## Before something new goes on a page

1. What does it replace? A page that only grows ends up where the dashboard was.
2. Does the page say it already?
3. Would a student miss it today? If not, it belongs on Analytics, in the side panel or in Settings.

## What is tested

| Rules | Where |
| --- | --- |
| 1, 3, 6, 9 | `tests/e2e/a11y.e2e.js` measures the page in a browser, from 320 to 1920 pixels |
| 2, 4, 5, 8 | `tests/integration/test_dashboard.py` and `test_weekly_reset.py` |
| 7, 12 | `tests/unit/test_static_contract.py` looks for the words above |
| 10, 11 | `tests/integration/test_weekly_reset.py` and `tests/e2e/jsdom/dashboard.test.js` |
| 13 | `tests/e2e/a11y.e2e.js`, and `tests/unit/test_static_contract.py` for the colors |
