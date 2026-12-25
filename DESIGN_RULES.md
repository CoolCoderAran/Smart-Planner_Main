# Design rules

Syllabix is for high school and college students: on a phone between two classes, on a laptop late in the evening. These are the
decisions about how its pages look and behave. Read them before changing a page.

They replace a first version that only counted how short a page was. The dashboard that came out of it was flat and empty, and it
was taken back. So the first rule is about looking.

## Before you change a page

1. **Look at it.** With the real font (Plus Jakarta Sans), in windows of 1440 × 780, 1920 × 950 and 390 × 760, in a dark theme and the
   light one, with a full semester and with an empty account. Then put before and after side by side.
2. **Change what was asked.** A bigger idea is shown as a picture first.
3. **Know what goes.** Before something is removed: who used it, and what made it good?

## The look

4. **One family.** Dashboard, calendar and Analytics belong together: large figures, cards, a side panel with small headings. A page
   may get shorter, but not flatter. Size shows what matters.
5. **Five slim cards, one row.** The figures on the dashboard stand side by side at every width, at most 80 pixels high. On a phone
   the labels get shorter, not the row longer.
6. **One place for a new task.** The bar “Say or type a task” is where it goes in. There is no second button for it beside the bar.
   It understands what the Planner's bar understands, typed or spoken, and the line below it says what that was, before and after.
7. **Room, not emptiness.** On a big screen the page keeps a width that is easy to read (1180 pixels) and stays in the middle.

## The side panel

8. **Closed until somebody opens it.** On a wide screen it then stays as the student leaves it. On a smaller one it is a drawer that
   never opens by itself.
9. **A nudge, not a nag.** One question leads to it: “Energy today?”, as a tab at the edge or as a slim row. It asks once a day.
   Answered, or closed without an answer, it is small and quiet until the next day. No pop-ups, no blinking, no counters.

## Energy

10. **One tap plans the day.** The level counts at once. One sentence says what happened, and Undo stands beside it.
11. **Low** keeps about half of today's study time: what is due today and the lightest of the rest. **Okay** keeps the plan. **High**
    keeps everything and adds the most important work in free gaps.
12. **What always holds.** Nothing moves past its deadline. Classes, events, the student's rules and the daily limit win over every
    level. No other plan fills a low day up again, and no text on the page argues with the level.
13. **No diary.** Only the latest level is stored. It is in no log, no statistic and no history, and it isn't sent to anybody.

## Everywhere

14. **Calm.** Late tasks aren't red, and nobody is counted down or shamed. Red is for errors.
15. **At once, and back again.** A change shows immediately. Whatever deletes, completes or plans something can be undone.
16. **For everyone.** All four themes, with colors only from the tokens in `static/hub.css`. Text has a contrast of at least 4.5:1.
    Everything works with a finger, with a keyboard and from 320 pixels on. Nothing depends on hovering, and hovering never looks
    like a choice.

## Voice

17. **Two ears.** In the bars on the dashboard and in the Planner the browser itself recognises speech. In Syllabix AI, and only there,
    AssemblyAI does, which also tidies the text up. Without a key for it, the chat simply has no microphone.
18. **An honest microphone.** It listens only while its button is lit, and says where the recording goes. What was understood can be
    read before anything is saved or sent. Nothing is read aloud while it listens, or it would hear that.
19. **Nobody says it twice.** If something goes wrong, the recording is still there for “Try again”. Cancel throws it away.

## What is tested

| Rules | Where |
| --- | --- |
| 5, 6, 8, 9 | `tests/e2e/energy.e2e.js` measures the page in a browser, from 320 to 1920 pixels |
| 6 | `tests/e2e/jsdom/dashboard_rebalance.test.js`, and `tests/e2e/journey.e2e.js` compares both bars |
| 8, 9, 10 | `tests/e2e/jsdom/dashboard_panel.test.js` |
| 11, 12 | `tests/unit/test_energy.py`, and `tests/property/test_energy_invariants.py` for hundreds of awkward weeks |
| 12, 13, 15 | `tests/integration/test_energy_api.py` |
| 16 | `tests/e2e/a11y.e2e.js`, and `tests/unit/test_static_contract.py` for the colors |
| 17, 18, 19 | `tests/integration/test_voice.py`, `tests/e2e/voice.e2e.js` (with a real recorder), and the suites of the bars |

How the levels plan a day is in `backend/energy.py`, and what is stored in `backend/energy_api.py`.
