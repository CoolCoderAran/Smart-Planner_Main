/* ==========================================================================
   SmartPlanner — legal pages behaviour. Dependency-free.
   - Mobile header menu
   - Scroll-spy for the table of contents (desktop sidebar + mobile bar)
   ========================================================================== */
(function () {
    'use strict';

    /* ---- Mobile header menu ------------------------------------------------ */
    var menuBtn = document.getElementById('lg-menu-btn');
    var menu = document.getElementById('mobile-menu');

    function setMenu(open) {
        if (!menuBtn || !menu) return;
        menu.hidden = !open;
        menuBtn.setAttribute('aria-expanded', String(open));
        var openIcon = menuBtn.querySelector('[data-icon="open"]');
        var closeIcon = menuBtn.querySelector('[data-icon="close"]');
        if (openIcon && closeIcon) {
            openIcon.hidden = open;
            closeIcon.hidden = !open;
        }
    }

    if (menuBtn && menu) {
        menuBtn.addEventListener('click', function () { setMenu(menu.hidden); });
        document.addEventListener('keydown', function (e) { if (e.key === 'Escape') setMenu(false); });
        document.addEventListener('click', function (e) {
            if (!menu.hidden && !menu.contains(e.target) && !menuBtn.contains(e.target)) setMenu(false);
        });
        menu.addEventListener('click', function (e) { if (e.target.closest('a')) setMenu(false); });
    }

    /* ---- Table of contents scroll-spy ------------------------------------- */
    var links = Array.prototype.slice.call(document.querySelectorAll('[data-toc-link]'));
    var headings = Array.prototype.slice.call(document.querySelectorAll('.lg-doc h2[id]'));
    var mobileToc = document.getElementById('lg-mtoc');
    var currentLabel = document.getElementById('lg-mtoc-current');

    function activate(id) {
        links.forEach(function (a) {
            var on = a.getAttribute('href') === '#' + id;
            a.classList.toggle('is-active', on);
            if (on) { a.setAttribute('aria-current', 'location'); } else { a.removeAttribute('aria-current'); }
        });

        if (currentLabel) {
            var h = document.getElementById(id);
            if (h) currentLabel.textContent = h.textContent.trim();
        }

        // Keep the active item visible inside the scrollable desktop sidebar.
        var desktopActive = document.querySelector('.lg-toc a.is-active');
        var box = document.querySelector('.lg-toc');
        if (desktopActive && box && box.scrollHeight > box.clientHeight) {
            var top = desktopActive.offsetTop;
            if (top < box.scrollTop || top > box.scrollTop + box.clientHeight - 40) {
                box.scrollTop = top - box.clientHeight / 2;
            }
        }
    }

    if (headings.length && 'IntersectionObserver' in window) {
        var visible = {};
        var observer = new IntersectionObserver(function (entries) {
            entries.forEach(function (entry) { visible[entry.target.id] = entry.isIntersecting; });
            // Active section = first heading (in document order) currently in the reading band.
            for (var i = 0; i < headings.length; i++) {
                if (visible[headings[i].id]) { activate(headings[i].id); return; }
            }
        }, { rootMargin: '-104px 0px -65% 0px', threshold: 0 });

        headings.forEach(function (h) { observer.observe(h); });
        activate(headings[0].id);
    }

    // Selecting a section from the mobile list closes it.
    if (mobileToc) {
        mobileToc.addEventListener('click', function (e) {
            if (e.target.closest('a')) mobileToc.removeAttribute('open');
        });
    }

    // If the page is opened with a #hash, reflect it immediately.
    if (location.hash) {
        var target = document.getElementById(location.hash.slice(1));
        if (target && target.matches('h2[id]')) activate(target.id);
    }
})();


