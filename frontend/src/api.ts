import type {
  Dashboard,
  GeneratorPreview,
  GeneratorResult,
  MonitorLogPosition,
  Task,
  TaskLogs,
  TaskPage,
  TaskSortMode,
  TaskSearchScope,
  TaskSearchOptions,
  TemplateContent,
  WorkspaceInfo,
  SystemMetrics,
  MemoryProcess,
  HostProcess,
  ActivityKind,
  DeviceSnapshot,
  NetworkLink,
  HostMetrics,
  DiskIoMetrics,
  DiskIoCounters,
  GPUProcessDetails,
  ScriptCandidate,
  ConfigCandidate,
  LauncherConfigsResponse,
  WorkspaceCandidate,
  GeneratorMode,
  PathValidationResult,
  RuntimeInfo,
  GpuSchedulerSettings,
  SystemInfo,
  UiUpdateResponse,
  UiVersionCheck,
  RunInput,
  RunInputDiff,
  RunComparison,
} from './types'
import { recordGpuWaitReceipt } from './utils/gpuWait'
import { MAX_MONITOR_LOG_CHARS, MAX_RECENT_MONITOR_LOGS } from './utils/monitorSettings'

const BASE = ''
const WORKSPACE_METADATA_HEADERS = { 'X-Pyruns-Include-Templates': 'false' }

export class ApiError extends Error {
  readonly status: number
  readonly body: unknown

  constructor(status: number, message: string, body: unknown) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.body = body
  }
}

type UnauthorizedListener = (error: ApiError) => void

const unauthorizedListeners = new Set<UnauthorizedListener>()
const workspaceChangedListeners = new Set<() => void>()
let workspaceContext = { root: '' }
// Keep only recently viewed history in this tab. Every reuse is checked by the server.
const logPreviews = new Map<string, { logs: TaskLogs; recentRevision?: string; fullRevision?: string }>()
const FIRST_LOG_PREVIEW_BYTES = 64 * 1024
const LOG_HISTORY_DELAY_MS = 100
let logPreviewEpoch = 0
// A live HTTP reader follows one file at a time. Periodically enumerate even on
// a validator hit, for mounts that report stale or coarse directory attributes.
const LOG_OPTIONS_RECHECK_MS = 30_000
let liveLogOptions: { task: string; file: string; revision: string; names: string[]; checkedAt: number } | null = null
let notifiedWorkspaceContext: typeof workspaceContext | null = null
let authorizationEpoch = 0
let sessionRecoveryPromise: Promise<boolean> | null = null

export function beginAuthorizationAttempt() {
  authorizationEpoch += 1
}

export function subscribeUnauthorized(listener: UnauthorizedListener) {
  unauthorizedListeners.add(listener)
  return () => {
    unauthorizedListeners.delete(listener)
  }
}

export function setWorkspaceContext(root: string) {
  if (root !== workspaceContext.root) {
    logPreviewEpoch++
    logPreviews.clear()
    liveLogOptions = null
  }
  workspaceContext = { root }
  notifiedWorkspaceContext = null
}

export function subscribeWorkspaceChanged(listener: () => void) {
  workspaceChangedListeners.add(listener)
  return () => { workspaceChangedListeners.delete(listener) }
}

function notifyWorkspaceChanged(context: typeof workspaceContext | null) {
  if (!context?.root || context !== workspaceContext || context === notifiedWorkspaceContext) return
  notifiedWorkspaceContext = context
  for (const listener of workspaceChangedListeners) {
    try { listener() } catch { /* Preserve the original request error. */ }
  }
}

function workspaceHeaders(context: typeof workspaceContext | null): Record<string, string> {
  return context?.root ? { 'X-Pyruns-Workspace': encodeURIComponent(context.root) } : {}
}

function isWorkspaceChanged(status: number, body: unknown) {
  return status === 409 && Boolean(body && typeof body === 'object'
    && 'code' in body && body.code === 'workspace_changed')
}

export function isWorkspaceChangedError(error: unknown) {
  return error instanceof ApiError && isWorkspaceChanged(error.status, error.body)
}

async function withConnectionTimeout<T>(connect: (signal: AbortSignal) => Promise<T>): Promise<T> {
  const controller = new AbortController()
  const timer = setTimeout(() => {
    controller.abort(new Error('The connection timed out. Please try again.'))
  }, 30_000)
  try {
    return await connect(controller.signal)
  } finally {
    clearTimeout(timer)
  }
}

export function recoverSession(): Promise<boolean> {
  if (sessionRecoveryPromise) {
    return sessionRecoveryPromise
  }
  const pending = withConnectionTimeout(signal => fetch('/session/recover', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    credentials: 'same-origin',
    body: '{}',
    signal,
  }))
    .then(response => response.ok)
    .catch(() => false)
  sessionRecoveryPromise = pending
  void pending.finally(() => {
    if (sessionRecoveryPromise === pending) {
      sessionRecoveryPromise = null
    }
  })
  return pending
}

function errorMessage(body: unknown, status: number) {
  if (
    body
    && typeof body === 'object'
    && 'detail' in body
    && typeof body.detail === 'string'
    && body.detail.trim()
  ) {
    return body.detail
  }
  return `HTTP ${status}`
}

async function responseError(res: Response, requestAuthorizationEpoch: number, context: typeof workspaceContext | null) {
  const body: unknown = await res.json().catch(() => undefined)
  const error = new ApiError(res.status, errorMessage(body, res.status), body)
  if (isWorkspaceChanged(res.status, body)) notifyWorkspaceChanged(context)
  if (res.status === 401 && requestAuthorizationEpoch === authorizationEpoch) {
    authorizationEpoch += 1
    for (const listener of unauthorizedListeners) {
      try {
        listener(error)
      } catch {
        // The request must still reject with the original authentication error.
      }
    }
  }
  return error
}

function recordTaskWaits<T>(data: T): T {
  const tasks = data as (Partial<Task> & { items?: Task[]; task?: Task }) | null
  const now = Date.now()
  recordGpuWaitReceipt(tasks?.gpu_wait, now)
  recordGpuWaitReceipt(tasks?.task?.gpu_wait, now)
  if (Array.isArray(tasks?.items)) {
    for (const task of tasks.items) recordGpuWaitReceipt(task?.gpu_wait, now)
  }
  return data
}

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const requestAuthorizationEpoch = authorizationEpoch
  const context = url === '/api/workspace' ? null : workspaceContext
  const res = await fetch(`${BASE}${url}`, {
    ...init,
    headers: { 'Content-Type': 'application/json', ...workspaceHeaders(context), ...init?.headers },
  })
  if (!res.ok) {
    throw await responseError(res, requestAuthorizationEpoch, context)
  }
  const data: T = await res.json()
  return url.startsWith('/api/tasks') ? recordTaskWaits(data) : data
}

export const getWorkspace = () => withConnectionTimeout(signal => request<WorkspaceInfo>('/api/workspace', {
  signal, headers: WORKSPACE_METADATA_HEADERS,
}))
export const setRunRoot = (path: string) =>
  request<WorkspaceInfo>('/api/workspace/run-root', { method: 'POST', headers: WORKSPACE_METADATA_HEADERS, body: JSON.stringify({ path }) })
export const openShellWorkspace = () =>
  request<WorkspaceInfo>('/api/workspace/shell', { method: 'POST', headers: WORKSPACE_METADATA_HEADERS })
export const getRuntimeInfo = (refreshProviders = true) =>
  request<RuntimeInfo>(refreshProviders ? '/api/runtime' : '/api/runtime?refresh_providers=false')
export const updateRuntimeInfo = (payload: Partial<{
  task_storage: 'shared' | 'local'
  python_executable: string
  conda_env: string
  conda_executable: string
  global_env: Record<string, string>
  global_env_text: string
  gpu_scheduler?: Partial<GpuSchedulerSettings>
}>, refreshProviders = false) =>
  request<RuntimeInfo>(`/api/runtime?refresh_providers=${refreshProviders}`, { method: 'PATCH', body: JSON.stringify(payload) })

export const getTemplates = (signal?: AbortSignal) => request<{ items: { value: string; label: string }[] }>('/api/templates', { signal })
export const getTemplateContent = (value: string, signal?: AbortSignal) =>
  request<TemplateContent>(`/api/templates/content?value=${encodeURIComponent(value)}`, { signal })
export const pickGeneratorShellFile = () =>
  request<TemplateContent>('/api/generator/pick-shell-file', { method: 'POST' })

export const createTasks = (payload: {
  name_prefix: string
  mode: GeneratorMode
  yaml_text?: string
  shell_text?: string
  template_value?: string
  append_timestamp?: boolean
  task_storage?: 'shared' | 'local'
}) => request<GeneratorResult>('/api/generator/create', { method: 'POST', body: JSON.stringify(payload) })

export const previewTasks = (payload: {
  mode: GeneratorMode
  yaml_text?: string
  shell_text?: string
  template_value?: string
}) => request<GeneratorPreview>('/api/generator/preview', { method: 'POST', body: JSON.stringify(payload) })

export const getDashboard = (refresh = true, recentLimit = 6, signal?: AbortSignal) =>
  request<Dashboard>(`/api/dashboard?refresh=${refresh}&recent_limit=${recentLimit}&include_workspace=false`, { signal })

export const getTasks = (params: {
  query?: string
  status?: string
  sources?: string[] | null
  offset?: number
  limit?: number
  refresh?: boolean
  forceRefresh?: boolean
  summary?: boolean
  compact?: boolean
  sort?: TaskSortMode
  includeLogs?: boolean
  searchField?: TaskSearchScope
  searchOptions?: TaskSearchOptions
  maxResults?: number | null
  onProgress?: (page: TaskPage) => void
} = {}, signal?: AbortSignal) => {
  const sp = new URLSearchParams()
  if (params.query) sp.set('query', params.query)
  if (params.status && params.status !== 'All') sp.set('status', params.status)
  if (params.sources != null) sp.set('sources', params.sources.join(','))
  if (params.offset != null) sp.set('offset', String(params.offset))
  if (params.limit != null) sp.set('limit', String(params.limit))
  if (params.refresh != null) sp.set('refresh', String(params.refresh))
  if (params.forceRefresh) sp.set('force_refresh', 'true')
  if (params.summary != null) sp.set('summary', String(params.summary))
  if (params.compact != null) sp.set('compact', String(params.compact))
  if (params.sort) sp.set('sort', params.sort)
  if (params.includeLogs) sp.set('include_logs', 'true')
  if (params.searchField) sp.set('search_field', params.searchField)
  if (params.searchOptions?.matchCase) sp.set('match_case', 'true')
  if (params.searchOptions?.wholeWord) sp.set('whole_word', 'true')
  if (params.searchOptions?.useRegex) sp.set('use_regex', 'true')
  if (params.maxResults !== undefined) sp.set('max_results', String(params.maxResults ?? 0))
  if (params.query && params.onProgress) {
    sp.set('stream', 'true')
    return streamTaskSearch(`/api/tasks?${sp}`, params.onProgress, signal)
  }
  return request<TaskPage>(`/api/tasks?${sp}`, { signal })
}

async function streamTaskSearch(url: string, onProgress: (page: TaskPage) => void, signal?: AbortSignal): Promise<TaskPage> {
  const requestAuthorizationEpoch = authorizationEpoch
  const context = workspaceContext
  const response = await fetch(`${BASE}${url}`, { signal, headers: workspaceHeaders(context) })
  if (!response.ok) throw await responseError(response, requestAuthorizationEpoch, context)
  if (!response.headers.get('content-type')?.includes('application/x-ndjson')) {
    return recordTaskWaits<TaskPage>(await response.json())
  }
  const reader = response.body?.getReader()
  if (!reader) throw new Error('Search response is empty. Refresh to search again.')
  const decoder = new TextDecoder()
  let buffer = ''
  const handleEvent = (line: string): TaskPage | null => {
    if (!line.trim()) return null
    const event = JSON.parse(line)
    if (event.type === 'error') {
      if (isWorkspaceChanged(event.status, event)) notifyWorkspaceChanged(context)
      throw new ApiError(event.status, event.detail, event)
    }
    if (event.type === 'complete') return recordTaskWaits(event.page as TaskPage)
    if (event.type === 'progress') onProgress(recordTaskWaits(event.page as TaskPage))
    return null
  }
  try {
    while (true) {
      const { value, done } = await reader.read()
      buffer += decoder.decode(value, { stream: !done })
      let newline: number
      while ((newline = buffer.indexOf('\n')) >= 0) {
        const page = handleEvent(buffer.slice(0, newline))
        buffer = buffer.slice(newline + 1)
        if (page) return page
      }
      if (done) {
        // NDJSON producers are allowed to omit the final line terminator.
        // Parse that final record before treating the stream as incomplete.
        const page = handleEvent(buffer)
        if (page) return page
        buffer = ''
        throw new Error('Search connection closed before completion. Refresh to search again.')
      }
    }
  } finally {
    await reader.cancel().catch(() => {})
    reader.releaseLock()
  }
}

export const getTask = (name: string, refresh = true, summary = false, signal?: AbortSignal) =>
  request<Task>(`/api/tasks/${encodeURIComponent(name)}?refresh=${refresh}&include_tracks=false${summary ? '&summary=true' : ''}`, { signal })

export interface RunStatus {
  task: string
  run: number
  status: string
  warnings: string[]
}

export interface RunResult extends RunStatus {
  start_time?: string
  duration_seconds?: number
  record: Record<string, unknown>
  checkpoints: { key: string; path: string; metrics: Record<string, number | string> }[]
}

export async function fetchRunResults<B extends boolean>(
  brief: B, sources: string[] | null, signal: AbortSignal,
  progress?: (done: number, total: number, preview?: (B extends true ? RunStatus : RunResult)[]) => void,
) {
  type Item = B extends true ? RunStatus : RunResult
  const rows = new Map<string, Item>()
  const query = new URLSearchParams({ brief: String(brief), limit: brief ? '2000' : '100' })
  if (sources !== null) query.set('sources', sources.join(','))
  const root = workspaceContext.root
  let total: number | undefined
  let order: string | undefined
  let offset = 0
  for (;;) {
    signal.throwIfAborted()
    const page = await request<{ items: Item[]; next: number; total: number; order?: string }>(
      `/api/results?${query}&offset=${offset}`, { signal },
    )
    signal.throwIfAborted()
    // A shifted offset can silently omit runs. Never offer a mixed table for export.
    if (workspaceContext.root !== root || (total !== undefined && (page.total !== total || page.order !== order))
        || (page.next <= offset && offset < page.total)) {
      throw new ApiError(409, 'The task list changed. Refresh results.', null)
    }
    total = page.total
    order = page.order
    const before = rows.size
    for (const row of page.items) rows.set(brief ? row.task : row.task + '@' + row.run, row)
    if (rows.size !== before + page.items.length) throw new ApiError(409, 'The task list changed. Refresh results.', null)
    if (page.next >= page.total) return Array.from(rows.values())
    // Paint once, then use larger pages. Do not copy and re-sort the whole table per response.
    progress?.(page.next, page.total, offset === 0 ? page.items : undefined)
    if (!brief) query.set('limit', '1000')
    offset = page.next
  }
}

export interface TrackPage {
  titles?: Record<string, string>
  times?: Record<string, (number | null)[]>
  warnings?: string[]
  live?: boolean
  cursor: string
  reset: boolean
  more: boolean
  series: Record<string, (number | null)[]>
}

export const getRunTracks = (name: string, run: number, cursor: string, signal: AbortSignal, timed = false) =>
  request<TrackPage>(
    `/api/tasks/${encodeURIComponent(name)}/runs/${run}/tracks?cursor=${encodeURIComponent(cursor)}${timed ? '&timed=true' : ''}`, { signal },
  )

export async function exportTrackCsv(name: string, run: number, signal: AbortSignal) {
  const epoch = authorizationEpoch
  const context = workspaceContext
  const res = await fetch(`${BASE}/api/tasks/${encodeURIComponent(name)}/runs/${run}/tracks.csv`, {
    headers: workspaceHeaders(context), signal,
  })
  if (!res.ok) throw await responseError(res, epoch, context)
  return res.blob()
}

export const getRunInput = (name: string, run: number, signal?: AbortSignal) =>
  request<{ schema_version: 1; task_name: string; run_index: number; input: RunInput | null }>(
    `/api/tasks/${encodeURIComponent(name)}/runs/${run}/input`, { signal },
  )

export const getRunInputDiff = (name: string, run: number, previous: number, signal?: AbortSignal) =>
  request<RunInputDiff>(`/api/tasks/${encodeURIComponent(name)}/runs/${run}/diff?other_run=${previous}`, { signal })

export const compareRuns = (name: string, run: number, otherTask: string, otherRun: number, signal?: AbortSignal) => {
  const params = new URLSearchParams({ other_task: otherTask, other_run: String(otherRun) })
  return request<RunComparison>(`/api/tasks/${encodeURIComponent(name)}/runs/${run}/compare?${params}`, { signal })
}

function createWorkspaceStream(path: string, params = new URLSearchParams()): WebSocket {
  const context = workspaceContext
  if (context.root) params.set('expected_workspace', context.root)
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:'
  const query = params.toString()
  const socket = new WebSocket(`${proto}//${location.host}${path}${query ? `?${query}` : ''}`)
  socket.addEventListener('close', event => {
    // A successful session refresh may accept a fresh snapshot of the same
    // workspace while this long-lived socket remains connected.
    if (event.code === 4409 && context.root === workspaceContext.root) {
      notifyWorkspaceChanged(workspaceContext)
    }
  })
  return socket
}

export function createTaskEventStream(): WebSocket {
  return createWorkspaceStream('/api/tasks/events')
}

export const batchRunTasks = (taskNames: string[], maxWorkers?: number, createdTaskIdentities?: Record<string, string>) =>
  request<{ count: number; items: Task[]; skipped: string[] }>('/api/tasks/batch/run?include_tracks=false', {
    method: 'POST',
    body: JSON.stringify({ task_names: taskNames, max_workers: maxWorkers, created_task_identities: createdTaskIdentities }),
  })

export const batchDeleteTasks = (taskNames: string[]) =>
  request<{ count: number; deleted: string[] }>('/api/tasks/batch/delete', {
    method: 'POST',
    body: JSON.stringify({ task_names: taskNames }),
  })

export type TaskExportField = 'environment' | 'notes' | 'config' | 'logs'

export const exportTasksCsv = (taskNames: string[]) => exportTaskReport(taskNames, 'csv')

export async function exportTaskReport(taskNames: string[], format: 'csv' | 'json', fields?: TaskExportField[]): Promise<Blob> {
  const requestAuthorizationEpoch = authorizationEpoch
  const context = workspaceContext
  const res = await fetch(`${BASE}/api/tasks/export/${format}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...workspaceHeaders(context) },
    body: JSON.stringify({ task_names: taskNames, fields: format === 'json' ? fields : undefined }),
  })
  if (!res.ok) {
    throw await responseError(res, requestAuthorizationEpoch, context)
  }
  return res.blob()
}

export const runTask = (name: string) =>
  request<{ ok: boolean; task: Task }>(`/api/tasks/${encodeURIComponent(name)}/run?include_tracks=false`, {
    method: 'POST',
  })

export const cancelTask = (name: string) =>
  request<{ ok: boolean; task: Task }>(`/api/tasks/${encodeURIComponent(name)}/cancel?include_tracks=false&local_only=true`, { method: 'POST' })

export const pinTask = (name: string, pinned?: boolean) =>
  request<{ ok: boolean; task: Task }>(`/api/tasks/${encodeURIComponent(name)}/pin?include_tracks=false`, {
    method: 'POST',
    body: JSON.stringify({ pinned }),
  })

export const reorderTasks = (items: { name: string; pinned: boolean }[]) =>
  request<{ count: number }>('/api/tasks/reorder?include_items=false', {
    method: 'POST',
    body: JSON.stringify({ items }),
  })

export const updateNotes = (
  name: string, notes: string, expectedNotes: string, expectedTaskIdentity?: string | null,
  saveId?: string, expectedNotesRevision?: string,
) =>
  request<{ ok: boolean; task: Task }>(`/api/tasks/${encodeURIComponent(name)}/notes?include_tracks=false`, {
    method: 'PATCH',
    body: JSON.stringify({
      notes, expected_notes: expectedNotes, expected_task_identity: expectedTaskIdentity ?? undefined,
      save_id: saveId, expected_notes_revision: expectedNotesRevision,
    }),
  })

export const updateEnv = (name: string, env: Record<string, any>, expectedEnv: Record<string, any>, expectedTaskIdentity?: string | null) =>
  request<{ ok: boolean; task: Task }>(`/api/tasks/${encodeURIComponent(name)}/env?include_tracks=false`, {
    method: 'PATCH',
    body: JSON.stringify({ env, expected_env: expectedEnv, expected_task_identity: expectedTaskIdentity ?? undefined }),
  })

export const updateGpuQueue = (
  name: string,
  rule: string | null,
  expectedRule: string | null,
  expectedTaskIdentity?: string | null,
) => request<{ ok: boolean; task: Task }>(`/api/tasks/${encodeURIComponent(name)}/gpu-queue?include_tracks=false`, {
  method: 'PATCH',
  body: JSON.stringify({
    rule,
    expected_rule: expectedRule,
    expected_task_identity: expectedTaskIdentity ?? undefined,
  }),
})

export const renameTask = (name: string, newName: string) =>
  request<{ ok: boolean; task: Task }>(`/api/tasks/${encodeURIComponent(name)}/rename?include_tracks=false`, {
    method: 'POST',
    body: JSON.stringify({ new_name: newName }),
  })

export const getMonitorLogPositions = (taskNames: string[], signal: AbortSignal) =>
  request<{ items: MonitorLogPosition[]; sampled_at_ms?: number }>('/api/monitor/log-positions', {
    method: 'POST', body: JSON.stringify({ task_names: taskNames }), signal,
  })

export const getTaskLogs = async (name: string, options: {
  logFileName?: string
  offset?: number
  logIdentity?: string
  logRevision?: string
  currentLogOptions?: string[]
  tailBytes?: number
  tailLines?: number
  chunkSize?: number
} = {}, signal?: AbortSignal, onRecent?: (logs: TaskLogs) => void) => {
  const sp = new URLSearchParams()
  if (options.logFileName) sp.set('log_file_name', options.logFileName)
  if (options.offset != null) sp.set('offset', String(options.offset))
  if (options.logIdentity) sp.set('log_identity', options.logIdentity)
  if (options.logRevision) sp.set('log_revision', options.logRevision)
  if (options.tailBytes != null) sp.set('tail_bytes', String(options.tailBytes))
  if (options.tailLines != null) sp.set('tail_lines', String(options.tailLines))
  if (options.chunkSize != null) sp.set('chunk_size', String(options.chunkSize))
  const url = `/api/tasks/${encodeURIComponent(name)}/logs?${sp}`
  const names = options.currentLogOptions
  if (names && options.offset != null && options.logFileName) {
    const context = workspaceContext
    const cached = liveLogOptions?.names === names && liveLogOptions.task === name && liveLogOptions.file === options.logFileName
      && performance.now() - liveLogOptions.checkedAt < LOG_OPTIONS_RECHECK_MS ? liveLogOptions : null
    const logs = await request<TaskLogs>(url + '&known_log_options=' + encodeURIComponent(cached?.revision ?? ''), { signal })
    const unchanged = cached !== null && logs.log_options_revision === cached.revision
    if (unchanged) logs.available_logs = cached.names
    if (!signal?.aborted && context === workspaceContext && logs.log_options_revision && !unchanged) {
      // The view may retain its original array after an equivalent response.
      // A manual reload gets a fresh array and therefore a fresh enumeration.
      if (names.length === logs.available_logs.length && names.every((item, i) => item === logs.available_logs[i])) {
        logs.available_logs = names
      }
      liveLogOptions = { task: name, file: options.logFileName, revision: logs.log_options_revision,
        names: logs.available_logs, checkedAt: performance.now() }
    }
    return logs
  }
  if (options.tailLines == null || options.offset != null) return request<TaskLogs>(url, { signal })

  const epoch = logPreviewEpoch
  const cached = logPreviews.get(url)
  const progressive = onRecent !== undefined && options.tailBytes == null
  const read = (path: string, revision?: string) =>
    request<TaskLogs>(path + '&known_preview=' + encodeURIComponent(revision ?? ''), { signal })
  const firstRevision = progressive ? cached?.recentRevision : cached?.fullRevision
  let logs = await read(progressive ? url + '&tail_bytes=' + FIRST_LOG_PREVIEW_BYTES : url, firstRevision)
  let recentRevision = progressive ? logs.preview_revision : undefined
  let fullRevision = progressive ? undefined : logs.preview_revision
  if (signal?.aborted || epoch !== logPreviewEpoch) return logs
  if (cached && firstRevision && logs.preview_unchanged && logs.preview_revision === firstRevision) {
    // Keep the body and its bounds together; the file list is freshly enumerated.
    logs = { ...logs, content: cached.logs.content, tail_truncated: cached.logs.tail_truncated,
      tail_byte_limited: cached.logs.tail_byte_limited, tail_limit_bytes: cached.logs.tail_limit_bytes,
      preview_revision: cached.logs.preview_revision }
    recentRevision = cached.recentRevision
    fullRevision = cached.fullRevision
  } else if (progressive && logs.tail_byte_limited) {
    const recent = logs
    onRecent(recent)
    // Let the recent rows paint. A quick switch needs no multi-megabyte disk read.
    await new Promise(resolve => setTimeout(resolve, LOG_HISTORY_DELAY_MS))
    if (signal?.aborted || epoch !== logPreviewEpoch) return recent
    logs = await read(url)
    fullRevision = logs.preview_revision
    if (!recent.log_identity || !recent.log_revision || recent.selected_log !== logs.selected_log ||
        recent.log_identity !== logs.log_identity || recent.log_revision !== logs.log_revision || recent.offset !== logs.offset) {
      recentRevision = undefined
    }
  }
  if (signal?.aborted || epoch !== logPreviewEpoch) return logs
  logPreviews.delete(url)
  if (logs.preview_revision && logs.content.length <= MAX_MONITOR_LOG_CHARS) {
    logPreviews.set(url, { logs, recentRevision, fullRevision })
    for (const key of logPreviews.keys()) {
      if (logPreviews.size <= MAX_RECENT_MONITOR_LOGS) break
      logPreviews.delete(key)
    }
  }
  return logs
}

export function createLogStream(taskName: string, options: {
  logFileName?: string
  offset?: number
  logIdentity?: string
  logRevision?: string
  tailLines?: number
} = {}): WebSocket {
  const sp = new URLSearchParams()
  if (options.logFileName) sp.set('log_file_name', options.logFileName)
  if (options.offset != null) sp.set('offset', String(options.offset))
  if (options.logIdentity) sp.set('log_identity', options.logIdentity)
  if (options.logRevision) sp.set('log_revision', options.logRevision)
  if (options.tailLines != null) sp.set('tail_lines', String(options.tailLines))
  return createWorkspaceStream(`/api/tasks/${encodeURIComponent(taskName)}/logs/stream`, sp)
}

export const getMetrics = (
  options: { includeProcesses?: boolean; detail?: boolean } = {},
  signal?: AbortSignal,
) => request<SystemMetrics>(
  `/api/system/metrics?include_processes=${options.includeProcesses ? 'true' : 'false'}&detail=${options.detail ? 'true' : 'false'}`,
  { signal },
)

export const getCpuCoreMetrics = (signal?: AbortSignal) => request<{ per_core_percent: number[]; time_percent?: Record<string, number> }>(
  '/api/system/metrics/cpu',
  { signal },
)

export const getMemoryProcesses = (signal?: AbortSignal) => request<MemoryProcess[]>('/api/system/metrics/memory/processes', { signal })
export const getHostProcesses = (signal: AbortSignal) => request<HostProcess[]>('/api/system/processes', { signal })
export const getLocalFilesystems = (signal: AbortSignal) => request<{
  mount: string; kind: string; free: number; total: number
}[]>('/api/system/metrics/filesystems', { signal })
export const getCpuProcesses = (signal: AbortSignal) =>
  request<{ pid: number; name: string; cpu_percent: number }[]>('/api/system/metrics/cpu/processes', { signal })
export const getHostMetrics = (signal: AbortSignal) => request<HostMetrics>('/api/system/metrics/host', { signal })
export const getTemperatures = (signal: AbortSignal) => request<{
  chip: string; label: string; current: number; high: number | null; critical: number | null
}[]>('/api/system/metrics/host/temperatures', { signal })
export const getDeviceActivity = (kind: ActivityKind, initial: boolean, signal: AbortSignal) =>
  request<{ current: DeviceSnapshot | null; previous: DeviceSnapshot | null; links?: Record<string, NetworkLink> }>(
    `/api/system/metrics/devices/${kind}?initial=${initial}`, { signal },
  )
export const getDiskIo = (signal: AbortSignal, countersOnly: boolean) =>
  request<(DiskIoMetrics & { counters?: DiskIoCounters }) | { counters: DiskIoCounters } | null>(
    '/api/system/metrics/disk-io' + (countersOnly ? '?counters_only=true' : ''), { signal },
  )

export const getGpuProcessDetails = (pid: number, signal?: AbortSignal) => request<GPUProcessDetails>(
  `/api/system/processes/${encodeURIComponent(String(pid))}`,
  { signal },
)

export const getSystemInfo = (signal?: AbortSignal) => request<SystemInfo>('/api/system/info', { signal })

export const checkPyrunsUpdate = (signal?: AbortSignal) => request<UiVersionCheck>(
  '/api/system/update/check',
  { signal },
)

export const updatePyruns = (targetVersion: string, signal?: AbortSignal) => request<UiUpdateResponse>('/api/system/update', {
  method: 'POST',
  body: JSON.stringify({ target_version: targetVersion, defer_if_busy: true }),
  signal,
})

export const restartPyruns = (signal?: AbortSignal) => request<UiUpdateResponse>('/api/system/restart', {
  method: 'POST',
  body: JSON.stringify({ defer_if_busy: true }),
  signal,
})

export const cancelScheduledPyrunsOperation = (id: string, signal?: AbortSignal) => request<{ ok: boolean }>(
  `/api/system/update/pending/${encodeURIComponent(id)}`,
  { method: 'DELETE', signal },
)

export const getLauncherScripts = (signal?: AbortSignal) => request<{ items: ScriptCandidate[] }>('/api/launcher/scripts', { signal })
export const getLauncherConfigs = (script: string, signal?: AbortSignal) =>
  request<LauncherConfigsResponse>(`/api/launcher/configs?script=${encodeURIComponent(script)}`, { signal })
export const getLauncherWorkspaces = (script: string, config?: string) => {
  const sp = new URLSearchParams({ script })
  if (config) sp.set('config', config)
  return request<{ items: WorkspaceCandidate[] }>(`/api/launcher/workspaces?${sp}`)
}

export const validateLauncherPath = (kind: 'python' | 'shell' | 'config', path: string, script?: string, signal?: AbortSignal) => {
  const sp = new URLSearchParams({ kind, path })
  if (script) sp.set('script', script)
  return request<PathValidationResult>(`/api/launcher/validate-path?${sp}`, { signal })
}

export const openLauncherWorkspace = (scriptPath: string, configPath?: string) =>
  request<WorkspaceInfo>('/api/launcher/open', {
    method: 'POST',
    headers: WORKSPACE_METADATA_HEADERS,
    body: JSON.stringify({ script_path: scriptPath, config_path: configPath }),
  })

export const pickLauncherScriptPath = () =>
  request<WorkspaceCandidate>('/api/launcher/pick-script-path', { method: 'POST' })

export const pickLauncherConfigPath = (scriptPath: string) =>
  request<ConfigCandidate>('/api/launcher/pick-config-path', {
    method: 'POST',
    body: JSON.stringify({ script_path: scriptPath }),
  })

export const pickLauncherScript = () =>
  request<WorkspaceInfo>('/api/launcher/pick-script', { method: 'POST', headers: WORKSPACE_METADATA_HEADERS })

export const pickLauncherShellRoot = () =>
  request<WorkspaceInfo>('/api/launcher/pick-shell-root', { method: 'POST', headers: WORKSPACE_METADATA_HEADERS })

export const openLauncherShellRoot = (path: string) =>
  request<WorkspaceInfo>('/api/launcher/open-shell-root', {
    method: 'POST',
    headers: WORKSPACE_METADATA_HEADERS,
    body: JSON.stringify({ path }),
  })
