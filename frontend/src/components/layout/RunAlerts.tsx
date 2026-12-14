import { useState } from 'react'
import { useTranslation } from '@/i18n'
import { events, useAlertOptions } from '@/hooks/useRunAlerts'

export default function RunAlerts() {
  const { t } = useTranslation()
  const { options: { enabled, desktop, minutes }, update } = useAlertOptions()
  const [draft, setDraft] = useState(String(minutes))
  const [blocked, setBlocked] = useState(false)
  const supported = typeof Notification !== 'undefined' && window.isSecureContext
  const canNotify = supported && Notification.permission === 'granted'
  return (
    <details className="mt-5 border-t border-border-subtle pt-5 text-xs">
      <summary className="cursor-pointer font-semibold">{t('Run notifications')} · {enabled.length || t('Off')}</summary>
      <p className="mb-2 mt-2 text-txt-secondary">{t('For this workspace while the app is open. Alerts never stop a task.')}</p>
      <div className="grid grid-cols-2 items-center gap-x-3">
        {(Object.keys(events) as (keyof typeof events)[]).map(key => <label key={key} className="flex min-h-9 cursor-pointer items-center gap-2">
          <input type="checkbox" checked={enabled.includes(key)}
            onChange={e => update({ enabled: e.target.checked ? [...enabled, key] : enabled.filter(k => k !== key) })} />
          {t(events[key])}
        </label>)}
        {enabled.includes('quiet') && <label className="flex items-center gap-2">
          <input type="number" aria-label={t('Quiet minutes')} min={1} max={1440} step={1} value={draft}
            className="min-h-8 w-20 rounded-md border border-border-subtle bg-surface-overlay px-2 tabular-nums"
            onChange={e => setDraft(e.target.value)} onBlur={() => {
              const next = Math.max(1, Math.min(1440, Math.round(Number(draft) || minutes)))
              update({ minutes: next })
              setDraft(String(next))
            }} onKeyDown={e => { if (e.key === 'Enter') e.currentTarget.blur() }} />{t('minutes')}
        </label>}
      </div>
      {!!enabled.length && <label className="mt-1 flex min-h-9 cursor-pointer items-center gap-2 text-txt-secondary">
        <input type="checkbox" disabled={!supported} checked={desktop && canNotify} onChange={async e => {
          if (!e.target.checked) { update({ desktop: false }); return }
          try {
            const granted = await Notification.requestPermission() === 'granted'
            setBlocked(!granted)
            update({ desktop: granted })
          } catch { setBlocked(true) }
        }} />
        {t('Desktop notifications in the background')}
      </label>}
      {!!enabled.length && (!supported || blocked || Notification.permission === 'denied') &&
        <p className="text-txt-secondary">{t('Desktop alerts unavailable. In-app alerts still work.')}</p>}
    </details>
  )
}
