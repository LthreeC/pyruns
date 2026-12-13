import type { ButtonHTMLAttributes, ReactNode } from 'react'
import clsx from 'clsx'

type ActionButtonVariant = 'primary' | 'success' | 'danger' | 'secondary' | 'ghost' | 'accentTint' | 'taskTone'
type ActionButtonSize = 'sm' | 'md'

interface Props extends ButtonHTMLAttributes<HTMLButtonElement> {
  icon?: ReactNode
  variant?: ActionButtonVariant
  size?: ActionButtonSize
  children: ReactNode
}

const VARIANT_STYLES: Record<ActionButtonVariant, string> = {
  primary: 'bg-accent text-white hover:bg-accent-hover',
  taskTone: 'bg-[var(--task-status-stripe)] text-white enabled:hover:bg-[var(--task-status-color)] dark:text-slate-950',
  success: 'bg-emerald-700 text-white hover:bg-emerald-800',
  danger: 'bg-rose-700 text-white hover:bg-rose-800',
  secondary: 'border border-border bg-surface-raised text-txt-secondary hover:bg-surface-overlay hover:text-txt-primary',
  ghost: 'bg-transparent text-txt-secondary hover:bg-surface-overlay hover:text-txt-primary',
  accentTint: 'bg-accent/[0.08] text-accent-ink hover:bg-accent/[0.14]',
}

const SIZE_STYLES: Record<ActionButtonSize, string> = {
  sm: 'min-h-11 gap-1.5 rounded-md px-3 py-1.5 text-xs sm:min-h-9',
  md: 'min-h-11 gap-2 rounded-md px-3.5 py-2 text-sm sm:min-h-10',
}

export default function ActionButton({
  icon,
  variant = 'ghost',
  size = 'sm',
  children,
  className,
  ...props
}: Props) {
  return (
    <button
      type="button"
      className={clsx(
        'touch-target inline-flex items-center justify-center font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-40',
        VARIANT_STYLES[variant],
        SIZE_STYLES[size],
        className,
      )}
      {...props}
    >
      {icon}
      <span>{children}</span>
    </button>
  )
}
