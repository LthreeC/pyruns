import { useEffect } from 'react'
import { create } from 'zustand'
import { fetchRunResults, getMonitorLogPositions, type RunStatus } from '../api'
import { t } from '../i18n'
import { useToastStore, useWorkspaceStore } from '../store'
import type { MonitorLogPosition } from '@/types'

export const events = {
  started: 'Queued task started', completed: 'Run completed', failed: 'Run failed',
  warning: 'Metric warning', quiet: 'No recent log output',
} as const
type Event = keyof typeof events
export interface AlertOptions {
  enabled: Event[]
  minutes: number
  desktop: boolean
}
const storage = 'pyruns.run-alerts.v1'
function readOptions(): AlertOptions {
  try {
    const item = JSON.parse(localStorage.getItem(storage) || '{}')
    return {
      enabled: (Object.keys(events) as Event[]).filter(k => Array.isArray(item.enabled) && item.enabled.includes(k)),
      minutes: Number.isInteger(item.minutes) && item.minutes >= 1 && item.minutes <= 1440 ? item.minutes : 15,
      desktop: item.desktop === true,
    }
  } catch { return { enabled: [], minutes: 15, desktop: false } }
}
export const useAlertOptions = create<{ options: AlertOptions; update: (patch: Partial<AlertOptions>) => void }>(set => ({
  options: readOptions(),
  update: patch => set(({ options }) => {
    const next = { ...options, ...patch }
    try { localStorage.setItem(storage, JSON.stringify(next)) } catch { /* Session only. */ }
    return { options: next }
  }),
}))

export function runChanges(before: RunStatus, now: RunStatus) {
  const changes: Event[] = []
  if (now.run < before.run || now.status === 'unavailable') return changes
  if (now.status === 'running' && before.status === 'queued') changes.push('started')
  if ((now.status === 'completed' || now.status === 'failed') &&
    (now.run > before.run || ['queued', 'running', 'pending'].includes(before.status))) changes.push(now.status)
  if (now.warnings.some(kind => now.run !== before.run || !before.warnings.includes(kind))) changes.push('warning')
  return changes
}

type QuietState = { mark: string; sent: boolean; since: number }
export function quietLog(previous: QuietState | undefined, log: MonitorLogPosition, now: number, minutes: number) {
  const mark = JSON.stringify([log.run_index, log.identity, log.size, log.revision, log.modified_at_ms])
  const same = mark === previous?.mark
  const since = same ? previous.since : previous ? now : Math.min(now, log.modified_at_ms || now)
  const sent = now - since >= minutes * 60_000
  return { state: { since, mark, sent }, notify: sent && !(same && previous.sent) }
}

function deliver(event: Event, runs: RunStatus[], options: AlertOptions) {
  const title = event === 'quiet' ? t('No output for {{minutes}} min', { minutes: options.minutes }) : t(events[event])
  const detail = runs.slice(0, 3).map(row => row.task + ' #' + row.run).join(', ') + (runs.length > 3 ? ' +' + (runs.length - 3) : '')
  if (options.desktop && document.hidden && typeof Notification !== 'undefined' && Notification.permission === 'granted') {
    try {
      new Notification(title, { body: detail, tag: 'pyruns-' + event + '-' + detail })
      return
    } catch { /* A platform can grant permission but not support the constructor. */ }
  }
  useToastStore.getState().notify({ title, detail, tone: event === 'failed' ? 'error' : event === 'completed' ? 'success' : 'info' })
}

// Disabled by default. One observer per open app, independent of Manager pagination.
export function useRunAlerts() {
  const options = useAlertOptions(state => state.options)
  const root = useWorkspaceStore(state => state.workspace?.run_root)
  const epoch = useWorkspaceStore(state => state.workspaceEpoch)
  useEffect(() => {
    if (!root || !options.enabled.length) return
    const controller = new AbortController()
    const { signal } = controller
    let timer: number | undefined
    let prior: Map<string, RunStatus> | undefined
    const quiet = new Map<string, QuietState>()
    async function poll() {
      try {
        const rows = await fetchRunResults(true, null, signal)
        if (signal.aborted) return
        const current = new Map(rows.map(row => [row.task, row]))
        const groups = new Map<Event, RunStatus[]>()
        for (const row of rows) {
          if (!prior) continue
          // A short job can be submitted and finish between two checks.
          const last = prior.get(row.task) ?? { task: row.task, run: 0, status: 'pending', warnings: [] }
          if (row.status === 'unavailable' || row.run < last.run) { current.set(row.task, last); continue }
          for (const event of runChanges(last, row)) {
            if (!options.enabled.includes(event)) continue
            if (!groups.has(event)) groups.set(event, [])
            groups.get(event)!.push(row)
          }
        }
        prior = current
        groups.forEach((list, event) => deliver(event, list, options))
        if (!options.enabled.includes('quiet')) return
        const names = rows.filter(row => row.status === 'running').map(row => row.task)
        for (const name of quiet.keys()) if (current.get(name)?.status !== 'running') quiet.delete(name)
        for (let offset = 0; offset < names.length; offset += 200) {
          const page = await getMonitorLogPositions(names.slice(offset, offset + 200), signal)
          if (signal.aborted) return
          const silent: RunStatus[] = []
          for (const log of page.items) {
            const row = current.get(log.name)
            if (!row || row.run !== log.run_index) continue
            const { state, notify } = quietLog(quiet.get(log.name), log, page.sampled_at_ms ?? Date.now(), options.minutes)
            if (notify) silent.push(row)
            quiet.set(log.name, state)
          }
          if (silent.length) deliver('quiet', silent, options)
        }
      } catch { /* A missed refresh is not a failed experiment. Keep the last observation. */ }
      finally { if (!signal.aborted) timer = window.setTimeout(poll, 15_000) }
    }
    void poll()
    return () => { controller.abort(); window.clearTimeout(timer) }
  }, [root, epoch, options])
}
