import { t, useTranslation } from '@/i18n'
import {
  lazy,
  memo,
  Suspense,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
} from 'react'
import { Terminal as XTerminal } from '@xterm/xterm'
import { FitAddon } from '@xterm/addon-fit'
import { SearchAddon, type ISearchOptions } from '@xterm/addon-search'
import '@xterm/xterm/css/xterm.css'
import {
  ChartLine,
  ChevronDown,
  ChevronUp,
  Cpu,
  Download,
  FileDown,
  LoaderCircle,
  PanelRightOpen,
  Pin,
  Play,
  RefreshCw,
  Rows3,
  Search,
  Square,
  Wifi,
  WifiOff,
  X,
} from 'lucide-react'
import clsx from 'clsx'
import { useShallow } from 'zustand/react/shallow'
import { appendMonitorLogContent, monitorLogAppendDelta, replaceMonitorLogContent, MONITOR_TASK_PAGE_SIZE, useMonitorStore, useSearchSettingsStore, useTaskStore, useToastStore, useWorkspaceStore } from '@/store'
import {
  useLogStream,
  type LogStreamStatus,
} from '@/hooks/useWebSocket'
import { usePolling } from '@/hooks/usePolling'
import { useTaskRefresh } from '@/hooks/useTaskRefresh'
import { usePageVisible } from '@/hooks/usePageVisible'
import { useLiveTime } from '@/hooks/useLiveTime'
import TaskSearchInput from '@/components/shared/TaskSearchInput'
import TaskSourceFilter from '@/components/shared/TaskSourceFilter'
import TaskSearchMatches, { SearchMatchContext } from '@/components/shared/TaskSearchMatches'
import StatusBadge from '@/components/shared/StatusBadge'
import TaskExecutionInfo from '@/components/shared/TaskExecutionInfo'
import TaskStatusDot from '@/components/shared/TaskStatusDot'
import SelectionIndicator from '@/components/shared/SelectionIndicator'
import EmptyState from '@/components/shared/EmptyState'
import ActionButton from '@/components/shared/ActionButton'
import CopyButton from '@/components/shared/CopyButton'
import ConfirmDialog from '@/components/shared/ConfirmDialog'
import CompactSection from '@/components/shared/CompactSection'
import Pagination from '@/components/shared/Pagination'
import TaskDetailPanel from '@/components/manager/TaskDetailPanel'
import TaskExportDialog from './TaskExportDialog'
import { useMonitorLogActivity } from './useMonitorLogActivity'
import type { GPUWaitStatus, LogStreamMessage, Task, TaskSearchMatch } from '@/types'
import { taskStatusLabel } from '@/theme/tokens'
import { errorMessage } from '@/utils/errors'
import * as api from '@/api'
import {
  DEFAULT_MONITOR_LINE_HEIGHT,
  DEFAULT_MONITOR_SCROLLBACK,
  MAX_MONITOR_LOG_CHARS,
  MAX_RECENT_MONITOR_LOGS,
  MONITOR_INITIAL_TAIL_LINES,
  monitorPreviewTailLines,
  resolveMonitorActivityMs,
  resolveMonitorChunkSize,
  resolveMonitorLineHeight,
  resolveMonitorScrollback,
} from '@/utils/monitorSettings'
import { boundTerminalAnnouncements, configureReadOnlyTerminalInput } from '@/utils/monitorAccessibility'
import { compactTerminalHistory, createTerminalLogWriter, TERMINAL_WRITE_CHARS } from '@/utils/monitorTerminal'
import {
  shouldDecorateTerminalSearch,
  TERMINAL_SEARCH_DEBOUNCE_MS,
  TERMINAL_SEARCH_HIGHLIGHT_LIMIT,
  terminalSearchResultLabel,
  splitTaskSearchSnippet,
} from '@/utils/monitorSearch'
import { pickInitialMonitorTask } from '@/utils/monitorSelection'
import { taskDetailRefreshKey } from '@/utils/taskSnapshots'
import { summarizeGpuWait } from '@/utils/gpuWait'
import { formatElapsedDuration } from '@/utils/taskRuntime'
import { canStopTask, describeTaskStop, taskStopFeedback } from '@/utils/taskStop'

const TrackPanel = lazy(() => import('./TrackPanel'))

type TerminalFrame = {
  key: string
  file: string
  identity: string
  text: string
  placeholder: boolean
  recentOnly: boolean
  completeOffset: number | null
  logTextVersion: number
  logTextEnd: number
}

interface MonitorTerminalView {
  key: string
  term: XTerminal
  fit: FitAddon
  search: SearchAddon
  writer: ReturnType<typeof createTerminalLogWriter>
  frame: TerminalFrame | null
  dispose: () => void
}

// Bound each inactive xterm's scrollback independently of the number of tasks on disk.
const MAX_INACTIVE_CELLS = 512 * 1024

const MONITOR_SIDEBAR_WIDTH_STORAGE_KEY = 'pyruns.monitorSidebarWidthPct'
const DEFAULT_MONITOR_SIDEBAR_WIDTH = 14
const MIN_MONITOR_SIDEBAR_WIDTH = 10
const MAX_MONITOR_SIDEBAR_WIDTH = 35
const MIN_MONITOR_SIDEBAR_WIDTH_PX = 240
const COMPACT_MONITOR_SIDEBAR_HEIGHT = 'clamp(18rem, 45vh, 24rem)'
const COMPACT_MONITOR_QUERY = '(max-width: 559px), (max-width: 700px) and (min-height: 500px)'
const QUEUE_LOG_NAME = 'queue.log'
const RUN_LOG_PATTERN = /^run\d+\.log$/
// Coalesce tiny stdout chunks so carriage-return progress bars paint as one frame.
const LOG_STREAM_FLUSH_MS = 50
const LIVE_LOG_REQUEST_TIMEOUT_MS = 10_000
const TASK_DETAIL_REQUEST_TIMEOUT_MS = 10_000
// Keep this aligned with the fields blanked by the server's compact Monitor payload.
const COMPACT_MONITOR_DETAIL_FIELDS = new Set([
  'config',
  'config_text',
  'log',
  'env',
  'cmd',
  'launch_command',
  'launch_workdir',
  'launch_started_at',
  'launch_run_index',
  'start_times',
  'finish_times',
  'pids',
  'durations',
  'exit_codes',
  'source_states',
  'run_environments',
  'run_statuses',
  'pid_create_times',
  'records',
  'tracks',
  'notes',
  'notes_revision',
  'record_notes_start',
  'preview_text',
  'search_text',
])
const TERMINAL_SEARCH_OPTIONS: ISearchOptions = {
  decorations: {
    matchBackground: '#1F4E79',
    matchBorder: '#4FC1FF',
    matchOverviewRuler: '#4FC1FF',
    activeMatchBackground: '#5F3B00',
    activeMatchBorder: '#F59E0B',
    activeMatchColorOverviewRuler: '#F59E0B',
  },
}
type PendingLiveLogChunk = {
  content: string
  offset?: number
  logIdentity?: string
  logRevision?: string
  activity?: boolean
}

type TerminalSearchDirection = 'next' | 'previous'

function clampMonitorSidebarWidth(value: number) {
  if (!Number.isFinite(value)) {
    return DEFAULT_MONITOR_SIDEBAR_WIDTH
  }
  return Math.min(MAX_MONITOR_SIDEBAR_WIDTH, Math.max(MIN_MONITOR_SIDEBAR_WIDTH, value))
}

function readStoredMonitorSidebarWidth(fallback: number) {
  if (typeof window === 'undefined') {
    return clampMonitorSidebarWidth(fallback)
  }

  try {
    const stored = Number(window.localStorage.getItem(MONITOR_SIDEBAR_WIDTH_STORAGE_KEY))
    if (stored) {
      return clampMonitorSidebarWidth(stored)
    }
  } catch {
    // Ignore storage failures and keep the workspace default.
  }

  return clampMonitorSidebarWidth(fallback)
}

function readCompactMonitorLayout() {
  if (typeof window === 'undefined') {
    return false
  }
  return window.matchMedia(COMPACT_MONITOR_QUERY).matches
}

function mergeMonitorTaskSummary(current: Task, refreshed: Task): Task {
  const summary = Object.fromEntries(
    Object.entries(refreshed).filter(([key]) => !COMPACT_MONITOR_DETAIL_FIELDS.has(key)),
  )
  return { ...current, ...summary }
}

export default function MonitorPage() {
  useTranslation()
  const {
    monitorTasks,
    monitorTotal,
    monitorOffset,
    monitorLoading,
    monitorError,
    monitorSearchLimitHit,
    monitorSearchField,
    setMonitorSearchField,
    monitorSearchOptions,
    setMonitorSearchOptions,
    fetchMonitorTasks,
    updateMonitorTask,
  } = useTaskStore(useShallow(state => ({
    monitorTasks: state.monitorTasks, monitorTotal: state.monitorTotal,
    monitorOffset: state.monitorOffset, monitorLoading: state.monitorLoading,
    monitorError: state.monitorError, monitorSearchLimitHit: state.monitorSearchLimitHit,
    monitorSearchField: state.monitorSearchField, setMonitorSearchField: state.setMonitorSearchField,
    monitorSearchOptions: state.monitorSearchOptions, setMonitorSearchOptions: state.setMonitorSearchOptions,
    fetchMonitorTasks: state.fetchMonitorTasks, updateMonitorTask: state.updateMonitorTask,
  })))
  const maxResults = useSearchSettingsStore(state => state.maxResults)
  const selectedSources = useTaskStore(state => state.selectedSources)
  const workspace = useWorkspaceStore(state => state.workspace)
  const workspaceEpoch = useWorkspaceStore(state => state.workspaceEpoch)
  const pageVisible = usePageVisible()
  const {
    selectedTaskName, logContent, logTextVersion, logTextEnd, logLastAppend, logOffset, logIdentity, logRevision, availableLogs, requestedLog, selectedLog,
    logTailTruncated, logTailByteLimited, logTailExpanded, logHistory, loading, exportIds, logMatch, logError, logGeneration,
    selectTask, selectLogFile, toggleExport, setExportSelected, clearExport,
  } = useMonitorStore()

  const [sidebarQuery, setSidebarQuery] = useState('')
  const [compactSearchFocused, setCompactSearchFocused] = useState(false)
  const [exportMode, setExportMode] = useState(false)
  const [exportOptionsOpen, setExportOptionsOpen] = useState(false)
  const [openChartKey, setOpenChartKey] = useState<string | null>(null)
  const closeCharts = useCallback(() => setOpenChartKey(null), [])
  const [detailTask, setDetailTask] = useState<Task | null>(null)
  const detailTaskRef = useRef(detailTask)
  const detailRequestSeqRef = useRef(0)
  const detailTaskControllerRef = useRef<AbortController | null>(null)
  detailTaskRef.current = detailTask
  const [selectedTaskSnapshot, setSelectedTaskSnapshot] = useState<Task | null>(null)
  const [streamStatus, setStreamStatus] = useState<LogStreamStatus>('idle')
  const [streamError, setStreamError] = useState('')
  const [logStreamRevision, setLogStreamRevision] = useState(0)
  const [taskActionPending, setTaskActionPending] = useState<'run' | 'cancel' | null>(null)
  const [stopConfirmTask, setStopConfirmTask] = useState('')
  const monitorShellRef = useRef<HTMLDivElement>(null)
  const sidebarListRef = useRef<HTMLDivElement>(null)
  const termContainerRef = useRef<HTMLDivElement>(null)
  const xtermRef = useRef<XTerminal | null>(null)
  const terminalWriterRef = useRef<ReturnType<typeof createTerminalLogWriter> | null>(null)
  const fitAddonRef = useRef<FitAddon | null>(null)
  const resizingCharts = useRef(false)
  const fitTerminal = useCallback(() => {
    if (resizingCharts.current) return
    try {
      fitAddonRef.current?.fit()
    } catch {
      // The current terminal can be detached during a task switch.
    }
  }, [])
  const onChartResize = useCallback((active: boolean) => {
    resizingCharts.current = active
    if (!active) fitTerminal()
  }, [fitTerminal])
  const searchAddonRef = useRef<SearchAddon | null>(null)
  const terminalViews = useRef(new Map<string, MonitorTerminalView>())
  const activeView = useRef<MonitorTerminalView | null>(null)
  const selectedTaskNameRef = useRef<string | null>(selectedTaskName)
  const selectedLogRef = useRef(selectedLog)
  const logOffsetRef = useRef(logOffset)
  const logIdentityRef = useRef(logIdentity)
  const workspaceKey = String(workspace?.run_root || '')
  const workspaceKeyRef = useRef(workspaceKey)
  const detailWorkspaceKeyRef = useRef('')
  const selectedTaskSnapshotWorkspaceKeyRef = useRef('')
  const taskActionRequestRef = useRef(0)
  const liveLogNameRef = useRef('')
  const queuedLiveLogTaskRef = useRef<{ taskName: string | null; runLogName: string }>({
    taskName: null,
    runLogName: '',
  })
  const manualHistoricalLogRef = useRef<{ taskName: string | null; logName: string }>({
    taskName: null,
    logName: '',
  })
  const sidebarSearchInputRef = useRef<HTMLTextAreaElement | null>(null)
  const terminalSearchInputRef = useRef<HTMLInputElement | null>(null)
  const terminalSearchShortcutScopeRef = useRef(false)
  const terminalSearchQueryRef = useRef('')
  const terminalSearchDecoratedRef = useRef<boolean | null>(null)
  const terminalSearchResultsRef = useRef<{ resultIndex: number; resultCount: number } | null>(null)
  const terminalSearchTimerRef = useRef<number | null>(null)
  const livePollingKeyRef = useRef('')
  const livePollInFlightRef = useRef(false)
  const livePollControllerRef = useRef<AbortController | null>(null)
  const pollHistoryEndRef = useRef<number | null>(null)
  const selectedTaskControllerRef = useRef<AbortController | null>(null)
  const liveStreamVersionRef = useRef(0)
  const wsStreamActiveRef = useRef(false)
  const followedLiveTaskRef = useRef('')
  const pendingLiveLogChunkRef = useRef({ key: '', chunks: [] as PendingLiveLogChunk[] })
  const liveLogFlushTimerRef = useRef<number | null>(null)
  const [terminalSearchOpen, setTerminalSearchOpen] = useState(false)
  const [terminalSearchStatus, setTerminalSearchStatus] = useState('')
  const selectedTaskFromList = useMemo(
    () => monitorTasks.find(task => task.name === selectedTaskName),
    [monitorTasks, selectedTaskName],
  )
  const selectedTask = selectedTaskFromList
    ?? (
      selectedTaskSnapshotWorkspaceKeyRef.current === workspaceKey
      && selectedTaskSnapshot?.name === selectedTaskName
        ? selectedTaskSnapshot
        : undefined
    )
  const selectedTaskRef = useRef(selectedTask)
  selectedTaskRef.current = selectedTask
  const runLogName = selectedTask ? `run${Math.max(selectedTask.run_index || 1, 1)}.log` : ''
  const liveLogName = selectedTask?.status === 'queued' ? QUEUE_LOG_NAME : runLogName
  const chartLog = logMatch?.log_file || requestedLog || selectedLog
  const chartRun = Number(/^run(\d+)\.log$/.exec(chartLog || '')?.[1] ?? selectedTask?.run_index ?? 0)
  const chartKey = JSON.stringify([workspaceEpoch, workspaceKey, selectedTaskName, selectedTask?.task_identity, chartRun])
  const chartsOpen = openChartKey === chartKey
  // Opt in for this selection only. Even the first render after switching
  // must not mount the next run's charts or start a metrics request.
  useEffect(closeCharts, [chartKey, closeCharts])
  const isFollowingQueuedTask = queuedLiveLogTaskRef.current.taskName === selectedTask?.name
  const isLive = Boolean(!logMatch && selectedTask && (
    (selectedTask.status === 'queued' && (!selectedLog || selectedLog === QUEUE_LOG_NAME))
    || (
      selectedTask.status === 'running'
      && (
        !selectedLog
        || selectedLog === runLogName
        || (isFollowingQueuedTask && selectedLog === QUEUE_LOG_NAME)
      )
    )
  ))
  const { markLogActivity, hasLogActivity } = useMonitorLogActivity(
    monitorTasks, workspaceKey, pageVisible, selectedTaskName, sidebarListRef,
    resolveMonitorActivityMs(workspace?.settings),
  )
  const activeLogRows = useMemo(
    () => new Set(monitorTasks.filter(hasLogActivity).map(task => task.name)), [hasLogActivity, monitorTasks],
  )
  const canUseLogStream = isLive
  const monitorChunkSize = resolveMonitorChunkSize(workspace?.settings)
  const monitorScrollback = resolveMonitorScrollback(workspace?.settings)
  const monitorLineHeight = resolveMonitorLineHeight(workspace?.settings)
  const sidebarWidthRaw = Number(workspace?.settings?.monitor_sidebar_width_pct ?? 14)
  const settingsSidebarWidthPct = Number.isFinite(sidebarWidthRaw)
    ? Math.min(35, Math.max(10, sidebarWidthRaw))
    : 14
  const [monitorSidebarWidthPct, setMonitorSidebarWidthPct] = useState(() => readStoredMonitorSidebarWidth(settingsSidebarWidthPct))
  const [compactMonitorLayout, setCompactMonitorLayout] = useState(readCompactMonitorLayout)
  const [resizingMonitorSidebar, setResizingMonitorSidebar] = useState(false)
  const notify = useToastStore(state => state.notify)
  const loadDetailTask = useCallback((task: Task) => {
    const requestId = ++detailRequestSeqRef.current
    const requestedKey = taskDetailRefreshKey(task)
    const requestedWorkspaceKey = workspaceKeyRef.current
    detailTaskControllerRef.current?.abort()
    const controller = new AbortController()
    detailTaskControllerRef.current = controller
    let timedOut = false
    const timeout = window.setTimeout(
      () => {
        timedOut = true
        controller.abort(new Error('Task detail loading timed out. Please retry.'))
      },
      TASK_DETAIL_REQUEST_TIMEOUT_MS,
    )
    const requestIsCurrent = () => requestId === detailRequestSeqRef.current
      && workspaceEpoch === useWorkspaceStore.getState().workspaceEpoch
      && detailWorkspaceKeyRef.current === requestedWorkspaceKey
    void api.getTask(task.name, true, false, controller.signal).then(fullTask => {
      if (!requestIsCurrent() || controller.signal.aborted) return
      setDetailTask(current => current?.name === task.name && taskDetailRefreshKey(current) === requestedKey
        ? fullTask : current)
    }).catch(err => {
      if (requestIsCurrent() && (!controller.signal.aborted || timedOut)) {
        notify({ tone: 'error', title: t('Could not load task details'), detail: errorMessage(err) })
      }
    }).finally(() => {
      window.clearTimeout(timeout)
      if (detailTaskControllerRef.current === controller) detailTaskControllerRef.current = null
    })
  }, [notify, workspaceEpoch])
  useEffect(() => () => detailTaskControllerRef.current?.abort(), [workspaceEpoch])
  const pendingMonitorSidebarWidthRef = useRef(monitorSidebarWidthPct)
  const monitorResizeFrameRef = useRef<number | null>(null)
  const terminalVisible = Boolean(selectedTaskName)
  const monitorShellClassName = clsx(
    'flex h-full w-full max-w-full min-w-0 overflow-hidden',
    compactMonitorLayout ? 'flex-col' : 'flex-row',
  )
  const refreshMonitorTasks = useCallback(
    (forceRefresh = false) => fetchMonitorTasks({
      query: sidebarQuery,
      searchField: monitorSearchField,
      searchOptions: monitorSearchOptions,
      refresh: forceRefresh || !sidebarQuery,
      forceRefresh,
      workspaceKey,
    }),
    [fetchMonitorTasks, sidebarQuery, monitorSearchField, monitorSearchOptions, workspaceKey],
  )
  const refreshDetachedSelectedTask = useCallback(async (refresh: boolean, duringSearch = false) => {
    if (!selectedTaskName || (!duringSearch && useTaskStore.getState().monitorTasks.some(task => task.name === selectedTaskName))) {
      return
    }
    const requestedWorkspaceKey = workspaceKey
    selectedTaskControllerRef.current?.abort()
    const controller = new AbortController()
    selectedTaskControllerRef.current = controller
    const timeout = window.setTimeout(() => controller.abort(), 10_000)
    try {
      const task = await api.getTask(selectedTaskName, refresh, true, controller.signal)
      if (
        !controller.signal.aborted
        && task.name === selectedTaskNameRef.current
        && workspaceKeyRef.current === requestedWorkspaceKey
      ) {
        selectedTaskSnapshotWorkspaceKeyRef.current = requestedWorkspaceKey
        setSelectedTaskSnapshot(task)
        if (duringSearch) useTaskStore.getState().updateMonitorTask(task)
      }
    } catch (error) {
      if (
        !controller.signal.aborted
        && /not found/i.test(errorMessage(error))
        && selectedTaskNameRef.current === selectedTaskName
        && workspaceKeyRef.current === requestedWorkspaceKey
      ) {
        setSelectedTaskSnapshot(null)
        useMonitorStore.getState().clearTask()
      }
      // Keep the selected log visible for transient transport failures.
    } finally {
      window.clearTimeout(timeout)
      if (selectedTaskControllerRef.current === controller) selectedTaskControllerRef.current = null
    }
  }, [selectedTaskName, workspaceKey])
  useEffect(() => () => selectedTaskControllerRef.current?.abort(), [workspaceKey, selectedTaskName, pageVisible])
  const refreshMonitorSnapshot = useCallback(async (refresh: boolean) => {
    if (sidebarQuery) {
      await refreshDetachedSelectedTask(refresh, true)
      return
    }
    await Promise.all([
      fetchMonitorTasks({
        query: sidebarQuery,
        refresh,
        background: true,
        workspaceKey,
      }),
      refreshDetachedSelectedTask(refresh),
    ])
    // A task can leave the current page as a result of the refresh itself.
    if (selectedTaskFromList) await refreshDetachedSelectedTask(refresh)
  }, [fetchMonitorTasks, refreshDetachedSelectedTask, selectedTaskFromList, sidebarQuery, workspaceKey])
  const taskEventStatus = useTaskRefresh(refreshMonitorSnapshot, workspaceKey, Boolean(sidebarQuery), monitorLoading)
  useEffect(() => {
    setStopConfirmTask('')
    setTaskActionPending(null)
  }, [workspaceKey])
  const runTerminalSearch = useCallback((
    query: string,
    direction: TerminalSearchDirection = 'next',
    incremental = false,
  ) => {
    const searchAddon = searchAddonRef.current
    const term = xtermRef.current
    if (!searchAddon || !term) {
      return ''
    }

    if (!query) {
      searchAddon.clearDecorations()
      terminalSearchDecoratedRef.current = null
      terminalSearchResultsRef.current = null
      return ''
    }

    const decorated = shouldDecorateTerminalSearch(term.buffer.active.length)
    if (terminalSearchDecoratedRef.current !== decorated) {
      searchAddon.clearDecorations()
      terminalSearchDecoratedRef.current = decorated
    }

    terminalSearchResultsRef.current = null
    const searchOptions = decorated
      ? { ...TERMINAL_SEARCH_OPTIONS, incremental }
      : { incremental }
    const found = direction === 'previous'
      ? searchAddon.findPrevious(query, searchOptions)
      : searchAddon.findNext(query, searchOptions)
    const result = terminalSearchResultsRef.current as {
      resultIndex: number
      resultCount: number
    } | null
    return terminalSearchResultLabel({
      found,
      decorated,
      resultIndex: result?.resultIndex,
      resultCount: result?.resultCount,
    })
  }, [])

  const cancelPendingTerminalSearch = useCallback(() => {
    if (terminalSearchTimerRef.current !== null) {
      window.clearTimeout(terminalSearchTimerRef.current)
      terminalSearchTimerRef.current = null
    }
  }, [])

  const scheduleTerminalSearch = useCallback((query: string) => {
    cancelPendingTerminalSearch()
    terminalSearchQueryRef.current = query
    if (!query) {
      setTerminalSearchStatus(runTerminalSearch('', 'next', true))
      return
    }

    setTerminalSearchStatus('Searching...')
    terminalSearchTimerRef.current = window.setTimeout(() => {
      terminalSearchTimerRef.current = null
      if (terminalSearchQueryRef.current === query) {
        setTerminalSearchStatus(runTerminalSearch(query, 'next', true))
      }
    }, TERMINAL_SEARCH_DEBOUNCE_MS)
  }, [cancelPendingTerminalSearch, runTerminalSearch])

  const runPendingTerminalSearchNow = useCallback((direction: TerminalSearchDirection) => {
    cancelPendingTerminalSearch()
    setTerminalSearchStatus(runTerminalSearch(terminalSearchQueryRef.current, direction))
  }, [cancelPendingTerminalSearch, runTerminalSearch])

  const isTerminalSearchShortcutTarget = useCallback((target: EventTarget | null) => {
    if (!(target instanceof Node)) {
      return false
    }
    return Boolean(
      termContainerRef.current?.contains(target)
      || terminalSearchInputRef.current?.contains(target),
    )
  }, [])

  const closeTerminalSearch = useCallback((restoreTerminalFocus = true) => {
    cancelPendingTerminalSearch()
    setTerminalSearchOpen(false)
    setTerminalSearchStatus('')
    terminalSearchQueryRef.current = ''
    terminalSearchDecoratedRef.current = null
    terminalSearchResultsRef.current = null
    searchAddonRef.current?.clearDecorations()
    if (restoreTerminalFocus) {
      window.requestAnimationFrame(() => xtermRef.current?.focus())
    }
  }, [cancelPendingTerminalSearch])

  useEffect(() => {
    taskActionRequestRef.current += 1
    detailRequestSeqRef.current += 1
    detailWorkspaceKeyRef.current = ''
    selectedTaskSnapshotWorkspaceKeyRef.current = ''
    selectedTaskNameRef.current = null
    selectedLogRef.current = ''
    logOffsetRef.current = 0
    logIdentityRef.current = ''
    liveLogNameRef.current = ''
    livePollingKeyRef.current = ''
    livePollInFlightRef.current = false
    wsStreamActiveRef.current = false
    queuedLiveLogTaskRef.current = { taskName: null, runLogName: '' }
    manualHistoricalLogRef.current = { taskName: null, logName: '' }
    if (liveLogFlushTimerRef.current !== null) {
      window.clearTimeout(liveLogFlushTimerRef.current)
      liveLogFlushTimerRef.current = null
    }
    pendingLiveLogChunkRef.current = { key: '', chunks: [] }
    setSidebarQuery('')
    setCompactSearchFocused(false)
    setExportMode(false)
    setExportOptionsOpen(false)
    setDetailTask(null)
    setSelectedTaskSnapshot(null)
    setTaskActionPending(null)
    setStreamStatus('idle')
    closeTerminalSearch(false)
  }, [closeTerminalSearch, workspaceKey])

  const startMonitorSidebarResize = useCallback((event: ReactPointerEvent<HTMLButtonElement>) => {
    event.preventDefault()
    if (compactMonitorLayout) {
      return
    }
    setResizingMonitorSidebar(true)
  }, [compactMonitorLayout])

  const resizeMonitorSidebarByKeyboard = useCallback((event: ReactKeyboardEvent<HTMLButtonElement>) => {
    const deltas: Record<string, number> = { ArrowLeft: -2, ArrowRight: 2 }
    let next = monitorSidebarWidthPct
    if (event.key in deltas) {
      next = clampMonitorSidebarWidth(monitorSidebarWidthPct + deltas[event.key])
    } else if (event.key === 'Home') {
      next = MIN_MONITOR_SIDEBAR_WIDTH
    } else if (event.key === 'End') {
      next = MAX_MONITOR_SIDEBAR_WIDTH
    } else {
      return
    }
    event.preventDefault()
    pendingMonitorSidebarWidthRef.current = next
    setMonitorSidebarWidthPct(next)
    try {
      window.localStorage.setItem(MONITOR_SIDEBAR_WIDTH_STORAGE_KEY, String(next))
    } catch {
      // Keyboard resizing remains available when storage is blocked.
    }
  }, [monitorSidebarWidthPct])

  useEffect(() => {
    void refreshMonitorTasks().catch(err => {
      // Incomplete expressions while typing are already explained beside the search.
      if (err instanceof api.ApiError && err.status === 422) return
      notify({
        tone: 'error',
        title: t("Could not load monitor tasks"),
        detail: errorMessage(err),
      })
    })
    return () => useTaskStore.getState().cancelMonitorSearch()
  }, [notify, refreshMonitorTasks, maxResults, selectedSources])

  useEffect(() => {
    if (selectedTask && selectedSources && !selectedSources.includes(selectedTask.task_source ?? 'shared')) {
      useMonitorStore.getState().clearTask()
    }
  }, [selectedSources, selectedTask])

  useEffect(() => {
    if (selectedTaskName || monitorLoading || monitorTasks.length === 0) {
      return
    }
    const initialTask = pickInitialMonitorTask(monitorTasks)
    if (!initialTask) {
      return
    }
    void selectTask(initialTask.name).catch(err => {
      notify({
        tone: 'error',
        title: t("Could not load task logs"),
        detail: errorMessage(err),
      })
    })
  }, [monitorLoading, monitorTasks, notify, selectTask, selectedTaskName])

  useEffect(() => {
    if (selectedTaskFromList) {
      selectedTaskSnapshotWorkspaceKeyRef.current = workspaceKey
      setSelectedTaskSnapshot(selectedTaskFromList)
    }
  }, [selectedTaskFromList, workspaceKey])

  useEffect(() => {
    sidebarListRef.current?.scrollTo({ top: 0 })
    sidebarListRef.current?.querySelector<HTMLElement>('[data-monitor-page-task]')
      ?.scrollIntoView({ block: 'nearest' })
  }, [monitorOffset, sidebarQuery, monitorSearchField, monitorSearchOptions, workspaceKey, compactMonitorLayout])

  useEffect(() => {
    if (typeof window === 'undefined') {
      return
    }

    const query = window.matchMedia(COMPACT_MONITOR_QUERY)
    const handleChange = () => setCompactMonitorLayout(query.matches)
    handleChange()
    query.addEventListener('change', handleChange)
    return () => query.removeEventListener('change', handleChange)
  }, [])

  useEffect(() => {
    try {
      if (!window.localStorage.getItem(MONITOR_SIDEBAR_WIDTH_STORAGE_KEY)) {
        setMonitorSidebarWidthPct(settingsSidebarWidthPct)
      }
    } catch {
      setMonitorSidebarWidthPct(settingsSidebarWidthPct)
    }
  }, [settingsSidebarWidthPct])

  useEffect(() => {
    if (!resizingMonitorSidebar) {
      return
    }

    const previousCursor = document.body.style.cursor
    const previousUserSelect = document.body.style.userSelect
    document.body.style.cursor = 'col-resize'
    document.body.style.userSelect = 'none'

    const persistMonitorSidebarWidth = (next: number) => {
      try {
        window.localStorage.setItem(MONITOR_SIDEBAR_WIDTH_STORAGE_KEY, String(next))
      } catch {
        // Runtime resizing should continue even when persistence is blocked.
      }
    }

    const fitMonitorTerminal = () => {
      try {
        fitAddonRef.current?.fit()
      } catch {
        // The terminal may be hidden while the sidebar is still resizable.
      }
    }

    const applyPendingMonitorSidebarWidth = () => {
      monitorResizeFrameRef.current = null
      setMonitorSidebarWidthPct(pendingMonitorSidebarWidthRef.current)
      fitMonitorTerminal()
    }

    const handlePointerMove = (event: PointerEvent) => {
      const rect = monitorShellRef.current?.getBoundingClientRect()
      const left = rect?.left ?? 0
      const width = rect?.width || window.innerWidth || 1
      pendingMonitorSidebarWidthRef.current = clampMonitorSidebarWidth(((event.clientX - left) / width) * 100)
      if (monitorResizeFrameRef.current == null) {
        monitorResizeFrameRef.current = window.requestAnimationFrame(applyPendingMonitorSidebarWidth)
      }
    }

    const stopResize = () => {
      if (monitorResizeFrameRef.current != null) {
        window.cancelAnimationFrame(monitorResizeFrameRef.current)
        monitorResizeFrameRef.current = null
      }
      setMonitorSidebarWidthPct(pendingMonitorSidebarWidthRef.current)
      fitMonitorTerminal()
      persistMonitorSidebarWidth(pendingMonitorSidebarWidthRef.current)
      setResizingMonitorSidebar(false)
    }

    window.addEventListener('pointermove', handlePointerMove)
    window.addEventListener('pointerup', stopResize, { once: true })
    window.addEventListener('pointercancel', stopResize, { once: true })

    return () => {
      window.removeEventListener('pointermove', handlePointerMove)
      window.removeEventListener('pointerup', stopResize)
      window.removeEventListener('pointercancel', stopResize)
      if (monitorResizeFrameRef.current != null) {
        window.cancelAnimationFrame(monitorResizeFrameRef.current)
        monitorResizeFrameRef.current = null
      }
      document.body.style.cursor = previousCursor
      document.body.style.userSelect = previousUserSelect
    }
  }, [resizingMonitorSidebar])

  const createTerminalView = useCallback((key: string): MonitorTerminalView => {
    const term = new XTerminal({
      convertEol: true,
      cursorBlink: false,
      disableStdin: true,
      screenReaderMode: true,
      scrollback: DEFAULT_MONITOR_SCROLLBACK,
      fontSize: 13,
      fontFamily: "'JetBrains Mono', 'Cascadia Code', Consolas, monospace",
      lineHeight: DEFAULT_MONITOR_LINE_HEIGHT,
      allowProposedApi: true,
      theme: {
        background: getComputedStyle(document.documentElement).getPropertyValue('--xterm-bg').trim() || '#101218',
        foreground: '#E4E4E7',
        cursor: '#E4E4E7',
        selectionBackground: '#5E6AD240',
        selectionForeground: '#FFFFFF',
        black: '#27272A',
        red: '#F43F5E',
        green: '#10B981',
        yellow: '#F59E0B',
        blue: '#3B82F6',
        magenta: '#A855F7',
        cyan: '#06B6D4',
        white: '#E4E4E7',
        brightBlack: '#52525B',
        brightRed: '#FB7185',
        brightGreen: '#34D399',
        brightYellow: '#FBBF24',
        brightBlue: '#60A5FA',
        brightMagenta: '#C084FC',
        brightCyan: '#22D3EE',
        brightWhite: '#FAFAFA',
      },
    })

    term.attachCustomKeyEventHandler(event => {
      const isCopyShortcut = (event.ctrlKey || event.metaKey)
        && !event.altKey
        && event.key.toLowerCase() === 'c'
      if (!isCopyShortcut) {
        return true
      }

      const selection = term.getSelection()
      if (!selection) {
        return true
      }

      event.preventDefault()
      if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
        void navigator.clipboard.writeText(selection)
          .then(() => notify({
            tone: 'success',
            title: t("Log copied"),
            detail: t('{{count}} character(s) copied.', { count: selection.length }),
          }))
          .catch(err => notify({ tone: 'error', title: t("Could not copy log"), detail: errorMessage(err) }))
      } else {
        notify({ tone: 'error', title: t("Clipboard unavailable"), detail: t("Use the browser or terminal copy shortcut instead.") })
      }
      return false
    })

    const fitAddon = new FitAddon()
    const searchAddon = new SearchAddon({ highlightLimit: TERMINAL_SEARCH_HIGHLIGHT_LIMIT })
    const searchResultsDisposable = searchAddon.onDidChangeResults(({ resultIndex, resultCount }) => {
      if (term !== xtermRef.current) return
      terminalSearchResultsRef.current = { resultIndex, resultCount }
      if (!terminalSearchQueryRef.current) {
        return
      }
      if (terminalSearchDecoratedRef.current) {
        setTerminalSearchStatus(terminalSearchResultLabel({
          found: resultCount > 0,
          decorated: true,
          resultIndex,
          resultCount,
        }))
      }
    })
    term.loadAddon(fitAddon)
    term.loadAddon(searchAddon)

    let stopObserving: (() => void) | undefined
    const writer = createTerminalLogWriter((text, done) => {
      if (term.options.screenReaderMode && term.element) stopObserving ??= boundTerminalAnnouncements(term.element)
      term.write(text, done)
    }, replaying => {
      // Historic redraws can contain millions of characters but no line feeds.
      // Expose the finished rows and announce subsequent live output normally.
      stopObserving?.()
      stopObserving = undefined
      term.options.screenReaderMode = !replaying
    })
    return {
      key, term, fit: fitAddon, search: searchAddon, writer, frame: null,
      dispose() {
        searchResultsDisposable.dispose()
        writer.dispose()
        stopObserving?.()
        term.dispose()
      },
    }
  }, [notify])

  const viewKey = JSON.stringify([
    workspaceEpoch, workspaceKey, selectedTaskName, selectedTask?.task_identity ?? selectedTask?.dir,
    requestedLog, requestedLog ? null : selectedTask?.run_index, !requestedLog && selectedTask?.status === 'queued',
    logTailExpanded, logMatch ? logGeneration : null,
  ])
  const showingPreviousView = loading && Boolean(terminalViews.current.get(viewKey)?.frame?.file)

  useLayoutEffect(() => {
    const views = terminalViews.current
    return () => {
      for (const view of views.values()) view.dispose()
      views.clear()
      activeView.current = null
      xtermRef.current = null
      terminalWriterRef.current = null
      fitAddonRef.current = null
      searchAddonRef.current = null
    }
  }, [workspaceEpoch, workspaceKey])

  useLayoutEffect(() => {
    const views = terminalViews.current
    const container = termContainerRef.current
    let next = views.get(viewKey)
    const previous = activeView.current
    if (previous && previous !== next) {
      previous.term.element?.remove()
      // Discard unfinished writes and oversized buffers instead of processing
      // a large, invisible log after the user has already moved on.
      if (!previous.frame || previous.writer.busy ||
          (previous.term.buffer.normal.length + previous.term.buffer.alternate.length) * previous.term.cols > MAX_INACTIVE_CELLS) {
        views.delete(previous.key)
        previous.dispose()
      }
    }
    if (container && terminalVisible) {
      if (!next && !loading) next = createTerminalView(viewKey)
      if (next && next !== previous) {
        views.delete(viewKey)
        views.set(viewKey, next)
        if (!next.term.element) next.term.open(container)
        else if (next.term.element.parentElement !== container) container.appendChild(next.term.element)
        configureReadOnlyTerminalInput(next.term.textarea)
        if (document.activeElement === container) next.term.focus()
      }
    }
    activeView.current = next ?? null
    xtermRef.current = next?.term ?? null
    terminalWriterRef.current = next?.writer ?? null
    fitAddonRef.current = next?.fit ?? null
    searchAddonRef.current = next?.search ?? null
    for (const [key, view] of views) {
      if (views.size <= (next ? MAX_RECENT_MONITOR_LOGS : MAX_RECENT_MONITOR_LOGS - 1)) break
      views.delete(key)
      view.dispose()
    }
  }, [viewKey, terminalVisible, loading, createTerminalView])

  useEffect(() => {
    if (xtermRef.current) {
      xtermRef.current.options.scrollback = logMatch ? Math.max(monitorScrollback, 32 * 1024) : monitorScrollback
    }
  }, [monitorScrollback, logMatch, viewKey, loading])

  useEffect(() => {
    const term = xtermRef.current
    const fitAddon = fitAddonRef.current
    const container = termContainerRef.current
    if (!term || !fitAddon || !container) return
    term.options.lineHeight = monitorLineHeight

    fitTerminal()
    const observer = new ResizeObserver(fitTerminal)
    observer.observe(container)
    return () => observer.disconnect()
  }, [monitorLineHeight, viewKey, loading, fitTerminal])

  const renderKey = `${workspaceKey}::${selectedTaskName ?? ''}::${selectedLog || ''}::${logGeneration}`
  const shouldShowNoLogPlaceholder = !loading && availableLogs.length === 0 && !selectedLog

  useEffect(() => {
    const view = activeView.current
    if (!view || loading) return
    const { writer } = view
    if (logError) {
      writer.replace('')
      view.frame = null
      return
    }

    const previous = view.frame
    let nextChunk = null
    if (previous?.key === renderKey) {
      nextChunk = monitorLogAppendDelta(previous, { logContent, logTextVersion, logTextEnd, logLastAppend })
    } else if (previous && !logMatch && !previous.placeholder && previous.file === selectedLog &&
        logIdentity && previous.identity === logIdentity && !logTailTruncated &&
        previous.completeOffset !== null && logOffset > previous.completeOffset) {
      // A revalidated full preview can extend the cached screen in place.
      // Compare its actual prefix so a rewrite or a rolling tail still repaints.
      const added = logContent.length - previous.text.length
      if (added > 0 && added <= TERMINAL_WRITE_CHARS && logContent.startsWith(previous.text)) {
        nextChunk = logContent.slice(previous.text.length)
      }
    }
    if (nextChunk !== null && writer.queuedChars + nextChunk.length <= MAX_MONITOR_LOG_CHARS) {
      writer.append(nextChunk)
    } else if (!previous || logMatch || previous.file !== selectedLog || previous.identity !== logIdentity ||
               previous.placeholder !== shouldShowNoLogPlaceholder || previous.text !== logContent) {
      // An unchanged, revalidated view keeps its xterm buffer and selection.
      const preview = logMatch ? logContent : compactTerminalHistory(logContent, view.term.cols)
      const buffer = view.term.buffer.active
      const rowsFromEnd = previous?.recentOnly && previous.key === renderKey && previous.identity === logIdentity &&
        buffer.viewportY < buffer.baseY ? buffer.length - buffer.viewportY : 0
      writer.replace(preview || (
        shouldShowNoLogPlaceholder ? '\x1b[2m  < NO LOG >\x1b[0m\r\n' : ''
      ))
      if (rowsFromEnd > 0) writer.whenIdle(() => {
        if (activeView.current !== view) return
        // Removing the history notice can add screen rows. xterm synchronizes
        // its scrollable viewport on the next render after fitting the buffer.
        view.fit.fit()
        window.requestAnimationFrame(() => {
          if (activeView.current === view && view.frame?.key === renderKey && view.frame.logTextVersion === logTextVersion) {
            view.term.scrollToLine(view.term.buffer.active.length - rowsFromEnd)
          }
        })
      })
    }

    view.frame = { key: renderKey, file: selectedLog, identity: logIdentity, text: logContent,
      completeOffset: !logTailTruncated && logTextEnd === logContent.length ? logOffset : null,
      placeholder: shouldShowNoLogPlaceholder, recentOnly: logHistory !== 'ready', logTextVersion, logTextEnd }
  }, [renderKey, viewKey, loading, logError, selectedLog, logIdentity, logContent, logOffset, logTailTruncated,
    logTextVersion, logTextEnd, logLastAppend, logHistory, shouldShowNoLogPlaceholder, logMatch])

  useEffect(() => {
    const term = xtermRef.current
    const writer = terminalWriterRef.current
    if (!term || !writer || !logMatch || loading || logError) return
    return writer.whenIdle(() => {
      term.clearSelection()
      term.scrollToTop()
      const [, query] = splitTaskSearchSnippet(logMatch.snippet, logMatch.match_start, logMatch.match_end)
      runTerminalSearch(query, 'next', true)
    })
  }, [logMatch, logContent, loading, logError, logGeneration, runTerminalSearch])

  useEffect(() => {
    if (!selectedTaskName && terminalSearchOpen) {
      closeTerminalSearch(false)
    }
  }, [closeTerminalSearch, selectedTaskName, terminalSearchOpen])

  useEffect(() => {
    if (!terminalSearchOpen) {
      return
    }

    const rafId = window.requestAnimationFrame(() => {
      terminalSearchInputRef.current?.focus()
      terminalSearchInputRef.current?.select()
    })
    return () => window.cancelAnimationFrame(rafId)
  }, [terminalSearchOpen])

  useEffect(() => {
    if (terminalSearchOpen && terminalSearchQueryRef.current) {
      scheduleTerminalSearch(terminalSearchQueryRef.current)
    }
  }, [renderKey, scheduleTerminalSearch, terminalSearchOpen])

  useEffect(() => () => cancelPendingTerminalSearch(), [cancelPendingTerminalSearch])

  useEffect(() => {
    const handleTerminalPointerScope = (event: PointerEvent) => {
      terminalSearchShortcutScopeRef.current = isTerminalSearchShortcutTarget(event.target)
    }

    window.addEventListener('pointerdown', handleTerminalPointerScope, true)
    return () => window.removeEventListener('pointerdown', handleTerminalPointerScope, true)
  }, [isTerminalSearchShortcutTarget])

  useEffect(() => {
    const handleTerminalSearchShortcut = (event: KeyboardEvent) => {
      const key = event.key.toLowerCase()
      const isFind = (event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey && key === 'f'
      const activeElement = document.activeElement
      const activeIsPageRoot = activeElement === document.body || activeElement === document.documentElement
      const shortcutTargetsTerminal = (
        isTerminalSearchShortcutTarget(event.target)
        || isTerminalSearchShortcutTarget(activeElement)
        || (terminalSearchShortcutScopeRef.current && activeIsPageRoot)
      )

      if (isFind && selectedTaskNameRef.current && shortcutTargetsTerminal) {
        event.preventDefault()
        terminalSearchShortcutScopeRef.current = true
        setTerminalSearchOpen(true)
        window.requestAnimationFrame(() => {
          terminalSearchInputRef.current?.focus()
          terminalSearchInputRef.current?.select()
        })
        return
      }

      if (!terminalSearchOpen || key !== 'f3' || !shortcutTargetsTerminal) {
        return
      }

      event.preventDefault()
      runPendingTerminalSearchNow(event.shiftKey ? 'previous' : 'next')
    }

    window.addEventListener('keydown', handleTerminalSearchShortcut, true)
    return () => window.removeEventListener('keydown', handleTerminalSearchShortcut, true)
  }, [isTerminalSearchShortcutTarget, runPendingTerminalSearchNow, terminalSearchOpen])

  useEffect(() => {
    const current = detailTaskRef.current
    if (!current) return
    const refreshed = selectedTask?.name === current.name
      ? selectedTask : monitorTasks.find(task => task.name === current.name)
    // Filtering and pagination can hide the summary without deleting the task.
    if (!refreshed || refreshed === current) return
    const replaced = current.task_identity !== refreshed.task_identity
    const next = replaced ? refreshed : mergeMonitorTaskSummary(current, refreshed)
    // A save can queue newer full details before this summary effect runs.
    setDetailTask(latest => latest === current ? next : latest)
    if (taskDetailRefreshKey(current) !== taskDetailRefreshKey(refreshed)) {
      loadDetailTask(next)
    }
  }, [monitorTasks, selectedTask, detailTask?.name, loadDetailTask])

  selectedTaskNameRef.current = selectedTaskName
  selectedLogRef.current = selectedLog
  logOffsetRef.current = logOffset
  logIdentityRef.current = logIdentity
  liveLogNameRef.current = liveLogName
  workspaceKeyRef.current = workspaceKey

  useEffect(() => {
    const taskName = selectedTask?.name ?? null
    if (logMatch) {
      queuedLiveLogTaskRef.current = { taskName: null, runLogName: '' }
      return
    }
    const taskStatus = selectedTask?.status ?? null
    const manualHistory = manualHistoricalLogRef.current
    if (manualHistory.taskName && manualHistory.taskName !== taskName) {
      manualHistoricalLogRef.current = { taskName: null, logName: '' }
    }

    if (!taskName) {
      queuedLiveLogTaskRef.current = { taskName: null, runLogName: '' }
      return
    }

    const viewingQueueOrLiveLog = !selectedLog || selectedLog === QUEUE_LOG_NAME
    if (taskStatus === 'queued' && viewingQueueOrLiveLog) {
      queuedLiveLogTaskRef.current = { taskName, runLogName }
      return
    }

    if (taskStatus !== 'running' || !runLogName) {
      return
    }

    const queuedLiveTask = queuedLiveLogTaskRef.current
    if (queuedLiveTask.taskName !== taskName) {
      return
    }

    const currentManualHistory = manualHistoricalLogRef.current
    if (
      currentManualHistory.taskName === taskName
      && currentManualHistory.logName
      && currentManualHistory.logName !== QUEUE_LOG_NAME
      && currentManualHistory.logName !== runLogName
    ) {
      return
    }

    if (selectedLog && selectedLog !== QUEUE_LOG_NAME && selectedLog !== runLogName) {
      return
    }

    if (selectedLog === runLogName) {
      queuedLiveLogTaskRef.current = { taskName: null, runLogName: '' }
      return
    }

    const fallbackTimer = window.setTimeout(() => {
      if (
        selectedTaskNameRef.current !== taskName
        || selectedLogRef.current !== QUEUE_LOG_NAME
        || queuedLiveLogTaskRef.current.taskName !== taskName
      ) {
        return
      }
      queuedLiveLogTaskRef.current = { taskName: null, runLogName: '' }
      if (liveLogFlushTimerRef.current !== null) {
        window.clearTimeout(liveLogFlushTimerRef.current)
        liveLogFlushTimerRef.current = null
      }
      pendingLiveLogChunkRef.current = { key: '', chunks: [] }
      void selectLogFile(runLogName)
        .catch(err => notify({ tone: 'error', title: t("Could not load run log"), detail: errorMessage(err) }))
    }, 1500)
    return () => window.clearTimeout(fallbackTimer)
  }, [logMatch, notify, runLogName, selectLogFile, selectedLog, selectedTask?.name, selectedTask?.status])

  const flushLiveLogChunkBuffer = useCallback(() => {
    if (liveLogFlushTimerRef.current !== null) {
      window.clearTimeout(liveLogFlushTimerRef.current)
      liveLogFlushTimerRef.current = null
    }

    const buffer = pendingLiveLogChunkRef.current
    if (buffer.chunks.length === 0) {
      return
    }

    pendingLiveLogChunkRef.current = { key: '', chunks: [] }

    const activeTaskName = selectedTaskNameRef.current
    const activeLog = selectedLogRef.current || liveLogNameRef.current
    const activeKey = activeTaskName
      ? `${workspaceKeyRef.current}::${activeTaskName}::${activeLog}::${useMonitorStore.getState().logGeneration}`
      : ''
    if (buffer.key === activeKey) {
      let logAppended = false
      useMonitorStore.setState(state => {
        if (state.loading || state.logMatch) return state
        const chunks: string[] = []
        let nextOffset = state.logOffset
        let nextIdentity = state.logIdentity
        let nextRevision = state.logRevision

        for (const chunk of buffer.chunks) {
          const chunkOffset = typeof chunk.offset === 'number' && Number.isFinite(chunk.offset)
            ? Math.max(0, Math.trunc(chunk.offset))
            : null
          if (chunkOffset !== null && chunkOffset <= nextOffset) {
            nextOffset = Math.max(nextOffset, chunkOffset)
            continue
          }
          chunks.push(chunk.content)
          logAppended ||= chunk.activity === true
          if (chunk.logIdentity) {
            if (chunk.logIdentity !== nextIdentity) nextRevision = ''
            nextIdentity = chunk.logIdentity
          }
          if (chunk.logRevision) nextRevision = chunk.logRevision
          if (chunkOffset !== null) {
            nextOffset = Math.max(nextOffset, chunkOffset)
          }
        }

        return { ...appendMonitorLogContent(state, chunks), logOffset: nextOffset, logIdentity: nextIdentity, logRevision: nextRevision }
      })
      if (logAppended && activeLog !== QUEUE_LOG_NAME) markLogActivity(selectedTaskRef.current)
    }
  }, [markLogActivity])

  useEffect(() => {
    return () => {
      if (liveLogFlushTimerRef.current !== null) {
        window.clearTimeout(liveLogFlushTimerRef.current)
        liveLogFlushTimerRef.current = null
      }
      pendingLiveLogChunkRef.current = { key: '', chunks: [] }
    }
  }, [])

  useEffect(() => {
    const key = `${workspaceKey}::${selectedTaskName ?? ''}::${liveLogName}::${logGeneration}`
    if (livePollingKeyRef.current === key) {
      return
    }
    livePollingKeyRef.current = key
    livePollInFlightRef.current = false
    wsStreamActiveRef.current = false
  }, [liveLogName, selectedTaskName, workspaceKey, logGeneration])

  const handleChunk = useCallback((message: LogStreamMessage) => {
    const state = useMonitorStore.getState()
    if (state.loading || state.logMatch) return
    const activeTaskName = selectedTaskNameRef.current
    const activeWorkspaceKey = workspaceKeyRef.current
    if (!activeTaskName || message.task_name !== activeTaskName) {
      return
    }

    let activeLog = selectedLogRef.current
    const liveLog = liveLogNameRef.current
    const messageLog = message.log_file_name || liveLog
    const currentLog = activeLog || liveLog
    const queueToRunTransition = Boolean(
      messageLog
      && messageLog !== currentLog
      && currentLog === QUEUE_LOG_NAME
      && RUN_LOG_PATTERN.test(messageLog)
      && queuedLiveLogTaskRef.current.taskName === activeTaskName
    )

    if (queueToRunTransition) {
      if (liveLogFlushTimerRef.current !== null) {
        window.clearTimeout(liveLogFlushTimerRef.current)
        liveLogFlushTimerRef.current = null
      }
      pendingLiveLogChunkRef.current = { key: '', chunks: [] }
      queuedLiveLogTaskRef.current = { taskName: null, runLogName: '' }
      selectedLogRef.current = messageLog
      liveLogNameRef.current = messageLog
      logOffsetRef.current = 0
      logIdentityRef.current = ''
      activeLog = messageLog
      useTaskStore.setState(state => ({
        monitorTasks: state.monitorTasks.map(task => (
          task.name === activeTaskName && taskStatusLabel(task) === 'Queued'
            ? { ...task, status: 'running' }
            : task
        )),
      }))
      selectedTaskSnapshotWorkspaceKeyRef.current = activeWorkspaceKey
      setSelectedTaskSnapshot(current => (
        current?.name === activeTaskName && taskStatusLabel(current) === 'Queued'
          ? { ...current, status: 'running' }
          : current
      ))
      useMonitorStore.setState(state => ({
        selectedLog: messageLog,
        ...replaceMonitorLogContent(state, ''),
        logOffset: 0,
        logIdentity: '',
        logRevision: '',
        logTailTruncated: false,
        logTailByteLimited: false,
        logTailExpanded: false,
        logHistory: 'ready',
        availableLogs: state.availableLogs.includes(messageLog)
          ? state.availableLogs
          : [messageLog, ...state.availableLogs],
      }))
    }

    if (messageLog && activeLog && messageLog !== activeLog) {
      return
    }
    if (!activeLog && messageLog && liveLog && messageLog !== liveLog) {
      return
    }

    wsStreamActiveRef.current = true
    if (message.type === 'reset') {
      if (liveLogFlushTimerRef.current !== null) {
        window.clearTimeout(liveLogFlushTimerRef.current)
        liveLogFlushTimerRef.current = null
      }
      pendingLiveLogChunkRef.current = { key: '', chunks: [] }
      const nextOffset = typeof message.offset === 'number' && Number.isFinite(message.offset)
        ? Math.max(0, Math.trunc(message.offset))
        : 0
      const nextIdentity = String(message.log_identity || '')
      logOffsetRef.current = nextOffset
      logIdentityRef.current = nextIdentity
      useMonitorStore.setState(state => (
        state.workspaceKey === activeWorkspaceKey && state.selectedTaskName === activeTaskName
          ? {
              ...replaceMonitorLogContent(state, message.content || ''),
              logOffset: nextOffset,
              logIdentity: nextIdentity,
              logRevision: message.log_revision || '',
              logTailTruncated: Boolean(message.tail_truncated),
              logTailByteLimited: Boolean(message.tail_byte_limited),
              logHistory: 'ready',
            }
          : state
      ))
      if (message.activity && messageLog !== QUEUE_LOG_NAME) markLogActivity(selectedTaskRef.current)
      return
    }

    if (!message.content) return
    const key = `${activeWorkspaceKey}::${activeTaskName}::${activeLog || messageLog || liveLog}::${state.logGeneration}`
    const buffer = pendingLiveLogChunkRef.current
    const chunk: PendingLiveLogChunk = {
      content: message.content, offset: message.offset, logIdentity: message.log_identity,
      logRevision: message.log_revision, activity: message.activity,
    }
    if (buffer.key === key) {
      buffer.chunks.push(chunk)
    } else {
      pendingLiveLogChunkRef.current = { key, chunks: [chunk] }
    }
    if (liveLogFlushTimerRef.current === null) {
      liveLogFlushTimerRef.current = window.setTimeout(flushLiveLogChunkBuffer, LOG_STREAM_FLUSH_MS)
    }
  }, [flushLiveLogChunkBuffer, markLogActivity])

  const handleLogStreamDisconnect = useCallback(() => {
    flushLiveLogChunkBuffer()
    wsStreamActiveRef.current = false
  }, [flushLiveLogChunkBuffer])

  const handleLogStreamStatus = useCallback((status: LogStreamStatus) => {
    if (status === 'live') {
      // A resumed stream owns the cursor; an older HTTP response must not
      // append the same bytes or restore the identity of a replaced log.
      liveStreamVersionRef.current += 1
      livePollControllerRef.current?.abort()
      pollHistoryEndRef.current = null
    }
    wsStreamActiveRef.current = status === 'live'
    setStreamStatus(status)
  }, [])

  const { disconnect: disconnectLogStream } = useLogStream({
    taskName: selectedTaskName,
    onChunk: handleChunk,
    onDisconnect: handleLogStreamDisconnect,
    onStatusChange: handleLogStreamStatus,
    onError: setStreamError,
    enabled: !loading && isLive && canUseLogStream,
    logFileName: selectedLog || liveLogName || undefined,
    offset: logOffsetRef.current,
    logIdentity: logIdentityRef.current,
    logRevision,
    tailLines: monitorPreviewTailLines(monitorScrollback, logTailExpanded),
    generationKey: `${workspaceKey}:${logGeneration}:${logStreamRevision}`,
  })

  useEffect(() => setStreamError(''), [workspaceKey, selectedTaskName, selectedLog, logGeneration])

  useEffect(() => () => {
    livePollControllerRef.current?.abort()
    livePollControllerRef.current = null
    livePollInFlightRef.current = false
    pollHistoryEndRef.current = null
  }, [workspaceKey, selectedTaskName, selectedLog, logGeneration, isLive, pageVisible])

  useEffect(() => {
    if (!pageVisible) return
    const taskKey = `${workspaceKey}::${selectedTaskName ?? ''}`
    const wasFollowing = followedLiveTaskRef.current === taskKey
    followedLiveTaskRef.current = isLive ? taskKey : ''
    if (
      wasFollowing && !isLive && !loading && !logMatch && selectedTask
      && ['completed', 'failed', 'cancelled'].includes(selectedTask.status)
      && (!selectedLog || selectedLog === runLogName || selectedLog === QUEUE_LOG_NAME)
    ) {
      // A finished status can arrive before the stream drains, especially after
      // a background pause. Load one bounded final tail before stopping updates.
      flushLiveLogChunkBuffer()
      void selectTask(selectedTask.name).catch(err => {
        notify({ tone: 'error', title: t("Could not load final task log"), detail: errorMessage(err) })
      })
    }
  }, [pageVisible, workspaceKey, selectedTaskName, selectedTask, isLive, loading, logMatch,
    selectedLog, runLogName, flushLiveLogChunkBuffer, selectTask, notify])

  const pollLiveLog = useCallback(async () => {
    const activeTaskName = selectedTaskNameRef.current
    const liveLog = liveLogNameRef.current
    if (!activeTaskName || !liveLog || (canUseLogStream && wsStreamActiveRef.current) || livePollInFlightRef.current) {
      return
    }

    livePollInFlightRef.current = true
    const requestedWorkspaceKey = workspaceKeyRef.current
    const requestedLog = selectedLogRef.current || liveLog
    const monitorState = useMonitorStore.getState()
    if (monitorState.loading || monitorState.logMatch) {
      livePollInFlightRef.current = false
      return
    }
    const currentOffset = monitorState.logOffset
    const currentIdentity = monitorState.logIdentity
    const streamVersion = liveStreamVersionRef.current
    const controller = new AbortController()
    livePollControllerRef.current = controller
    const timeout = window.setTimeout(() => controller.abort(), LIVE_LOG_REQUEST_TIMEOUT_MS)
    try {
      const logs = await api.getTaskLogs(activeTaskName, {
        logFileName: requestedLog,
        offset: currentOffset,
        logIdentity: currentIdentity,
        logRevision: monitorState.logRevision,
        // For short lists, a fresh listing is cheaper than a separate directory probe.
        currentLogOptions: monitorState.availableLogs.length >= 32 ? monitorState.availableLogs : undefined,
        tailLines: monitorPreviewTailLines(monitorScrollback, monitorState.logTailExpanded),
        chunkSize: monitorChunkSize,
      }, controller.signal)
      if (
        controller.signal.aborted
        || liveStreamVersionRef.current !== streamVersion
        || selectedTaskNameRef.current !== activeTaskName
        || workspaceKeyRef.current !== requestedWorkspaceKey
        || useMonitorStore.getState().logGeneration !== monitorState.logGeneration
        || useMonitorStore.getState().logOffset !== currentOffset
        || useMonitorStore.getState().logIdentity !== currentIdentity
      ) {
        return
      }
      const stillViewingLog = selectedLogRef.current || liveLogNameRef.current
      if (logs.selected_log && stillViewingLog && logs.selected_log !== stillViewingLog) {
        return
      }

      const nextIdentity = String(logs.log_identity || '')
      const shouldReplaceContent = Boolean(logs.reset)
        || logs.offset < currentOffset
        || Boolean(currentIdentity && nextIdentity && currentIdentity !== nextIdentity)
      const sameFile = Boolean(currentIdentity && currentIdentity === nextIdentity)
      const historyEnd = pollHistoryEndRef.current
      if (requestedLog !== QUEUE_LOG_NAME && historyEnd !== null && logs.file_size !== undefined) {
        const observedReset = shouldReplaceContent && monitorState.logRevision && logs.log_revision
        const appended = !shouldReplaceContent && sameFile && logs.content && logs.offset > Math.max(currentOffset, historyEnd)
        if (observedReset || appended) markLogActivity(selectedTaskRef.current)
      }
      if (logs.file_size === undefined || pollHistoryEndRef.current === null || shouldReplaceContent || !sameFile) {
        // The first incremental read can contain backlog accumulated while disconnected.
        pollHistoryEndRef.current = logs.file_size ?? null
      }
      const cursorChanged = shouldReplaceContent
        || logs.offset !== currentOffset || nextIdentity !== currentIdentity
      const nextRevision = logs.log_revision || ''
      // An idle HTTP fallback must not rerender the terminal at each poll.
      if (!cursorChanged && !logs.content && nextRevision === monitorState.logRevision
        && logs.selected_log === monitorState.selectedLog && (logs.available_logs === monitorState.availableLogs
          || (logs.available_logs.length === monitorState.availableLogs.length
            && logs.available_logs.every((name, index) => name === monitorState.availableLogs[index])))) return
      if (cursorChanged) {
        // HTTP won while the socket was connecting. Retire that socket before
        // committing its new cursor, then reconnect from the committed bytes.
        disconnectLogStream()
      }
      logOffsetRef.current = logs.offset
      logIdentityRef.current = nextIdentity
      useMonitorStore.setState(state => (
        state.workspaceKey === requestedWorkspaceKey && state.selectedTaskName === activeTaskName
          ? {
              ...(shouldReplaceContent
                ? replaceMonitorLogContent(state, logs.content)
                : appendMonitorLogContent(state, logs.content)),
              logOffset: logs.offset,
              logIdentity: nextIdentity,
              logRevision: nextRevision,
              availableLogs: logs.available_logs,
              selectedLog: state.selectedLog || logs.selected_log,
              logTailTruncated: shouldReplaceContent ? Boolean(logs.tail_truncated) : state.logTailTruncated,
              logTailByteLimited: shouldReplaceContent ? Boolean(logs.tail_byte_limited) : state.logTailByteLimited,
              logHistory: shouldReplaceContent ? 'ready' : state.logHistory,
            }
          : state
      ))
      if (cursorChanged) setLogStreamRevision(revision => revision + 1)
    } catch {
      // Keep the monitor quiet; task polling still refreshes status.
    } finally {
      window.clearTimeout(timeout)
      if (livePollControllerRef.current === controller) {
        livePollControllerRef.current = null
        livePollInFlightRef.current = false
      }
    }
  }, [canUseLogStream, disconnectLogStream, markLogActivity, monitorChunkSize, monitorScrollback])

  // The WebSocket resumes immediately on return; keep HTTP on its fallback cadence.
  usePolling(pollLiveLog, 1500, !loading && isLive, false, false)

  const filteredTasks = monitorTasks
  const sidebarSearchActive = Boolean(sidebarQuery)
  const loadedSearchMatchCount = useMemo(
    () => monitorTasks.reduce(
      (count, task) => count + Math.max(task.search_matches?.length ?? 0, task.search_match_count ?? 0),
      0,
    ),
    [monitorTasks],
  )
  const completeSearchSummaryKey = loadedSearchMatchCount === 1
    ? monitorTotal === 1 ? '{{matches}} match in {{tasks}} task' : '{{matches}} match in {{tasks}} tasks'
    : monitorTotal === 1 ? '{{matches}} matches in {{tasks}} task' : '{{matches}} matches in {{tasks}} tasks'
  const searchResultSummary = monitorLoading
    ? t('Searching… {{count}} tasks found so far', { count: monitorTotal.toLocaleString() })
    : monitorTotal > monitorTasks.length
    ? t('{{matches}} matches on this page · {{tasks}} tasks', { matches: loadedSearchMatchCount.toLocaleString(), tasks: monitorTotal.toLocaleString() })
    : t(completeSearchSummaryKey, { matches: loadedSearchMatchCount.toLocaleString(), tasks: monitorTotal.toLocaleString() })
  const pinnedTasks = useMemo(
    () => filteredTasks.filter(task => task.pinned),
    [filteredTasks],
  )
  const otherTasks = useMemo(
    () => filteredTasks.filter(task => !task.pinned),
    [filteredTasks],
  )
  const allExportSelected = useMemo(
    () => filteredTasks.length > 0 && filteredTasks.every(task => exportIds.has(task.name)),
    [exportIds, filteredTasks],
  )
  const selectedTaskOutsideList = Boolean(
    !sidebarSearchActive
    && selectedTask
    && !filteredTasks.some(task => task.name === selectedTask.name),
  )

  const handleSidebarClick = useCallback((task: Task, match?: TaskSearchMatch) => {
    if (exportMode) {
      toggleExport(task.name)
      return
    }
    closeTerminalSearch(false)
    if (compactMonitorLayout && sidebarQuery) setCompactSearchFocused(true)
    pendingLiveLogChunkRef.current = { key: '', chunks: [] }
    void selectTask(task.name, match)
      .catch(err => notify({ tone: 'error', title: t("Could not load task logs"), detail: errorMessage(err) }))
    termContainerRef.current?.scrollIntoView({ block: 'nearest' })
    window.requestAnimationFrame(() => {
      if (xtermRef.current) xtermRef.current.focus()
      else termContainerRef.current?.focus({ preventScroll: true })
    })
  }, [exportMode, toggleExport, closeTerminalSearch, compactMonitorLayout, sidebarQuery, selectTask, notify])

  const handleTaskAction = useCallback(async (action: 'run' | 'cancel') => {
    if (!selectedTaskName || !selectedTask || taskActionPending) return
    if (action === 'cancel' && !canStopTask(selectedTask)) return

    const currentTaskName = selectedTaskName
    const requestedWorkspaceKey = workspaceKeyRef.current
    const actionRequestId = ++taskActionRequestRef.current
    setTaskActionPending(action)

    try {
      let task: Task | null = null
      if (action === 'run') {
        task = (await api.runTask(currentTaskName)).task
      } else {
        task = (await api.cancelTask(currentTaskName)).task
      }

      const stillSelected = workspaceKeyRef.current === requestedWorkspaceKey
        && selectedTaskNameRef.current === currentTaskName
      if (task && stillSelected) {
        updateMonitorTask(task)
        selectedTaskSnapshotWorkspaceKeyRef.current = requestedWorkspaceKey
        setSelectedTaskSnapshot(task)
      }

      if (stillSelected) {
        const refreshLog = selectTask(currentTaskName).catch(err => {
          notify({ tone: 'error', title: t("Task changed, but its log could not refresh"), detail: errorMessage(err) })
        })
        if (action !== 'cancel') await refreshLog
      }
      const refreshTasks = fetchMonitorTasks({ workspaceKey: requestedWorkspaceKey }).catch(() => {
        // The action response already updated the selected task; polling will retry the sidebar.
      })
      if (action !== 'cancel') await refreshTasks
      notify({
        tone: 'success',
        title: action === 'run' ? t("Task started") : t(taskStopFeedback(task)),
        detail: currentTaskName,
      })
    } catch (err) {
      notify({
        tone: 'error',
        title: action === 'run' ? t("Could not start task") : t("Could not cancel task"),
        detail: errorMessage(err),
      })
    } finally {
      if (taskActionRequestRef.current === actionRequestId) {
        setTaskActionPending(null)
      }
    }
  }, [selectedTaskName, selectedTask, taskActionPending, fetchMonitorTasks, selectTask, updateMonitorTask, notify])

  const openDetailTask = useCallback((task: Task) => {
    detailWorkspaceKeyRef.current = workspaceKeyRef.current
    setDetailTask(task)
    loadDetailTask(task)
  }, [loadDetailTask])

  const handleExport = async (names: string[], format: 'csv' | 'json', fields: api.TaskExportField[]) => {
    const requestedWorkspaceKey = workspaceKeyRef.current
    const blob = await api.exportTaskReport(names, format, fields)
    if (workspaceKeyRef.current !== requestedWorkspaceKey) return
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = `pyruns_export_${new Date().toISOString().slice(0, 19).replace(/:/g, '-')}.${format}`
    anchor.style.display = 'none'
    document.body.appendChild(anchor)
    anchor.click()
    window.setTimeout(() => {
      URL.revokeObjectURL(url)
      anchor.remove()
    }, 0)
    setExportMode(false)
    setExportOptionsOpen(false)
    clearExport()
    notify({
      tone: 'success',
      title: t('Tasks exported'),
      detail: t('{{count}} task(s) exported.', { count: names.length }),
    })
  }

  const handleSelectLogFile = useCallback((logName: string, expanded?: boolean) => {
    const taskName = selectedTaskNameRef.current
    const liveLog = liveLogNameRef.current
    const taskStatus = useTaskStore.getState().monitorTasks.find(task => task.name === taskName)?.status
      ?? selectedTaskSnapshot?.status
    const liveChoice = taskStatus === 'queued' ? QUEUE_LOG_NAME : liveLog
    const selectingHistory = Boolean(taskName && logName && logName !== liveChoice)
    manualHistoricalLogRef.current = selectingHistory
      ? { taskName, logName }
      : { taskName: null, logName: '' }
    if (selectingHistory) {
      queuedLiveLogTaskRef.current = { taskName: null, runLogName: '' }
    }
    void selectLogFile(logName, expanded)
      .catch(err => notify({ tone: 'error', title: t("Could not load log file"), detail: errorMessage(err) }))
  }, [notify, selectLogFile, selectedTaskSnapshot?.status])

  const handleTaskPageChange = useCallback((offset: number) => {
    void fetchMonitorTasks({ query: sidebarQuery, offset, refresh: false, workspaceKey })
      .catch(err => notify({
        tone: 'error',
        title: t("Could not load task page"),
        detail: errorMessage(err),
      }))
  }, [fetchMonitorTasks, notify, sidebarQuery, workspaceKey])

  return (
    <div ref={monitorShellRef} className={monitorShellClassName}>
      <aside
        aria-label={t("Task monitor sidebar")}
        className={clsx(
          'flex-none flex-col overflow-hidden bg-surface-raised',
          compactMonitorLayout && compactSearchFocused && selectedTaskName ? 'hidden' : 'flex',
          compactMonitorLayout ? 'w-full max-w-full border-b border-border-subtle' : 'border-r border-border-subtle',
        )}
        style={compactMonitorLayout
          ? { height: sidebarSearchActive ? '100%' : COMPACT_MONITOR_SIDEBAR_HEIGHT }
          : { width: `max(${monitorSidebarWidthPct}%, ${MIN_MONITOR_SIDEBAR_WIDTH_PX}px)` }}
      >
        <div data-tour="monitor-controls" className="flex-none border-b border-border-subtle px-3 py-2.5">
          <div className="mb-2 flex min-h-7 items-center justify-between gap-2">
            <div className="flex min-w-0 items-center gap-2">
              <h1 className="text-sm font-semibold tracking-tight text-txt-primary">{t("Monitor")}</h1>
              <TaskSourceFilter />
              <span className="rounded-md bg-surface-overlay px-1.5 py-0.5 text-[11px] font-medium tabular-nums text-txt-secondary" title={t('{{count}} tasks', { count: monitorTotal.toLocaleString() })}>
                {monitorTotal.toLocaleString()}
              </span>
            </div>
            <div className="flex flex-none items-center gap-1">
              <span
                role="status"
                aria-live="polite"
                aria-label={taskEventStatus === 'live'
                  ? t('Task list updates live')
                  : taskEventStatus === 'reconnecting'
                    ? t('Live task updates disconnected; fallback refresh is active')
                    : t('Connecting live task updates')}
                title={taskEventStatus === 'live'
                  ? t('Task changes appear automatically')
                  : t('Using fallback refresh while the live connection recovers')}
                className={clsx(
                  'inline-flex items-center gap-1.5 text-2xs',
                  taskEventStatus === 'live' ? 'text-txt-tertiary' : 'text-amber-700 dark:text-amber-300',
                )}
              >
                {taskEventStatus === 'live'
                  ? <span aria-hidden="true" className="h-1.5 w-1.5 rounded-full bg-emerald-500" />
                  : <LoaderCircle aria-hidden="true" className="h-3 w-3 motion-safe:animate-spin" />}
                {taskEventStatus === 'live'
                  ? t("Live")
                  : taskEventStatus === 'reconnecting'
                    ? t('Retrying')
                    : t("Connecting")}
              </span>
              <button
                type="button"
                aria-label={monitorLoading && sidebarSearchActive
                  ? t("Cancel search")
                  : sidebarSearchActive
                    ? t("Refresh search results")
                    : t("Refresh tasks")}
                title={monitorLoading && sidebarSearchActive
                  ? t("Cancel search")
                  : sidebarSearchActive
                    ? t("Refresh search results")
                    : t("Refresh tasks")}
                disabled={monitorLoading && !sidebarSearchActive}
                onClick={() => monitorLoading && sidebarSearchActive
                  ? useTaskStore.getState().cancelMonitorSearch()
                  : void refreshMonitorTasks(true).catch(() => {})}
                className="touch-target inline-flex h-11 w-11 items-center justify-center rounded-md text-txt-secondary transition-colors hover:bg-surface-overlay hover:text-txt-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/30 disabled:cursor-wait disabled:opacity-50 sm:h-8 sm:w-8"
              >
                {monitorLoading
                  ? sidebarSearchActive
                    ? <Square aria-hidden="true" className="h-3.5 w-3.5" />
                    : <LoaderCircle aria-hidden="true" className="h-3.5 w-3.5 motion-safe:animate-spin" />
                  : <RefreshCw aria-hidden="true" className="h-4 w-4" />}
              </button>
            </div>
          </div>
          <TaskSearchInput
            compact
            workspaceKind={workspace?.workspace_kind}
            value={sidebarQuery}
            onChange={setSidebarQuery}
            searchField={monitorSearchField}
            onSearchFieldChange={setMonitorSearchField}
            searchOptions={monitorSearchOptions}
            onSearchOptionsChange={setMonitorSearchOptions}
            searching={monitorLoading}
            limitHit={monitorSearchLimitHit}
            onRefresh={() => void refreshMonitorTasks(true).catch(() => {})}
            onCancel={() => useTaskStore.getState().cancelMonitorSearch()}
            onFocusSearch={() => setCompactSearchFocused(false)}
            ariaLabel={t("Search monitor tasks")}
            inputRef={sidebarSearchInputRef}
          />
          {monitorError && (
            <div className="mt-2 flex items-start gap-1.5 rounded-md border border-rose-500/20 bg-rose-500/8 px-2 py-1.5 text-2xs text-rose-700 dark:text-rose-300" role="alert">
              <WifiOff className="mt-0.5 h-3 w-3 flex-none" />
              <span className="min-w-0 flex-1">{sidebarSearchActive ? monitorError : t("Task updates are delayed. Retrying automatically.")}</span>
            </div>
          )}
        </div>

        <div ref={sidebarListRef} className="min-h-0 flex-1 overflow-y-auto px-1.5 py-1.5">
          {sidebarSearchActive ? (
            <CompactSection
              title={t("Search Results")}
              subtitle={searchResultSummary}
              icon={<Search className="h-3.5 w-3.5 text-accent" />}
              bodyClassName="border-y border-border-subtle"
            >
              {monitorTasks.length === 0 ? (
                <div className="px-2 py-5 text-center text-2xs text-txt-tertiary" role="status">
                  {monitorLoading ? t("Searching tasks...") : t("No matching tasks")}
                </div>
              ) : monitorTasks.map(task => (
                <SearchResultGroup
                  key={task.name}
                  task={task}
                  logActivity={activeLogRows.has(task.name)}
                  active={!exportMode && task.name === selectedTaskName}
                  exportMode={exportMode}
                  exportSelected={exportIds.has(task.name)}
                  onSelect={handleSidebarClick}
                />
              ))}
            </CompactSection>
          ) : (
            <>
              {selectedTaskOutsideList && selectedTask && (
                <CompactSection
                  title={t("Current Task")}
                  icon={<Rows3 className="h-3.5 w-3.5 text-accent" />}
                  className="mb-3 rounded-md border border-accent/20 bg-accent/5 p-2"
                  bodyClassName="space-y-1 pt-0"
                >
                  <SidebarItem
                    task={selectedTask}
                    logActivity={hasLogActivity(selectedTask)}
                    active={!exportMode}
                    exportMode={exportMode}
                    exportSelected={exportIds.has(selectedTask.name)}
                    onSelect={handleSidebarClick}
                  />
                </CompactSection>
              )}
              {pinnedTasks.length > 0 && (
                <CompactSection
                  title={t("Pinned Tasks")}
                  count={pinnedTasks.length}
                  icon={<Pin className="h-3.5 w-3.5 text-accent-ink" />}
                  className="mb-3"
                  bodyClassName="space-y-0.5 pt-1"
                >
                  {pinnedTasks.map(task => (
                    <SidebarItem
                      key={task.name}
                      pageItem
                      task={task}
                      logActivity={activeLogRows.has(task.name)}
                      active={!exportMode && task.name === selectedTaskName}
                      exportMode={exportMode}
                      exportSelected={exportIds.has(task.name)}
                      onSelect={handleSidebarClick}
                    />
                  ))}
                </CompactSection>
              )}

              <CompactSection
                title={t("Tasks")}
                count={pinnedTasks.length ? otherTasks.length : undefined}
                icon={<Rows3 className="h-3.5 w-3.5 text-txt-tertiary" />}
                bodyClassName="space-y-0.5 pt-1"
              >
                {otherTasks.length === 0 && pinnedTasks.length === 0 ? (
                  <div className="px-2 py-5 text-center text-2xs text-txt-tertiary">
                    {monitorLoading ? t("Loading tasks...") : t(selectedSources?.length === 0 ? "No task sources selected" : "No tasks")}
                  </div>
                ) : otherTasks.map(task => (
                  <SidebarItem
                    key={task.name}
                    pageItem
                    task={task}
                    logActivity={activeLogRows.has(task.name)}
                    active={!exportMode && task.name === selectedTaskName}
                    exportMode={exportMode}
                    exportSelected={exportIds.has(task.name)}
                    onSelect={handleSidebarClick}
                  />
                ))}
              </CompactSection>
            </>
          )}

        </div>

        <div className="flex-none border-t border-border-subtle px-2 py-1">
          {monitorTotal > MONITOR_TASK_PAGE_SIZE && (
            <div className="mb-1 flex min-w-0 flex-nowrap items-center gap-1" aria-label={t("Monitor task pagination")}>
              <div className="min-w-0 flex-1 truncate whitespace-nowrap text-2xs tabular-nums text-txt-tertiary">
                {t('Tasks {{start}}–{{end}}', { start: monitorOffset + 1, end: monitorOffset + monitorTasks.length })}
              </div>
              <Pagination total={monitorTotal} offset={monitorOffset} limit={MONITOR_TASK_PAGE_SIZE}
                onOffsetChange={handleTaskPageChange} disabled={monitorLoading} compact />
            </div>
          )}
          {!exportMode ? (
            <ActionButton
              icon={<FileDown className="h-3.5 w-3.5" />}
              variant="secondary"
              className="w-full border-border-subtle"
              onClick={() => setExportOptionsOpen(true)}
              disabled={!selectedTask && filteredTasks.length === 0}
            >
              {t("Export")}
            </ActionButton>
          ) : (
            <div className="space-y-2">
              <div className="flex items-center justify-between px-0.5 text-2xs">
                <button
                  type="button"
                  onClick={() => setExportSelected(filteredTasks.map(task => task.name), !allExportSelected)}
                  disabled={monitorLoading}
                  className="touch-target inline-flex items-center gap-1.5 text-accent-ink transition-colors hover:underline"
                >
                  <SelectionIndicator selected={allExportSelected} />
                  {allExportSelected ? t("Deselect page") : t("Select page")}
                </button>
                <span className="text-txt-tertiary">{t('{{count}} selected', { count: exportIds.size })}</span>
              </div>

              <div className="flex items-center gap-2">
                <ActionButton
                  icon={<Download className="h-3.5 w-3.5" />}
                  variant="primary"
                  className="flex-1"
                  onClick={() => setExportOptionsOpen(true)}
                  disabled={exportIds.size === 0}
                >
                  {t("Export")}
                </ActionButton>
                <ActionButton
                  variant="ghost"
                  onClick={() => {
                    setExportMode(false)
                    clearExport()
                  }}
                >
                  {t("Cancel")}
                </ActionButton>
              </div>
            </div>
          )}
        </div>
      </aside>
      {!compactMonitorLayout && (
        <button
          type="button"
          role="separator"
          aria-label={t("Resize monitor sidebar")}
          aria-orientation="vertical"
          aria-valuemin={MIN_MONITOR_SIDEBAR_WIDTH}
          aria-valuemax={MAX_MONITOR_SIDEBAR_WIDTH}
          aria-valuenow={Math.round(monitorSidebarWidthPct)}
          onPointerDown={startMonitorSidebarResize}
          onKeyDown={resizeMonitorSidebarByKeyboard}
          className={clsx(
            'h-full w-1 flex-none cursor-col-resize touch-none transition-colors focus:outline-none focus:ring-2 focus:ring-accent/35',
            resizingMonitorSidebar ? 'bg-accent/45' : 'bg-transparent hover:bg-accent/25',
          )}
        />
      )}

      <div className="monitor-terminal-shell flex min-h-0 min-w-0 max-w-full flex-1 flex-col border-l border-border-subtle">
        <div className="monitor-header flex shrink-0 items-center gap-2 border-b border-border-subtle bg-surface-raised px-3 py-1">
          {selectedTask ? (
            <div className="monitor-header-content flex min-w-0 flex-1 items-center justify-between gap-3">
              <div className="monitor-task-context flex min-w-0 flex-1 items-center gap-2">
                {compactMonitorLayout && compactSearchFocused && selectedTaskName && (
                  <ActionButton
                    aria-label={t("Search results")}
                    title={t("Back to search results")}
                    className="flex-none px-2 [&>span]:sr-only"
                    variant="secondary"
                    icon={<Search className="h-3.5 w-3.5" />}
                    onClick={() => {
                      setCompactSearchFocused(false)
                      window.requestAnimationFrame(() => sidebarSearchInputRef.current?.focus())
                    }}
                  >
                    {t("Search results")}
                  </ActionButton>
                )}
                <StatusBadge task={selectedTask} logActivity={isLive && hasLogActivity(selectedTask)} />
                <div className="monitor-task-title min-w-0 flex-1">
                  <div className="truncate text-xs font-semibold text-txt-primary" title={selectedTask.display_name ?? selectedTask.name}>
                    {selectedTask.display_name ?? selectedTask.name}
                  </div>
                  <div className="monitor-log-name truncate font-mono text-[11px] text-txt-tertiary" title={selectedLog || liveLogName || t("latest log")}>
                    {selectedLog || liveLogName || t("latest log")}
                  </div>
                  <TaskExecutionInfo task={selectedTask} singleLine className="monitor-execution-info border-s border-border-subtle ps-2" />
                </div>

                {isLive && (
                  <span
                    role="status"
                    aria-live="polite"
                    title={streamStatus === 'reconnecting' ? t("Live stream disconnected; incremental polling remains active while reconnecting.") : t('Log connection status; task execution is reported separately.')}
                    className={clsx(
                      'inline-flex flex-none items-center gap-1 rounded-md px-2 py-1 text-2xs font-medium',
                      streamStatus === 'live'
                        ? 'bg-emerald-500/10 text-emerald-700 dark:text-emerald-300'
                        : 'bg-amber-500/10 text-amber-700 dark:text-amber-300',
                    )}
                  >
                    {streamStatus === 'live'
                      ? <Wifi className="h-3 w-3" />
                      : <RefreshCw className="h-3 w-3 motion-safe:animate-spin" />}
                    {streamStatus === 'live'
                      ? t("Live")
                      : streamStatus === 'reconnecting'
                        ? t("Reconnecting")
                        : t("Connecting")}
                  </span>
                )}
              </div>

              <div
                className={clsx(
                  'monitor-action-toolbar flex min-w-0 max-w-full flex-none items-center justify-end gap-1',
                  compactMonitorLayout ? 'max-w-full' : 'ml-auto',
                )}
                role="toolbar"
                aria-label={t("Log actions")}
              >
                {availableLogs.length > 1 && (
                  <div className="relative min-w-0">
                    <select
                      value={selectedLog}
                      onChange={event => handleSelectLogFile(event.target.value)}
                      title={t("Select log file")}
                      aria-label={t("Select task log file")}
                      disabled={loading}
                      className="touch-input h-8 max-w-28 appearance-none truncate rounded-md border border-border-subtle bg-surface-raised px-2 pr-6 text-xs text-txt-primary transition-colors hover:bg-surface-overlay"
                    >
                      {availableLogs.map(log => (
                        <option key={log} value={log}>{log}</option>
                      ))}
                    </select>
                    <ChevronDown className="pointer-events-none absolute right-1.5 top-1/2 h-3 w-3 -translate-y-1/2 text-txt-tertiary" />
                  </div>
                )}

                <ActionButton icon={<ChartLine className="h-4 w-4" />}
                  variant={chartsOpen ? 'accentTint' : 'ghost'}
                  aria-expanded={chartsOpen} aria-controls={chartsOpen ? 'monitor-charts' : undefined}
                  title={t('Metric charts')} aria-label={t('Charts')}
                  className="!rounded-none max-[900px]:px-2 max-[900px]:[&>span]:sr-only"
                  onClick={() => setOpenChartKey(chartsOpen ? null : chartKey)}>
                  {t('Charts')}
                </ActionButton>
                <ActionButton
                  icon={<PanelRightOpen className="h-3.5 w-3.5" />}
                  variant="ghost"
                  aria-label={t("View Details")}
                  title={t("View task details")}
                  className="monitor-detail-action max-[1100px]:px-2 max-[1100px]:[&>span]:sr-only"
                  onClick={() => openDetailTask(selectedTask)}
                >
                  {t("View Details")}
                </ActionButton>

                <CopyButton
                  value={logContent}
                  label={t("Copy current log")}
                  size="md"
                  className="bg-transparent"
                />

                {selectedTask.task_storage !== 'remote' && (selectedTask.status === 'pending'
                  || selectedTask.status === 'failed'
                  || selectedTask.status === 'completed'
                  || selectedTask.status === 'cancelled') && (
                  <ActionButton
                    icon={taskActionPending === 'run'
                      ? <LoaderCircle className="h-3.5 w-3.5 motion-safe:animate-spin" />
                      : <Play className="h-3.5 w-3.5" />}
                    variant="success"
                    onClick={() => void handleTaskAction('run')}
                    disabled={taskActionPending !== null}
                  >
                    {taskActionPending === 'run' ? t("Starting") : t("Run")}
                  </ActionButton>
                )}

                {canStopTask(selectedTask) && (
                  <ActionButton
                    icon={taskActionPending === 'cancel'
                      ? <LoaderCircle className="h-3.5 w-3.5 motion-safe:animate-spin" />
                      : <Square className="h-3.5 w-3.5" />}
                    variant="danger"
                    onClick={() => setStopConfirmTask(selectedTask.name)}
                    disabled={taskActionPending !== null}
                  >
                    {t('Stop')}
                  </ActionButton>
                )}
              </div>
            </div>
          ) : (
            <>
              {compactMonitorLayout && compactSearchFocused && selectedTaskName && (
                <ActionButton variant="secondary" icon={<Search className="h-3.5 w-3.5" />} onClick={() => {
                  setCompactSearchFocused(false)
                  window.requestAnimationFrame(() => sidebarSearchInputRef.current?.focus())
                }}>{t("Search results")}</ActionButton>
              )}
              <span className="text-xs text-txt-tertiary">{t("Select a task to view logs")}</span>
            </>
          )}
        </div>

        {logMatch && (
          <div aria-label={t("Selected log match")} className="border-b border-border bg-surface-raised px-3 py-2">
            <div className="flex min-w-0 items-center justify-between gap-2">
              <p className="min-w-0 flex-1 text-xs text-txt-secondary">{logMatch.log_file}:{logMatch.line}{t(' · Search match · Up to 32 KB')}</p>
              <ActionButton
                variant="secondary"
                icon={<X className="h-3.5 w-3.5" />}
                aria-label={t("Back to latest log")}
                title={t("Close this search match and return to the latest log")}
                className="flex-none max-[900px]:px-2 max-[900px]:[&>span]:sr-only"
                onClick={() => selectedTask && handleSidebarClick(selectedTask)}
              >
                {t("Back to latest log")}
              </ActionButton>
            </div>
            <SearchMatchContext match={logMatch} />
          </div>
        )}
        {isLive && streamError && (
          <div role="status" className="border-b border-amber-500/20 bg-amber-500/10 px-3 py-2 text-xs text-amber-800 dark:text-amber-200">
            {streamError}
          </div>
        )}
        {logError && (
          <div role="alert" className="border-b border-border bg-surface-raised px-3 py-2 text-xs text-rose-600 dark:text-rose-300">
            {logError}
            <button type="button" className="touch-target ml-2 text-accent underline" onClick={() => {
              if (!logMatch && selectedLog) handleSelectLogFile(selectedLog, logTailExpanded)
              else if (selectedTask) handleSidebarClick(selectedTask, logMatch ?? undefined)
            }}>{t("Retry")}</button>
          </div>
        )}

        {selectedTask?.status === 'queued' && selectedTask.gpu_wait && (
          <GPUWaitPanel wait={selectedTask.gpu_wait} live={selectedTask.task_storage !== 'remote'} />
        )}

        {logTailTruncated && (
          <div
            role="status"
            className="flex flex-wrap items-center gap-x-3 gap-y-1 border-b border-border bg-surface-raised px-3 py-1.5 text-xs text-txt-secondary"
          >
            <span>
              {logHistory === 'loading' ? t('Loading earlier output…') :
                logTailByteLimited ? t('Showing the end of a large log.') : t('Showing up to {{lines}} recent log lines.', {
                lines: monitorPreviewTailLines(monitorScrollback, logTailExpanded).toLocaleString(),
              })}
            </span>
            {selectedLog && (logHistory === 'partial' ||
              (logHistory === 'ready' && !logTailByteLimited && !logTailExpanded && monitorScrollback > MONITOR_INITIAL_TAIL_LINES)) && (
              <button type="button" className="touch-target shrink-0 font-medium text-accent hover:underline"
                onClick={() => {
                  handleSelectLogFile(selectedLog, true)
                  xtermRef.current?.focus()
                }}>
                {t("Load more history")}
              </button>
            )}
          </div>
        )}

        <div className="monitor-split flex min-h-0 flex-1 flex-col">
          {chartsOpen && selectedTask && (
            <Suspense fallback={null}>
              <TrackPanel key={chartKey} onClose={closeCharts} onResize={onChartResize}
                workspace={workspaceKey} task={selectedTask.name} run={chartRun} visible={pageVisible}
                live={chartRun === selectedTask.run_index && ['running', 'unavailable'].includes(selectedTask.status)} />
            </Suspense>
          )}
          <div id="monitor-log-output" className="monitor-log-output relative min-h-0 flex-1 overflow-hidden" aria-busy={loading}>
            {selectedTaskName ? (
              <>
                <div
                  ref={termContainerRef}
                  className="monitor-terminal-shell h-full w-full"
                  role="region"
                  tabIndex={-1}
                  aria-label={t('Read-only logs for {{name}}', { name: selectedTask?.display_name ?? selectedTaskName })}
                />
                {loading && (
                  <div className={clsx('pointer-events-none absolute z-10 flex text-xs text-[#cbd5e1]', showingPreviousView
                    ? 'right-2 top-2' : 'monitor-loading-overlay inset-0 items-center justify-center')} role="status">
                    <span className="inline-flex items-center gap-2 rounded-md border border-[#303136] bg-[#18181b] px-3 py-2">
                      <LoaderCircle className="h-4 w-4 motion-safe:animate-spin" />
                      {showingPreviousView ? t("Checking for new output…") : t("Loading log…")}
                    </span>
                  </div>
                )}
                {terminalSearchOpen && (
                  <form
                    role="search"
                    className="absolute right-3 top-3 z-20 flex w-[calc(100%-1.5rem)] max-w-[26rem] items-center gap-1 rounded-md border border-[#454545] bg-[#252526] px-1.5 py-1 text-[#cccccc] shadow-[0_2px_10px_rgba(0,0,0,0.45)]"
                    onSubmit={event => {
                      event.preventDefault()
                      runPendingTerminalSearchNow('next')
                    }}
                  >
                    <Search className="h-3.5 w-3.5 flex-none text-[#8b949e]" />
                    <input
                      ref={terminalSearchInputRef}
                      defaultValue=""
                      onChange={event => scheduleTerminalSearch(event.target.value)}
                      onKeyDown={event => {
                        if (event.key === 'Enter') {
                          event.preventDefault()
                          runPendingTerminalSearchNow(event.shiftKey ? 'previous' : 'next')
                        }
                        if (event.key === 'Escape') {
                          event.preventDefault()
                          closeTerminalSearch()
                        }
                      }}
                      placeholder={t("Search logs")}
                      aria-label={t("Search terminal logs")}
                      className="touch-input min-w-0 flex-1 bg-transparent px-1 py-0.5 text-xs text-[#cccccc] caret-[#cccccc] outline-none selection:bg-[#264f78] selection:text-white placeholder:text-[#6f7787]"
                    />
                    <span
                      role="status"
                      aria-live="polite"
                      aria-atomic="true"
                      className={clsx(
                        'min-w-[3.25rem] text-right text-2xs',
                        terminalSearchStatus === 'No match' ? 'text-[#f48771]' : 'text-[#a0a6b1]',
                      )}
                    >
                      {t(terminalSearchStatus)}
                    </span>
                    <button
                      type="button"
                      onClick={() => runPendingTerminalSearchNow('previous')}
                      className="touch-target rounded-md p-1 text-[#a0a6b1] transition-colors hover:bg-[#2a2d2e] hover:text-[#f0f0f0] focus:outline-none focus:ring-2 focus:ring-[#007acc]/40"
                      title={t("Previous match")}
                      aria-label={t("Previous match")}
                    >
                      <ChevronUp className="h-3.5 w-3.5" />
                    </button>
                    <button
                      type="button"
                      onClick={() => runPendingTerminalSearchNow('next')}
                      className="touch-target rounded-md p-1 text-[#a0a6b1] transition-colors hover:bg-[#2a2d2e] hover:text-[#f0f0f0] focus:outline-none focus:ring-2 focus:ring-[#007acc]/40"
                      title={t("Next match")}
                      aria-label={t("Next match")}
                    >
                      <ChevronDown className="h-3.5 w-3.5" />
                    </button>
                    <button
                      type="button"
                      onClick={() => closeTerminalSearch()}
                      className="touch-target rounded-md p-1 text-[#a0a6b1] transition-colors hover:bg-[#2a2d2e] hover:text-[#f0f0f0] focus:outline-none focus:ring-2 focus:ring-[#007acc]/40"
                      title={t("Close search")}
                      aria-label={t("Close terminal search")}
                    >
                      <X className="h-3.5 w-3.5" />
                    </button>
                  </form>
                )}
              </>
            ) : (
              <div className="flex h-full min-w-0 items-center justify-center px-4">
                <EmptyState title={t("No task selected")} description={t("Select a task from the sidebar to inspect logs")} />
              </div>
            )}
          </div>
        </div>
      </div>

      {detailTask && detailWorkspaceKeyRef.current === workspaceKey && (
        <TaskDetailPanel
          task={detailTask}
          onClose={() => {
            detailRequestSeqRef.current += 1
            detailTaskControllerRef.current?.abort()
            detailTaskControllerRef.current = null
            detailWorkspaceKeyRef.current = ''
            setDetailTask(null)
          }}
          onTaskUpdated={updatedTask => {
            detailRequestSeqRef.current += 1
            detailTaskControllerRef.current?.abort()
            setDetailTask(current => current?.name === updatedTask.name ? updatedTask : current)
            updateMonitorTask(updatedTask)
            if (updatedTask.name === selectedTaskNameRef.current) {
              selectedTaskSnapshotWorkspaceKeyRef.current = workspaceKey
              setSelectedTaskSnapshot(updatedTask)
            }
          }}
          onRefresh={() => {
            void fetchMonitorTasks()
          }}
        />
      )}
      {exportOptionsOpen && (
        <TaskExportDialog
          current={selectedTask?.name || ''}
          page={filteredTasks.map(task => task.name)}
          selected={[...exportIds]}
          onClose={() => setExportOptionsOpen(false)}
          onChoose={() => {
            setExportOptionsOpen(false)
            setExportMode(true)
          }}
          onDownload={handleExport}
        />
      )}
      <ConfirmDialog
        open={Boolean(stopConfirmTask)}
        title={t("Stop active task?")}
        description={selectedTask?.name === stopConfirmTask ? describeTaskStop(selectedTask) : ''}
        confirmLabel={t("Stop Task")}
        confirmVariant="danger"
        onConfirm={async () => {
          if (!stopConfirmTask || selectedTaskName !== stopConfirmTask) {
            setStopConfirmTask('')
            return
          }
          try {
            await handleTaskAction('cancel')
          } finally {
            setStopConfirmTask('')
          }
        }}
        onCancel={() => setStopConfirmTask('')}
      />
    </div>
  )
}

function GPUWaitPanel({ wait, live }: { wait: GPUWaitStatus; live: boolean }) {
  useTranslation()
  const now = useLiveTime(live)
  const {
    requestedGpuCount: requested,
    eligibleGpuCount: eligible,
    waitedSeconds,
    remainingSeconds,
  } = summarizeGpuWait(wait, live ? now : undefined)
  const devices = Array.isArray(wait?.devices) ? wait.devices : []

  return (
    <section
      aria-labelledby="gpu-wait-heading"
      className="gpu-wait-panel min-h-0 overflow-y-auto overscroll-contain px-3 pb-2 pt-3 focus-visible:outline-offset-[-2px] sm:px-4"
      tabIndex={0}
    >
      <div className="flex flex-wrap items-start justify-between gap-x-6 gap-y-3">
        <div className="flex min-w-0 flex-1 basis-72 items-start gap-2.5">
          <span className="gpu-wait-accent flex size-8 shrink-0 items-center justify-center" aria-hidden="true">
            <Cpu className="size-4" />
          </span>
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
              <h2 id="gpu-wait-heading" className="text-sm font-semibold text-txt-primary">
                {t(live ? 'Waiting for GPU capacity' : 'Last reported GPU wait')}
              </h2>
              <span className="gpu-wait-accent px-1.5 py-0.5 text-xs font-medium tabular-nums">
                {eligible === null ? t("Checking eligibility") : t('{{eligible}}/{{requested}} eligible', { eligible, requested })}
              </span>
            </div>
            <p className="mt-1 text-xs leading-relaxed text-txt-secondary [overflow-wrap:anywhere]">
              {wait?.reason || t("The scheduler is checking memory, utilization, reservations, and the stability window.")}
            </p>
          </div>
        </div>

        <dl className="flex flex-wrap gap-x-5 gap-y-2 text-xs sm:gap-x-6">
          <div>
            <dt className="text-txt-secondary">{t("Waited")}</dt>
            <dd className="mt-0.5 font-medium tabular-nums text-txt-primary">{formatElapsedDuration(waitedSeconds)}</dd>
          </div>
          <div>
            <dt className="text-txt-secondary">{t("Time left")}</dt>
            <dd className="mt-0.5 font-medium tabular-nums text-txt-primary">
              {remainingSeconds === null ? t("No limit") : formatElapsedDuration(Math.ceil(remainingSeconds))}
            </dd>
          </div>
          <div>
            <dt className="text-txt-secondary">{t("Visible GPUs")}</dt>
            <dd className="mt-0.5 font-medium tabular-nums text-txt-primary">
              {wait?.total_gpu_count ?? (devices.length || '—')}
            </dd>
          </div>
        </dl>
      </div>

      {devices.length > 0 && (
        <details className="gpu-wait-details group mt-2 border-t">
          <summary className="flex min-h-11 cursor-pointer list-none items-center gap-1.5 text-xs font-medium text-txt-secondary hover:text-txt-primary focus-visible:outline-offset-0 sm:min-h-8">
            <ChevronDown className="size-3.5 shrink-0 -rotate-90 transition-transform group-open:rotate-0" aria-hidden="true" />
            <span>{t("Why each GPU is waiting")}</span>
          </summary>
          <ul
            className="gpu-wait-device-list grid grid-cols-[repeat(auto-fit,minmax(min(100%,16rem),1fr))] gap-x-6 border-t py-1"
            aria-label={t("GPU eligibility details")}
          >
            {devices.map(device => (
              <li key={device.uuid || device.index} className="flex min-w-0 items-start gap-2 py-1.5 text-xs">
                <span
                  aria-hidden="true"
                  className={clsx('mt-1.5 size-1.5 shrink-0 rounded-full', device.eligible ? 'bg-emerald-500' : 'bg-amber-500')}
                />
                <div className="min-w-0 [overflow-wrap:anywhere]">
                  <p className="font-medium text-txt-primary">
                    {t("GPU")} {device.index}{device.name ? ` · ${device.name}` : ''}
                  </p>
                  <p className="text-txt-secondary">
                    {device.eligible ? t("Passes current thresholds") : device.reason || t("Waiting for current thresholds")}
                  </p>
                  <p className="text-txt-tertiary">{formatGPUDeviceMetrics(device)}</p>
                </div>
              </li>
            ))}
          </ul>
        </details>
      )}
    </section>
  )
}

function formatGPUDeviceMetrics(device: NonNullable<GPUWaitStatus['devices']>[number]) {
  const parts: string[] = []
  if (device.free_memory_gb != null && Number.isFinite(Number(device.free_memory_gb))) {
    parts.push(t('{{value}} GiB free', { value: Number(device.free_memory_gb).toFixed(1) }))
  }
  if (device.memory_used_pct != null && Number.isFinite(Number(device.memory_used_pct))) {
    parts.push(t('{{value}}% memory', { value: Math.round(Number(device.memory_used_pct)) }))
  }
  if (device.compute_util_pct != null && Number.isFinite(Number(device.compute_util_pct))) {
    parts.push(t('{{value}}% compute', { value: Math.round(Number(device.compute_util_pct)) }))
  }
  return parts.join(' · ') || t("Metrics unavailable")
}

const SidebarItem = memo(function SidebarItem({
  task,
  logActivity,
  pageItem = false,
  active,
  exportMode,
  exportSelected,
  onSelect,
}: {
  task: Task
  logActivity: boolean
  pageItem?: boolean
  active: boolean
  exportMode: boolean
  exportSelected: boolean
  onSelect: (task: Task) => void
}) {
  useTranslation()
  const displayName = task.display_name ?? task.name
  const title = task.task_source_host ? `${displayName} · ${task.task_source_host}` : displayName
  const status = taskStatusLabel(task)
  return (
    <button
      type="button"
      data-monitor-page-task={pageItem ? task.name : undefined}
      data-log-activity={logActivity || undefined}
      onClick={() => onSelect(task)}
      aria-current={!exportMode && active ? 'true' : undefined}
      aria-pressed={exportMode ? exportSelected : undefined}
      aria-label={t('{{action}} {{name}}, {{status}}', {
        action: exportMode ? (exportSelected ? t("Deselect") : t("Select")) : t("View"),
        name: title, status: t(status).toLocaleLowerCase(),
      })}
      aria-description={logActivity ? t('New log output') : undefined}
      className={clsx(
        'relative flex min-h-8 w-full items-center rounded-md border px-2 py-1 text-left transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-accent/35',
        exportMode && exportSelected && 'border-accent/25 bg-accent/10',
        !exportMode && active
          ? 'border-accent/25 bg-accent/10'
          : 'border-transparent hover:border-border-subtle hover:bg-surface-overlay'
      )}
      title={title}
      style={{ contentVisibility: 'auto', containIntrinsicSize: '32px' }}
    >
      <span className="flex w-full min-w-0 items-center gap-1.5">
        {exportMode && <SelectionIndicator selected={exportSelected} />}
        <TaskStatusDot task={task} />
        <span className={clsx(
          'min-w-0 flex-1 truncate whitespace-nowrap text-xs leading-4',
          active && !exportMode ? 'font-medium text-txt-primary' : 'text-txt-secondary'
        )}>
          {displayName}
        </span>
        {task.task_source_host && <span className="max-w-[40%] shrink-0 truncate text-2xs text-txt-secondary">{task.task_source_host}</span>}
      </span>
      {logActivity && <span className="monitor-log-activity" aria-hidden="true" />}
    </button>
  )
})

const SearchResultGroup = memo(function SearchResultGroup({
  task,
  logActivity,
  active,
  exportMode,
  exportSelected,
  onSelect,
}: {
  task: Task
  logActivity: boolean
  active: boolean
  exportMode: boolean
  exportSelected: boolean
  onSelect: (task: Task, match?: TaskSearchMatch) => void
}) {
  useTranslation()
  const matches = task.search_matches ?? []
  const matchCount = Math.max(matches.length, task.search_match_count ?? 0)
  const action = exportMode ? (exportSelected ? t("Deselect") : t("Select")) : t("View")
  const [expanded, setExpanded] = useState(true)
  const displayName = task.display_name ?? task.name

  return (
    <details
      open={expanded}
      onToggle={event => setExpanded(event.currentTarget.open)}
      className="group border-b border-border-subtle last:border-b-0"
      style={{ contentVisibility: 'auto', containIntrinsicSize: '180px' }}
    >
      <summary
        className={clsx(
          'relative flex min-h-9 cursor-pointer list-none items-center gap-1.5 px-1.5 py-1.5 text-left transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/35',
          active ? 'bg-accent/10' : 'hover:bg-surface-overlay',
        )}
        data-log-activity={logActivity || undefined}
        aria-description={logActivity ? t('New log output') : undefined}
        title={task.task_source_host ? `${displayName} · ${task.task_source_host}` : displayName}
      >
        <ChevronDown className="h-3.5 w-3.5 flex-none -rotate-90 text-txt-tertiary transition-transform group-open:rotate-0" aria-hidden="true" />
        {exportMode && <SelectionIndicator selected={exportSelected} />}
        <TaskStatusDot task={task} />
        <span className={clsx(
          'min-w-0 flex-1 truncate text-xs leading-4',
          active && !exportMode ? 'font-medium text-txt-primary' : 'text-txt-secondary',
        )}>
          {displayName}
        </span>
        {task.task_source_host && <span className="max-w-[35%] shrink-0 truncate text-2xs text-txt-secondary">{task.task_source_host}</span>}
        <span className="flex-none rounded bg-surface-overlay px-1.5 py-0.5 text-2xs tabular-nums text-txt-tertiary">
          {matchCount.toLocaleString()}
        </span>
        {logActivity && <span className="monitor-log-activity" aria-hidden="true" />}
      </summary>
      <TaskSearchMatches task={task} onSelect={() => onSelect(task)} onSelectMatch={match => onSelect(task, match)} action={action} exportMode={exportMode} />
    </details>
  )
})
