/* A worker that says "a second has gone by". Browsers slow the timers of a page in the background down to one a minute, but not
 * those of its workers: so the end of a focus session or a break is announced in time while the student works in another tab. */
setInterval(function () { postMessage(0); }, 1000);
