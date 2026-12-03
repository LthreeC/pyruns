import { useEffect, useRef, useState } from 'react'
import { ApiError } from '@/api'
import { t } from '@/i18n'
import { errorMessage } from '@/utils/errors'
import { usePolling } from './usePolling'

export function useLiveResource<T>(load: (signal: AbortSignal, first: boolean) => Promise<T>, intervalSec: number, paused?: boolean) {
  const [data, setData] = useState<T>()
  const [error, setError] = useState('')
  const [missingEndpoint, setMissingEndpoint] = useState(false)
  const pending = useRef<AbortController | null>(null)
  const first = useRef(true)

  useEffect(() => {
    if (paused) return
    const abort = () => {
      pending.current?.abort()
      pending.current = null
      first.current = true
    }
    const onVisibility = () => { if (document.visibilityState === 'hidden') abort() }
    document.addEventListener('visibilitychange', onVisibility)
    return () => {
      document.removeEventListener('visibilitychange', onVisibility)
      abort()
    }
  }, [paused])

  // Keep a resumed ranking in place until its regular sampling interval elapses.
  const sampleImmediately = paused === undefined || data === undefined
  usePolling(async () => {
    if (pending.current) return
    const controller = new AbortController()
    pending.current = controller
    const timeout = window.setTimeout(() => controller.abort(), 10_000)
    try {
      const next = await load(controller.signal, first.current)
      if (pending.current !== controller) return
      first.current = false
      setData(next)
      setError('')
    } catch (err) {
      if (pending.current !== controller) return
      first.current = true
      if (err instanceof ApiError && err.status === 404) {
        setMissingEndpoint(true)
        setError(t('This UI service lacks this metric. Restart it after updating Pyruns.'))
      } else {
        setError(controller.signal.aborted
          ? t('The sample timed out. Retrying automatically.')
          : errorMessage(err))
      }
    } finally {
      window.clearTimeout(timeout)
      if (pending.current === controller) pending.current = null
    }
  }, intervalSec * 1000, !missingEndpoint && !paused, sampleImmediately)
  return { data, error }
}
