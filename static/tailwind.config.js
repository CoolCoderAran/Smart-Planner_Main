/** Tailwind config for the public landing page. Compiled at build time by build.sh. */
module.exports = {
  content: [
    './templates/home.html',
    './templates/legal_base.html',
    './templates/terms.html',
    './templates/privacy.html',
    './static/landing-home.js',
    './static/legal.js',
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
