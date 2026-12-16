/** Tailwind config for the public landing page. Compiled at build time by build.sh. */
module.exports = {
  content: [
    './templates/home.html',
    './templates/legal_base.html',
    './templates/terms.html',
    './templates/privacy.html',
    './templates/auth_base.html',
    './templates/auth_macros.html',
    './templates/login.html',
    './templates/signup.html',
    './templates/verify_email.html',
    './templates/about.html',
    './templates/partials/site_header.html',
    './templates/partials/site_footer.html',
    './templates/forgot_password.html',
    './templates/reset_password.html',
    './templates/unsubscribe.html',
    './static/landing-home.js',
    './static/legal.js',
    './static/auth.js',
  ],
  theme: {
    extend: {
      fontFamily: {
        sans: ['"Plus Jakarta Sans"', 'ui-sans-serif', 'system-ui', '-apple-system', 'sans-serif'],
      },
      colors: {
        ink: '#09090B',
        panel: '#111114',
        fg: '#FAFAFA',
        mute: '#A1A1AA',
        hair: 'rgba(255,255,255,0.08)',
        accent: '#6366F1',
      },
    },
  },
  plugins: [],
};
