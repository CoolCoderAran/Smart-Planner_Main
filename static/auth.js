/* ==========================================================================
   SmartPlanner — login / signup behaviour.
   Loaded with `defer` BEFORE Alpine so components register before it boots.
   Forms still work as plain POSTs without JavaScript; this adds inline
   errors, a loading state and the password helpers on top.
   ========================================================================== */
(function () {
    'use strict';

    var REDUCED_MOTION = window.matchMedia &&
        window.matchMedia('(prefers-reduced-motion: reduce)').matches;

    var EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/;
    var MIN_LENGTH = 12; // mirrors settings_store.password_is_secure

    /* ---- "Continue with Google": carry the browser time zone along -------- */
    // New Google accounts are created server-side, so the form's hidden timezone
    // field never gets a chance to run. Passing it on the link keeps parity.
    document.addEventListener('DOMContentLoaded', function () {
        var tz = '';
        try { tz = Intl.DateTimeFormat().resolvedOptions().timeZone || ''; } catch (e) { /* skip */ }
        if (!tz) return;
        document.querySelectorAll('a[data-google-signin]').forEach(function (link) {
            try {
                var url = new URL(link.getAttribute('href'), window.location.origin);
                url.searchParams.set('tz', tz);
                link.setAttribute('href', url.pathname + url.search);
            } catch (e) { /* leave the link as is */ }
        });
    });

    document.addEventListener('alpine:init', function () {

        /* ---- Login / signup form ------------------------------------------- */
        Alpine.data('authForm', function (cfg) {
            cfg = cfg || {};
            return {
                mode: cfg.mode || 'login',
                email: cfg.email || '',
                password: '',
                show: false,
                newsletter: !!cfg.newsletter,
                busy: false,
                error: cfg.error || '',
                done: !!cfg.done,        // inline success state (forgot / reset)
                notice: cfg.notice || '',
                tz: 'UTC',

                init() {
                    try {
                        var tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
                        if (tz) this.tz = tz;
                    } catch (e) { /* keep UTC */ }

                    // A server-rendered error (non-JS fallback) puts focus where the fix is.
                    if (this.error) {
                        var self = this;
                        this.$nextTick(function () { self.focusField(self.email ? 'password' : 'email'); });
                    }
                },

                /* -- password helpers (signup) -- */
                get len() { return this.password.length; },

                get rules() {
                    var p = this.password;
                    return {
                        length: p.length >= MIN_LENGTH,
                        upper: /\p{Lu}/u.test(p),
                        lower: /\p{Ll}/u.test(p),
                        digit: /\p{Nd}/u.test(p),
                        symbol: /[^\p{L}\p{N}]/u.test(p)
                    };
                },

                get missing() {
                    var r = this.rules, out = [];
                    if (!r.upper) out.push('an uppercase letter');
                    if (!r.lower) out.push('a lowercase letter');
                    if (!r.digit) out.push('a number');
                    if (!r.symbol) out.push('a symbol');
                    return out;
                },

                get meterPct() { return Math.min(this.len / MIN_LENGTH, 1) * 100; },

                get strong() { return this.rules.length && this.missing.length === 0; },

                get meterClass() {
                    if (this.strong) return 'is-ok';
                    return this.rules.length ? 'is-warn' : '';
                },

                get meterHint() {
                    if (this.len === 0) return 'At least 12 characters, with upper and lower case, a number and a symbol.';
                    if (!this.rules.length) {
                        var n = MIN_LENGTH - this.len;
                        return n + ' more character' + (n === 1 ? '' : 's');
                    }
                    if (this.missing.length) return 'Add ' + this.joinList(this.missing) + '.';
                    return 'Strong password';
                },

                joinList(items) {
                    if (items.length <= 1) return items.join('');
                    return items.slice(0, -1).join(', ') + ' and ' + items[items.length - 1];
                },

                /* -- UX helpers -- */
                focusField(name) {
                    var el = this.$root.querySelector('[name="' + name + '"]');
                    if (el) el.focus();
                },

                fail(message, field) {
                    this.error = message;
                    var self = this;
                    this.$nextTick(function () { self.focusField(field); });
                },

                friendly(status, data) {
                    if (data && data.code === 'CSRF_FAILED') return 'This page expired. Refresh and try again.';
                    if (data && data.error) return data.error;
                    if (status === 429) return 'Too many attempts. Please wait a moment and try again.';
                    return 'Something went wrong. Please try again.';
                },

                /* -- submit -- */
                async submit(event) {
                    if (this.busy) return;
                    this.error = '';

                    var email = this.email.trim();
                    var needsEmail = this.mode !== 'reset';
                    var needsPassword = this.mode !== 'forgot';
                    var strictEmail = this.mode === 'signup' || this.mode === 'forgot';
                    var strictPassword = this.mode === 'signup' || this.mode === 'reset';

                    if (needsEmail && !email) return this.fail('Enter your email address.', 'email');
                    if (strictEmail && !EMAIL_RE.test(email)) {
                        return this.fail('Enter a valid email address, like you@school.edu.', 'email');
                    }
                    if (needsPassword && !this.password) {
                        return this.fail(this.mode === 'login' ? 'Enter your password.'
                            : (this.mode === 'reset' ? 'Enter a new password.' : 'Create a password.'), 'password');
                    }
                    if (strictPassword && !this.strong) {
                        var hint = !this.rules.length
                            ? 'Your password needs at least 12 characters.'
                            : 'Your password needs ' + this.joinList(this.missing) + '.';
                        return this.fail(hint, 'password');
                    }

                    this.busy = true;
                    var form = event.target;
                    try {
                        var body = new URLSearchParams(new FormData(form));
                        var res = await fetch(form.getAttribute('action'), {
                            method: 'POST',
                            body: body,
                            credentials: 'same-origin',
                            headers: {
                                'X-Requested-With': 'XMLHttpRequest',
                                'X-CSRF-Token': body.get('csrf_token') || '',
                                'Accept': 'application/json'
                            }
                        });

                        var data = {};
                        try { data = await res.json(); } catch (e) { /* non-JSON error page */ }

                        if (res.ok && data.success) {
                            if (data.redirect) {
                                // Keep the button in its loading state while the browser navigates.
                                window.location.assign(data.redirect);
                                return;
                            }
                            // Forgot / reset: show the success state in place.
                            this.notice = data.message || '';
                            this.done = true;
                            this.busy = false;
                            return;
                        }

                        this.error = this.friendly(res.status, data);
                        this.busy = false;
                        if (this.mode === 'login' && res.status === 401) this.password = '';
                        var self = this;
                        this.$nextTick(function () {
                            var field = self.mode === 'reset' ? 'password'
                                : self.mode === 'forgot' ? 'email'
                                : (res.status === 409 || (res.status === 400 && /email/i.test(self.error)) ? 'email' : 'password');
                            self.focusField(field);
                        });
                    } catch (err) {
                        this.error = 'Couldn\u2019t reach the server. Check your connection and try again.';
                        this.busy = false;
                    }
                }
            };
        });

        /* ---- Right-hand product showcase ----------------------------------- */
        // Plays once on load, then rests on the finished schedule.
        Alpine.data('showcase', function () {
            return {
                step: 0,        // 0 raw input, 1 reasoning, 2 placing, 3 done
                placed: 0,
                hours: [15, 16, 17, 18, 19, 20, 21],

                // Existing commitments the schedule has to work around
                busy: [
                    { d: 0, s: 15,   e: 17,   t: 'Practice' },
                    { d: 2, s: 15,   e: 18,   t: 'Work' },
                    { d: 3, s: 18,   e: 19,   t: 'Family dinner' }
                ],

                // Scheduled study blocks (hours as decimals, 24h clock)
                tasks: [
                    { d: 0, s: 17.5, e: 19,   t: 'Chem lab report', sub: 'Part 1, deep focus',   c: 'chem' },
                    { d: 1, s: 16,   e: 17.5, t: 'Calc FRQ set',    sub: 'Due Thursday',          c: 'calc' },
                    { d: 1, s: 19,   e: 20,   t: 'Chem lab report', sub: 'Part 2',                c: 'chem' },
                    { d: 2, s: 19,   e: 20.5, t: 'APUSH DBQ',       sub: 'Outline and draft',     c: 'hist' },
                    { d: 3, s: 15.5, e: 17,   t: 'Chem lab report', sub: 'Finish and submit',     c: 'chem' },
                    { d: 4, s: 16,   e: 17.5, t: 'APUSH DBQ',       sub: 'Revise and submit',     c: 'hist' }
                ],

                init() {
                    var self = this;
                    if (REDUCED_MOTION) {
                        this.step = 3;
                        this.placed = this.tasks.length;
                        return;
                    }
                    setTimeout(function () { self.step = 1; }, 900);
                    setTimeout(function () {
                        self.step = 2;
                        var timer = setInterval(function () {
                            self.placed += 1;
                            if (self.placed >= self.tasks.length) {
                                clearInterval(timer);
                                setTimeout(function () { self.step = 3; }, 350);
                            }
                        }, 260);
                    }, 1900);
                },

                label(h) {
                    var hr = h % 12 === 0 ? 12 : h % 12;
                    return hr + (h < 12 ? ' AM' : ' PM');
                },

                pos(b) {
                    var hourPx = 44;
                    return 'left:calc(' + (b.d * 20) + '% + 2px);width:calc(20% - 4px);' +
                           'top:' + ((b.s - 15) * hourPx + 1) + 'px;' +
                           'height:' + ((b.e - b.s) * hourPx - 2) + 'px;';
                },

                get status() {
                    return ['Raw input', 'Reasoning', 'Scheduling', 'Scheduled'][this.step];
                },

                get scheduledHours() {
                    return this.tasks.reduce(function (sum, t) { return sum + (t.e - t.s); }, 0);
                }
            };
        });
    });
})();


