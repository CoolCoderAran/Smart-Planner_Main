/** Tailwind config. Compiled at build time by build.sh into static/landing-tailwind.css.
 *
 * Used by: the public landing/legal/auth pages (static palette below), the dashboard and the calendar.
 */
module.exports = {
  content: [
    // Public pages + auth
    './templates/home.html',
    './templates/about.html',
    './templates/legal_base.html',
    './templates/terms.html',
    './templates/privacy.html',
    './templates/auth_base.html',
    './templates/auth_macros.html',
    './templates/login.html',
    './templates/signup.html',
    './templates/verify_email.html',
    './templates/forgot_password.html',
    './templates/reset_password.html',
    './templates/unsubscribe.html',
    './templates/simple_base.html',
    './templates/error.html',
    './templates/contact.html',
    './templates/partials/brand.html',
    './templates/partials/site_header.html',
    './templates/partials/site_footer.html',
    './templates/partials/site_links.html',
    // Dashboard workspace
    './templates/dashboard.html',
    './templates/calendar.html',
    './templates/partials/verify_banner.html',
    './templates/partials/sample_banner.html',
    './templates/partials/onboarding_modal.html',
    // Scripts that add classes at runtime
    './static/landing-home.js',
    './static/legal.js',
    './static/auth.js',
    './static/dashboard.js',
    './static/onboarding.js',
    './static/tour.js',
    './static/calendar.js',
    './static/shell.js',
    './static/theme.js',
  ],
  theme: {
    extend: {
      fontFamily: {
        sans: ['"Plus Jakarta Sans"', 'ui-sans-serif', 'system-ui', '-apple-system', 'sans-serif'],
      },
      colors: {
        // Static palette: public pages are always Calm Obsidian.
        ink: '#09090B',
        panel: '#111114',
        fg: '#FAFAFA',
        mute: '#A1A1AA',
        hair: 'rgba(255,255,255,0.08)',
        accent: '#5C5FEE',      // hub.css' accent: white text on it is readable (4.85:1)
      },
    },
  },
  plugins: [],
};


