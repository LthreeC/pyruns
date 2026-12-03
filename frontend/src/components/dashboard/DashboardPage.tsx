import { useCallback, useEffect, useId, useRef, useState, type ElementType, type ReactNode } from 'react'
import { useNavigate } from 'react-router-dom'
import {
  Activity,
  AlertTriangle,
  ArrowRight,
  ChevronDown,
  ChevronRight,
  CheckCircle2,
  Cpu,
  Fan,
  Gauge,
  HardDrive,
  Layers,
  MemoryStick,
  Network,
  RefreshCw,
  Search,
  Server,
  Thermometer,
  Wand2,
  X,
  XCircle,
  Zap,
} from 'lucide-react'
import clsx from 'clsx'
import { useDashboardStore, useMonitorStore, useToastStore, useWorkspaceStore } from '@/store'
import { usePolling } from '@/hooks/usePolling'
import { useLiveResource } from '@/hooks/useLiveResource'
import DeviceActivity from './DeviceActivity'
import GpuHistory from './GpuHistory'
import { Filesystems, ProcessExplorer } from './HostSnapshots'
import HostHistory from './HostHistory'
import { formatByteRate, formatMemory, formatMemoryBytes } from '@/utils/resourceFormat'
import { useLiveTime } from '@/hooks/useLiveTime'
import StatusBadge from '@/components/shared/StatusBadge'
import CopyButton from '@/components/shared/CopyButton'
import { formatElapsedDuration } from '@/utils/taskRuntime'
import { getWorkspaceWorkingPath } from '@/utils/workspace'
import { gpuFreeMemoryMb, gpuMemoryUsedPercent, summarizeGpuMetrics } from '@/utils/gpuMetrics'
import { errorMessage } from '@/utils/errors'
import type { DiskIoCounters, GPUMetric, GPUProcessDetails, GPUProcessInfo, SystemMetrics, Task } from '@/types'
import * as api from '@/api'
import { t, useTranslation } from '@/i18n'

const STAT_CARDS: { key: string; label: string; icon: ElementType; color: string }[] = [
  { key: 'total', label: 'Total Tasks', icon: Layers, color: 'text-txt-secondary' },
  { key: 'running', label: 'Running on this device', icon: Activity, color: 'text-amber-700 dark:text-amber-300' },
  { key: 'completed', label: 'Completed', icon: CheckCircle2, color: 'text-emerald-700 dark:text-emerald-300' },
  { key: 'failed', label: 'Failed', icon: XCircle, color: 'text-rose-700 dark:text-rose-300' },
]

const DASHBOARD_REQUEST_TIMEOUT_MS = 10_000
const GPU_DETAILS_REQUEST_TIMEOUT_MS = 10_000
const PROCESS_DETAILS_REQUEST_TIMEOUT_MS = 10_000
const GPU_PROCESS_GRID = 'grid grid-cols-[88px_minmax(0,1fr)_56px_44px] items-center gap-x-2 px-3 sm:grid-cols-[96px_96px_minmax(0,1fr)_80px_48px_44px] sm:gap-x-3 sm:px-4'

const RESOURCE_LABELS = { cpu: 'CPU', ram: 'RAM', gpu: 'GPU Avg', vram: 'GPU VRAM', io: 'Disk I/O', network: 'Network', host: 'Host' } as const
const RESOURCE_ACTIONS = [['io', HardDrive], ['network', Network], ['host', Server]] as const
type ResourceMetric = keyof typeof RESOURCE_LABELS

interface DashboardRead {
  controller: AbortController
  promise: Promise<boolean>
}

interface ProcessDetailLoadState {
  loading: boolean
  data: GPUProcessDetails | null
  error: string
}

export default function DashboardPage() {
  useTranslation()
  const {
    data, loading, error: dashboardError, fetch,
    metrics, metricsLoading, metricsError, metricsUpdatedAt, fetchMetrics,
  } = useDashboardStore()
  const workspace = useWorkspaceStore(s => s.workspace)
  const notify = useToastStore(state => state.notify)
  const navigate = useNavigate()
  const [activeGpu, setActiveGpu] = useState<GPUMetric | null>(null)
  const [activeResource, setActiveResource] = useState<ResourceMetric | null>(null)
  const [gpuDetailsLoading, setGpuDetailsLoading] = useState(false)
  const [gpuDetailsError, setGpuDetailsError] = useState('')
  const gpuDialogTriggerRef = useRef<HTMLElement | null>(null)
  const gpuDetailsRequestSeqRef = useRef(0)
  const gpuDetailsAbortControllerRef = useRef<AbortController | null>(null)
  const dashboardLifecycleRef = useRef(0)
  const dashboardReadsRef = useRef<Partial<Record<'summary' | 'metrics', DashboardRead>>>({})
  const [manualRefreshing, setManualRefreshing] = useState(false)
  const refreshIntervalRaw = Number(workspace?.settings?.header_refresh_interval ?? 3)
  const refreshIntervalSec = Number.isFinite(refreshIntervalRaw) ? Math.max(1, refreshIntervalRaw) : 3

  const refreshDashboardPart = useCallback((part: 'summary' | 'metrics') => {
    const pending = dashboardReadsRef.current[part]
    if (pending) {
      return pending.promise
    }

    const controller = new AbortController()
    const timeoutId = window.setTimeout(() => {
      controller.abort(new DOMException(t('Dashboard refresh timed out. Check the connection and retry.'), 'TimeoutError'))
    }, DASHBOARD_REQUEST_TIMEOUT_MS)
    // Publish and poll each resource independently: task metadata can be slow on NFS.
    const promise = (part === 'summary' ? fetch : fetchMetrics)(controller.signal)
      .then(() => true, () => false).finally(() => {
        window.clearTimeout(timeoutId)
        if (dashboardReadsRef.current[part]?.controller === controller) {
          delete dashboardReadsRef.current[part]
        }
      })
    dashboardReadsRef.current[part] = { controller, promise }
    return promise
  }, [fetch, fetchMetrics])

  const openTaskInMonitor = useCallback((task: Task) => {
    void useMonitorStore.getState().selectTask(task.name)
      .catch(err => notify({ tone: 'error', title: t('Could not load task logs'), detail: errorMessage(err) }))
    navigate('/monitor')
  }, [navigate, notify])

  const loadGpuDetails = useCallback(async (gpu: GPUMetric) => {
    gpuDetailsAbortControllerRef.current?.abort()
    const controller = new AbortController()
    gpuDetailsAbortControllerRef.current = controller
    const requestId = ++gpuDetailsRequestSeqRef.current
    let timedOut = false
    const timeoutId = window.setTimeout(() => {
      timedOut = true
      controller.abort()
    }, GPU_DETAILS_REQUEST_TIMEOUT_MS)
    setGpuDetailsLoading(true)
    setGpuDetailsError('')
    try {
      const details = await api.getMetrics(
        { includeProcesses: true, detail: true },
        controller.signal,
      )
      const matchingGpu = details.gpus.find(item => gpuKey(item) === gpuKey(gpu))
      if (!matchingGpu) {
        throw new Error(t('This GPU is no longer available.'))
      }
      if (requestId !== gpuDetailsRequestSeqRef.current) {
        return
      }
      setActiveGpu(matchingGpu)
    } catch (err) {
      if (requestId !== gpuDetailsRequestSeqRef.current) {
        return
      }
      setGpuDetailsError(timedOut
        ? t('GPU process details timed out. Check the connection and retry.')
        : errorMessage(err, t('GPU process details are unavailable.')))
    } finally {
      window.clearTimeout(timeoutId)
      if (gpuDetailsAbortControllerRef.current === controller) {
        gpuDetailsAbortControllerRef.current = null
      }
      if (requestId === gpuDetailsRequestSeqRef.current) {
        setGpuDetailsLoading(false)
      }
    }
  }, [])

  const openGpuDetails = useCallback((gpu: GPUMetric, trigger: HTMLElement) => {
    gpuDialogTriggerRef.current = trigger
    setActiveGpu(gpu)
    void loadGpuDetails(gpu)
  }, [loadGpuDetails])

  const closeGpuDetails = useCallback(() => {
    gpuDetailsRequestSeqRef.current += 1
    gpuDetailsAbortControllerRef.current?.abort()
    gpuDetailsAbortControllerRef.current = null
    setActiveGpu(null)
    setGpuDetailsLoading(false)
    setGpuDetailsError('')
    const trigger = gpuDialogTriggerRef.current
    gpuDialogTriggerRef.current = null
    window.requestAnimationFrame(() => trigger?.focus())
  }, [])

  const handleManualRefresh = useCallback(async () => {
    const lifecycle = dashboardLifecycleRef.current
    setManualRefreshing(true)
    try {
      const [dashboardOk, metricsOk] = await Promise.all([
        refreshDashboardPart('summary'), refreshDashboardPart('metrics'),
      ])
      if (lifecycle !== dashboardLifecycleRef.current) return
      if (dashboardOk && metricsOk) {
        notify({
          tone: 'success',
          title: t('Dashboard refreshed'),
          detail: t('Task summary and system metrics are up to date.'),
        })
      } else if (dashboardOk || metricsOk) {
        notify({
          tone: 'info',
          title: t('Dashboard partially refreshed'),
          detail: dashboardOk
            ? useDashboardStore.getState().metrics
              ? t('Task summary is current; system metrics are showing the last available values.')
              : t('Task summary is current; system metrics are unavailable.')
            : t('System metrics are current; task summary could not be refreshed.'),
        })
      } else {
        notify({ tone: 'error', title: t('Could not refresh dashboard'), detail: t('Task summary and system metrics are unavailable.') })
      }
    } catch (err) {
      if (lifecycle === dashboardLifecycleRef.current) {
        notify({ tone: 'error', title: t('Could not refresh dashboard'), detail: errorMessage(err) })
      }
    } finally {
      if (lifecycle === dashboardLifecycleRef.current) setManualRefreshing(false)
    }
  }, [notify, refreshDashboardPart])

  usePolling(async () => {
    await refreshDashboardPart('summary')
  }, refreshIntervalSec * 1000, true, false)

  usePolling(async () => {
    await refreshDashboardPart('metrics')
  }, refreshIntervalSec * 1000, true, false)

  useEffect(() => {
    dashboardLifecycleRef.current += 1
    gpuDetailsRequestSeqRef.current += 1
    gpuDetailsAbortControllerRef.current?.abort()
    gpuDetailsAbortControllerRef.current = null
    setActiveGpu(null)
    setActiveResource(null)
    setGpuDetailsLoading(false)
    setGpuDetailsError('')
    setManualRefreshing(false)
    void refreshDashboardPart('summary')
    void refreshDashboardPart('metrics')
    return () => {
      dashboardLifecycleRef.current += 1
      for (const read of Object.values(dashboardReadsRef.current)) read.controller.abort()
      dashboardReadsRef.current = {}
      gpuDetailsRequestSeqRef.current += 1
      gpuDetailsAbortControllerRef.current?.abort()
      gpuDetailsAbortControllerRef.current = null
    }
  }, [refreshDashboardPart, workspace?.run_root])

  const summary = data?.summary
  const workspaceReady = workspace?.workspace_ready === true
  const isShellWorkspace = workspaceReady && workspace?.workspace_kind === 'shell'
  const workspaceKindLabel = !workspaceReady ? t('Workspace Needed') : isShellWorkspace ? t('Shell Workspace') : t('Script Workspace')
  const workspaceName = workspaceReady
    ? (workspace?.script_name || (isShellWorkspace ? '_shell_' : t('Workspace')))
    : t('Choose a workspace to start')
  const workspaceWorkingPath = getWorkspaceWorkingPath(workspace)
  const gpuCount = metrics?.gpus.length ?? 0
  const {
    averageUtil: averageGpuUtil,
    memoryPercent: gpuMemoryPct,
    largestMemoryGiB: largestGpuGiB,
  } = summarizeGpuMetrics(metrics?.gpus ?? [])
  const resourceValues = {
    cpu: metrics ? `${metrics.cpu_percent.toFixed(0)}%` : '',
    ram: metrics ? `${metrics.mem_percent.toFixed(0)}%` : '',
    gpu: formatPercent(averageGpuUtil),
    vram: formatPercent(gpuMemoryPct),
    io: '',
    network: '',
    host: '',
  }
  const gpuSchedulerEnabledRaw = workspace?.settings?.gpu_scheduler_enabled
  const gpuSchedulerEnabled = gpuSchedulerEnabledRaw === true
    || ['1', 'true', 'yes', 'on'].includes(String(gpuSchedulerEnabledRaw || '').toLowerCase())
  const configuredMinFreeGiB = Number(workspace?.settings?.gpu_scheduler_min_free_memory_gb ?? 0)
  const impossibleGpuRule = gpuSchedulerEnabled
    && Number.isFinite(configuredMinFreeGiB)
    && configuredMinFreeGiB > 0
    && largestGpuGiB != null
    && configuredMinFreeGiB > largestGpuGiB
  const queuedCount = data?.local_activity?.queued ?? 0
  const runningCount = data?.local_activity?.running ?? 0
  const pendingCount = summary?.pending ?? 0
  const activeCount = runningCount + queuedCount

  return (
    <>
      <div className="h-full overflow-y-auto bg-surface-base">
        <div className="dashboard-content flex min-h-full w-full flex-col gap-3 px-4 py-4 sm:gap-2 sm:px-5">
          <header className="dashboard-header workspace-header shrink-0 flex flex-wrap items-center justify-between gap-x-3 gap-y-2 border-b border-border-subtle pb-3">
            <div className={clsx('min-w-0 flex-1', !workspaceReady && 'basis-full sm:basis-0')}>
              <div className="flex flex-wrap items-center gap-2">
                <h1 className="workspace-heading mr-2 text-lg font-semibold text-txt-primary">{t('Dashboard')}</h1>
                <span className="inline-flex items-center rounded-md bg-accent/10 px-2 py-1 text-2xs font-medium text-accent">
                  {workspaceKindLabel}
                </span>
                <span className="min-w-0 max-w-full truncate font-mono text-2xs text-txt-tertiary sm:max-w-[56rem]" title={workspaceWorkingPath || ''}>
                  {workspaceWorkingPath || t('Choose a workspace to start')}
                </span>
              </div>
              {workspaceReady && !isShellWorkspace && (
                <div className="mt-0.5 truncate font-mono text-2xs text-txt-secondary" title={workspaceName}>{workspaceName}</div>
              )}
            </div>
            <div className={clsx(
              'min-w-0 gap-2',
              workspaceReady ? 'flex flex-none items-center' : 'grid w-full grid-cols-[44px_minmax(0,1fr)] sm:flex sm:w-auto sm:flex-wrap sm:items-center',
            )}>
              <button
                type="button"
                onClick={() => void handleManualRefresh()}
                disabled={manualRefreshing || loading || metricsLoading}
                className="touch-target inline-flex min-h-11 min-w-0 items-center justify-center gap-2 rounded-md border border-border-subtle bg-surface-raised px-2 py-2 text-sm font-medium text-txt-secondary transition-colors hover:bg-surface-overlay hover:text-txt-primary disabled:cursor-not-allowed disabled:opacity-60 sm:min-h-8 sm:px-3"
                aria-label={t('Refresh dashboard')}
                title={t('Refresh dashboard now')}
              >
                <RefreshCw aria-hidden="true" className={clsx('h-4 w-4', manualRefreshing && 'animate-spin')} />
                <span className="hidden sm:inline">{t('Refresh')}</span>
              </button>
              {!workspaceReady && <button
                type="button"
                onClick={() => navigate('/?launcher=1&mode=python')}
                className="touch-target inline-flex min-h-11 min-w-0 items-center justify-center gap-2 rounded-md bg-accent px-2 py-2 text-sm font-semibold text-white transition-colors hover:bg-accent-hover sm:min-h-8 sm:px-3"
              >
                <Wand2 className="h-4 w-4" />
                <span className="whitespace-nowrap">{t('Choose Workspace')}</span>
              </button>}
            </div>
          </header>

          {dashboardError && (
            <div role="alert" className="flex shrink-0 items-start gap-2 rounded-md border border-rose-200 bg-rose-50 px-3 py-2.5 text-xs text-rose-800 dark:border-rose-800 dark:bg-rose-950/45 dark:text-rose-300">
              <AlertTriangle className="mt-0.5 h-4 w-4 flex-none" />
              <div className="min-w-0">
                <div className="font-semibold">{data ? t('Task summary refresh failed') : t('Task summary unavailable')}</div>
                <div className="mt-0.5 break-words">{dashboardError}</div>
                {data && <div className="mt-0.5">{t('Showing the last successful values.')}</div>}
              </div>
            </div>
          )}

          <section className="dashboard-system flex shrink-0 flex-col overflow-hidden" aria-label={t('GPU & System')}>
            <div className="shrink-0 flex flex-wrap items-center justify-between gap-x-3 gap-y-1 pb-2">
              <div className="flex min-w-0 flex-wrap items-baseline gap-x-3 gap-y-1">
                <h2 className="text-sm font-semibold text-txt-primary">{t('GPU & System')}</h2>
                {metrics?.host && <span className="min-w-0 break-all text-2xs text-txt-secondary">{t('Resource host: {{host}}', { host: metrics.host })}</span>}
              </div>
              <div className="flex flex-wrap items-center gap-2 text-2xs">
                {metricsUpdatedAt != null && (
                  <span className="text-txt-tertiary" title={new Date(metricsUpdatedAt).toLocaleString()}>
                    {t('Last updated {{time}}', { time: new Date(metricsUpdatedAt).toLocaleTimeString() })}
                    {metricsLoading && ` · ${t('Refreshing')}`}
                  </span>
                )}
                {metrics && <SummaryPill>{gpuCount} GPU{gpuCount === 1 ? '' : 's'}</SummaryPill>}
              </div>
            </div>

            <div className="shrink-0 border-y border-border-subtle">
              {metrics ? (
                <>
                  {impossibleGpuRule && (
                    <div className="mb-3 flex items-start gap-2 rounded-md border border-rose-500/20 bg-rose-500/10 px-3 py-2 text-xs text-rose-700 dark:text-rose-300">
                      <AlertTriangle className="mt-0.5 h-3.5 w-3.5 flex-none" />
                      <span>
                        {t('GPU rule needs attention: {{required}} GiB free exceeds this machine\'s {{capacity}} GiB physical capacity.', { required: configuredMinFreeGiB.toFixed(0), capacity: largestGpuGiB.toFixed(1) })}
                      </span>
                    </div>
                  )}
                  {metricsError && (
                    <div role="alert" className="mb-3 flex items-center gap-2 rounded-md bg-amber-500/10 px-3 py-2 text-2xs text-amber-800 dark:text-amber-300">
                      <AlertTriangle className="h-3.5 w-3.5 flex-none" />
                      <span className="min-w-0 break-words">{t('Metrics refresh failed. Showing last values.')}</span>
                    </div>
                  )}
                  <div className="dashboard-resources grid grid-cols-2 lg:grid-cols-4">
                    <ResourceTile label="CPU" value={resourceValues.cpu} onClick={() => setActiveResource('cpu')}>
                      <MetricBar label="CPU" value={metrics.cpu_percent} icon={Cpu} compact />
                    </ResourceTile>
                    <ResourceTile label="RAM" value={resourceValues.ram} onClick={() => setActiveResource('ram')}>
                      <MetricBar label="RAM" value={metrics.mem_percent} icon={MemoryStick} compact />
                    </ResourceTile>
                    <ResourceTile label={t('GPU Avg')} value={resourceValues.gpu} tone="sky" onClick={() => setActiveResource('gpu')} />
                    <ResourceTile label={t('GPU VRAM')} value={resourceValues.vram} tone={(gpuMemoryPct ?? 0) > 85 ? 'amber' : 'slate'} onClick={() => setActiveResource('vram')} />
                  </div>
                </>
              ) : (
                <div
                  role={metricsError ? 'alert' : 'status'}
                  className={clsx(
                    'flex items-center gap-2 rounded-md px-3 py-4 text-2xs',
                    metricsError ? 'bg-amber-500/10 text-amber-800 dark:text-amber-300' : 'bg-surface-overlay/50 text-txt-tertiary',
                  )}
                >
                  {metricsError && <AlertTriangle className="h-3.5 w-3.5 flex-none" />}
                  <span className="min-w-0 break-words">
                    {metricsError ? `${t('System metrics unavailable.')} ${metricsError}` : t('Loading system metrics...')}
                  </span>
                </div>
              )}
            </div>

            <div className="dashboard-gpu-list">
              {metrics?.gpus?.length ? (
                <div className="divide-y divide-border-subtle">
                  {metrics.gpus.map(gpu => (
                    <GpuMetricCard
                      key={gpuKey(gpu)}
                      gpu={gpu}
                      onClick={trigger => openGpuDetails(gpu, trigger)}
                    />
                  ))}
                </div>
              ) : metrics ? (
                <div className="flex items-center justify-center px-3 py-5 text-center text-2xs text-txt-tertiary">
                  {t('No NVIDIA GPU metrics detected.')}
                </div>
              ) : null}
            </div>
            {metrics && (
              <div role="group" aria-label={t('Host diagnostics')} className="grid grid-cols-3 divide-x divide-border-subtle border-x border-t border-border-subtle bg-surface-raised">
                {RESOURCE_ACTIONS.map(([resource, Icon]) => (
                  <button key={resource} type="button" aria-haspopup="dialog" onClick={() => setActiveResource(resource)}
                    className="touch-target flex min-h-11 min-w-0 items-center justify-center gap-1.5 px-1 text-xs font-medium text-txt-primary hover:bg-surface-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent sm:min-h-8 sm:justify-start sm:gap-2.5 sm:px-3">
                    <Icon aria-hidden="true" className="size-4 shrink-0 text-txt-secondary" />
                    <span>{t(RESOURCE_LABELS[resource])}</span>
                    <ChevronRight aria-hidden="true" className="ml-auto hidden size-3.5 shrink-0 text-txt-tertiary sm:block" />
                  </button>
                ))}
              </div>
            )}
          </section>

          <div className="dashboard-stats grid shrink-0 grid-cols-2 lg:grid-cols-4" aria-label={t('Tasks')}>
            {STAT_CARDS.map(({ key, label, icon: Icon, color }) => (
              <div key={key} className="dashboard-stat flex min-w-0 items-center gap-2.5 px-3 py-1.5">
                <Icon className={clsx('h-4 w-4 flex-none', color)} />
                <div className="min-w-0 flex-1">
                  <div className="flex items-baseline gap-2">
                    <span className="text-lg font-semibold leading-6 tabular-nums text-txt-primary">
                      {loading && !data ? '--' : key === 'running' ? runningCount : (summary as Record<string, number> | undefined)?.[key] ?? 0}
                    </span>
                    <span className="truncate text-xs text-txt-secondary">{t(label)}</span>
                  </div>
                  {key === 'running' && (
                    <div className="flex flex-wrap gap-x-2 text-2xs leading-4 text-txt-tertiary">
                      <span>{t('{{count}} queued', { count: queuedCount })}</span>
                      <span>{t('{{count}} executing', { count: runningCount })}</span>
                    </div>
                  )}
                  {key === 'total' && (
                    <div className="text-2xs leading-4 text-txt-tertiary">{t('{{count}} pending tasks', { count: pendingCount })}</div>
                  )}
                </div>
              </div>
            ))}
          </div>

          <section className="dashboard-recent flex min-h-0 flex-1 flex-col overflow-hidden">
            <div className="shrink-0 flex flex-wrap items-center justify-between gap-2 border-b border-border-subtle pb-2">
              <h2 className="text-sm font-semibold text-txt-primary">{t('Recent Tasks')}</h2>
              <div className="flex flex-wrap items-center gap-2">
                <SummaryPill>{t('{{count}} active locally', { count: activeCount })}</SummaryPill>
                <SummaryPill>{t('{{count}} pending', { count: pendingCount })}</SummaryPill>
                <button
                  type="button"
                  onClick={() => navigate('/manager')}
                  className="touch-target inline-flex min-h-11 items-center gap-1 rounded-md px-2 py-1 text-2xs text-txt-tertiary transition-colors hover:bg-surface-overlay hover:text-accent sm:min-h-0"
                >
                  {t('View all')}  <ArrowRight className="h-3 w-3" />
                </button>
              </div>
            </div>
            <div className="min-h-0 flex-1 divide-y divide-border-subtle overflow-y-auto">
              {dashboardError && !data ? (
                <div className="py-8 text-center text-xs text-rose-700 dark:text-rose-300">{t('Recent tasks could not be loaded.')}</div>
              ) : !data?.recent_tasks?.length ? (
                <div className="py-8 text-center text-xs text-txt-tertiary">{t('No tasks yet')}</div>
              ) : (
                data.recent_tasks.map(task => (
                  <TaskRow key={task.name} task={task} onClick={() => openTaskInMonitor(task)} />
                ))
              )}
            </div>
          </section>
        </div>
      </div>

      {metrics && activeResource && (
        <ResourceDetailsDialog
          resource={activeResource}
          metrics={metrics}
          value={resourceValues[activeResource]}
          intervalSec={refreshIntervalSec}
          onClose={() => setActiveResource(null)}
          onOpenGpu={openGpuDetails}
        />
      )}
      <GpuProcessDialog
        key={activeGpu ? gpuKey(activeGpu) : 'closed'}
        gpu={activeGpu}
        summary={activeGpu ? metrics?.gpus.find(card => gpuKey(card) === gpuKey(activeGpu)) : undefined}
        intervalSec={refreshIntervalSec}
        loading={gpuDetailsLoading}
        error={gpuDetailsError}
        onRetry={() => activeGpu && void loadGpuDetails(activeGpu)}
        onClose={closeGpuDetails}
      />
    </>
  )
}

function TaskRow({ task, onClick }: { task: Task; onClick: () => void }) {
  const taskKindLabel = task.task_kind === 'shell' ? 'shell' : 'python'
  const runIndex = Math.max(task.run_index || 1, 1)

  return (
    <button
      type="button"
      onClick={onClick}
      className="grid min-h-11 w-full min-w-0 grid-cols-[auto_minmax(0,1fr)_auto_auto] items-center gap-2 px-2 py-1.5 text-left transition-colors hover:bg-surface-overlay focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/40 sm:grid-cols-[auto_minmax(0,1fr)_auto_auto_auto] lg:grid-cols-[auto_minmax(0,1fr)_auto_auto_auto_auto]"
    >
      <div className="flex-none">
        <StatusBadge task={task} />
      </div>
      <span className="min-w-0 truncate text-sm font-medium text-txt-primary" title={task.name}>{task.name}</span>
      <span className="hidden rounded-md bg-surface-overlay px-1.5 py-0.5 text-2xs uppercase tracking-[0.14em] text-txt-tertiary sm:inline">
        {taskKindLabel}
      </span>
      <span className="whitespace-nowrap font-mono text-2xs text-txt-tertiary">{t('Run #{{run}}', { run: runIndex })}</span>
      <time className="hidden whitespace-nowrap font-mono text-2xs text-txt-tertiary lg:block" dateTime={task.created_at} title={task.created_at}>
        {task.created_at}
      </time>
      <ChevronRight className="h-3.5 w-3.5 flex-none text-txt-tertiary" />
    </button>
  )
}

function ResourceTile({
  label,
  value,
  tone = 'slate',
  children,
  onClick,
}: {
  label: string
  value: string
  tone?: 'emerald' | 'sky' | 'amber' | 'slate'
  children?: ReactNode
  onClick: () => void
}) {
  const toneClass = {
    emerald: 'text-emerald-700 dark:text-emerald-300',
    sky: 'text-sky-700 dark:text-sky-300',
    amber: 'text-amber-800 dark:text-amber-300',
    slate: 'text-txt-secondary',
  }[tone]

  return (
    <button
      type="button"
      onClick={onClick}
      aria-haspopup="dialog"
      aria-label={t('View details for {{resource}}', { resource: label })}
      aria-description={value}
      className={clsx('dashboard-resource touch-target min-h-11 min-w-0 px-3 py-2 text-left transition-colors hover:bg-surface-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/40', toneClass)}
    >
      <span className="flex min-w-0 items-center gap-1.5">
        <span className="min-w-0 flex-1 truncate text-2xs font-medium text-txt-secondary" title={label}>{label}</span>
        <span className="flex-none font-mono text-xs font-semibold tabular-nums">{value}</span>
        <ChevronRight aria-hidden="true" className="h-3 w-3 flex-none text-txt-tertiary" />
      </span>
      {children && <span className="mt-1.5 block">{children}</span>}
    </button>
  )
}

function MetricBar({
  label,
  value,
  icon: Icon,
  compact = false,
}: {
  label: string
  value: number
  icon: ElementType
  compact?: boolean
}) {
  const pct = Math.min(100, Math.max(0, value))
  const color = pct > 90 ? 'bg-rose-500' : pct > 70 ? 'bg-amber-500' : 'bg-emerald-500'

  return (
    <span className="flex items-center gap-2" aria-hidden="true">
      <Icon className="h-3.5 w-3.5 flex-none text-txt-tertiary" />
      {!compact && <span className="w-8 flex-none text-2xs text-txt-secondary">{label}</span>}
      <span className="h-1.5 flex-1 overflow-hidden rounded-full bg-surface-overlay">
        <span className={clsx('block h-full rounded-full transition-all duration-500', color)} style={{ width: `${pct}%` }} />
      </span>
      {!compact && <span className="w-10 text-right text-2xs tabular-nums text-txt-secondary">{pct.toFixed(0)}%</span>}
    </span>
  )
}

function GpuMetricCard({
  gpu,
  onClick,
}: {
  gpu: GPUMetric
  onClick: (trigger: HTMLElement) => void
}) {
  const memoryPct = gpuMemoryUsedPercent(gpu)

  return (
    <button
      type="button"
      onClick={event => onClick(event.currentTarget)}
      aria-label={t('View details for GPU {{index}} {{name}}', { index: gpu.index, name: gpu.name })}
      className="gpu-metric-row grid w-full min-w-0 items-center gap-x-3 gap-y-0.5 px-3 py-1 text-left transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/40"
    >
      <div className="flex min-w-0 items-center gap-3">
        <span className="whitespace-nowrap font-mono text-xs font-semibold text-txt-primary">GPU {gpu.index}</span>
        <span className="truncate text-xs text-txt-secondary" title={gpu.name}>{gpu.name}</span>
      </div>
      <UsageTrack label={t('Compute')} value={gpu.util} tone="util" />
      <UsageTrack label="VRAM" value={memoryPct} tone="memory" />
      <span className="gpu-memory-value whitespace-nowrap text-right font-mono text-2xs tabular-nums text-txt-secondary">
        {formatMemory(gpu.mem_used)} / {formatMemory(gpu.mem_total)}
      </span>
      <ChevronRight aria-hidden="true" className="gpu-row-chevron h-3.5 w-3.5 justify-self-end text-txt-tertiary" />
    </button>
  )
}

function UsageTrack({ label, value, tone }: { label: string; value: number | null; tone: 'util' | 'memory' }) {
  const pct = Math.min(100, Math.max(0, value ?? 0))
  const barColor = tone === 'memory'
    ? pct > 92 ? 'bg-rose-500' : pct > 75 ? 'bg-amber-500' : 'bg-cyan-500'
    : pct > 92 ? 'bg-rose-500' : pct > 75 ? 'bg-amber-500' : 'bg-emerald-500'

  return (
    <div className="gpu-usage-track flex min-w-0 items-center gap-2">
      <span className="w-12 flex-none text-2xs text-txt-secondary">{label}</span>
      <div className="h-1.5 flex-1 overflow-hidden rounded-full bg-black/10 dark:bg-white/15">
        <div className={clsx('h-full rounded-full transition-all duration-500', barColor)} style={{ width: `${pct}%` }} />
      </div>
      <span className="w-14 text-right text-2xs tabular-nums text-txt-secondary">{formatPercent(value)}</span>
    </div>
  )
}

function ResourceDetailsDialog({ resource, metrics, value, intervalSec, onClose, onOpenGpu }: {
  resource: ResourceMetric
  metrics: SystemMetrics
  value: string
  intervalSec: number
  onClose: () => void
  onOpenGpu: (gpu: GPUMetric, trigger: HTMLElement) => void
}) {
  const titleId = useId()
  const dialogRef = useRef<HTMLDialogElement>(null)
  const backdropPressed = useRef(false)

  useEffect(() => {
    const dialog = dialogRef.current
    dialog?.showModal()
    return () => dialog?.close()
  }, [])

  const close = () => {
    dialogRef.current?.close()
    onClose()
  }
  const title = t('{{resource}} details', { resource: t(RESOURCE_LABELS[resource]) })
  const overallLabel = {
    cpu: 'CPU usage',
    ram: '',
    gpu: 'Average GPU utilization',
    vram: 'Total VRAM usage',
    io: '',
    host: '',
    network: '',
  }[resource]

  return (
    <dialog
      ref={dialogRef}
      aria-labelledby={titleId}
      className="fixed inset-0 m-auto w-[calc(100vw-2rem)] max-w-xl overflow-hidden rounded-md border border-border-subtle bg-surface-raised p-0 text-txt-primary shadow-md backdrop:bg-black/60"
      onCancel={event => { event.preventDefault(); close() }}
      onPointerDown={event => { backdropPressed.current = event.target === event.currentTarget }}
      onClick={event => {
        if (backdropPressed.current && event.target === event.currentTarget) close()
        backdropPressed.current = false
      }}
    >
      <div className="flex max-h-[calc(100dvh-2rem)] flex-col">
        <header className="flex flex-none items-center justify-between gap-3 border-b border-border-subtle px-4 py-3 sm:px-5">
          <div className="min-w-0">
            <h2 id={titleId} className="text-base font-semibold">{title}</h2>
            {metrics.host && <p className="break-all text-2xs text-txt-secondary">{t('Resource host: {{host}}', { host: metrics.host })}</p>}
          </div>
          <button
            type="button"
            autoFocus
            onClick={close}
            aria-label={t('Close')}
            className="touch-target inline-flex size-11 flex-none items-center justify-center rounded-md text-txt-secondary hover:bg-surface-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/40 sm:size-9"
          >
            <X aria-hidden="true" className="h-4 w-4" />
          </button>
        </header>
        <div className="min-h-0 space-y-4 overflow-y-auto overscroll-contain p-4 sm:px-5">
          {overallLabel && <DetailMetric label={t(overallLabel)} value={value} tone="slate" />}
          {resource === 'cpu' && <>
            <ResourceDisclosure label={t('Top CPU processes')}>
              <ProcessRanking cpu intervalSec={Math.max(10, intervalSec)} />
            </ResourceDisclosure>
            <CpuCoreDetails intervalSec={intervalSec} />
          </>}
          {resource === 'ram' && <RamDetails metrics={metrics} intervalSec={intervalSec} />}
          {(resource === 'gpu' || resource === 'vram') && <GpuSummaryDetails gpus={metrics.gpus} vram={resource === 'vram'} onSelect={gpu => {
            close()
            onOpenGpu(gpu, document.activeElement instanceof HTMLElement ? document.activeElement : document.body)
          }} />}
          {resource === 'io' && <DiskIoDetails intervalSec={intervalSec} />}
          {resource === 'network' && <DeviceActivity kind="network" intervalSec={intervalSec} />}
          {resource === 'host' && <>
            <HostDetails intervalSec={intervalSec} />
            <ResourceDisclosure label={t('Host history')}><HostHistory intervalSec={intervalSec} /></ResourceDisclosure>
            <ResourceDisclosure label={t('All processes')}><ProcessExplorer renderDetails={(p, close) =>
              <RankedProcessDetails pid={p.pid} expectedStart={p.created_at} close={close} />} /></ResourceDisclosure>
          </>}
        </div>
      </div>
    </dialog>
  )
}

const CPU_TIME_LABELS: Record<string, string> = { user: 'User time', nice: 'Nice time', system: 'Kernel time',
  idle: 'Idle time', iowait: 'I/O wait', irq: 'Hardware interrupts', softirq: 'Software interrupts', steal: 'Steal time' }

function CpuCoreDetails({ intervalSec }: { intervalSec: number }) {
  const { data, error } = useLiveResource(api.getCpuCoreMetrics, intervalSec)
  const cores = data?.per_core_percent
  if (error || !cores?.length) {
    return (
      <p role="status" className="border-t border-border-subtle pt-3 text-xs text-txt-secondary">
        {error || t(data ? 'Per-core CPU usage is unavailable.' : 'Sampling CPU cores…')}
      </p>
    )
  }
  return (
    <div className="border-t border-border-subtle pt-3">
      {data?.time_percent && Object.keys(data.time_percent).length > 0 && <section className="mb-4">
        <h3 className="mb-2 text-xs font-semibold">{t('CPU time breakdown')}</h3>
        <dl className="grid grid-cols-2 gap-x-5 gap-y-1.5">{Object.entries(data.time_percent).map(([mode, percent]) => (
          <div key={mode} className="flex justify-between gap-1 text-xs"><dt className="text-txt-secondary">{t(CPU_TIME_LABELS[mode] ?? mode)}</dt>
            <dd className="font-mono tabular-nums">{percent.toFixed(1)}%</dd></div>
        ))}</dl>
      </section>}
      <h3 className="mb-2 text-xs font-semibold">{t('Logical cores ({{count}}) · 200 ms sample', { count: cores.length })}</h3>
      <div className="grid gap-x-6 gap-y-2 sm:grid-cols-2">
        {cores.map((usage, index) => (
          <UsageTrack key={index} label={t('Core {{index}}', { index })} value={usage} tone="util" />
        ))}
      </div>
    </div>
  )
}

function HostDetails({ intervalSec }: { intervalSec: number }) {
  const { data, error } = useLiveResource(api.getHostMetrics, Math.max(10, intervalSec))
  if (error || !data) return <p role="status" className="text-xs text-txt-secondary">{error || t('Reading host metrics…')}</p>
  return <>
    <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
      <DetailMetric label={t('Operating system')} value={data.os} tone="slate" />
      <DetailMetric label={t('Architecture')} value={data.architecture} tone="slate" />
      <DetailMetric label={t('Uptime')} value={formatElapsedDuration(data.uptime_seconds)} tone="slate" />
      {data.logical_cpus != null && <DetailMetric label={t('Logical CPUs')} value={String(data.logical_cpus)} tone="slate" />}
      {data.load_average && <div className="col-span-2"><DetailMetric label={t('Load average · 1 / 5 / 15 min')}
        value={data.load_average.map(value => value.toFixed(2)).join(' / ')} tone="slate" /></div>}
    </div>
    <ResourceDisclosure label={t('Temperature sensors')}><Temperatures intervalSec={intervalSec} /></ResourceDisclosure>
    {Object.keys(data.pressure).length > 0 && <section className="border-t border-border-subtle pt-3">
      <h3 className="text-xs font-semibold">{t('Resource pressure')}</h3>
      <p className="my-1.5 text-2xs text-txt-secondary">{t('Time with at least one task waiting for the resource.')}</p>
      <table className="w-full text-right text-xs tabular-nums"><thead><tr>
        <th className="text-left">{t('Resource')}</th>{['10 s', '60 s', '300 s'].map(window => <th key={window}>{window}</th>)}
      </tr></thead><tbody>{Object.entries(data.pressure).map(([resource, values]) => <tr key={resource} className="border-t border-border-subtle">
        <th className="py-2 text-left font-medium">{resource === 'memory' ? 'RAM' : resource === 'io' ? 'I/O' : 'CPU'}</th>
        {[values.avg10, values.avg60, values.avg300].map((percent, i) => <td key={i}>{percent.toFixed(2)}%</td>)}
      </tr>)}</tbody></table>
    </section>}
  </>
}

function Temperatures({ intervalSec }: { intervalSec: number }) {
  const { data, error } = useLiveResource(api.getTemperatures, Math.max(30, intervalSec))
  if (error || !data?.length) return <p role="status" className="text-xs text-txt-secondary">
    {error || t(data ? 'No temperature sensors reported by this host.' : 'Reading temperature sensors…')}
  </p>
  return <table className="w-full text-right text-xs tabular-nums">
    <thead><tr><th className="text-left">{t('Sensor')}</th>{['Current', 'High', 'Critical'].map(label => <th key={label}>{t(label)}</th>)}</tr></thead>
    <tbody>{data.map((sensor, i) => <tr key={i} className="border-t border-border-subtle">
      <th className="break-words py-1.5 text-left font-medium">{[sensor.chip, sensor.label].filter(Boolean).join(' · ')}</th>
      {[sensor.current, sensor.high, sensor.critical].map((temp, n) => <td key={n}>{temp == null ? '—' : `${temp.toFixed(1)} °C`}</td>)}
    </tr>)}</tbody>
  </table>
}

function ResourceDisclosure({ label, children }: { label: string; children: ReactNode }) {
  const [open, setOpen] = useState(false)
  return <section>
    <button type="button" aria-expanded={open} onClick={() => setOpen(value => !value)}
      className="touch-target flex min-h-11 w-full items-center justify-between rounded-sm border border-border-subtle bg-surface-overlay/40 px-3 text-left text-xs font-semibold hover:bg-surface-hover focus-visible:outline-accent sm:min-h-9">
      {label}<ChevronDown aria-hidden="true" className={clsx('size-3.5', open && 'rotate-180')} />
    </button>
    {open && <div className="mt-2">{children}</div>}
  </section>
}

function RamDetails({ metrics, intervalSec }: { metrics: SystemMetrics; intervalSec: number }) {
  const data = metrics.memory_details
  const total = metrics.mem_total_bytes
  const available = metrics.mem_available_bytes
  const used = total != null && available != null ? total - available : null
  const usedPercent = formatPercent(metrics.mem_percent)
  return (
    <>
      <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
        <DetailMetric label={t('RAM used')} value={used == null ? usedPercent : `${formatMemoryBytes(used)} · ${usedPercent}`} tone="slate" />
        {available != null && <DetailMetric label={t('RAM available')} value={formatMemoryBytes(available)} tone="slate" />}
        {total != null && <DetailMetric label={t('RAM total')} value={formatMemoryBytes(total)} tone="slate" />}
        {data?.cached_bytes != null && <DetailMetric label={t('Cache')} value={formatMemoryBytes(data.cached_bytes)} tone="slate" />}
        {data?.buffers_bytes != null && <DetailMetric label={t('Buffers')} value={formatMemoryBytes(data.buffers_bytes)} tone="slate" />}
        {data?.active_bytes != null && <DetailMetric label={t('Active memory')} value={formatMemoryBytes(data.active_bytes)} tone="slate" />}
        {data?.inactive_bytes != null && <DetailMetric label={t('Inactive memory')} value={formatMemoryBytes(data.inactive_bytes)} tone="slate" />}
        {data?.shared_bytes != null && <DetailMetric label={t('Shared memory')} value={formatMemoryBytes(data.shared_bytes)} tone="slate" />}
        {data?.free_bytes != null && data.free_bytes !== available && <DetailMetric label={t('Completely free')} value={formatMemoryBytes(data.free_bytes)} tone="slate" />}
        {data?.slab_bytes != null && <DetailMetric label={t('Kernel slab')} value={formatMemoryBytes(data.slab_bytes)} tone="slate" />}
        {data?.wired_bytes != null && <DetailMetric label={t('Wired memory')} value={formatMemoryBytes(data.wired_bytes)} tone="slate" />}
        {data?.swap_total_bytes != null && data.swap_used_bytes != null && (
          <DetailMetric label={t('Swap')} value={data.swap_total_bytes
            ? `${formatMemoryBytes(data.swap_used_bytes)} / ${formatMemoryBytes(data.swap_total_bytes)}`
            : t('Disabled')} tone="slate" />
        )}
      </div>
      <ResourceDisclosure label={t('Top memory processes')}><ProcessRanking intervalSec={Math.max(5, intervalSec)} /></ResourceDisclosure>
    </>
  )
}

function ProcessRanking({ intervalSec, cpu = false }: { intervalSec: number; cpu?: boolean }) {
  const [pid, setPid] = useState<number | null>(null)
  const [filter, setFilter] = useState('')
  const { data, error } = useLiveResource(async signal => cpu ? api.getCpuProcesses(signal) : api.getMemoryProcesses(signal), intervalSec, pid !== null)
  const trigger = useRef<HTMLButtonElement | null>(null)
  const detailId = useId()
  const query = filter.trim().toLowerCase()
  const rows = data?.filter(process => String(process.pid).includes(query) || process.name.toLowerCase().includes(query)) ?? []
  const closeDetails = () => {
    setPid(null)
    trigger.current?.focus({ preventScroll: true })
  }
  if (error || !data?.length) {
    return <p role="status" className="px-2 py-2 text-xs text-txt-secondary">
      {error || (cpu ? t(data ? 'No readable process used CPU during this sample.' : 'Sampling CPU processes…')
        : t(data ? 'No readable processes with resident memory.' : 'Loading memory processes…'))}
    </p>
  }
  return <div onKeyDown={event => {
    if (event.key === 'Escape' && pid !== null) {
      event.preventDefault()
      closeDetails()
    }
  }}>
    <label className="mb-2 flex items-center gap-2 border-b border-border-subtle px-2 text-txt-secondary focus-within:border-accent">
      <Search aria-hidden="true" className="size-3.5 shrink-0" />
      <input type="search" value={filter} aria-label={t('Filter top 10 by name or PID')} placeholder={t('Filter top 10 by name or PID')}
        onChange={event => { setFilter(event.target.value); setPid(null) }}
        className="min-h-10 min-w-0 flex-1 bg-transparent text-xs text-txt-primary outline-none" />
    </label>
    <table className="w-full table-fixed text-left text-xs">
      {cpu && <caption className="pb-2 text-left text-2xs text-txt-secondary">{t('250 ms sample · 100% equals one logical CPU')}</caption>}
      <thead className="text-txt-secondary">
        <tr>
          <th scope="col" className="w-16 px-2 py-2 font-medium">PID</th>
          <th scope="col" className="py-2 font-medium">{t('Process')}</th>
          <th scope="col" aria-label={cpu ? 'CPU' : t('Resident memory')} className="w-24 px-2 py-2 text-right font-medium">{cpu ? 'CPU' : 'RSS'}</th>
        </tr>
      </thead>
      <tbody className="divide-y divide-border-subtle border-t border-border-subtle">
        {rows.map(process => (
          <tr key={process.pid}>
            <td colSpan={3}>
              <button type="button" data-rank-row aria-expanded={pid === process.pid} aria-controls={pid === process.pid ? detailId : undefined}
                onKeyDown={event => {
                  if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return
                  event.preventDefault()
                  const buttons = Array.from(event.currentTarget.closest('tbody')!.querySelectorAll<HTMLButtonElement>('[data-rank-row]'))
                  const next = buttons.indexOf(event.currentTarget) + (event.key === 'ArrowDown' ? 1 : -1)
                  buttons[next]?.focus()
                }} onClick={event => {
                trigger.current = event.currentTarget
                setPid(pid === process.pid ? null : process.pid)
              }}
                className={clsx('grid min-h-11 w-full grid-cols-[4rem_minmax(0,1fr)_6rem] items-center text-left hover:bg-surface-hover focus-visible:outline-accent', pid === process.pid && 'bg-surface-overlay')}>
                <span className="px-2 font-mono tabular-nums">{process.pid}</span>
                <span className="break-words">{process.name || t('Unknown')}</span>
                <span className="flex items-center justify-end gap-1 px-2 font-mono tabular-nums">
                  {'rss_bytes' in process ? formatMemoryBytes(process.rss_bytes) : formatPercent(process.cpu_percent)}
                  <ChevronRight aria-hidden="true" className={clsx('size-3 text-txt-tertiary', pid === process.pid && 'rotate-90')} />
                </span>
              </button>
              {pid === process.pid && <RankedProcessDetails id={detailId} pid={pid} close={closeDetails} />}
            </td>
          </tr>
        ))}
        {rows.length === 0 && <tr><td colSpan={3} role="status" className="px-2 py-3 text-txt-secondary">{t('No matching process in the top 10.')}</td></tr>}
      </tbody>
    </table>
  </div>
}

function RankedProcessDetails({ id, pid, expectedStart, close }: { id?: string; pid: number; expectedStart?: number | null; close: () => void }) {
  const [attempt, setAttempt] = useState(0)
  const [state, setState] = useState<ProcessDetailLoadState>({ loading: true, data: null, error: '' })
  useEffect(() => {
    const controller = new AbortController()
    let active = true
    const timeout = window.setTimeout(() => controller.abort(), PROCESS_DETAILS_REQUEST_TIMEOUT_MS)
    setState({ loading: true, data: null, error: '' })
    void api.getGpuProcessDetails(pid, controller.signal).then(data => {
      if (!active) return
      const reused = expectedStart != null && data.created_at != null && Math.abs(data.created_at - expectedStart) > 0.01
      setState({ loading: false, data: reused ? null : data, error: reused ? t('This PID has been reused. Refresh the snapshot.') : '' })
    }, err => {
      if (active) setState({ loading: false, data: null, error: errorMessage(err, t('Process details timed out. Check the connection and retry.')) })
    }).finally(() => window.clearTimeout(timeout))
    return () => { active = false; window.clearTimeout(timeout); controller.abort() }
  }, [pid, expectedStart, attempt])
  return <section id={id} aria-label={`PID ${pid}`} className="border-l-2 border-accent/60">
    <div className="flex items-center gap-2 bg-surface-overlay/30 pl-3 text-xs">
      <span className="font-mono font-semibold">PID {pid}</span>
      <CopyButton value={String(pid)} label={t('Copy PID {{pid}}', { pid })} size="xs" />
      <span className="ml-auto text-2xs text-txt-secondary">{t(id ? 'Ranking paused' : 'Snapshot')}</span>
      <button type="button" aria-label={t('Close process details')} onClick={close}
        className="flex size-11 items-center justify-center hover:bg-surface-hover"><X aria-hidden="true" className="size-4" /></button>
    </div>
    <ProcessMetadata pid={pid} state={state} onRetry={() => setAttempt(n => n + 1)} />
  </section>
}

function DiskIoDetails({ intervalSec }: { intervalSec: number }) {
  const previous = useRef<DiskIoCounters>()
  const { data, error } = useLiveResource(async (signal, first) => {
    const before = first ? undefined : previous.current
    const sample = await api.getDiskIo(signal, !!before)
    signal.throwIfAborted()
    previous.current = sample?.counters
    // The first sample and older servers supply ready-to-display rates.
    if (!sample || 'read_bytes_per_sec' in sample) return sample
    const after = sample.counters
    if (!before || after.time <= before.time) return undefined
    const elapsed = after.time - before.time
    const rates = {
      read_bytes_per_sec: (after.read_bytes - before.read_bytes) / elapsed,
      write_bytes_per_sec: (after.write_bytes - before.write_bytes) / elapsed,
      reads_per_sec: (after.reads - before.reads) / elapsed,
      writes_per_sec: (after.writes - before.writes) / elapsed,
    }
    return Object.values(rates).every(rate => Number.isFinite(rate) && rate >= 0) ? rates : undefined
  }, intervalSec)
  return (
    <section className="space-y-3">
      <p className="text-xs text-txt-secondary">{t('Host block devices · every {{seconds}}s', { seconds: intervalSec })}</p>
      {error || !data ? (
        <p role="status" className="text-xs text-txt-secondary">
          {error || t(data === undefined ? 'Sampling disk I/O…' : 'This host did not report disk I/O counters.')}
        </p>
      ) : (
        <div className="grid grid-cols-2 gap-3 border-t border-border-subtle pt-3">
          <DetailMetric label={t('Read rate')} value={formatByteRate(data.read_bytes_per_sec)} tone="slate" />
          <DetailMetric label={t('Write rate')} value={formatByteRate(data.write_bytes_per_sec)} tone="slate" />
          <DetailMetric label={t('Reads per second')} value={data.reads_per_sec.toFixed(1)} tone="slate" />
          <DetailMetric label={t('Writes per second')} value={data.writes_per_sec.toFixed(1)} tone="slate" />
        </div>
      )}
      <ResourceDisclosure label={t('Individual devices')}><DeviceActivity kind="disk" intervalSec={intervalSec} /></ResourceDisclosure>
      <ResourceDisclosure label={t('Local filesystem capacity')}><Filesystems /></ResourceDisclosure>
    </section>
  )
}

function GpuSummaryDetails({ gpus, vram, onSelect }: { gpus: GPUMetric[]; vram: boolean; onSelect: (gpu: GPUMetric) => void }) {
  if (!gpus.length) {
    return <p className="border-t border-border-subtle pt-3 text-xs text-txt-secondary">{t('No NVIDIA GPU metrics detected.')}</p>
  }
  return (
    <ul className="divide-y divide-border-subtle border-y border-border-subtle">
      {gpus.map(gpu => (
        <li key={gpuKey(gpu)}><button type="button" onClick={() => onSelect(gpu)} aria-haspopup="dialog"
          className="flex min-h-11 w-full items-center gap-3 px-2 py-2 text-left text-xs hover:bg-surface-hover focus-visible:outline-accent">
          <span className="flex-none whitespace-nowrap font-mono font-semibold">GPU {gpu.index}</span>
          <span className="min-w-0 flex-1 break-words text-txt-secondary">{gpu.name}</span>
          <span className="flex-none text-right font-mono tabular-nums text-txt-secondary">
            {vram && <span className="block">{formatMemory(gpu.mem_used)} / {formatMemory(gpu.mem_total)}</span>}
            <span>{formatPercent(vram ? gpuMemoryUsedPercent(gpu) : gpu.util)}</span>
          </span>
          <ChevronRight aria-hidden="true" className="size-3.5 shrink-0 text-txt-secondary" />
        </button></li>
      ))}
    </ul>
  )
}

function GpuProcessDialog({
  gpu,
  summary,
  intervalSec,
  loading,
  error,
  onRetry,
  onClose,
}: {
  gpu: GPUMetric | null
  summary?: GPUMetric
  intervalSec: number
  loading: boolean
  error: string
  onRetry: () => void
  onClose: () => void
}) {
  const backdropPointerStartedRef = useRef(false)
  const dialogRef = useRef<HTMLDivElement>(null)
  const closeButtonRef = useRef<HTMLButtonElement>(null)
  const [expandedProcessKey, setExpandedProcessKey] = useState<string | null>(null)
  const [processDetailsByKey, setProcessDetailsByKey] = useState<Record<string, ProcessDetailLoadState>>({})
  const processDetailsControllersRef = useRef<Map<string, AbortController>>(new Map())
  const selectedGpuKey = gpu ? gpuKey(gpu) : ''
  const [liveProcesses, setLiveProcesses] = useState(false)
  usePolling(() => { if (!loading) onRetry() }, Math.max(10, intervalSec) * 1000,
    !!gpu && liveProcesses && expandedProcessKey === null, false)

  useEffect(() => {
    for (const controller of processDetailsControllersRef.current.values()) {
      controller.abort()
    }
    processDetailsControllersRef.current.clear()
    setExpandedProcessKey(null)
    setProcessDetailsByKey({})
  }, [gpu, loading])

  useEffect(() => () => {
    for (const controller of processDetailsControllersRef.current.values()) {
      controller.abort()
    }
    processDetailsControllersRef.current.clear()
  }, [])

  const loadProcessDetails = useCallback(async (process: GPUProcessInfo, rowKey: string) => {
    if (processDetailsControllersRef.current.has(rowKey)) {
      return
    }
    const controller = new AbortController()
    processDetailsControllersRef.current.set(rowKey, controller)
    let timedOut = false
    const timeoutId = window.setTimeout(() => {
      timedOut = true
      controller.abort()
    }, PROCESS_DETAILS_REQUEST_TIMEOUT_MS)
    setProcessDetailsByKey(current => ({
      ...current,
      [rowKey]: { loading: true, data: null, error: '' },
    }))
    try {
      const details = await api.getGpuProcessDetails(process.pid, controller.signal)
      if (processDetailsControllersRef.current.get(rowKey) !== controller) {
        return
      }
      setProcessDetailsByKey(current => ({
        ...current,
        [rowKey]: { loading: false, data: details, error: '' },
      }))
    } catch (err) {
      if (
        processDetailsControllersRef.current.get(rowKey) !== controller
        || (controller.signal.aborted && !timedOut)
      ) {
        return
      }
      setProcessDetailsByKey(current => ({
        ...current,
        [rowKey]: {
          loading: false,
          data: null,
          error: timedOut
            ? t('Process details timed out. Check the connection and retry.')
            : errorMessage(err, t('Process details are unavailable.')),
        },
      }))
    } finally {
      window.clearTimeout(timeoutId)
      if (processDetailsControllersRef.current.get(rowKey) === controller) {
        processDetailsControllersRef.current.delete(rowKey)
      }
    }
  }, [])

  const toggleProcessDetails = useCallback((process: GPUProcessInfo, rowKey: string) => {
    if (loading) return
    if (expandedProcessKey === rowKey) {
      setExpandedProcessKey(null)
      const controller = processDetailsControllersRef.current.get(rowKey)
      if (controller) {
        controller.abort()
        processDetailsControllersRef.current.delete(rowKey)
        setProcessDetailsByKey(current => {
          const next = { ...current }
          delete next[rowKey]
          return next
        })
      }
      return
    }

    if (expandedProcessKey) {
      const previousController = processDetailsControllersRef.current.get(expandedProcessKey)
      if (previousController) {
        previousController.abort()
        processDetailsControllersRef.current.delete(expandedProcessKey)
        setProcessDetailsByKey(current => {
          const next = { ...current }
          delete next[expandedProcessKey]
          return next
        })
      }
    }
    setExpandedProcessKey(rowKey)
    const state = processDetailsByKey[rowKey]
    if (!state?.data && !state?.loading) {
      void loadProcessDetails(process, rowKey)
    }
  }, [expandedProcessKey, loadProcessDetails, loading, processDetailsByKey])

  useEffect(() => {
    if (!gpu) {
      return
    }

    const handleKeyDown = (event: KeyboardEvent) => {
      if (document.querySelector('dialog[open]')) return
      if (event.key === 'Escape') {
        event.preventDefault()
        onClose()
        return
      }
      if (event.key !== 'Tab' || !dialogRef.current) {
        return
      }
      const focusable = Array.from(dialogRef.current.querySelectorAll<HTMLElement>(
        'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])',
      )).filter(element => element.getClientRects().length > 0)
      if (!focusable.length) {
        event.preventDefault()
        return
      }
      const first = focusable[0]
      const last = focusable[focusable.length - 1]
      const outsideDialog = !dialogRef.current.contains(document.activeElement)
      if (event.shiftKey && (document.activeElement === first || outsideDialog)) {
        event.preventDefault()
        last.focus()
      } else if (!event.shiftKey && (document.activeElement === last || outsideDialog)) {
        event.preventDefault()
        first.focus()
      }
    }

    const focusTimer = window.setTimeout(() => closeButtonRef.current?.focus(), 0)
    window.addEventListener('keydown', handleKeyDown)
    return () => {
      window.clearTimeout(focusTimer)
      window.removeEventListener('keydown', handleKeyDown)
    }
  }, [selectedGpuKey, onClose])

  if (!gpu) {
    return null
  }

  const current = summary?.sampled_at != null && summary.sampled_at > (gpu.sampled_at ?? -1) ? summary : gpu
  const memoryPct = gpuMemoryUsedPercent(current)
  const memoryFree = gpuFreeMemoryMb(current)
  const sortedProcesses = [...gpu.processes].sort(
    (left, right) => (right.memory_mb ?? -1) - (left.memory_mb ?? -1),
  )
  const knownMemoryProcesses = sortedProcesses.filter(
    (process): process is typeof process & { memory_mb: number } => process.memory_mb != null,
  )
  const processMemoryTotal = knownMemoryProcesses.reduce(
    (total, process) => total + Math.max(0, process.memory_mb),
    0,
  )
  const averageProcessMemory = knownMemoryProcesses.length
    ? processMemoryTotal / knownMemoryProcesses.length
    : null
  const reportedMemoryFree = current.mem_free == null ? memoryFree : Math.max(0, current.mem_free)
  const processError = error || gpu.processes_error || ''

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
      onPointerDown={event => {
        backdropPointerStartedRef.current = event.target === event.currentTarget
      }}
      onClick={event => {
        if (backdropPointerStartedRef.current && event.target === event.currentTarget) {
          onClose()
        }
        backdropPointerStartedRef.current = false
      }}
    >
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="gpu-detail-title"
        aria-describedby="gpu-detail-description"
        aria-busy={loading}
        className="flex max-h-[calc(100dvh-2rem)] w-full max-w-5xl select-text flex-col overflow-hidden rounded-md border border-border-subtle bg-surface-raised shadow-md"
        onPointerDown={() => {
          backdropPointerStartedRef.current = false
        }}
        onClick={event => event.stopPropagation()}
      >
        <div className="shrink-0 flex items-start justify-between gap-4 border-b border-border-subtle px-4 py-3 sm:px-5 sm:py-4">
          <div className="min-w-0">
            <div className="text-xs uppercase tracking-[0.18em] text-txt-tertiary">{t('GPU Detail')}</div>
            <div id="gpu-detail-title" className="mt-1 truncate text-base font-semibold text-txt-primary">
              GPU {gpu.index} | {gpu.name}
            </div>
            <div className="mt-1 flex min-w-0 items-center gap-1">
              <div id="gpu-detail-description" className="min-w-0 flex-1 truncate font-mono text-2xs text-txt-tertiary" title={gpu.uuid}>{gpu.uuid || t('UUID unavailable')}</div>
              {gpu.uuid && <CopyButton value={gpu.uuid} label={t('Copy GPU UUID')} className="-my-1" />}
            </div>
          </div>
          <div className="flex flex-none items-center gap-1">
            <button
              type="button"
              onClick={onRetry}
              disabled={loading}
              aria-label={t('Refresh GPU details')}
              title={t('Refresh GPU details')}
              className="touch-target inline-flex h-11 w-11 items-center justify-center rounded-md text-txt-tertiary transition-colors hover:bg-surface-hover hover:text-txt-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/40 disabled:cursor-wait disabled:opacity-50 sm:h-9 sm:w-9"
            >
              <RefreshCw className={clsx('h-4 w-4', loading && 'motion-safe:animate-spin')} />
            </button>
            <button
              ref={closeButtonRef}
              type="button"
              onClick={onClose}
              aria-label={t('Close GPU details')}
              className="touch-target inline-flex h-11 w-11 items-center justify-center rounded-md text-txt-tertiary transition-colors hover:bg-surface-hover hover:text-txt-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/40 sm:h-9 sm:w-9"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>

        <div className="min-h-0 flex-1 space-y-5 overflow-y-auto px-4 py-4 sm:px-5">
          <section aria-labelledby="gpu-live-metrics-title">
            <h3 id="gpu-live-metrics-title" className="mb-3 flex items-center gap-2 text-xs font-semibold text-txt-primary">
              <Gauge className="h-3.5 w-3.5 text-txt-tertiary" />
              {t('GPU metrics')}
            </h3>
            <div className="grid grid-cols-2 gap-x-5 gap-y-4 lg:grid-cols-4">
              <DetailMetric label={t('Compute')} value={formatPercent(current.util)} tone="emerald" />
              <DetailMetric label={t('Memory I/O')} value={formatOptionalMetric(gpu.mem_util, '%')} tone="sky" />
              <DetailMetric label={t('VRAM used')} value={`${formatMemory(current.mem_used)} / ${formatMemory(current.mem_total)}`} tone="sky" />
              <DetailMetric label={t('VRAM free')} value={formatMemory(reportedMemoryFree)} tone={(memoryPct ?? 0) > 85 ? 'amber' : 'slate'} />
              <DetailMetric label={t('Temperature')} value={formatOptionalMetric(gpu.temperature_c, ' °C')} tone={(gpu.temperature_c ?? 0) >= 80 ? 'amber' : 'slate'} icon={Thermometer} />
              <DetailMetric label={t('Power')} value={formatPower(gpu.power_draw_w, gpu.power_limit_w)} tone="slate" icon={Zap} />
              <DetailMetric label={t('Fan')} value={formatOptionalMetric(gpu.fan_speed_pct, '%')} tone="slate" icon={Fan} />
              <DetailMetric label={t('Processes')} value={loading || processError ? '--' : String(gpu.processes.length)} tone={gpu.processes.length ? 'emerald' : 'slate'} />
            </div>
          </section>

          <GpuHistory card={gpuKey(gpu)} intervalSec={intervalSec} />
          <section aria-labelledby="gpu-device-information-title" className="border-t border-border-subtle pt-4">
            <h3 id="gpu-device-information-title" className="mb-3 flex items-center gap-2 text-xs font-semibold text-txt-primary">
              <Cpu className="h-3.5 w-3.5 text-txt-tertiary" />
              {t('Device information')}
            </h3>
            <dl className="grid grid-cols-2 gap-x-5 gap-y-4 lg:grid-cols-4">
              <DeviceDetail label={t('GPU index')} value={String(gpu.index)} mono />
              <DeviceDetail label={t('PCI bus')} value={gpu.pci_bus_id} mono />
              <DeviceDetail label={t('Driver')} value={gpu.driver_version} mono />
              <DeviceDetail label={t('Performance state')} value={gpu.performance_state} mono />
              <DeviceDetail label={t('Compute mode')} value={gpu.compute_mode} />
              <DeviceDetail label={t('Graphics clock')} value={formatOptionalMetric(gpu.graphics_clock_mhz, ' MHz')} mono />
              <DeviceDetail label={t('Memory clock')} value={formatOptionalMetric(gpu.memory_clock_mhz, ' MHz')} mono />
              <DeviceDetail label={t('Process VRAM')} value={knownMemoryProcesses.length ? t('{{total}} total | {{average}} avg', { total: formatMemory(processMemoryTotal), average: formatMemory(averageProcessMemory) }) : ''} mono />
            </dl>
          </section>

          <section aria-labelledby="gpu-processes-title" className="border-t border-border-subtle pt-4">
            <div className="mb-2 flex items-center justify-between gap-3">
              <h3 id="gpu-processes-title" className="flex items-center gap-2 text-xs font-semibold text-txt-primary">
                <Activity className="h-3.5 w-3.5 text-txt-tertiary" />
                {t('GPU processes')}
              </h3>
              <label className="ml-auto flex min-h-10 cursor-pointer items-center gap-1.5 text-xs">
                <input type="checkbox" checked={liveProcesses} onChange={e => setLiveProcesses(e.target.checked)} />
                {t('Auto-refresh processes')}
              </label>
              <span className="text-2xs tabular-nums text-txt-tertiary" aria-live="polite">
                {loading ? t('Refreshing') : processError ? t('Unavailable') : t('{{count}} reported', { count: gpu.processes.length })}
              </span>
            </div>
          {processError && (
            <div role="alert" className="mb-3 flex items-center justify-between gap-3 rounded-md border border-rose-500/20 bg-rose-500/10 px-3 py-2 text-xs text-rose-700 dark:text-rose-300">
              <span>{processError}{gpu.processes.length > 0 && t(' Showing the last successful process list.')}</span>
              <button type="button" onClick={onRetry} disabled={loading} className="touch-target inline-flex min-h-11 flex-none items-center rounded-md px-2 font-medium text-accent hover:text-accent-hover disabled:cursor-wait disabled:opacity-50 sm:min-h-0">
          {t('Retry')}
        </button>
            </div>
          )}
          {loading && gpu.processes.length === 0 ? (
            <div className="flex items-center justify-center gap-2 rounded-md bg-surface-overlay/60 px-4 py-8 text-sm text-txt-tertiary">
              <RefreshCw className="h-4 w-4 animate-spin" /> {t('Loading GPU processes…')}</div>
          ) : gpu.processes.length === 0 ? (
            <div className="rounded-md bg-surface-overlay/60 px-4 py-8 text-center text-sm text-txt-tertiary">
              {processError
                ? t('The GPU process list could not be refreshed.')
                : t('No compute processes are currently reported by NVIDIA for this GPU.')}
            </div>
          ) : (
            <div className="overflow-hidden rounded-md border border-border-subtle">
              <div>
                <div className={clsx(GPU_PROCESS_GRID, 'border-b border-border-subtle bg-surface-overlay/70 py-2 text-2xs uppercase tracking-[0.18em] text-txt-tertiary')}>
                  <span>PID</span>
                  <span className="hidden sm:block">{t('User')}</span>
                  <span>{t('Process')}</span>
                  <span className="text-right">VRAM</span>
                  <span className="hidden text-right sm:block">{t('Share')}</span>
                  <span aria-hidden="true" />
                </div>
                {sortedProcesses.map(process => {
                  const rowKey = gpuProcessKey(process)
                  const expanded = expandedProcessKey === rowKey
                  const processDetailsState = processDetailsByKey[rowKey]
                  const processDetails = processDetailsState?.data
                  const displayName = processDetails?.process_name?.trim() || process.name
                  const pid = process.pid >= 0 ? String(process.pid) : ''
                  return (
                    <div key={rowKey} className="border-b border-border-subtle/80 last:border-b-0">
                      <div
                        className={clsx(GPU_PROCESS_GRID, 'min-h-11 cursor-text gap-y-0.5 py-1 text-xs transition-colors hover:bg-surface-overlay/45 sm:text-sm')}
                        onClick={event => {
                          if (event.target instanceof Element && event.target.closest('button')) return
                          const selection = window.getSelection()
                          if (selection && !selection.isCollapsed && selection.containsNode(event.currentTarget, true)) return
                          toggleProcessDetails(process, rowKey)
                        }}
                      >
                        <div className="row-span-2 flex min-w-0 items-center gap-1 font-mono text-txt-secondary sm:row-span-1">
                          <span className="truncate" title={pid}>{pid || '--'}</span>
                          {pid && <CopyButton value={pid} label={t('Copy PID {{pid}}', { pid })} size="xs" />}
                        </div>
                        <span className="col-start-2 row-start-2 truncate font-mono text-xs text-txt-secondary sm:col-auto sm:row-auto" title={process.user || processDetails?.user || 'unknown'}>
                          {process.user || processDetails?.user || 'unknown'}
                        </span>
                        <span className="col-start-2 row-start-1 truncate text-txt-primary sm:col-auto sm:row-auto" title={process.name}>{displayName}</span>
                        <span className="row-span-2 text-right font-mono text-txt-secondary sm:row-span-1">{formatMemory(process.memory_mb)}</span>
                        <span className="hidden text-right font-mono text-txt-tertiary sm:block">
                          {process.memory_mb == null || gpu.mem_total == null || gpu.mem_total <= 0
                            ? '--'
                            : formatPercent((process.memory_mb / gpu.mem_total) * 100)}
                        </span>
                        <button
                          type="button"
                          disabled={loading}
                          aria-expanded={expanded}
                          aria-label={t(expanded ? 'Hide details for process {{pid}} {{name}}' : 'View details for process {{pid}} {{name}}', { pid: process.pid, name: displayName })}
                          onClick={() => toggleProcessDetails(process, rowKey)}
                          className="touch-target row-span-2 inline-flex size-9 items-center justify-center justify-self-end rounded-md text-txt-tertiary hover:bg-surface-overlay hover:text-txt-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/40 disabled:cursor-wait disabled:opacity-50 sm:row-span-1"
                        >
                          <ChevronDown aria-hidden="true" className={clsx('size-4 transition-transform', expanded && 'rotate-180')} />
                        </button>
                      </div>
                      {expanded && (
                        <ProcessMetadata
                          pid={process.pid}
                          gpuName={process.name}
                          state={processDetailsState}
                          onRetry={() => void loadProcessDetails(process, rowKey)}
                        />
                      )}
                    </div>
                  )
                })}
              </div>
            </div>
          )}
          </section>
        </div>
      </div>
    </div>
  )
}

function DetailMetric({
  label,
  value,
  tone,
  icon: Icon,
}: {
  label: string
  value: string
  tone: 'emerald' | 'sky' | 'amber' | 'slate'
  icon?: ElementType
}) {
  const toneClass = {
    emerald: 'text-emerald-700 dark:text-emerald-300',
    sky: 'text-sky-700 dark:text-sky-300',
    amber: 'text-amber-800 dark:text-amber-300',
    slate: 'text-txt-secondary',
  }[tone]

  return (
    <div className="min-w-0">
      <div className="flex items-center gap-1.5 text-2xs text-txt-tertiary">
        {Icon && <Icon className="h-3 w-3 flex-none" />}
        <span>{label}</span>
      </div>
      <div className={clsx('mt-1 truncate text-sm font-semibold tabular-nums', toneClass)} title={value}>{value}</div>
    </div>
  )
}

function ProcessMetadata({
  pid,
  gpuName,
  state,
  onRetry,
}: {
  pid: number
  gpuName?: string
  state?: ProcessDetailLoadState
  onRetry: () => void
}) {
  const now = useLiveTime(Boolean(state?.data?.available && state.data.created_at))
  if (!state || state.loading) {
    return (
      <div className="flex items-center justify-center gap-2 border-t border-border-subtle/80 bg-surface-overlay/30 px-4 py-6 text-xs text-txt-tertiary" aria-live="polite">
        <RefreshCw className="h-3.5 w-3.5 motion-safe:animate-spin" /> {t('Loading process details...')}</div>
    )
  }

  if (state.error || !state.data?.available) {
    return (
      <div role="alert" className="flex items-center justify-between gap-3 border-t border-border-subtle/80 bg-surface-overlay/30 px-4 py-4 text-xs text-txt-secondary">
        <span>{state.error || t('This process is no longer available on the host.')}</span>
        <button type="button" onClick={onRetry} className="touch-target inline-flex min-h-11 flex-none items-center rounded-md px-2 font-medium text-accent hover:text-accent-hover sm:min-h-0">
          {t('Retry')}
        </button>
      </div>
    )
  }

  const details = state.data
  const startedAt = formatProcessStartedAt(details.created_at)
  const runtime = formatProcessRuntime(details.created_at, now)
  const hostMemory = details.host_memory_mb == null
    ? t('Not available')
    : `${formatMemory(details.host_memory_mb)}${
      details.host_memory_percent == null
        ? ''
        : ` (${formatOptionalMetric(details.host_memory_percent, '%')} RAM)`
    }`

  return (
    <div className="border-t border-border-subtle/80 bg-surface-overlay/30 px-4 py-3">
      <dl className="grid grid-cols-[repeat(auto-fit,minmax(min(7.75rem,100%),1fr))] gap-x-4 gap-y-3">
        {gpuName == null && <>
          <ProcessDetail label={t('Process')} value={details.process_name} />
          <ProcessDetail label={t('User')} value={details.user} />
        </>}
        <ProcessDetail label={t('Status')} value={formatProcessStatus(details.status)} />
        <ProcessDetail label={t('Host RAM')} value={hostMemory} mono />
        <ProcessDetail label={t('Started')} value={startedAt} />
        <ProcessDetail label={t('Time since process start')} value={runtime} mono />
        <ProcessDetail label={t('Parent PID')} value={details.parent_pid != null && details.parent_pid >= 0 ? String(details.parent_pid) : t('Not available')} mono />
        <ProcessDetail label={t('Threads')} value={formatOptionalInteger(details.thread_count)} mono />
      </dl>
      <div className="mt-3 grid gap-3 border-t border-border-subtle/80 pt-3 lg:grid-cols-2">
        <ProcessTextDetail label={t('Executable')} value={details.executable} copyLabel={t('Copy executable path for PID {{pid}}', { pid })} />
        <ProcessTextDetail label={t('Working directory')} value={details.working_directory} copyLabel={t('Copy working directory for PID {{pid}}', { pid })} />
        {gpuName != null && <ProcessTextDetail label={t('GPU-reported process')} value={gpuName} copyLabel={t('Copy GPU process path for PID {{pid}}', { pid })} />}
        <ProcessTextDetail
          label={details.command_line_truncated ? t('Command line (truncated)') : t('Command line')}
          value={details.command_line}
          copyLabel={t('Copy command line for PID {{pid}}', { pid })}
          wide
        />
      </div>
    </div>
  )
}

function ProcessDetail({ label, value, mono = false }: { label: string; value: string; mono?: boolean }) {
  return (
    <div className="min-w-0">
      <dt className="text-2xs text-txt-tertiary">{label}</dt>
      <dd className={clsx('mt-0.5 text-xs text-txt-primary [overflow-wrap:anywhere]', mono && 'font-mono tabular-nums')}>{value}</dd>
    </div>
  )
}

function ProcessTextDetail({
  label,
  value,
  copyLabel,
  wide = false,
}: {
  label: string
  value?: string
  copyLabel: string
  wide?: boolean
}) {
  const copyValue = value?.trim() || ''
  const displayValue = copyValue || t('Not available')
  return (
    <div className={clsx('min-w-0', wide && 'lg:col-span-2')}>
      <div className="flex items-center justify-between gap-2">
        <div className="text-2xs text-txt-tertiary">{label}</div>
        {copyValue && <CopyButton value={copyValue} label={copyLabel} size="xs" />}
      </div>
      <div className="mt-0.5 whitespace-pre-wrap break-all font-mono text-xs leading-5 text-txt-primary">{displayValue}</div>
    </div>
  )
}

function DeviceDetail({ label, value, mono = false }: { label: string; value?: string; mono?: boolean }) {
  const displayValue = value?.trim() || t('Not reported')
  return (
    <div className="min-w-0">
      <dt className="text-2xs text-txt-tertiary">{label}</dt>
      <dd className={clsx('mt-0.5 text-xs text-txt-primary [overflow-wrap:anywhere]', mono && 'font-mono')} title={displayValue}>
        {displayValue}
      </dd>
    </div>
  )
}

function SummaryPill({ children }: { children: ReactNode }) {
  return (
    <span className="rounded-md bg-surface-overlay px-2.5 py-1 text-txt-secondary">
      {children}
    </span>
  )
}

function gpuKey(gpu: GPUMetric): string {
  return gpu.uuid || `${gpu.id}`
}

function gpuProcessKey(process: GPUProcessInfo): string {
  return `${process.pid}-${process.name}`
}

function formatProcessStatus(value: string | null | undefined): string {
  const status = value?.trim()
  if (!status) {
    return t('Not available')
  }
  return status.replace(/_/g, ' ')
}

function formatProcessStartedAt(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value) || value <= 0) {
    return t('Not available')
  }
  const date = new Date(value * 1000)
  return Number.isNaN(date.getTime()) ? t('Not available') : date.toLocaleString()
}

function formatProcessRuntime(value: number | null | undefined, now: number): string {
  if (value == null || !Number.isFinite(value) || value <= 0) {
    return t('Not available')
  }
  return formatElapsedDuration(now / 1000 - value)
}

function formatOptionalInteger(value: number | null | undefined): string {
  return value == null || !Number.isFinite(value) || value < 0
    ? t('Not available')
    : Math.floor(value).toLocaleString()
}

function formatPercent(value: number | null): string {
  if (value == null || !Number.isFinite(value)) {
    return t('Unknown')
  }
  if (value <= 0) {
    return '0%'
  }
  return `${value >= 10 ? value.toFixed(0) : value.toFixed(1)}%`
}

function formatOptionalMetric(value: number | null | undefined, suffix: string): string {
  if (value == null || !Number.isFinite(value)) {
    return t('Not reported')
  }
  const formatted = Math.abs(value) >= 100 ? value.toFixed(0) : value.toFixed(1).replace(/\.0$/, '')
  return `${formatted}${suffix}`
}

function formatPower(draw: number | null | undefined, limit: number | null | undefined): string {
  if (draw == null || !Number.isFinite(draw)) {
    return t('Not reported')
  }
  const drawText = formatOptionalMetric(draw, ' W')
  return limit == null || !Number.isFinite(limit)
    ? drawText
    : `${drawText} / ${formatOptionalMetric(limit, ' W')}`
}
