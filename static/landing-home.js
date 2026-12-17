/* ==========================================================================
   SmartPlanner — landing page behaviour (templates/home.html)
   Pure client-side. Loaded with `defer` BEFORE Alpine so the components
   below are registered when Alpine boots.
   ========================================================================== */
(function () {
    'use strict';

    var REDUCED_MOTION = window.matchMedia &&
        window.matchMedia('(prefers-reduced-motion: reduce)').matches;

    /* ----------------------------------------------------------------------
       Sandbox sample data (illustrative — not user data)
       ---------------------------------------------------------------------- */
    var COURSE_COLORS = {
        bio:  '#34D399',
        calc: '#818CF8',
        eng:  '#F472B6',
        chem: '#FBBF24',
        hist: '#60A5FA',
        psyc: '#A78BFA',
        stat: '#2DD4BF',
        life: '#A1A1AA'
    };

    var LOAD_LABELS = {
        deep: 'Deep focus',
        moderate: 'Moderate',
        light: 'Light',
        recovery: 'Recovery'
    };

    var PRESETS = [
        {
            id: 'ap',
            label: 'AP Finals Crunch',
            meta: 'Pasted notes, 6 lines',
            voice: false,
            raw:
                'ap bio final FRIDAY 8am!! redo ch 9-12 + do a practice test\n' +
                'calc frq - 3 sets before thurs\n' +
                'gatsby essay draft due wed 11:59pm (still no thesis)\n' +
                'chem lab report due thurs, havent started\n' +
                'apush dbq x2 sometime\n' +
                'cant do mornings. work sat 10-4',
            deadlines: [
                { t: 'AP Bio final',     w: 'Fri 8:00 AM' },
                { t: 'Gatsby draft',     w: 'Wed 11:59 PM' },
                { t: 'Chem lab report',  w: 'Thu' },
                { t: 'Calc FRQ sets',    w: 'Thu' },
                { t: 'APUSH DBQs',       w: 'This week' }
            ],
            constraints: ['No mornings', 'Work Sat 10\u20134'],
            risk: 98,
            unplanned: 41,
            summary: '5 tasks became 14 subtasks across 18.5 hours, with 2 recovery blocks.',
            more: 8,
            week: [
                { d: 'M', h: 3.5 },
                { d: 'T', h: 3.5 },
                { d: 'W', h: 3.5, due: true },
                { d: 'T', h: 3.5, due: true },
                { d: 'F', h: 0.5, due: true },
                { d: 'S', h: 2 },
                { d: 'S', h: 2.5 }
            ],
            blocks: [
                { day: 'Mon', time: '4:00\u20135:30 PM', title: 'FRQ set 1: limits and series',   parent: 'AP Calc',   course: 'calc', split: '1/3', load: 'deep' },
                { day: 'Mon', time: '7:00\u20138:00 PM', title: 'Gatsby thesis and outline',       parent: 'English',   course: 'eng',  split: '1/3', load: 'moderate' },
                { day: 'Tue', time: '4:00\u20135:15 PM', title: 'Ch. 9 cellular respiration recall', parent: 'AP Bio',  course: 'bio',  split: '1/4', load: 'deep' },
                { day: 'Wed', time: '4:00\u20135:30 PM', title: 'Draft the body paragraphs',       parent: 'English',   course: 'eng',  split: '2/3', load: 'deep' },
                { day: 'Thu', time: '7:00\u20138:30 PM', title: 'Full practice test, timed',       parent: 'AP Bio',    course: 'bio',  split: '4/4', load: 'deep' },
                { day: 'Thu', time: '9:00\u20139:30 PM', title: 'Wind down, lights out by 10:30',  parent: 'Recovery',  course: 'life', split: '',    load: 'recovery' }
            ]
        },
        {
            id: 'syllabus',
            label: 'Messy Syllabus Paste',
            meta: 'Pasted from a syllabus, 7 lines',
            voice: false,
            raw:
                'PSYC 201 \u2014 week 12 (excerpt)\n' +
                'Reading: Ch. 14, pp. 402\u2013431\n' +
                'Reflection post -> due Tue 9:00am, ~300 words\n' +
                'Peer review: 2 classmates\u2019 proposals, BEFORE Wed class\n' +
                'Research proposal (15%) \u2014 due Fri, 5 pgs APA\n' +
                'Midterm II Thu: Ch. 9\u201313, 50 MC + 2 short answer\n' +
                'STAT 110 PS7 due Mon 11:59pm',
            deadlines: [
                { t: 'STAT 110 PS7',        w: 'Mon 11:59 PM' },
                { t: 'Reflection post',     w: 'Tue 9:00 AM' },
                { t: 'Ch. 14 reading',      w: 'Before Wed' },
                { t: 'Peer reviews (2)',    w: 'Wed' },
                { t: 'Midterm II',          w: 'Thu' },
                { t: 'Research proposal',   w: 'Fri' }
            ],
            constraints: ['Class Mon/Wed/Fri 10\u201311:30', 'Gym Tue/Thu 5\u20136 PM'],
            risk: 96,
            unplanned: 37,
            summary: '6 tasks became 17 subtasks across 22 hours, with 2 recovery blocks.',
            more: 11,
            week: [
                { d: 'M', h: 3.5, due: true },
                { d: 'T', h: 4,   due: true },
                { d: 'W', h: 3.5, due: true },
                { d: 'T', h: 3.5, due: true },
                { d: 'F', h: 3.5, due: true },
                { d: 'S', h: 1.5 },
                { d: 'S', h: 2 }
            ],
            blocks: [
                { day: 'Mon', time: '4:00\u20134:45 PM', title: 'Ch. 14 reading, pp. 402\u2013431',     parent: 'PSYC 201', course: 'psyc', split: '1/2', load: 'moderate' },
                { day: 'Mon', time: '7:00\u20138:00 PM', title: 'PS7 problems 4\u20136, then submit',   parent: 'STAT 110', course: 'stat', split: '3/3', load: 'deep' },
                { day: 'Tue', time: '7:45\u20138:30 AM', title: 'Reflection post, submit by 9:00',     parent: 'PSYC 201', course: 'psyc', split: '1/1', load: 'moderate' },
                { day: 'Tue', time: '7:00\u20138:30 PM', title: 'Midterm II: Ch. 9\u201310 active recall', parent: 'PSYC 201', course: 'psyc', split: '1/4', load: 'deep' },
                { day: 'Wed', time: '3:00\u20134:00 PM', title: 'Peer review: proposal 1 of 2',        parent: 'PSYC 201', course: 'psyc', split: '1/2', load: 'moderate' },
                { day: 'Wed', time: '7:00\u20138:30 PM', title: 'Midterm II: mock exam, timed',        parent: 'PSYC 201', course: 'psyc', split: '3/4', load: 'deep' }
            ]
        },
        {
            id: 'voice',
            label: 'Voice Brain-Dump',
            meta: 'Voice memo, 0:38, transcribed',
            voice: true,
            raw:
                'okay so uh\u2026 chem midterm is thursday I think? and the history paper, ' +
                'ten pages, due next monday, I haven\u2019t even picked a topic. oh and I need ' +
                'to email Professor Okafor about the extension thing. practice every day ' +
                'till six so nothing before then. and Saturday night is my sister\u2019s ' +
                'birthday so don\u2019t, like, put anything there',
            deadlines: [
                { t: 'Chem midterm',          w: 'Thu (confirm)' },
                { t: 'History paper, 10 pp',  w: 'Next Mon' },
                { t: 'Email Prof. Okafor',    w: 'No date' }
            ],
            constraints: ['Practice until 6 PM daily', 'Sat night blocked'],
            risk: 94,
            unplanned: 29,
            summary: '3 tasks became 11 subtasks across 16 hours, with a catch-up buffer.',
            more: 5,
            week: [
                { d: 'M', h: 1.75 },
                { d: 'T', h: 2 },
                { d: 'W', h: 2.5 },
                { d: 'T', h: 1, due: true },
                { d: 'F', h: 2.5 },
                { d: 'S', h: 2.5 },
                { d: 'S', h: 3.5 }
            ],
            blocks: [
                { day: 'Mon', time: '6:30\u20136:45 PM', title: 'Email Prof. Okafor about the extension', parent: 'History', course: 'hist', split: '1/1', load: 'light' },
                { day: 'Mon', time: '7:00\u20138:30 PM', title: 'Pick a topic, skim three sources',       parent: 'History', course: 'hist', split: '1/5', load: 'moderate' },
                { day: 'Tue', time: '6:30\u20138:00 PM', title: 'Midterm review: stoichiometry sets',     parent: 'Chem',    course: 'chem', split: '1/4', load: 'deep' },
                { day: 'Wed', time: '6:30\u20138:00 PM', title: 'Mock midterm, timed',                    parent: 'Chem',    course: 'chem', split: '3/4', load: 'deep' },
                { day: 'Wed', time: '8:30\u20139:00 PM', title: 'Catch-up buffer, nothing assigned',      parent: 'Buffer',  course: 'life', split: '',    load: 'recovery' },
                { day: 'Sun', time: '2:00\u20134:00 PM', title: 'Draft pages 1\u20135',                   parent: 'History', course: 'hist', split: '3/5', load: 'deep' }
            ]
        }
    ];

    /* Static waveform heights for the live voice preview in the sandbox */
    var WAVE = [];
    for (var i = 0; i < 40; i++) {
        WAVE.push({
            h: Math.round(5 + Math.abs(Math.sin(i * 1.7) * Math.cos(i * 0.6)) * 20),
            d: ((i % 9) * 0.11).toFixed(2)
        });
    }

    /* ----------------------------------------------------------------------
       Alpine components
       ---------------------------------------------------------------------- */
    document.addEventListener('alpine:init', function () {

        /* ---- Hero sandbox -------------------------------------------------- */
        Alpine.data('sandbox', function () {
            return {
                presets: PRESETS,
                wave: WAVE,
                active: 0,
                running: false,
                run: 0,           // bumped on every finished simulation to replay entry animations
                shownRisk: 0,
                _timer: null,
                _raf: null,

                get current() { return this.presets[this.active]; },

                get tone() {
                    if (this.shownRisk >= 90) return 'ok';
                    if (this.shownRisk >= 75) return 'warn';
                    return 'bad';
                },

                init() {
                    // One orchestrated moment on load: the sandbox plans itself once.
                    this.simulate();
                },

                select(i) {
                    if (i === this.active && !this.running) return;
                    this.active = i;
                    this.simulate();
                },

                simulate() {
                    var self = this;
                    clearTimeout(this._timer);
                    this.running = true;
                    this._timer = setTimeout(function () {
                        self.run += 1;
                        self.running = false;
                        self.tweenRisk(self.current.risk);
                        if (window.lucide) { window.lucide.createIcons(); }
                    }, 420);
                },

                tweenRisk(target) {
                    var self = this;
                    cancelAnimationFrame(this._raf);
                    if (REDUCED_MOTION) { this.shownRisk = target; return; }
                    var from = this.shownRisk;
                    var start = null;
                    var duration = 700;
                    function step(ts) {
                        if (start === null) start = ts;
                        var p = Math.min((ts - start) / duration, 1);
                        var eased = 1 - Math.pow(1 - p, 3);
                        self.shownRisk = Math.round(from + (target - from) * eased);
                        if (p < 1) { self._raf = requestAnimationFrame(step); }
                    }
                    this._raf = requestAnimationFrame(step);
                },

                courseColor(key) { return COURSE_COLORS[key] || COURSE_COLORS.life; },
                loadLabel(key)   { return LOAD_LABELS[key] || ''; },

                // "4:00\u20135:30 PM" -> "4:00 PM" (compact form for narrow screens)
                startTime(b) {
                    var parts = b.time.split('\u2013');
                    var meridiem = (parts[1] || '').match(/(AM|PM)$/);
                    var start = parts[0];
                    return /(AM|PM)$/.test(start) || !meridiem ? start : start + ' ' + meridiem[1];
                }
            };
        });

        /* ---- Newsletter ---------------------------------------------------- */
        // Posts to the existing POST /subscribe route (CSRF-protected, responds
        // with a redirect + flash message). We follow the redirect, read the
        // flash text out of the returned page, and show it inline. No reload.
        var EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/;

        Alpine.data('newsletter', function () {
            return {
                email: '',
                state: 'idle',   // idle | loading | success | error
                message: '',

                reset() {
                    this.email = '';
                    this.state = 'idle';
                    this.message = '';
                },

                async submit(event) {
                    if (this.state === 'loading') return;

                    var email = this.email.trim();
                    if (!EMAIL_RE.test(email)) {
                        this.state = 'error';
                        this.message = 'Enter a valid email address, like you@school.edu.';
                        return;
                    }

                    this.state = 'loading';
                    this.message = '';

                    var form = event.target;
                    var data = new FormData(form);
                    data.set('email', email);

                    try {
                        var res = await fetch(form.getAttribute('action'), {
                            method: 'POST',
                            body: new URLSearchParams(data),
                            credentials: 'same-origin',
                            headers: {
                                'X-Requested-With': 'XMLHttpRequest',
                                'X-CSRF-Token': data.get('csrf_token') || ''
                            }
                        });

                        if (res.status === 403) {
                            this.state = 'error';
                            this.message = 'This page expired. Refresh and try again.';
                            return;
                        }
                        if (!res.ok) { throw new Error('HTTP ' + res.status); }

                        // The route flashes a message and redirects to "/#updates";
                        // the redirected page renders it inside #updates.
                        var html = await res.text();
                        var doc = new DOMParser().parseFromString(html, 'text/html');
                        var node = doc.getElementById('updates');
                        var flash = node ? node.textContent.trim() : '';

                        if (/thanks/i.test(flash)) {
                            this.state = 'success';
                            this.message = 'You\u2019re on the list. The next issue goes to ' + email + '.';
                        } else {
                            this.state = 'error';
                            this.message = flash || 'We couldn\u2019t confirm your signup. Please try again.';
                        }
                    } catch (err) {
                        this.state = 'error';
                        this.message = 'Couldn\u2019t reach the server. Check your connection and try again.';
                    } finally {
                        this.$nextTick(function () {
                            if (window.lucide) { window.lucide.createIcons(); }
                        });
                    }
                }
            };
        });
    });

    /* ----------------------------------------------------------------------
       Lucide icons (static ones). Runs after all deferred scripts have loaded.
       ---------------------------------------------------------------------- */
    document.addEventListener('DOMContentLoaded', function () {
        if (window.lucide) { window.lucide.createIcons(); }
    });
})();


