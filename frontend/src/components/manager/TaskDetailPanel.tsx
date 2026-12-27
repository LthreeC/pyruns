import { t, useTranslation } from '@/i18n'
import {
  memo,
  useState,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  type ComponentType,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
} from 'react'
import {
  X, FileText, Settings, StickyNote, Variable, Save, Pencil, Check, Plus, Loader2, AlertCircle, CheckCircle2,
  ChevronDown, Gauge, Globe2, SlidersHorizontal,
} from 'lucide-react'
import clsx from 'clsx'
import { stringify as yamlStringify } from 'yaml'
import StatusBadge from '@/components/shared/StatusBadge'
import TaskExecutionInfo from '@/components/shared/TaskExecutionInfo'
import ConfirmDialog from '@/components/shared/ConfirmDialog'
import CopyButton from '@/components/shared/CopyButton'
import ActionButton from '@/components/shared/ActionButton'
import { useLiveTime } from '@/hooks/useLiveTime'
import RunInputView from './RunInputView'
import { useTaskDetailDraftStore, useToastStore } from '@/store'
import type { RunEnvironment, Task } from '@/types'
import { taskStatusLabel } from '@/theme/tokens'
import { errorMessage } from '@/utils/errors'
import { metricWarning } from '@/utils/metricWarnings'
import { groupRecords, splitNotes } from '@/utils/taskNotes'
import { mergeSeparateNoteChanges } from '@/utils/mergeNotes'
import { formatElapsedDuration, formatStoredCommand, parseTaskTimestampMillis } from '@/utils/taskRuntime'
import { summarizeGpuWait } from '@/utils/gpuWait'
import * as api from '@/api'

interface Props {
  task: Task
  onClose: () => void
  onTaskUpdated: (task: Task) => void
  onRefresh: () => void
}

type Tab = 'info' | 'config' | 'notes' | 'env' | 'queue'
type EnvPair = { id: string; key: string; value: string }
type EnvSaveStatus = 'idle' | 'saved' | 'error'
type GpuQueueMode = 'inherit' | 'custom'
type GpuQueueSaveStatus = 'idle' | 'saved' | 'error'

const ENV_NAME_PATTERN = /^[A-Za-z_][A-Za-z0-9_]*$/

const TASK_DETAIL_WIDTH_STORAGE_KEY = 'pyruns.taskDetailPanelWidth'
const DEFAULT_PANEL_WIDTH = 720
const MIN_PANEL_WIDTH = 420
const MAX_PANEL_WIDTH = 960
let nextEnvPairId = 0

function clampPanelWidth(value: number) {
  if (!Number.isFinite(value)) {
    return DEFAULT_PANEL_WIDTH
  }
  const viewportMax = typeof window === 'undefined'
    ? MAX_PANEL_WIDTH
    : Math.max(0, window.innerWidth - 8)
  const viewportMin = Math.min(MIN_PANEL_WIDTH, viewportMax)
  return Math.min(Math.min(MAX_PANEL_WIDTH, viewportMax), Math.max(viewportMin, value))
}

function readStoredPanelWidth() {
  if (typeof window === 'undefined') {
    return DEFAULT_PANEL_WIDTH
  }

  try {
    const stored = Number(window.localStorage.getItem(TASK_DETAIL_WIDTH_STORAGE_KEY))
    if (stored) {
      return clampPanelWidth(stored)
    }
  } catch {
    // Keep the default width when persisted state is unavailable.
  }

  return clampPanelWidth(window.innerWidth * 0.44)
}

function createEnvPair(key = '', value = ''): EnvPair {
  nextEnvPairId += 1
  return { id: `env-${nextEnvPairId}`, key, value }
}

function buildEnvPairsFromEnv(env: Record<string, string> = {}): EnvPair[] {
  return Object.entries(env || {}).map(([key, value]) => createEnvPair(key, String(value)))
}

function buildEnvPairs(task: Task): EnvPair[] {
  return buildEnvPairsFromEnv(task.env || {})
}

function copyEnv(env: Record<string, string> = {}) {
  return Object.fromEntries(
    Object.entries(env || {}).map(([key, value]) => [key, String(value)])
  )
}

function getGpuQueueMode(rule: string | null | undefined): GpuQueueMode {
  if (!rule) return 'inherit'
  return 'custom'
}

function getDuplicateEnvKeys(envPairs: EnvPair[]): Set<string> {
  const seen = new Set<string>()
  const duplicates = new Set<string>()

  envPairs.forEach(({ key }) => {
    const normalized = key.trim()
    if (!normalized) {
      return
    }
    if (seen.has(normalized)) {
      duplicates.add(normalized)
      return
    }
    seen.add(normalized)
  })

  return duplicates
}

function getEnvValidationMessage(envPairs: EnvPair[]): string {
  const duplicateKeys = getDuplicateEnvKeys(envPairs)
  if (duplicateKeys.size > 0) {
    return t('Duplicate key: {{key}}', { key: [...duplicateKeys][0] })
  }

  if (envPairs.some(({ key, value }) => !key.trim() && value.trim())) {
    return t("Add a key before saving this value.")
  }

  const invalidPair = envPairs.find(({ key }) => key.trim() && !ENV_NAME_PATTERN.test(key.trim()))
  if (invalidPair) {
    return t('Invalid environment variable name: {{key}}', { key: invalidPair.key.trim() })
  }

  return ''
}

const ScriptRecords = memo(function ScriptRecords({ records }: { records: string }) {
  const { t } = useTranslation()
  const groups = groupRecords(records)
  return (
    <section aria-label={t('Script records')} className="border-t border-border-subtle pt-3">
      <div className="mb-2 flex items-center justify-between">
        <h3 className="text-sm font-medium text-txt-primary">{t('Script records')}</h3>
        <CopyButton value={records} label="Copy script records" size="xs" />
      </div>
      {groups.map(({ run, text }, i) => (
        <details key={run} open={i === 0} className="border-b border-border-subtle last:border-0">
          <summary className="cursor-pointer py-2 text-sm font-medium text-txt-secondary hover:text-txt-primary">
            {run ? t('Run #{{run}}', { run }) : 'pyr.record'}
          </summary>
          <pre className="mb-3 max-h-64 select-text overflow-auto whitespace-pre-wrap break-words border-l-2 border-accent/40 pl-3 font-sans text-sm leading-relaxed text-txt-primary">{text}</pre>
        </details>
      ))}
    </section>
  )
})

export default function TaskDetailPanel({ task, onClose, onTaskUpdated, onRefresh }: Props) {
  useTranslation()
  const displayName = task.display_name ?? task.name
  const [tab, setTab] = useState<Tab>('info')
  const { manual, records } = useMemo(() => splitNotes(task), [task.notes, task.record_notes_start])
  const [notes, setNotes] = useState(manual)
  const [envPairs, setEnvPairs] = useState(() => buildEnvPairs(task))
  const [saving, setSaving] = useState(false)
  const [renaming, setRenaming] = useState(false)
  const [newName, setNewName] = useState(displayName)
  const [notesDirty, setNotesDirty] = useState(false)
  const [notesSaved, setNotesSaved] = useState(false)
  const [notesConflict, setNotesConflict] = useState<'choose' | 'saved' | 'draft' | 'merged' | null>(null)
  const [mergedPreview, setMergedPreview] = useState<string | null>(null)
  const displayedNotes = notesConflict === 'merged' ? mergedPreview ?? notes : notes
  const [notesSaveError, setNotesSaveError] = useState('')
  const [envDirty, setEnvDirty] = useState(false)
  const [envConflict, setEnvConflict] = useState(false)
  const [envSaveStatus, setEnvSaveStatus] = useState<EnvSaveStatus>('idle')
  const [envSaveError, setEnvSaveError] = useState('')
  const [pendingEnvFocusId, setPendingEnvFocusId] = useState<string | null>(null)
  const [gpuQueueMode, setGpuQueueMode] = useState<GpuQueueMode>(() => getGpuQueueMode(task.gpu_queue))
  const [gpuQueueRule, setGpuQueueRule] = useState(() => task.gpu_queue || '')
  const [gpuQueueDirty, setGpuQueueDirty] = useState(false)
  const [gpuQueueConflict, setGpuQueueConflict] = useState(false)
  const [gpuQueueSaveStatus, setGpuQueueSaveStatus] = useState<GpuQueueSaveStatus>('idle')
  const [gpuQueueSaveError, setGpuQueueSaveError] = useState('')
  const [panelWidth, setPanelWidth] = useState(readStoredPanelWidth)
  const [resizingPanel, setResizingPanel] = useState(false)
  const [discardConfirmOpen, setDiscardConfirmOpen] = useState(false)
  const previousTaskNameRef = useRef(task.name)
  const currentTaskNameRef = useRef(task.name)
  const currentTaskIdentityRef = useRef(task.task_identity)
  const envKeyInputRefs = useRef<Record<string, HTMLInputElement | null>>({})
  const suppressNextCloseRef = useRef(false)
  const backdropPointerStartedRef = useRef(false)
  const pendingPanelWidthRef = useRef(panelWidth)
  const panelResizeFrameRef = useRef<number | null>(null)
  const panelRef = useRef<HTMLDivElement>(null)
  const closeButtonRef = useRef<HTMLButtonElement>(null)
  const previousFocusRef = useRef<HTMLElement | null>(null)
  const taskRequestSeqRef = useRef(0)
  const notesDraftRevisionRef = useRef(0)
  const notesSaveIdRef = useRef<string | undefined>(undefined)
  const envDraftRevisionRef = useRef(0)
  const gpuQueueDraftRevisionRef = useRef(0)
  const envBaseRef = useRef(copyEnv(task.env || {}))
  const gpuQueueBaseRef = useRef<string | null>(task.gpu_queue ?? null)
  const notesBaseRef = useRef(manual)
  const notesRevisionRef = useRef(task.notes_revision ?? '')
  const envTaskIdentityRef = useRef(task.task_identity)
  const gpuQueueTaskIdentityRef = useRef(task.task_identity)
  const notesTaskIdentityRef = useRef(task.task_identity)
  const notify = useToastStore(state => state.notify)
  const setTaskDetailDraftDirty = useTaskDetailDraftStore(state => state.setDirty)
  const clearTaskDetailDraft = useTaskDetailDraftStore(state => state.clear)
  currentTaskNameRef.current = task.name
  currentTaskIdentityRef.current = task.task_identity

  const startPanelResize = useCallback((event: ReactPointerEvent<HTMLButtonElement>) => {
    event.preventDefault()
    event.stopPropagation()
    try {
      event.currentTarget.setPointerCapture?.(event.pointerId)
    } catch {
      // Synthetic pointer events may not have an active pointer to capture.
    }
    suppressNextCloseRef.current = true
    setResizingPanel(true)
  }, [])

  const resizePanelByKeyboard = useCallback((event: ReactKeyboardEvent<HTMLButtonElement>) => {
    let nextWidth: number | null = null
    if (event.key === 'ArrowLeft') nextWidth = panelWidth + 16
    if (event.key === 'ArrowRight') nextWidth = panelWidth - 16
    if (event.key === 'Home') nextWidth = MIN_PANEL_WIDTH
    if (event.key === 'End') nextWidth = MAX_PANEL_WIDTH
    if (nextWidth == null) return

    event.preventDefault()
    const next = clampPanelWidth(nextWidth)
    pendingPanelWidthRef.current = next
    setPanelWidth(next)
    try {
      window.localStorage.setItem(TASK_DETAIL_WIDTH_STORAGE_KEY, String(next))
    } catch {
      // Keyboard resizing remains usable without persisted preferences.
    }
  }, [panelWidth])

  useEffect(() => {
    const previousTaskName = previousTaskNameRef.current
    previousTaskNameRef.current = task.name

    if (previousTaskName === task.name) {
      return
    }

    notesDraftRevisionRef.current += 1
    notesSaveIdRef.current = undefined
    envDraftRevisionRef.current += 1
    gpuQueueDraftRevisionRef.current += 1
    setTab('info')
    setNotes(manual)
    setEnvPairs(buildEnvPairs(task))
    setNewName(displayName)
    setSaving(false)
    setRenaming(false)
    setNotesDirty(false)
    setNotesSaved(false)
    setNotesConflict(null)
    setNotesSaveError('')
    setEnvDirty(false)
    setEnvConflict(false)
    setEnvSaveStatus('idle')
    setEnvSaveError('')
    setPendingEnvFocusId(null)
    setGpuQueueMode(getGpuQueueMode(task.gpu_queue))
    setGpuQueueRule(task.gpu_queue || '')
    setGpuQueueDirty(false)
    setGpuQueueConflict(false)
    setGpuQueueSaveStatus('idle')
    setGpuQueueSaveError('')
    setDiscardConfirmOpen(false)
    notesBaseRef.current = manual
    notesRevisionRef.current = task.notes_revision ?? ''
    envBaseRef.current = copyEnv(task.env || {})
    gpuQueueBaseRef.current = task.gpu_queue ?? null
    notesTaskIdentityRef.current = task.task_identity
    envTaskIdentityRef.current = task.task_identity
    gpuQueueTaskIdentityRef.current = task.task_identity
  }, [task.name, displayName])

  useEffect(() => () => {
    taskRequestSeqRef.current += 1
  }, [task.name])

  useEffect(() => {
    if (notesDirty || previousTaskNameRef.current !== task.name) {
      return
    }
    const incomingNotes = manual
    notesBaseRef.current = incomingNotes
    notesRevisionRef.current = task.notes_revision ?? ''
    notesTaskIdentityRef.current = task.task_identity
    setNotes(incomingNotes)
    setNotesConflict(null)
    setNotesSaveError('')
  }, [task.name, manual, task.notes_revision, task.task_identity, notesDirty])

  useEffect(() => {
    if (envDirty || previousTaskNameRef.current !== task.name) {
      return
    }
    const incomingEnv = copyEnv(task.env || {})
    envBaseRef.current = incomingEnv
    envTaskIdentityRef.current = task.task_identity
    setEnvConflict(false)
    setEnvPairs(buildEnvPairs(task))
  }, [task.name, task.env, task.task_identity, envDirty])

  useEffect(() => {
    if (gpuQueueDirty || previousTaskNameRef.current !== task.name) {
      return
    }
    gpuQueueBaseRef.current = task.gpu_queue ?? null
    gpuQueueTaskIdentityRef.current = task.task_identity
    setGpuQueueMode(getGpuQueueMode(task.gpu_queue))
    setGpuQueueRule(task.gpu_queue || '')
    setGpuQueueConflict(false)
    setGpuQueueSaveError('')
  }, [task.name, task.gpu_queue, task.task_identity, gpuQueueDirty])

  useEffect(() => {
    if (!pendingEnvFocusId) {
      return
    }

    const input = envKeyInputRefs.current[pendingEnvFocusId]
    if (!input) {
      return
    }

    input.focus()
    input.select()
    setPendingEnvFocusId(null)
  }, [pendingEnvFocusId, envPairs])

  useEffect(() => {
    if (renaming) {
      return
    }
    setNewName(displayName)
  }, [displayName, renaming])

  useEffect(() => {
    if (!resizingPanel) {
      return
    }

    const previousCursor = document.body.style.cursor
    const previousUserSelect = document.body.style.userSelect
    document.body.style.cursor = 'col-resize'
    document.body.style.userSelect = 'none'

    const persistPanelWidth = (next: number) => {
      try {
        window.localStorage.setItem(TASK_DETAIL_WIDTH_STORAGE_KEY, String(next))
      } catch {
        // Resizing still works without persisted storage.
      }
    }

    const applyPendingPanelWidth = () => {
      panelResizeFrameRef.current = null
      setPanelWidth(pendingPanelWidthRef.current)
    }

    const handlePointerMove = (event: PointerEvent) => {
      suppressNextCloseRef.current = true
      pendingPanelWidthRef.current = clampPanelWidth(window.innerWidth - event.clientX)
      if (panelResizeFrameRef.current == null) {
        panelResizeFrameRef.current = window.requestAnimationFrame(applyPendingPanelWidth)
      }
    }

    const stopResize = () => {
      suppressNextCloseRef.current = true
      if (panelResizeFrameRef.current != null) {
        window.cancelAnimationFrame(panelResizeFrameRef.current)
        panelResizeFrameRef.current = null
      }
      setPanelWidth(pendingPanelWidthRef.current)
      persistPanelWidth(pendingPanelWidthRef.current)
      setResizingPanel(false)
    }

    window.addEventListener('pointermove', handlePointerMove)
    window.addEventListener('pointerup', stopResize, { once: true })
    window.addEventListener('pointercancel', stopResize, { once: true })

    return () => {
      window.removeEventListener('pointermove', handlePointerMove)
      window.removeEventListener('pointerup', stopResize)
      window.removeEventListener('pointercancel', stopResize)
      if (panelResizeFrameRef.current != null) {
        window.cancelAnimationFrame(panelResizeFrameRef.current)
        panelResizeFrameRef.current = null
      }
      document.body.style.cursor = previousCursor
      document.body.style.userSelect = previousUserSelect
    }
  }, [resizingPanel])

  const markEnvDirty = useCallback(() => {
    envDraftRevisionRef.current += 1
    setEnvDirty(true)
    setEnvSaveStatus('idle')
    setEnvSaveError('')
  }, [])

  const markGpuQueueDirty = useCallback(() => {
    gpuQueueDraftRevisionRef.current += 1
    setGpuQueueDirty(true)
    setGpuQueueConflict(false)
    setGpuQueueSaveStatus('idle')
    setGpuQueueSaveError('')
  }, [])

  const handleSaveNotes = useCallback(async () => {
    const requestId = ++taskRequestSeqRef.current
    const taskName = task.name
    const taskIdentity = task.task_identity
    const requestIsCurrent = () => requestId === taskRequestSeqRef.current
      && currentTaskNameRef.current === taskName && currentTaskIdentityRef.current === taskIdentity
    const draftRevision = notesDraftRevisionRef.current
    const expectedNotes = notesBaseRef.current
    const expectedRevision = notesRevisionRef.current
    const expectedIdentity = notesTaskIdentityRef.current
    const useSavedVersion = notesConflict === 'saved'
    setSaving(true)
    setNotesSaved(false)
    setNotesSaveError('')
    try {
      // If the response is lost, retry the same edit even when two run notes have identical text.
      const saveId = notesSaveIdRef.current ??= crypto.getRandomValues(new Uint32Array(4)).join('-')
      const savedTask = useSavedVersion
        ? await api.getTask(taskName, true)
        : (await api.updateNotes(taskName, displayedNotes, expectedNotes, expectedIdentity, saveId, expectedRevision)).task
      if (!requestIsCurrent()) return
      if (expectedIdentity && savedTask.task_identity !== expectedIdentity) {
        setNotesConflict(null)
        setNotesSaveError(t('This task was replaced. Your draft is safe. Close and reopen task details before editing the new task.'))
        onRefresh()
        return
      }
      const savedNotes = splitNotes(savedTask).manual
      // Keep the submitted manual text as the base for keystrokes made during the save.
      const continuedTyping = notesDraftRevisionRef.current !== draftRevision
      if (useSavedVersion && continuedTyping) return
      const savedRevision = savedTask.notes_revision ?? ''
      notesBaseRef.current = continuedTyping ? displayedNotes : savedNotes
      notesRevisionRef.current = continuedTyping && savedRevision !== expectedRevision ? saveId : savedRevision
      onTaskUpdated(savedTask)
      setNotesConflict(null)
      setNotesSaveError('')
      if (!continuedTyping) {
        setNotes(savedNotes)
        setNotesDirty(false)
        setNotesSaved(!useSavedVersion)
      }
      onRefresh()
    } catch (err) {
      if (!requestIsCurrent()) return
      if (err instanceof api.ApiError && err.status === 409 && !api.isWorkspaceChangedError(err)) {
        try {
          const latestTask = await api.getTask(taskName, true)
          if (!requestIsCurrent()) return
          if (expectedIdentity && latestTask.task_identity !== expectedIdentity) {
            setNotesConflict(null)
            setNotesSaveError(t('This task was replaced. Your draft is safe. Close and reopen task details before editing the new task.'))
            onRefresh()
            return
          }
          const latest = splitNotes(latestTask).manual
          // Keep keystrokes that arrived during the PATCH or the follow-up GET.
          const unchangedDraft = notesDraftRevisionRef.current === draftRevision
          setMergedPreview(unchangedDraft ? mergeSeparateNoteChanges(expectedNotes, displayedNotes, latest) : null)
          if (unchangedDraft) setNotes(displayedNotes)
          notesBaseRef.current = latest
          notesRevisionRef.current = latestTask.notes_revision ?? ''
          notesSaveIdRef.current = undefined
        } catch {
          if (!requestIsCurrent()) return
          setNotesConflict(null)
          setNotesSaveError(t("Newer notes exist, but their latest version could not be loaded. Your draft is safe. Retry Save Notes before replacing anything."))
          onRefresh()
          return
        }
        setNotesConflict('choose')
        setNotesSaveError('')
        onRefresh()
        return
      }
      const message = errorMessage(err)
      setNotesSaveError(useSavedVersion
        ? t('Could not load saved notes. Your draft is safe. {{message}}', { message })
        : t('Could not save notes. Your draft is safe. {{message}}', { message }))
    } finally {
      if (requestId === taskRequestSeqRef.current) setSaving(false)
    }
  }, [task.name, task.task_identity, displayedNotes, notesConflict, onTaskUpdated, onRefresh])

  const handleSaveEnv = useCallback(async () => {
    const validationMessage = getEnvValidationMessage(envPairs)
    if (validationMessage) {
      setEnvSaveStatus('error')
      setEnvSaveError(validationMessage)
      return
    }

    const requestId = ++taskRequestSeqRef.current
    const taskName = task.name
    const taskIdentity = task.task_identity
    const requestIsCurrent = () => requestId === taskRequestSeqRef.current
      && currentTaskNameRef.current === taskName && currentTaskIdentityRef.current === taskIdentity
    const draftRevision = envDraftRevisionRef.current
    const expectedEnv = envBaseRef.current
    const expectedIdentity = envTaskIdentityRef.current
    setSaving(true)
    setEnvSaveStatus('idle')
    setEnvSaveError('')
    const env = Object.fromEntries(
      envPairs
        .filter(({ key }) => key.trim())
        .map(({ key, value }) => [key.trim(), value])
    )
    try {
      const response = await api.updateEnv(taskName, env, expectedEnv, expectedIdentity)
      if (!requestIsCurrent()) return
      const savedEnv = copyEnv(response.task?.env || env)
      envBaseRef.current = savedEnv
      onTaskUpdated(response.task)
      setEnvConflict(false)
      if (envDraftRevisionRef.current === draftRevision) {
        setEnvPairs(buildEnvPairsFromEnv(savedEnv))
        setEnvDirty(false)
        setEnvSaveStatus('saved')
      }
      onRefresh()
    } catch (err) {
      if (!requestIsCurrent()) return
      if (err instanceof api.ApiError && err.status === 409 && !api.isWorkspaceChangedError(err)) {
        try {
          const latestTask = await api.getTask(taskName, true)
          if (!requestIsCurrent()) return
          if (expectedIdentity && latestTask.task_identity !== expectedIdentity) {
            setEnvConflict(false)
            setEnvSaveStatus('error')
            setEnvSaveError(t('This task was replaced. Your draft is safe. Close and reopen task details before editing the new task.'))
            onRefresh()
            return
          }
          envBaseRef.current = copyEnv(latestTask.env || {})
        } catch {
          if (!requestIsCurrent()) return
          setEnvConflict(false)
          setEnvSaveStatus('error')
          setEnvSaveError(t("Newer environment variables exist, but their latest version could not be loaded. Your draft is safe. Retry Save before replacing anything."))
          onRefresh()
          return
        }
        setEnvConflict(true)
        setEnvSaveStatus('error')
        setEnvSaveError('')
        onRefresh()
        return
      }
      if (envDraftRevisionRef.current !== draftRevision) return
      setEnvSaveStatus('error')
      setEnvSaveError(errorMessage(err))
    } finally {
      if (requestId === taskRequestSeqRef.current) setSaving(false)
    }
  }, [task.name, task.task_identity, envPairs, onTaskUpdated, onRefresh])

  const handleSaveGpuQueue = useCallback(async () => {
    const nextRule = gpuQueueMode === 'inherit' ? null : gpuQueueRule.trim()
    if (gpuQueueMode === 'custom' && !nextRule) {
      setGpuQueueSaveStatus('error')
      setGpuQueueSaveError(t('Enter a GPU Queue rule or type off.'))
      return
    }

    const requestId = ++taskRequestSeqRef.current
    const taskName = task.name
    const taskIdentity = task.task_identity
    const requestIsCurrent = () => requestId === taskRequestSeqRef.current
      && currentTaskNameRef.current === taskName && currentTaskIdentityRef.current === taskIdentity
    const draftRule = nextRule
    const draftRevision = gpuQueueDraftRevisionRef.current
    const expectedRule = gpuQueueBaseRef.current
    const expectedIdentity = gpuQueueTaskIdentityRef.current
    setSaving(true)
    setGpuQueueSaveStatus('idle')
    setGpuQueueSaveError('')
    try {
      const response = await api.updateGpuQueue(taskName, draftRule, expectedRule, expectedIdentity)
      if (!requestIsCurrent()) return
      const savedRule = response.task.gpu_queue ?? null
      gpuQueueBaseRef.current = savedRule
      onTaskUpdated(response.task)
      setGpuQueueConflict(false)
      if (gpuQueueDraftRevisionRef.current === draftRevision) {
        setGpuQueueMode(getGpuQueueMode(savedRule))
        setGpuQueueRule(savedRule || '')
        setGpuQueueDirty(false)
        setGpuQueueSaveStatus('saved')
      }
      onRefresh()
    } catch (err) {
      if (!requestIsCurrent()) return
      if (err instanceof api.ApiError && err.status === 409 && !api.isWorkspaceChangedError(err)) {
        try {
          const latestTask = await api.getTask(taskName, true)
          if (!requestIsCurrent()) return
          if (expectedIdentity && latestTask.task_identity !== expectedIdentity) {
            setGpuQueueSaveStatus('error')
            setGpuQueueSaveError(t('This task was replaced. Close and reopen task details before editing the new task.'))
            onRefresh()
            return
          }
          gpuQueueBaseRef.current = latestTask.gpu_queue ?? null
          gpuQueueTaskIdentityRef.current = latestTask.task_identity
        } catch {
          if (!requestIsCurrent()) return
          setGpuQueueSaveStatus('error')
          setGpuQueueSaveError(t('Newer GPU Queue settings exist, but the latest version could not be loaded. Retry Save before replacing anything.'))
          onRefresh()
          return
        }
        setGpuQueueConflict(true)
        setGpuQueueSaveStatus('error')
        setGpuQueueSaveError('')
        onRefresh()
        return
      }
      setGpuQueueSaveStatus('error')
      setGpuQueueSaveError(errorMessage(err))
    } finally {
      if (requestId === taskRequestSeqRef.current) setSaving(false)
    }
  }, [gpuQueueDirty, gpuQueueMode, gpuQueueRule, onRefresh, onTaskUpdated, task.name, task.task_identity])

  function requestClose() {
    if (hasUnsavedChanges) {
      setDiscardConfirmOpen(true)
      return
    }

    clearTaskDetailDraft(task.name)
    onClose()
  }

  function handlePanelBackdropClick() {
    if (suppressNextCloseRef.current) {
      suppressNextCloseRef.current = false
      return
    }

    requestClose()
  }

  const addEnvPair = useCallback(() => {
    const pair = createEnvPair()
    setEnvPairs(current => [...current, pair])
    setPendingEnvFocusId(pair.id)
    markEnvDirty()
  }, [markEnvDirty])

  const handleRename = useCallback(async () => {
    if (!newName.trim() || newName.trim() === displayName) {
      setRenaming(false)
      return
    }
    if (notesDirty || envDirty || gpuQueueDirty) {
      notify({
        tone: 'info',
        title: t("Save task details before renaming"),
        detail: t("Save or discard the Notes, Env, and GPU Queue changes first."),
      })
      return
    }

    const requestId = ++taskRequestSeqRef.current
    const taskName = task.name
    setSaving(true)
    try {
      await api.renameTask(taskName, newName.trim())
      if (requestId !== taskRequestSeqRef.current || currentTaskNameRef.current !== taskName) return
      onRefresh()
      clearTaskDetailDraft(taskName)
      onClose()
      notify({ tone: 'success', title: t("Task renamed"), detail: newName.trim() })
    } catch (err) {
      if (requestId !== taskRequestSeqRef.current || currentTaskNameRef.current !== taskName) return
      setNewName(displayName)
      notify({ tone: 'error', title: t("Could not rename task"), detail: errorMessage(err) })
    } finally {
      if (requestId === taskRequestSeqRef.current) {
        setSaving(false)
        setRenaming(false)
      }
    }
  }, [clearTaskDetailDraft, displayName, envDirty, gpuQueueDirty, task.name, newName, notesDirty, onRefresh, onClose, notify])

  const tabs: { key: Tab; label: string; icon: ComponentType<{ className?: string }> }[] = [
    { key: 'info', label: 'Info', icon: FileText },
    { key: 'config', label: 'Config', icon: Settings },
    { key: 'notes', label: 'Notes', icon: StickyNote },
    { key: 'env', label: 'Environment', icon: Variable },
    { key: 'queue', label: 'GPU Queue', icon: Gauge },
  ]
  const duplicateEnvKeys = getDuplicateEnvKeys(envPairs)
  const envValidationMessage = getEnvValidationMessage(envPairs)
  const envSaveDisabled = saving || !envDirty || Boolean(envValidationMessage)
  const envSaveButtonLabel = saving
    ? t("Saving...")
    : envConflict
      ? t("Replace Env")
      : envSaveStatus === 'saved'
        ? t("Saved")
        : t("Save")
  const envFeedback = envValidationMessage
    || (envConflict ? t("Another editor saved newer environment variables. Your draft is unchanged.") : envSaveError)
  const envFeedbackIsError = envConflict || envSaveStatus === 'error' || Boolean(envValidationMessage)
  const envSaveTitle = envValidationMessage
    || (envConflict
      ? t("Replace the newer environment variables with this draft")
      : envDirty
        ? t("Save environment variables")
        : t("No environment changes to save"))
  const gpuQueueValidationMessage = gpuQueueMode === 'custom' && !gpuQueueRule.trim()
    ? t('Enter a GPU Queue rule or type off.')
    : ''
  const gpuQueueSaveDisabled = saving || !gpuQueueDirty || Boolean(gpuQueueValidationMessage)
  const gpuQueueSaveButtonLabel = saving
    ? t('Saving...')
    : gpuQueueConflict
      ? t('Replace GPU Queue')
      : gpuQueueSaveStatus === 'saved'
        ? t('Saved')
        : t('Save')
  const gpuQueueFeedback = gpuQueueValidationMessage
    || (gpuQueueConflict ? t('Another editor saved newer GPU Queue settings. Your draft is unchanged.') : gpuQueueSaveError)
  const gpuQueueFeedbackIsError = gpuQueueConflict || gpuQueueSaveStatus === 'error' || Boolean(gpuQueueValidationMessage)
  const notesActionLabel = notesConflict === 'saved' ? t('Discard draft and use saved version')
    : notesConflict === 'merged' ? t('Save combined notes')
    : notesConflict === 'draft' ? t('Replace saved notes with draft')
    : notesConflict === 'choose' ? t('Choose a version') : t('Save Notes')
  function chooseNoteVersion(version: 'saved' | 'draft' | 'merged') {
    notesSaveIdRef.current = undefined
    setNotesConflict(version)
  }
  const renameDirty = renaming && newName.trim() !== '' && newName.trim() !== task.name
  const hasUnsavedChanges = notesDirty || envDirty || gpuQueueDirty || renameDirty

  useLayoutEffect(() => {
    setTaskDetailDraftDirty(task.name, hasUnsavedChanges)
  }, [hasUnsavedChanges, setTaskDetailDraftDirty, task.name])

  useEffect(() => () => {
    clearTaskDetailDraft(task.name)
  }, [clearTaskDetailDraft, task.name])

  useEffect(() => {
    previousFocusRef.current = document.activeElement instanceof HTMLElement
      ? document.activeElement
      : null
    const focusFrame = window.requestAnimationFrame(() => closeButtonRef.current?.focus())
    return () => {
      window.cancelAnimationFrame(focusFrame)
      const previousFocus = previousFocusRef.current
      if (previousFocus?.isConnected) previousFocus.focus()
    }
  }, [])

  useEffect(() => {
    if (discardConfirmOpen) return

    const handleKeyDown = (event: KeyboardEvent) => {
      if (document.querySelector('dialog[open]')) {
        return
      }
      if (event.key === 'Escape') {
        event.preventDefault()
        if (hasUnsavedChanges) {
          setDiscardConfirmOpen(true)
        } else {
          clearTaskDetailDraft(task.name)
          onClose()
        }
        return
      }
      if (event.key !== 'Tab') return

      const focusable = Array.from(panelRef.current?.querySelectorAll<HTMLElement>(
        'button:not([disabled]), input:not([disabled]), textarea:not([disabled]), select:not([disabled]), [href], [tabindex]:not([tabindex="-1"])',
      ) || []).filter(element => element.offsetParent !== null)
      if (focusable.length === 0) {
        event.preventDefault()
        panelRef.current?.focus()
        return
      }
      const first = focusable[0]
      const last = focusable[focusable.length - 1]
      const active = document.activeElement
      if (event.shiftKey && (active === first || !panelRef.current?.contains(active))) {
        event.preventDefault()
        last.focus()
      } else if (!event.shiftKey && (active === last || !panelRef.current?.contains(active))) {
        event.preventDefault()
        first.focus()
      }
    }

    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [clearTaskDetailDraft, discardConfirmOpen, hasUnsavedChanges, onClose, task.name])

  return (
    <>
      <div className="fixed inset-0 z-50 flex justify-end">
        <div
          className="absolute inset-0 bg-black/40"
          onPointerDown={event => {
            backdropPointerStartedRef.current = event.target === event.currentTarget
          }}
          onClick={event => {
            if (backdropPointerStartedRef.current && event.target === event.currentTarget) {
              handlePanelBackdropClick()
            }
            backdropPointerStartedRef.current = false
          }}
        />
        <div
          ref={panelRef}
          role="dialog"
          aria-modal="true"
          aria-labelledby="task-detail-title"
          tabIndex={-1}
          className="animate-slide-in relative flex h-full min-w-0 max-w-[calc(100vw-8px)] flex-col border-l border-border-subtle bg-surface-raised"
          style={{ width: panelWidth }}
          onPointerDown={() => {
            backdropPointerStartedRef.current = false
          }}
          onClick={event => event.stopPropagation()}
        >
        <span id="task-detail-title" className="sr-only">{t('Task details for {{name}}', { name: displayName })}</span>
        <button
          type="button"
          role="separator"
          tabIndex={0}
          aria-label={t("Resize task detail panel")}
          aria-orientation="vertical"
          aria-valuemin={Math.min(MIN_PANEL_WIDTH, clampPanelWidth(MAX_PANEL_WIDTH))}
          aria-valuemax={clampPanelWidth(MAX_PANEL_WIDTH)}
          aria-valuenow={panelWidth}
          onPointerDown={startPanelResize}
          onKeyDown={resizePanelByKeyboard}
          className={clsx(
            'group absolute left-0 top-0 z-20 h-full w-5 -translate-x-2.5 cursor-col-resize touch-none focus:outline-none focus:ring-2 focus:ring-accent/35',
            resizingPanel ? 'bg-accent/10' : 'bg-transparent',
          )}
        >
          <span
            aria-hidden="true"
            className={clsx(
              'absolute left-1/2 top-0 h-full w-px -translate-x-1/2 transition-colors',
              resizingPanel ? 'bg-accent/70' : 'bg-border-subtle group-hover:bg-accent/45',
            )}
          />
        </button>
        <div className="flex min-h-14 flex-wrap items-center gap-2 px-4 pb-1 pt-2 sm:px-5">
          <div className="order-2 w-full sm:order-none sm:w-auto">
            <StatusBadge task={task} />
          </div>

          <div className="min-w-0 flex-1">
            {renaming ? (
              <div className="flex items-center gap-1.5">
                <input
                  autoFocus
                  value={newName}
                  onChange={event => setNewName(event.target.value)}
                  onKeyDown={event => {
                    if (event.key === 'Enter') void handleRename()
                    if (event.key === 'Escape') {
                      setRenaming(false)
                      setNewName(displayName)
                    }
                  }}
                  title={t("New task name")}
                  className="touch-input w-full rounded-md border border-border-subtle bg-surface-overlay px-2.5 py-1.5 text-sm text-txt-primary outline-none focus:border-border"
                />
                <button
                  type="button"
                  onClick={() => void handleRename()}
                  title={t("Save name")}
                  aria-label={t("Save task name")}
                  className="touch-target inline-flex h-11 w-11 items-center justify-center rounded-md text-txt-secondary transition-colors hover:bg-surface-overlay hover:text-txt-primary sm:h-8 sm:w-8"
                >
                  <Check className="h-3.5 w-3.5" />
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setRenaming(false)
                    setNewName(displayName)
                  }}
                  title={t("Cancel")}
                  aria-label={t("Cancel task rename")}
                  className="touch-target inline-flex h-11 w-11 items-center justify-center rounded-md text-txt-tertiary transition-colors hover:bg-surface-overlay hover:text-txt-primary sm:h-8 sm:w-8"
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              </div>
            ) : (
              <div className="flex items-center gap-2">
                <span className="min-w-0 select-text text-base font-semibold tracking-tight text-txt-primary [overflow-wrap:anywhere]">{displayName}</span>
                <button
                  type="button"
                  onClick={() => setRenaming(true)}
                  disabled={task.status === 'running' || task.status === 'queued' || task.status === 'unavailable'}
                  title={t("Rename task")}
                  aria-label={t("Rename task")}
                  className="touch-target inline-flex h-11 w-11 shrink-0 items-center justify-center rounded-md text-txt-tertiary transition-colors hover:bg-surface-overlay hover:text-txt-primary sm:h-8 sm:w-8"
                >
                  <Pencil className="h-3 w-3" />
                </button>
              </div>
            )}
          </div>

          <button
            ref={closeButtonRef}
            type="button"
            onClick={requestClose}
            className="touch-target inline-flex h-11 w-11 shrink-0 items-center justify-center rounded-md text-txt-tertiary transition-colors hover:bg-surface-overlay hover:text-txt-primary sm:h-8 sm:w-8"
            title={t("Close")}
            aria-label={t("Close task details")}
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="border-b border-border-subtle px-4 pb-2 pt-1 sm:px-5">
          <div role="tablist" aria-label={t("Task detail sections")} className="panel-tabs">
            {tabs.map(({ key, label, icon: Icon }) => (
              <button
                key={key}
                type="button"
                id={`task-detail-tab-${key}`}
                role="tab"
                aria-selected={tab === key}
                aria-controls={`task-detail-panel-${key}`}
                tabIndex={tab === key ? 0 : -1}
                onClick={() => setTab(key)}
                onKeyDown={event => {
                  if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return
                  event.preventDefault()
                  const currentIndex = tabs.findIndex(item => item.key === key)
                  const nextIndex = event.key === 'Home'
                    ? 0
                    : event.key === 'End'
                      ? tabs.length - 1
                      : (currentIndex + (event.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length
                  const nextTab = tabs[nextIndex].key
                  setTab(nextTab)
                  panelRef.current?.querySelector<HTMLElement>(`#task-detail-tab-${nextTab}`)?.focus()
                }}
                className="touch-target panel-tab"
              >
                <Icon className="h-3.5 w-3.5" />
                <span>{t(label)}</span>
              </button>
            ))}
          </div>
        </div>

        <div
          hidden={tab !== 'info'}
          id="task-detail-panel-info"
          role="tabpanel"
          aria-labelledby="task-detail-tab-info"
          className="task-detail-body min-h-0 flex-1 overflow-y-auto p-4 sm:px-5"
        >
          <InfoTab key={task.task_identity || `${task.dir}:${task.created_at}`} task={task} active={tab === 'info'} />
        </div>
        {tab !== 'info' && <div
          key={tab}
          id={`task-detail-panel-${tab}`}
          role="tabpanel"
          aria-labelledby={`task-detail-tab-${tab}`}
          className="task-detail-body min-h-0 flex-1 overflow-y-auto p-4 sm:px-5"
        >
          {tab === 'config' && <ConfigTab task={task} />}
          {tab === 'notes' && (
            <div className="flex min-h-full flex-col gap-3">
              {notesConflict && (
                <fieldset className="space-y-2">
                  <legend className="mb-2 text-sm font-medium text-txt-primary">{t('Resolve note changes')}</legend>
                  <p role="status" className="text-xs text-txt-secondary">{t('Another editor saved changes. Choose a version or edit your draft to merge.')}</p>
                  <label className="flex cursor-pointer items-center gap-2 text-sm text-txt-primary">
                    <input type="radio" name="note-version" checked={notesConflict === 'saved'} disabled={saving}
                      onChange={() => chooseNoteVersion('saved')} />
                    {t('Saved version')}
                  </label>
                  <pre className="max-h-40 select-text overflow-auto whitespace-pre-wrap break-words border-l-2 border-border pl-4 font-sans text-sm text-txt-secondary">{notesBaseRef.current || t('(empty)')}</pre>
                  <label className="flex cursor-pointer items-center gap-2 pt-2 text-sm text-txt-primary">
                    <input type="radio" name="note-version" checked={notesConflict === 'draft'} disabled={saving}
                      onChange={() => chooseNoteVersion('draft')} />
                    {t('My draft')}
                  </label>
                  {mergedPreview !== null && (
                    <label className="flex cursor-pointer items-center gap-2 text-sm text-txt-primary">
                      <input type="radio" name="note-version" checked={notesConflict === 'merged'} disabled={saving}
                        onChange={() => chooseNoteVersion('merged')} />
                      {t('Combine separate edits')}
                    </label>
                  )}
                </fieldset>
              )}
              <label htmlFor="task-notes" className="text-sm font-medium text-txt-primary">{t('My notes')}</label>
              <textarea
                id="task-notes"
                value={displayedNotes}
                onKeyDown={event => {
                  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's' && !event.nativeEvent.isComposing) {
                    event.preventDefault()
                    if (!saving && notesDirty && notesConflict !== 'choose') void handleSaveNotes()
                  }
                }}
                onChange={event => {
                  notesDraftRevisionRef.current += 1
                  notesSaveIdRef.current = undefined
                  setNotes(event.target.value)
                  if (notesConflict) {
                    setMergedPreview(null)
                    setNotesConflict('draft')
                  }
                  setNotesDirty(saving || !!notesConflict || event.target.value !== notesBaseRef.current)
                  setNotesSaved(false)
                }}
                placeholder={t("Add notes...")}
                aria-label={t("Task notes")}
                className={clsx('min-h-[152px] resize-y rounded-none border border-border-subtle bg-surface-base p-3 text-sm leading-relaxed text-txt-primary placeholder:text-txt-secondary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/50',
                  records ? 'h-48 shrink-0' : 'flex-1')}
              />
              {notesSaveError && (
                <div role="alert" className="rounded-md border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs text-rose-700 dark:text-rose-300">
                  {notesSaveError}
                </div>
              )}
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span role="status" className="text-xs text-txt-secondary">{notesSaveError || notesConflict ? '' : notesDirty ? t("Unsaved changes") : notesSaved ? t("Saved") : ''}</span>
                <ActionButton
                  onClick={() => void handleSaveNotes()}
                  disabled={saving || !notesDirty || notesConflict === 'choose'}
                  variant="primary"
                  icon={saving ? <Loader2 className="h-3.5 w-3.5 motion-safe:animate-spin" /> : notesConflict === 'saved' ? <Check className="h-3.5 w-3.5" /> : <Save className="h-3.5 w-3.5" />}
                >
                  {saving ? (notesConflict === 'saved' ? t('Loading...') : t('Saving...')) : notesActionLabel}
                </ActionButton>
              </div>
              {records && <ScriptRecords records={records} />}
            </div>
          )}
          {tab === 'queue' && (
            <div className="space-y-4">
              <section className="space-y-3 border-b border-border-subtle pb-4" aria-labelledby="task-gpu-queue-heading">
                <div className="space-y-1">
                  <h3 id="task-gpu-queue-heading" className="text-sm font-semibold text-txt-primary">{t('GPU Queue')}</h3>
                  <p className="text-xs leading-5 text-txt-secondary">{t('Choose where this task gets its GPU Queue rule. A CLI rule still applies only to that run.')}</p>
                </div>
                <div role="radiogroup" aria-label={t('Task GPU Queue')} className="grid gap-2 sm:grid-cols-2">
                  <button
                    type="button"
                    role="radio"
                    aria-checked={gpuQueueMode === 'inherit'}
                    onClick={() => {
                      setGpuQueueMode('inherit')
                      markGpuQueueDirty()
                    }}
                    className={clsx(
                      'group min-h-[78px] border px-3 py-2.5 text-left transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/50',
                      gpuQueueMode === 'inherit'
                        ? 'border-accent bg-accent/8 text-txt-primary'
                        : 'border-border-subtle bg-surface-base text-txt-secondary hover:border-accent/50 hover:text-txt-primary',
                    )}
                  >
                    <span className="flex items-start gap-2.5">
                      <Globe2 className={clsx('mt-0.5 h-4 w-4 shrink-0', gpuQueueMode === 'inherit' ? 'text-accent' : 'text-txt-secondary')} aria-hidden="true" />
                      <span className="min-w-0 flex-1">
                        <span className="block text-sm font-semibold">{t('Use project default')}</span>
                        <span className="mt-1 block text-xs leading-4 text-txt-secondary">{t('Use the rule saved in the sidebar GPU Queue settings.')}</span>
                      </span>
                      {gpuQueueMode === 'inherit' && <Check className="mt-0.5 h-4 w-4 shrink-0 text-accent" aria-hidden="true" />}
                    </span>
                  </button>
                  <button
                    type="button"
                    role="radio"
                    aria-checked={gpuQueueMode === 'custom'}
                    onClick={() => {
                      setGpuQueueMode('custom')
                      markGpuQueueDirty()
                    }}
                    className={clsx(
                      'group min-h-[78px] border px-3 py-2.5 text-left transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/50',
                      gpuQueueMode === 'custom'
                        ? 'border-accent bg-accent/8 text-txt-primary'
                        : 'border-border-subtle bg-surface-base text-txt-secondary hover:border-accent/50 hover:text-txt-primary',
                    )}
                  >
                    <span className="flex items-start gap-2.5">
                      <SlidersHorizontal className={clsx('mt-0.5 h-4 w-4 shrink-0', gpuQueueMode === 'custom' ? 'text-accent' : 'text-txt-secondary')} aria-hidden="true" />
                      <span className="min-w-0 flex-1">
                        <span className="block text-sm font-semibold">{t('Set a rule for this task')}</span>
                        <span className="mt-1 block text-xs leading-4 text-txt-secondary">{t('Keep this task independent from the project default.')}</span>
                      </span>
                      {gpuQueueMode === 'custom' && <Check className="mt-0.5 h-4 w-4 shrink-0 text-accent" aria-hidden="true" />}
                    </span>
                  </button>
                </div>
                {gpuQueueMode === 'custom' && (
                  <label className="block space-y-1">
                    <span className="text-xs font-medium text-txt-secondary">{t('GPU Queue rule')}</span>
                    <input
                      value={gpuQueueRule}
                      onChange={event => {
                        setGpuQueueRule(event.target.value)
                        markGpuQueueDirty()
                      }}
                      placeholder="1-8-70-15-2 or off"
                      aria-label={t('GPU Queue rule')}
                      className={clsx(
                        'touch-input min-h-11 w-full border bg-surface-base px-2.5 py-1.5 font-mono text-sm text-txt-primary placeholder:text-txt-secondary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/50 sm:min-h-9',
                        gpuQueueValidationMessage ? 'border-rose-400' : 'border-border',
                      )}
                    />
                    <p className="text-xs leading-5 text-txt-secondary">{t('Format: GPUs-free GiB-idle %-stable seconds-timeout hours. Type off to bypass the queue.')}</p>
                  </label>
                )}
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span role="status" className="text-xs text-txt-secondary">
                    {!gpuQueueDirty && gpuQueueMode === 'inherit'
                      ? t('Using the project GPU Queue default.')
                      : !gpuQueueDirty && gpuQueueRule.trim().toLowerCase() === 'off'
                          ? t('Queue bypassed for this task.')
                        : gpuQueueDirty
                          ? t('Unsaved changes')
                          : gpuQueueSaveStatus === 'saved' ? t('Saved') : ''}
                  </span>
                  <ActionButton
                    onClick={() => void handleSaveGpuQueue()}
                    disabled={gpuQueueSaveDisabled}
                    title={gpuQueueValidationMessage || t('Save GPU Queue rule')}
                    variant={gpuQueueSaveStatus === 'saved' && !gpuQueueDirty ? 'secondary' : 'primary'}
                    icon={saving
                      ? <Loader2 className="h-3.5 w-3.5 motion-safe:animate-spin" />
                      : gpuQueueSaveStatus === 'saved'
                        ? <CheckCircle2 className="h-3.5 w-3.5" />
                        : <Save className="h-3.5 w-3.5" />}
                  >
                    {gpuQueueSaveButtonLabel}
                  </ActionButton>
                </div>
                <div role={gpuQueueFeedback ? 'alert' : 'status'} className="text-xs">
                  {gpuQueueFeedback ? (
                    <span className={clsx(
                      'inline-flex items-start gap-1.5 [overflow-wrap:anywhere]',
                      gpuQueueFeedbackIsError ? 'text-rose-700 dark:text-rose-300' : 'text-txt-secondary',
                    )}>
                      <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                      {gpuQueueFeedback}
                    </span>
                  ) : null}
                </div>
              </section>
            </div>
          )}

          {tab === 'env' && (
            <div className="flex flex-col gap-3">

              <div className="space-y-1">
                <h3 className="text-sm font-semibold text-txt-primary">{t("Environment Variables")}</h3>
                <p className="text-xs leading-5 text-txt-secondary">{t("These variables override the project defaults for future runs. The script can still change them during a run.")}</p>
              </div>

              {envPairs.length > 0 && (
                <div className="hidden grid-cols-[minmax(0,2fr)_minmax(0,3fr)_36px] gap-2 px-0.5 text-xs font-medium text-txt-secondary sm:grid">
                  <span>{t("Key")}</span>
                  <span>{t("Value")}</span>
                  <span className="sr-only">{t("Actions")}</span>
                </div>
              )}

              {envPairs.length === 0 && (
                <div className="px-3 py-8 text-center text-xs text-txt-secondary">
                  {t("No environment variables")}
                </div>
              )}

              {envPairs.map(pair => {
                const normalizedKey = pair.key.trim()
                const keyHasError = (!normalizedKey && pair.value.trim())
                  || duplicateEnvKeys.has(normalizedKey)
                  || Boolean(normalizedKey && !ENV_NAME_PATTERN.test(normalizedKey))

                return (
                <div key={pair.id} className="grid grid-cols-[minmax(0,1fr)_44px] items-start gap-2 border-b border-border-subtle pb-4 sm:grid-cols-[minmax(0,2fr)_minmax(0,3fr)_36px] sm:border-0 sm:pb-0">
                  <label className="min-w-0 space-y-1">
                    <span className="text-xs font-medium text-txt-secondary sm:hidden">{t("Key")}</span>
                    <input
                      ref={node => { envKeyInputRefs.current[pair.id] = node }}
                      value={pair.key}
                      onChange={event => {
                        setEnvPairs(current => current.map(envPair => (
                          envPair.id === pair.id ? { ...envPair, key: event.target.value } : envPair
                        )))
                        markEnvDirty()
                      }}
                      placeholder={t("KEY")}
                      aria-label={t("Environment variable key")}
                      aria-invalid={Boolean(keyHasError)}
                      aria-describedby={keyHasError ? 'task-env-feedback' : undefined}
                      className={clsx(
                        'touch-input min-h-11 min-w-0 w-full rounded-none border bg-surface-base px-2.5 py-1.5 font-mono text-xs text-txt-primary placeholder:text-txt-secondary transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/50 sm:min-h-9',
                        keyHasError ? 'border-rose-400' : 'border-border',
                      )}
                    />
                  </label>
                  <label className="col-start-1 row-start-2 min-w-0 space-y-1 sm:col-auto sm:row-auto">
                    <span className="text-xs font-medium text-txt-secondary sm:hidden">{t("Value")}</span>
                    <input
                      value={pair.value}
                      onChange={event => {
                        setEnvPairs(current => current.map(envPair => (
                          envPair.id === pair.id ? { ...envPair, value: event.target.value } : envPair
                        )))
                        markEnvDirty()
                      }}
                      placeholder={t("value")}
                      aria-label={t("Environment variable value")}
                      className="touch-input min-h-11 min-w-0 w-full rounded-none border border-border bg-surface-base px-2.5 py-1.5 font-mono text-xs text-txt-primary placeholder:text-txt-secondary transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/50 sm:min-h-9"
                    />
                  </label>
                  <button
                    type="button"
                    onClick={() => {
                      setEnvPairs(current => current.filter(envPair => envPair.id !== pair.id))
                      markEnvDirty()
                    }}
                    className="touch-target col-start-2 row-start-1 inline-flex h-11 w-11 items-center justify-center rounded-none text-txt-secondary transition-colors hover:bg-rose-500/10 hover:text-rose-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-rose-400/50 dark:hover:text-rose-300 sm:col-auto sm:row-auto sm:h-9 sm:w-9"
                    title={t("Remove variable")}
                    aria-label={t('Remove {{name}}', { name: pair.key.trim() || t("environment variable") })}
                  >
                    <X className="h-3.5 w-3.5" />
                  </button>
                </div>
                )
              })}

              <div className="sticky bottom-0 flex flex-wrap items-center justify-between gap-2 border-t border-border-subtle bg-surface-raised py-3">
                <ActionButton
                  onClick={addEnvPair}
                  variant="secondary"
                  icon={<Plus className="h-3.5 w-3.5" />}
                  aria-label={t("Add environment variable")}
                >
                  {t("Add variable")}
                </ActionButton>
                <ActionButton
                  onClick={() => void handleSaveEnv()}
                  disabled={envSaveDisabled}
                  title={envSaveTitle}
                  variant={envSaveStatus === 'saved' && !envDirty ? 'secondary' : 'primary'}
                  className={envSaveStatus === 'saved' && !envDirty ? 'disabled:!opacity-100' : undefined}
                  icon={saving
                    ? <Loader2 className="h-3.5 w-3.5 motion-safe:animate-spin" />
                    : envSaveStatus === 'saved'
                      ? <CheckCircle2 className="h-3.5 w-3.5" />
                      : <Save className="h-3.5 w-3.5" />}
                >
                  {envSaveButtonLabel}
                </ActionButton>
              </div>

              <div id="task-env-feedback" role={envFeedback ? 'alert' : 'status'} className="text-xs">
                {envFeedback ? (
                  <span className={clsx(
                    'inline-flex items-start gap-1.5 [overflow-wrap:anywhere]',
                    envFeedbackIsError ? 'text-rose-700 dark:text-rose-300' : 'text-txt-secondary',
                  )}>
                    <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                    {envFeedback}
                  </span>
                ) : envDirty ? (
                  <span className="text-amber-700 dark:text-amber-300">{t("Unsaved changes")}</span>
                ) : null}
              </div>
            </div>
          )}
        </div>}
        </div>
      </div>
      <ConfirmDialog
        open={discardConfirmOpen}
        title={t("Discard changes?")}
        description={t("Unsaved task details will be lost.")}
        confirmLabel={t("Discard")}
        confirmVariant="danger"
        onConfirm={() => {
          setDiscardConfirmOpen(false)
          clearTaskDetailDraft(task.name)
          onClose()
        }}
        onCancel={() => setDiscardConfirmOpen(false)}
      />
    </>
  )
}

function isShellTask(task: Task) {
  return task.task_kind === 'shell'
}

function getTaskMode(task: Task): string {
  return isShellTask(task) ? 'shell' : 'python'
}

function formatScalarValue(value: unknown): string {
  if (value === null || value === undefined || value === '') {
    return '(none)'
  }
  return String(value)
}

function formatDurationSeconds(value: number | null | undefined): string {
  return typeof value === 'number' && Number.isFinite(value) ? `${value.toFixed(3)}s` : '(none)'
}

function formatRunDuration(
  value: number | null | undefined,
  start: string | number | null | undefined,
  finish: string | number | null | undefined,
): string {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return formatDurationSeconds(value)
  }

  const startMillis = parseTaskTimestampMillis(start)
  const finishMillis = parseTaskTimestampMillis(finish)
  if (startMillis === null || finishMillis === null || finishMillis < startMillis) {
    return '(none)'
  }

  return formatDurationSeconds((finishMillis - startMillis) / 1000)
}

function formatTimestampValue(value: string | number | null | undefined): string {
  if (value === null || value === undefined || value === '') return '(none)'
  if (typeof value === 'number' || /^\d+(?:\.\d+)?$/.test(String(value).trim())) {
    const millis = parseTaskTimestampMillis(value)
    return millis === null ? String(value) : new Date(millis).toLocaleString()
  }
  return String(value).replace(/^(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})$/, '$1 $2:$3:$4')
}

function formatRecordValue(value: unknown): string {
  if (value === null || value === undefined) {
    return '(empty)'
  }
  if (typeof value !== 'object') {
    return String(value)
  }
  if (Array.isArray(value)) {
    return value.length > 0 ? yamlStringify(value).trim() : '(empty)'
  }
  return Object.keys(value as Record<string, unknown>).length > 0
    ? yamlStringify(value as Record<string, unknown>).trim()
    : '(empty)'
}

function buildRunEntries(task: Task) {
  const totalRuns = Math.max(
    task.start_times?.length ?? 0,
    task.finish_times?.length ?? 0,
    task.pids?.length ?? 0,
    task.durations?.length ?? 0,
    task.exit_codes?.length ?? 0,
    task.source_states?.length ?? 0,
    task.run_environments?.length ?? 0,
    task.run_statuses?.length ?? 0,
    task.records?.length ?? 0,
  )

  return Array.from({ length: totalRuns }, (_, index) => ({
    index: index + 1,
    start: task.start_times?.[index] || '',
    finish: task.finish_times?.[index] || '',
    pid: task.pids?.[index],
    duration: task.durations?.[index],
    exitCode: task.exit_codes?.[index],
    source: task.source_states?.[index] || '',
    environment: task.run_environments?.[index],
    status: task.run_statuses?.[index] || '',
    record: task.records?.[index],
    recordText: formatRecordValue(task.records?.[index]),
  }))
}

function gpuAssignmentLabel(task: Task): string {
  const assignment = task._gpu_assignment
  const assigned = assignment?.gpu_ids?.length
    ? assignment.gpu_ids.join(',')
    : assignment?.env?.PYRUNS_ASSIGNED_GPUS || task.env?.PYRUNS_ASSIGNED_GPUS || ''
  const visible = assignment?.cuda_visible_devices
    || assignment?.env?.CUDA_VISIBLE_DEVICES
    || task.env?.CUDA_VISIBLE_DEVICES
    || ''
  if (assigned && visible && assigned !== visible) {
    return `GPU ${assigned} | CUDA_VISIBLE_DEVICES=${visible}`
  }
  if (assigned) return `GPU ${assigned}`
  if (visible) return `CUDA_VISIBLE_DEVICES=${visible}`
  return ''
}

function InfoValueRow({
  label,
  value,
  copyLabel,
  detail,
  mono = false,
}: {
  label: string
  value: string
  copyLabel?: string
  detail?: string
  mono?: boolean
}) {
  useTranslation()
  return (
    <div className="task-detail-value-row grid grid-cols-[88px_minmax(0,1fr)] items-start gap-3 py-1.5 sm:grid-cols-[112px_minmax(0,1fr)]">
      <span className="text-xs leading-6 text-txt-secondary">{t(label)}</span>
      <div className="flex min-w-0 items-start gap-2">
        <div className="min-w-0 flex-1">
          <div className={clsx('whitespace-pre-wrap text-xs leading-6 text-txt-primary [overflow-wrap:anywhere]', mono && 'font-mono')}>
            {value === '(none)' || value === '(empty)' ? t(value) : value}
          </div>
          {detail && <div className="mt-0.5 whitespace-pre-wrap font-mono text-2xs leading-5 text-txt-secondary [overflow-wrap:anywhere]">{detail}</div>}
        </div>
        {copyLabel && value !== '(none)' && (
          <CopyButton value={[value, detail].filter(Boolean).join('\n')} label={t(copyLabel)} size="xs" />
        )}
      </div>
    </div>
  )
}

function RunMetric({ label, value, detail, copyLabel, mono, fullWidth }: {
  label: string; value: string; detail?: string; copyLabel?: string; mono?: boolean; fullWidth?: boolean
}) {
  useTranslation()
  return (
    <div className={clsx('relative min-w-0', fullWidth && 'col-span-full', copyLabel && 'pr-11 sm:pr-7')}>
      <dt className="text-xs text-txt-secondary">{t(label)}</dt>
      <dd className="mt-1 text-xs leading-5">
        <span className={clsx('whitespace-pre-wrap font-medium tabular-nums text-txt-primary [overflow-wrap:anywhere]', mono && 'font-mono')}>
          {value === '(none)' || value === '(empty)' ? t(value) : value}
          {detail && <span className="block font-mono text-2xs font-normal text-txt-secondary">{detail}</span>}
        </span>
        {copyLabel && <CopyButton value={[value, detail].filter(Boolean).join('\n')} label={copyLabel} size="xs" className="absolute right-0 top-0" />}
      </dd>
    </div>
  )
}

function RunEnvironmentRows({ environment }: { environment?: RunEnvironment | null }) {
  useTranslation()
  if (!environment) {
    return <div className="py-2 text-xs text-txt-secondary">{t("Environment was not recorded for this run.")}</div>
  }
  const groups = new Map<string, number[]>()
  for (const gpu of environment.gpus) {
    const capacity = gpu.memory_total_mb != null && gpu.memory_total_mb > 0
      ? ` · ${(gpu.memory_total_mb / 1024).toFixed(0)} GiB`
      : ''
    const label = `${gpu.name}${capacity}`
    groups.set(label, [...(groups.get(label) || []), gpu.index])
  }
  const devices = [...groups].map(([label, indexes]) =>
    `${indexes.length} × ${label} · GPU ${indexes.join(', ')}`,
  ).join('\n')
  const scope = { assigned: t("Assigned"), visible: t("Visible"), detected: t("Detected"), disabled: t("Disabled") }[environment.gpu_scope]
  let gpuValue = environment.gpu_scope === 'disabled'
    ? t("No visible CUDA GPUs")
    : environment.gpu_status !== 'ok'
      ? t("GPU information unavailable")
      : devices ? `${scope}: ${devices}` : t("No NVIDIA GPUs detected")
  if (environment.gpu_status !== 'ok' && environment.assigned_gpu_ids.length) {
    gpuValue += ` · ${t('Assigned GPU {{ids}}', { ids: environment.assigned_gpu_ids.join(', ') })}`
  }
  const visibility = environment.cuda_visible_devices != null
    ? `CUDA_VISIBLE_DEVICES=${environment.cuda_visible_devices || '(empty)'}`
    : t("CUDA visibility unrestricted")
  const rows = [
    ['Host', environment.host],
    ['System', environment.system],
    ['GPU', gpuValue],
    ['Launcher', [environment.launcher, environment.conda_env && `Conda: ${environment.conda_env}`].filter(Boolean).join(' · ')],
  ]
  return <dl className="task-detail-environment grid grid-cols-1 gap-x-5 gap-y-3 rounded-md border border-border-subtle bg-surface-base p-3">{rows.map(([label, value]) => (
    <RunMetric
      key={label}
      label={t(label)}
      value={value || t("Not recorded")}
      detail={label === 'GPU' ? visibility : undefined}
      mono={label === 'Launcher'}
      fullWidth={label === 'GPU' || label === 'Launcher'}
      copyLabel={value ? t('Copy {{label}}', { label: t(label) }) : undefined}
    />
  ))}</dl>
}

function RunElapsedMetric({ label, start, active, reportedAt }: {
  label: string; start: number | null; active: boolean; reportedAt?: number | null
}) {
  const now = useLiveTime(active && start !== null && reportedAt === undefined)
  const end = reportedAt === undefined ? now : reportedAt
  return <RunMetric label={label} value={start === null || end === null ? '(none)' : formatElapsedDuration((end - start) / 1000)} />
}

function InfoTab({ task, active }: { task: Task; active: boolean }) {
  useTranslation()
  const runs = useMemo(() => buildRunEntries(task), [task])
  const [openRunIndexes, setOpenRunIndexes] = useState<Set<number>>(
    () => new Set(),
  )
  const previousRunTaskRef = useRef(task.name)
  useEffect(() => {
    const taskChanged = previousRunTaskRef.current !== task.name
    if (taskChanged) {
      setOpenRunIndexes(new Set<number>())
    }
    previousRunTaskRef.current = task.name
  }, [task.name])

  const live = task.status === 'running' || task.status === 'queued'
  const fromOtherDevice = task.task_storage === 'remote'
  const gpuWait = task.status === 'queued' ? task.gpu_wait : null

  const overview: [string, string][] = [
    ['Created', formatTimestampValue(task.created_at)],
    ['Mode', t(isShellTask(task) ? 'Shell' : 'Python')],
    ['Recorded Runs', String(runs.length)],
  ]

  const queuedRunIndex = Number(task.gpu_wait?.run_index || 0)
  const displayedRunIndex = task.status === 'queued'
    ? Math.max(1, queuedRunIndex || (task.run_index > runs.length ? task.run_index : runs.length + 1))
    : task.status === 'running'
      ? Math.max(1, task.run_index || runs.length)
      : runs.length
  const displayedRun = displayedRunIndex > 0 ? runs[displayedRunIndex - 1] : undefined
  const launchMatchesRun = Boolean(
    task.launch_command
    && (!task.launch_run_index || task.launch_run_index === displayedRunIndex),
  )
  const runStartMillis = task.status === 'queued'
    ? parseTaskTimestampMillis(task.queued_at)
    : (launchMatchesRun ? parseTaskTimestampMillis(task.launch_started_at) : null)
      ?? parseTaskTimestampMillis(displayedRun?.start)
  const displayedStart = task.status === 'queued'
    ? formatTimestampValue(task.queued_at ?? task.gpu_wait?.started_at)
    : formatTimestampValue(displayedRun?.start)
  const running = task.status === 'running'
  const gpuLabel = running ? gpuAssignmentLabel(task) : ''
  const configuredCommand = formatStoredCommand(task.cmd)
  const command = launchMatchesRun ? String(task.launch_command) : configuredCommand
  const commandLabel = launchMatchesRun
    ? t("Launch Command")
    : Array.isArray(task.cmd)
      ? t("Configured argv")
      : t("Configured Command")
  const executionWorkdir = launchMatchesRun ? task.launch_workdir : task.workdir
  const shell = [task.shell_kind, task.shell_executable].filter(Boolean).join(' | ')
  const taskScript = isShellTask(task) ? task.config_file : task.script
  const usesShellSnapshot = isShellTask(task) && launchMatchesRun && command.includes('.pyruns-input-')
  const executionRows: [string, string, string?][] = [
    ...(taskScript ? [[isShellTask(task) ? 'Config' : 'Script', taskScript, 'Copy script path'] as [string, string, string]] : []),
    ...(executionWorkdir ? [['Working Directory', executionWorkdir, 'Copy working directory'] as [string, string, string]] : []),
  ]
  const launchRows: [string, string, string?][] = [
    ...(shell ? [['Shell', shell, 'Copy shell information'] as [string, string, string]] : []),
    ...(task.command_mode && task.command_mode !== getTaskMode(task) ? [['Command Mode', task.command_mode] as [string, string]] : []),
    ...(running && task.runner_host ? [['Runner Host', task.runner_host, 'Copy runner host'] as [string, string, string]] : []),
    ...(running && task.runner_id ? [['Runner ID', task.runner_id, 'Copy runner ID'] as [string, string, string]] : []),
    ...(running && task.lease_until ? [['Lease Until', formatTimestampValue(task.lease_until)] as [string, string]] : []),
  ]

  return (
    <div className="task-detail-info space-y-3">
      <TaskExecutionInfo task={task} showRecordedHost={false} />
      {live && displayedRunIndex > 0 && (
        <section className="space-y-2" aria-labelledby="task-current-run-heading">
          <h3 id="task-current-run-heading" className="text-sm font-semibold text-txt-primary">
            {task.status === 'running' ? t("Current Run") : t("Scheduled Run")}
          </h3>
          <dl className="grid grid-cols-[repeat(auto-fit,minmax(132px,1fr))] gap-x-6 gap-y-4 py-1">
            <RunMetric label="Run" value={`#${displayedRunIndex}`} />
            <RunMetric label="Status" value={t(taskStatusLabel(task))} />
            <RunMetric label="Started" value={displayedStart} />
            {!gpuWait && <RunElapsedMetric
              label={running ? 'Elapsed' : 'Waited'}
              start={runStartMillis}
              active={active}
              reportedAt={fromOtherDevice ? parseTaskTimestampMillis(task.lease_heartbeat) : undefined}
            />}
            <RunMetric label="PID" value={formatScalarValue(displayedRun?.pid)} />
            {gpuLabel && <RunMetric label="GPU" value={gpuLabel} />}
          </dl>
        </section>
      )}

      {gpuWait && (
        <GPUWaitSummary wait={gpuWait} live={!fromOtherDevice} active={active} />
      )}

      <section className="space-y-2" aria-labelledby="task-overview-heading">
        <h3 id="task-overview-heading" className="text-sm font-semibold text-txt-primary">{t("Task")}</h3>
        <dl className="task-detail-overview gap-x-5 gap-y-3 rounded-md border border-border-subtle bg-surface-base p-3">
          {overview.map(([label, value]) => <RunMetric key={label} label={t(label)} value={value} />)}
        </dl>
        <div className="pt-1">
          <InfoValueRow label={t("Directory")} value={task.dir} mono copyLabel={t("Copy task directory")} />
          {task._load_error && <InfoValueRow label={t("Load Error")} value={task._load_error} />}
        </div>
      </section>

      {(displayedRunIndex > 0 || live) && (
        <section className="space-y-2" aria-label={t("Run environment")}>
          <div className="flex items-center justify-between gap-2">
            <h3 className="text-sm font-semibold text-txt-primary">{t("Run Environment")}</h3>
            {displayedRunIndex > 0 && <span className="text-xs tabular-nums text-txt-secondary">{t('Run #{{index}}', { index: displayedRunIndex })}</span>}
          </div>
          <div>
            {task.status === 'queued' ? (
              <div className="py-3 text-xs text-txt-secondary">{t("Environment will be recorded when this run starts.")}</div>
            ) : <RunEnvironmentRows environment={displayedRun?.environment} />}
          </div>
        </section>
      )}

      <section className="space-y-2" aria-labelledby="task-execution-heading">
        <h3 id="task-execution-heading" className="text-sm font-semibold text-txt-primary">{t("Execution")}</h3>
        {executionRows.map(([label, value, copyLabel]) => (
          <InfoValueRow key={label} label={label} value={value} copyLabel={copyLabel} mono />
        ))}
        {(command || launchRows.length > 0) && (
          <details className="group rounded-md border border-border-subtle bg-surface-base">
            <summary className="flex min-h-11 cursor-pointer list-none items-center gap-2 rounded-md px-3 text-xs font-medium text-txt-primary hover:bg-surface-overlay">
              <ChevronDown aria-hidden="true" className="size-3.5 -rotate-90 group-open:rotate-0" />
              {t('Launch details')}
            </summary>
            <div className="border-t border-border-subtle px-3 pb-2">
              {command && (
                <div className="py-2">
                  <div className="flex items-center justify-between gap-2 text-xs font-medium text-txt-secondary">
                    {commandLabel}
                    <CopyButton value={command} label={t('Copy {{label}}', { label: commandLabel })} size="xs" />
                  </div>
                  {usesShellSnapshot && <p className="my-1 text-xs text-txt-secondary">{t('The runner executed a snapshot of {{file}} captured at launch.', { file: taskScript })}</p>}
                  <pre className="max-h-56 overflow-auto whitespace-pre-wrap [overflow-wrap:anywhere] font-mono text-xs leading-relaxed text-txt-primary">{command}</pre>
                </div>
              )}
              {launchRows.map(([label, value, copyLabel]) => (
                <InfoValueRow key={label} label={label} value={value} copyLabel={copyLabel} mono={label === 'Runner ID' || label === 'Shell'} />
              ))}
            </div>
          </details>
        )}
      </section>

      <section className="space-y-2" aria-labelledby="task-history-heading">
        <h3 id="task-history-heading" className="text-sm font-semibold text-txt-primary">{t("Run History")}</h3>
        {runs.length === 0 ? (
          <div className="px-0.5 py-2 text-xs text-txt-secondary">
            {t("No runs recorded yet.")}
          </div>
        ) : (
          <div>
            {runs.map(run => (
              <details
                key={run.index}
                open={openRunIndexes.has(run.index)}
                onToggle={event => {
                  const isOpen = event.currentTarget.open
                  setOpenRunIndexes(current => {
                    const next = new Set(current)
                    if (isOpen) {
                      next.add(run.index)
                    } else {
                      next.delete(run.index)
                    }
                    return next
                  })
                }}
                className="group border-b border-border-subtle last:border-b-0 [content-visibility:auto] [contain-intrinsic-size:48px]"
              >
                <summary className="flex min-h-11 cursor-pointer list-none items-center gap-2 py-2 text-xs transition-colors hover:bg-surface-overlay focus:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent/35">
                  <ChevronDown className="h-3.5 w-3.5 shrink-0 -rotate-90 text-txt-secondary transition-transform group-open:rotate-0" />
                  <span className="font-medium text-txt-primary">{t('Run #{{index}}', { index: run.index })}</span>
                  <span className="text-txt-secondary">{run.status || (run.index === task.run_index ? task.status : '')}</span>
                  <span className="ml-auto tabular-nums text-txt-secondary">{formatRunDuration(run.duration, run.start, run.finish)}</span>
                </summary>
                <div className="mb-3 ml-1.5 border-l border-border-subtle py-1 pl-4">
                  <InfoValueRow label={t("Start")} value={formatScalarValue(run.start)} />
                  <InfoValueRow label={t("Finish")} value={formatScalarValue(run.finish)} />
                  <InfoValueRow label={t("PID")} value={formatScalarValue(run.pid)} />
                  <InfoValueRow label={t("Exit Code")} value={formatScalarValue(run.exitCode)} />
                  {run.source && <InfoValueRow label={t("Source")} value={run.source} mono copyLabel={t('Copy source state for run {{index}}', { index: run.index })} />}
                  {run.index !== displayedRunIndex && (
                    <div className="my-3 border-t border-border-subtle pt-3">
                      <h4 className="pb-1 text-xs font-semibold text-txt-primary">{t("Environment")}</h4>
                      <RunEnvironmentRows environment={run.environment} />
                    </div>
                  )}
                  {!!task.metric_warnings?.[run.index]?.length && <InfoValueRow label={t('Metric warning')}
                    value={task.metric_warnings[run.index].map(metricWarning).join(' · ')} />}
                  {run.recordText !== '(empty)' && <InfoValueRow label={t("Record")} value={run.recordText} mono copyLabel={t('Copy record for run {{index}}', { index: run.index })} />}
                  {openRunIndexes.has(run.index) && task.checkpoints?.[run.index]?.map((item, i) =>
                    <InfoValueRow key={i} label={item.key} value={[item.path, formatRecordValue(item.metrics)].join('\n')} mono
                      copyLabel={t('Copy checkpoint details')} />)}
                  {openRunIndexes.has(run.index) && <RunInputView key={`${task.dir}:${run.index}`} name={task.name} run={run.index} />}
                </div>
              </details>
            ))}
          </div>
        )}
      </section>
    </div>
  )
}

function GPUWaitSummary({ wait, live, active }: { wait: NonNullable<Task['gpu_wait']>; live: boolean; active: boolean }) {
  const { t } = useTranslation()
  const now = useLiveTime(live && active)
  const { requestedGpuCount, eligibleGpuCount, waitedSeconds, remainingSeconds } = summarizeGpuWait(wait, live ? now : undefined)
  return (
    <section
      aria-labelledby="task-gpu-wait-heading"
      className="rounded-md border border-amber-500/20 bg-amber-500/5 px-3 py-3 dark:bg-amber-500/10"
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <h3 id="task-gpu-wait-heading" className="text-xs font-semibold text-txt-primary">
            {t(live ? 'Waiting for GPU capacity' : 'Last reported GPU wait')}
          </h3>
          <p className="mt-1 text-2xs leading-5 text-txt-secondary">
            {wait.reason || t("The scheduler is checking memory, utilization, reservations, and the stability window.")}
          </p>
        </div>
        <span className="rounded-md border border-amber-500/20 bg-amber-500/10 px-2 py-1 text-2xs font-medium tabular-nums text-amber-700 dark:text-amber-300">
          {eligibleGpuCount === null
            ? t("Checking eligibility")
            : t('{{eligible}}/{{requested}} eligible', { eligible: eligibleGpuCount, requested: requestedGpuCount })}
        </span>
      </div>
      <dl className="mt-2 grid grid-cols-2 gap-2 text-2xs sm:grid-cols-3">
        <div className="rounded-md bg-surface-overlay/55 px-2 py-1.5">
          <dt className="text-txt-tertiary">{t("Waited")}</dt>
          <dd className="font-medium tabular-nums text-txt-primary">{formatElapsedDuration(waitedSeconds)}</dd>
        </div>
        <div className="rounded-md bg-surface-overlay/55 px-2 py-1.5">
          <dt className="text-txt-tertiary">{t("Time left")}</dt>
          <dd className="font-medium tabular-nums text-txt-primary">
            {remainingSeconds === null ? t("No limit") : formatElapsedDuration(Math.ceil(remainingSeconds))}
          </dd>
        </div>
      </dl>
    </section>
  )
}

function ConfigTab({ task }: { task: Task }) {
  useTranslation()
  const normalizedConfig = Object.fromEntries(
    Object.entries(task.config || {}).filter(([key]) => !key.startsWith('_meta'))
  )
  const content = task.config_text?.trim()
    ? task.config_text
    : Object.keys(normalizedConfig).length > 0
      ? yamlStringify(normalizedConfig)
      : ''
  const shell = isShellTask(task)
  const filename = task.config_file?.split(/[\\/]/).pop()

  const title = filename || t('Config')

  return (
    <section className="overflow-hidden rounded-lg border border-border-subtle" aria-label={t("Configuration")}>
      <div className="flex min-h-11 items-center justify-between gap-2 border-b border-border-subtle px-3">
        <h3 className="min-w-0 truncate font-mono text-xs font-medium text-txt-primary">{title}</h3>
        {content && (
          <CopyButton value={content} label={shell ? t("Copy script") : t("Copy configuration")} size="xs" />
        )}
      </div>
      {content ? (
        <pre className="whitespace-pre-wrap bg-surface-base p-4 font-mono text-xs leading-relaxed text-txt-primary [overflow-wrap:anywhere]">
          {content}
        </pre>
      ) : <p className="p-3 text-xs text-txt-secondary">{t(shell ? 'No script recorded for this task.' : 'No configuration recorded for this task.')}</p>}
    </section>
  )
}
