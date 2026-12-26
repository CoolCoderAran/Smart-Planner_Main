/* The menu of the public pages on phones (templates/partials/site_header.html). It closes with Esc, a tap beside it or a choice. */
(function () {
    'use strict';
    var button = document.getElementById('menuBtn'), menu = document.getElementById('mobile-menu');
    if (!button || !menu) return;

    function set(open) {
        menu.hidden = !open;
        button.setAttribute('aria-expanded', String(open));
        button.querySelector('[data-icon="open"]').style.display = open ? 'none' : '';
        button.querySelector('[data-icon="close"]').style.display = open ? '' : 'none';
    }
    button.addEventListener('click', function () { set(menu.hidden); });
    menu.addEventListener('click', function (e) { if (e.target.closest('a')) set(false); });
    document.addEventListener('click', function (e) { if (!menu.contains(e.target) && !button.contains(e.target)) set(false); });
    document.addEventListener('keydown', function (e) {
        if (e.key !== 'Escape' || menu.hidden) return;
        set(false);
        button.focus();
    });
})();
