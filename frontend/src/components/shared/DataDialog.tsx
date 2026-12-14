import { useEffect, useId, useRef, type ReactNode } from 'react'
import { X } from 'lucide-react'
import { useTranslation } from '@/i18n'

export default function DataDialog({ title, className, children, close, actions }: {
  title: string; className: string; children: ReactNode; close: () => void; actions?: ReactNode
}) {
  const ref = useRef<HTMLDialogElement>(null)
  const id = useId()
  const { t } = useTranslation()
  useEffect(() => {
    const dialog = ref.current!
    dialog.showModal()
    return () => dialog.close()
  }, [])
  return (
    <dialog ref={ref} aria-labelledby={id} className={`fixed inset-0 m-auto overflow-hidden border border-border bg-surface-raised p-0 text-txt-primary shadow-md backdrop:bg-black/50 ${className}`}
      onCancel={event => {
        if (event.currentTarget !== event.target) return
        event.preventDefault()
        close()
      }}
      onClick={event => {
        if (event.currentTarget === event.target) close()
        event.stopPropagation()
      }}>
      <div className="flex min-h-0 flex-col">
        <div className="flex flex-none items-center gap-2 border-b border-border-subtle px-4 py-3">
          <h2 className="mr-auto truncate text-sm font-semibold" id={id} title={title}>{title}</h2>
          {actions}
          <button type="button" aria-label={t('Close dialog')} className="flex h-8 w-8 items-center justify-center text-txt-secondary hover:bg-surface-hover hover:text-txt-primary"
            onClick={close}><X size={16} /></button>
        </div>
        {children}
      </div>
    </dialog>
  )
}
