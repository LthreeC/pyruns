import type { Config } from 'tailwindcss'

export default {
  content: ['./index.html', './src/**/*.{ts,tsx}'],
  darkMode: 'class',
  theme: {
    // Keep surfaces and controls square. Reserve rounded-full for dots and switches.
    borderRadius: {
      none: '0px', DEFAULT: '0px', sm: '0px', md: '0px', lg: '0px',
      xl: '0px', '2xl': '0px', '3xl': '0px', full: '9999px',
    },
    extend: {
      fontFamily: {
        sans: ['var(--font-sans)'],
        mono: ['var(--font-mono)'],
      },
      fontSize: {
        '2xs': ['12px', '16px'],
        xs: ['13px', '18px'],
        sm: ['14px', '20px'],
        base: ['15px', '22px'],
        lg: ['16px', '24px'],
        xl: ['20px', '28px'],
      },
      colors: {
        surface: {
          base: 'var(--surface-base)',
          raised: 'var(--surface-raised)',
          overlay: 'var(--surface-overlay)',
          hover: 'var(--surface-hover)',
        },
        border: {
          subtle: 'var(--border-subtle)',
          DEFAULT: 'var(--border-default)',
          strong: 'var(--border-strong)',
        },
        accent: {
          DEFAULT: '#5360C9',
          hover: '#4F5BC4',
          ink: 'var(--accent-ink)',
        },
        status: {
          pending: '#6B7280',
          queued: '#3B82F6',
          running: '#F59E0B',
          completed: '#10B981',
          failed: '#F43F5E',
        },
        txt: {
          primary: 'var(--text-primary)',
          secondary: 'var(--text-secondary)',
          tertiary: 'var(--text-tertiary)',
        },
      },
      spacing: {
        '4.5': '18px',
        '13': '52px',
        '15': '60px',
        '18': '72px',
        sidebar: '8%',
      },
      animation: {
        'pulse-slow': 'pulse 3s cubic-bezier(0.4, 0, 0.6, 1) infinite',
      },
    },
  },
  plugins: [],
} satisfies Config
