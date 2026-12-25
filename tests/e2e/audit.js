/* Accessibility checks that run inside a page (tests/e2e/a11y.e2e.js hands this function to the browser). They look at
 * what is rendered, so they also see what no stylesheet search can: layers of transparent colours, a control that has no
 * width, text cut off by its box. Each one returns a list of problems, empty if all is well.
 *   AUDIT.contrast()   text below WCAG AA (4.5:1, large text 3:1) on the colours that are really behind it
 *   AUDIT.layout()     sideways scrolling, clipped text, controls that lie under something else
 *   AUDIT.touch()      controls that nobody can see without a mouse, or that are too small and crowded (WCAG 2.5.8)
 *   AUDIT.rest() then AUDIT.focus() after every Tab: does the focused control show itself, and a ring of 3:1?          */
module.exports = () => {
  /* ---- colours ---- */
  const brush = Object.assign(document.createElement("canvas"), { width: 1, height: 1 }).getContext("2d", { willReadFrequently: true });
  const known = {};
  const rgba = css => known[css] || (known[css] = (() => {
    brush.clearRect(0, 0, 1, 1); brush.fillStyle = css; brush.fillRect(0, 0, 1, 1);
    const [r, g, b, a] = brush.getImageData(0, 0, 1, 1).data;
    return [r, g, b, a / 255];
  })());
  const over = (top, under) => [0, 1, 2].map(i => top[i] * top[3] + under[i] * (1 - top[3])).concat(1);
  const light = c => { const [r, g, b] = c.map(v => (v /= 255) <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4); return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
  const ratio = (a, b) => { const [hi, lo] = [light(a), light(b)].sort((x, y) => y - x); return (hi + 0.05) / (lo + 0.05); };
  /* What can be behind an element: every layer from the page up to it; each stop of a gradient is a candidate. */
  const behind = el => {
    const layers = [];
    for (let n = el; n; n = n.parentElement) layers.unshift(getComputedStyle(n));
    let found = [[255, 255, 255, 1]];
    for (const s of layers) {
      const flat = rgba(s.backgroundColor);
      found = found.map(b => over(flat, b));
      if (s.backgroundImage === "none" || s.webkitBackgroundClip === "text") continue;
      const stops = (s.backgroundImage.match(/rgba?\([^)]*\)/g) || []).slice(0, 4).map(rgba);
      if (stops.length) found = found.flatMap(b => stops.map(c => over(c, b))).slice(0, 24);
    }
    return found;
  };

  /* ---- elements ---- */
  const CONTROLS = "button, a[href], input:not([type=hidden]), select, textarea, summary, [role=switch]";
  const name = el => el.tagName.toLowerCase() + (el.id ? "#" + el.id : "") + [...el.classList].slice(0, 3).map(c => "." + c).join("");
  const chain = el => { const out = []; for (let n = el; n; n = n.parentElement) out.push(n); return out; };
  const shown = el => {
    const box = el.getBoundingClientRect();
    return box.width > 0 && box.height > 0 && el.checkVisibility() && !el.closest("[inert]") &&       // (a closed <details> has boxes, too)
      chain(el).every(n => { const s = getComputedStyle(n); return s.visibility !== "hidden" && +s.opacity > 0.05; });
  };
  const forReaders = el => !!el.closest(".sr-only") || chain(el).slice(0, 2).some(n => getComputedStyle(n).clipPath === "inset(50%)");
  /* The window or drawer in front, if there is one: nothing behind it counts. */
  const front = () => document.querySelector("dialog[open]") || [...document.querySelectorAll('[aria-modal="true"]')].find(shown) || document.body;
  const words = el => [...el.childNodes].some(n => n.nodeType === 3 && n.data.trim()) && !["SCRIPT", "STYLE", "NOSCRIPT", "OPTION"].includes(el.tagName);
  const says = el => `"${(el.getAttribute("aria-label") || el.textContent || el.placeholder || "").trim().replace(/\s+/g, " ").slice(0, 32)}"`;
  const covers = (top, el) => top && top !== el && !el.contains(top) && !top.contains(el) && ![...(el.labels || [])].some(l => l.contains(top));
  /* A switch or a file field is a transparent input over something visible that shows its state. */
  const standsIn = el => { const box = el.labels && el.labels[0] || el.parentElement; return ["checkbox", "file"].includes(el.type) && box && shown(box) && box.getBoundingClientRect().width >= 24; };

  /* ---- what a focused control looks like, on itself, its next neighbour and up to two boxes around it ---- */
  const look = el => [el, el.parentElement, el.parentElement?.parentElement, el.nextElementSibling].filter(Boolean).map(n => {
    const s = getComputedStyle(n);
    return { n, colours: [s.outlineStyle !== "none" && parseFloat(s.outlineWidth) >= 1 && s.outlineColor, s.boxShadow !== "none" && s.boxShadow.match(/rgba?\([^)]*\)/)[0], s.borderTopColor, s.borderBottomColor],
             key: [s.outlineStyle, s.outlineWidth, s.outlineColor, s.boxShadow, s.borderTopColor, s.borderBottomColor].join() };
  });
  let resting;

  window.AUDIT = {
    contrast() {
      const out = new Set(), root = front();
      const judge = (el, colour, text) => {
        const s = getComputedStyle(el), size = parseFloat(s.fontSize), c = rgba(colour).slice();
        if (s.webkitTextFillColor === "rgba(0, 0, 0, 0)") return;                       // the logo's gradient
        c[3] *= chain(el).reduce((a, n) => a * getComputedStyle(n).opacity, 1);
        const need = size >= 24 || (size >= 18.66 && +s.fontWeight >= 700) ? 3 : 4.5, worst = Math.min(...behind(el).map(b => ratio(over(c, b), b)));
        if (worst < need - 0.005) out.add(`${worst.toFixed(2)}:1 ${name(el)} ${text}`);
      };
      for (const el of root.querySelectorAll("*")) {
        if (el.closest("[disabled], [aria-disabled=true]") || !(words(el) || el.placeholder) || forReaders(el) || !shown(el)) continue;
        if (words(el)) judge(el, el instanceof SVGElement ? getComputedStyle(el).fill : getComputedStyle(el).color, says(el));
        else judge(el, getComputedStyle(el, "::placeholder").color, "placeholder");
      }
      return [...out];
    },

    layout() {
      const out = new Set(), wide = document.documentElement.clientWidth, root = front();
      const extra = Math.max(document.documentElement.scrollWidth, document.body.scrollWidth) - wide;
      if (extra > 1) out.add(`${extra}px wider than the screen`);
      for (const el of root.querySelectorAll("*")) {
        if (!words(el) || forReaders(el) || !shown(el)) continue;
        const s = getComputedStyle(el), box = el.getBoundingClientRect(), dots = s => s.textOverflow === "ellipsis" && !/flex|grid/.test(s.display);   // (no … in a flex box)
        const frame = chain(el).slice(1).find(n => getComputedStyle(n).overflowX !== "visible"), f = frame && getComputedStyle(frame);
        if (frame && /hidden|clip/.test(f.overflowX) && !dots(f) && (box.right > frame.getBoundingClientRect().right + 2 || box.left < frame.getBoundingClientRect().left - 2)) out.add(`cut off by ${name(frame)}: ${name(el)} ${says(el)}`);
        if (/hidden|clip/.test(s.overflowX) && !dots(s) && el.scrollWidth > el.clientWidth + 1) out.add(`cut off at the side: ${name(el)} ${says(el)}`);
        if (/hidden|clip/.test(s.overflowY) && s.webkitLineClamp === "none" && el.scrollHeight > el.clientHeight + 3) out.add(`cut off below: ${name(el)} ${says(el)}`);
      }
      for (const el of root.querySelectorAll(CONTROLS)) {
        if (!shown(el)) continue;
        const box = el.getBoundingClientRect(), x = box.left + box.width / 2, y = box.top + box.height / 2;
        const inView = chain(el).slice(1).every(n => { const o = n === document.body || n === document.documentElement ? null : getComputedStyle(n).overflow; if (!o || o === "visible") return true;
          const q = n.getBoundingClientRect(); return x > q.left && x < q.right && y > q.top && y < q.bottom; });
        if (!inView || y < 0 || y > innerHeight) continue;                                // scrolled away, not covered
        if (x < 0 || x > wide) { out.add(`outside the screen: ${name(el)} ${says(el)}`); continue; }
        const top = document.elementFromPoint(x, y);
        if (covers(top, el) && !top.closest(".ws-topbar, .pl-bar, .pl-batch, .wk-head")) out.add(`${name(el)} ${says(el)} lies under ${name(top)}`);     // (sticky: scroll)
      }
      return [...out];
    },

    touch() {
      const out = new Set(), root = front(), all = [...root.querySelectorAll(CONTROLS)].filter(shown);
      const layer = el => chain(el).find(n => n.matches(".pl-popover") || /fixed|sticky/.test(getComputedStyle(n).position));      // the list lies under a bar or an open menu: no neighbours
      for (const el of root.querySelectorAll(CONTROLS)) {
        if (el.closest("[hidden], [inert]") || !el.checkVisibility() || !el.getClientRects().length || chain(el).some(n => getComputedStyle(n).visibility === "hidden")) continue;       // not on the page now
        if (!shown(el)) { if (!standsIn(el)) out.add(`invisible: ${name(el)} ${says(el)}`); continue; }
        const label = [...(el.labels || [])].find(l => l.contains(el)), box = (label || el).getBoundingClientRect();
        if ((box.width >= 24 && box.height >= 24) || getComputedStyle(el).display === "inline") continue;
        const x = box.left + box.width / 2, y = box.top + box.height / 2;
        const close = all.find(o => { if (o === el || o.contains(el) || el.contains(o) || layer(o) !== layer(el)) return false; const q = o.getBoundingClientRect();
          return Math.hypot(Math.max(q.left - x, 0, x - q.right), Math.max(q.top - y, 0, y - q.bottom)) < 12; });
        if (close) out.add(`${Math.round(box.width)}x${Math.round(box.height)} right beside ${name(close)}: ${name(el)} ${says(el)}`);
      }
      return [...out];
    },

    rest() {
      const start = Object.assign(document.createElement("a"), { href: "#" });            // Tab starts again at the top
      document.body.prepend(start); start.focus();
      resting = new Map([...document.querySelectorAll(CONTROLS + ", [tabindex]")].map(el => [el, look(el).map(l => l.key)]));
      start.remove();
      this.met = new Set();
    },
    /* null at the end of the page, otherwise the problem with the focused control ("" if there is none) */
    focus() {
      const el = document.activeElement;
      if (!el || el === document.body || this.met.has(el)) return null;
      this.met.add(el);
      const box = el.getBoundingClientRect(), before = resting.get(el);
      if ((!shown(el) || box.width < 12 || box.height < 12) && !standsIn(el)) return `focused but invisible: ${name(el)} ${says(el)}`;
      const top = document.elementFromPoint(Math.min(innerWidth - 2, Math.max(1, box.left + box.width / 2)), box.top + Math.min(box.height, 40) / 2);
      if (!top || covers(top, el)) return `focused but hidden${top ? " under " + name(top) : ""}: ${name(el)} ${says(el)}`;
      if (!before) return "";                                                               // drawn since: nothing to compare with
      const best = Math.max(0, ...look(el).filter((l, i) => l.key !== before[i]).flatMap(l => l.colours.filter(Boolean).map(rgba).filter(c => c[3] > 0)
        .map(c => Math.min(...behind(l.n.parentElement || l.n).map(b => ratio(over(c, b), b))))));
      return best < 3 ? `${best ? `a ring of ${best.toFixed(2)}:1` : "no focus ring"}: ${name(el)} ${says(el)}` : "";
    },
  };
};
