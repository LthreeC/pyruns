import { t, useTranslation, translateMessage } from '@/i18n'
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
} from 'react'
import { useNavigate } from 'react-router-dom'
import {
  AlertTriangle,
  ArrowRight,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  CheckCircle2,
  FileCode,
  FoldVertical,
  Hash,
  LayoutGrid,
  ListChecks,
  Loader2,
  Pin,
  Play,
  Search,
  Terminal,
  UnfoldVertical,
  Workflow,
} from 'lucide-react'
import clsx from 'clsx'
import { requestConfirmation, useGeneratorStore, useTaskStore, useThemeStore, useWorkspaceStore } from '@/store'
import EmptyState from '@/components/shared/EmptyState'
import ConfirmDialog from '@/components/shared/ConfirmDialog'
import ActionButton from '@/components/shared/ActionButton'
import CompactSection from '@/components/shared/CompactSection'
import CodeTextEditor from '@/components/shared/CodeTextEditor'
import ToggleSwitch from '@/components/shared/ToggleSwitch'
import { PARAM_TYPE_STYLES } from '@/theme/tokens'
import * as api from '@/api'
import type { GeneratorPreview, GeneratorResult, PreviewItem, ShellRuntimeInfo, TemplateContent } from '@/types'
import { parseConfigYaml, parseIntegerInput, stringifyConfigYaml } from '@/utils/configYaml'
import {
  configPathId, configPathFromId, formatConfigPath, getConfigValue,
  isConfigMap as isNestedGroup, updateConfigValue,
  type ConfigKey, type ConfigMap, type ConfigPath,
} from '@/utils/configPaths'

const DEFAULT_SHELL_TEMPLATE = ''
const GENERATOR_SETTINGS_WIDTH_STORAGE_KEY = 'pyruns.generatorSettingsWidth'
const DEFAULT_GENERATOR_SETTINGS_WIDTH = 286
const MIN_GENERATOR_SETTINGS_WIDTH = 268
const MAX_GENERATOR_SETTINGS_WIDTH = 560
const TREE_OUTLINE_WIDTH_STORAGE_KEY = 'pyruns.generatorTreeOutlineWidth'
const DEFAULT_TREE_OUTLINE_WIDTH = 244
const MIN_TREE_OUTLINE_WIDTH = 200
const MAX_TREE_OUTLINE_WIDTH = 380
const TEMPLATE_PICKER_WINDOW_SIZE = 24
type GenerationStatus = 'idle' | 'previewing' | 'creating' | 'submitting' | 'created' | 'error'
type FormLayoutMode = 'grid' | 'tree'
type GeneratorDisplayMode = FormLayoutMode | 'yaml'
const GeneratorDraftEditContext = createContext<() => void>(() => undefined)

interface CreatedTaskResult {
  count: number
  taskKind: string
  firstTaskName: string
  source: string
  runMessage?: string
}

async function submitCreatedShell(result: GeneratorResult) {
  const [task] = result.items
  if (result.task_kind !== 'shell' || result.count !== 1 || result.items.length !== 1 || !task?.name || !task.task_identity) {
    throw new Error('Could not verify the new Shell task.')
  }
  // Only the first run of this exact task may be claimed, even if its name is reused.
  const { items: [submitted] } = await api.batchRunTasks([task.name], 1, { [task.name]: task.task_identity })
  if (submitted?.name !== task.name) throw new Error('Start was not confirmed.')
  if (submitted.status === 'queued') return submitted.gpu_wait ? 'Waiting for GPU capacity' : 'Task queued'
  return 'Task submitted'
}

type GenerationPayload = Readonly<{
  name_prefix: string
  mode: 'form' | 'yaml' | 'shell'
  yaml_text: string
  shell_text: string
  template_value?: string
  append_timestamp: boolean
  task_storage: 'shared' | 'local'
}>

interface PreviewSnapshot {
  inputKey: string
  payload: GenerationPayload
}

function hasBatchExpression(text: string) {
  return text.includes('|') || /-?\d+\s*:\s*-?\d+(?:\s*:\s*-?\d+)?/.test(text)
}

function getBatchTriggerKind(text: string) {
  const trimmed = text.trim()
  if (/^-?\d+\s*:\s*-?\d+(?:\s*:\s*-?\d+)?$/.test(trimmed)) {
    return 'range'
  }
  if (trimmed.includes('|')) {
    return trimmed.startsWith('(') && trimmed.endsWith(')') ? 'zip' : 'product'
  }
  return 'batch'
}

function formatBatchKind(kind: string) {
  return t(kind.charAt(0).toUpperCase() + kind.slice(1))
}

function buildColumnGridStyle(columns: number) {
  return { gridTemplateColumns: `repeat(${columns}, minmax(20rem, 1fr))` }
}

function readCompactGeneratorLayout() {
  if (typeof window === 'undefined') {
    return false
  }
  return window.matchMedia('(max-width: 700px)').matches
}

function clampGeneratorSettingsWidth(value: number) {
  if (!Number.isFinite(value)) {
    return DEFAULT_GENERATOR_SETTINGS_WIDTH
  }
  const viewportMax = typeof window === 'undefined'
    ? MAX_GENERATOR_SETTINGS_WIDTH
    : Math.max(MIN_GENERATOR_SETTINGS_WIDTH, Math.min(MAX_GENERATOR_SETTINGS_WIDTH, window.innerWidth - 360))
  return Math.min(viewportMax, Math.max(MIN_GENERATOR_SETTINGS_WIDTH, value))
}

function readStoredGeneratorSettingsWidth() {
  if (typeof window === 'undefined') {
    return DEFAULT_GENERATOR_SETTINGS_WIDTH
  }

  try {
    const stored = Number(window.localStorage.getItem(GENERATOR_SETTINGS_WIDTH_STORAGE_KEY))
    if (stored) {
      return clampGeneratorSettingsWidth(stored)
    }
  } catch {
    // Runtime resizing still works if storage is blocked.
  }

  return clampGeneratorSettingsWidth(DEFAULT_GENERATOR_SETTINGS_WIDTH)
}

function clampTreeOutlineWidth(value: number) {
  if (!Number.isFinite(value)) {
    return DEFAULT_TREE_OUTLINE_WIDTH
  }
  const viewportMax = typeof window === 'undefined'
    ? MAX_TREE_OUTLINE_WIDTH
    : Math.max(MIN_TREE_OUTLINE_WIDTH, Math.min(MAX_TREE_OUTLINE_WIDTH, window.innerWidth - 520))
  return Math.min(viewportMax, Math.max(MIN_TREE_OUTLINE_WIDTH, value))
}

function readStoredTreeOutlineWidth() {
  if (typeof window === 'undefined') {
    return DEFAULT_TREE_OUTLINE_WIDTH
  }

  try {
    const stored = Number(window.localStorage.getItem(TREE_OUTLINE_WIDTH_STORAGE_KEY))
    if (stored) {
      return clampTreeOutlineWidth(stored)
    }
  } catch {
    // Keep the default when persisted state is unavailable.
  }

  return clampTreeOutlineWidth(DEFAULT_TREE_OUTLINE_WIDTH)
}

function compactPreviewText(text: string) {
  return String(text || '').replace(/,\s+/g, '  ·  ')
}

function getShellConfigFilename(runtime?: ShellRuntimeInfo) {
  const kind = String(runtime?.terminal_kind || '').toLowerCase()
  if (kind === 'powershell') {
    return 'config.ps1'
  }
  if (kind === 'cmd') {
    return 'config.cmd'
  }
  if (kind === 'fish') {
    return 'config.fish'
  }
  return 'config.sh'
}

function pathLeaf(path?: string) {
  const parts = String(path || '').split(/[\\/]/).filter(Boolean)
  return parts[parts.length - 1] || ''
}

interface TemplateOption {
  value: string
  label: string
}

interface TemplatePickerProps {
  value: string
  options: TemplateOption[]
  placeholder: string
  searchPlaceholder: string
  emptyLabel?: string
  allowEmpty?: boolean
  compact: boolean
  loading: boolean
  loadError: string
  onOpen: () => void
  onRetry: () => void
  onChange: (value: string) => void
}

function TemplatePicker({
  value,
  options,
  placeholder,
  searchPlaceholder,
  emptyLabel = 'No matching templates',
  allowEmpty = false,
  compact,
  loading,
  loadError,
  onOpen,
  onRetry,
  onChange,
}: TemplatePickerProps) {
  const [open, setOpen] = useState(false)
  const [templateFilter, setTemplateFilter] = useState('')
  const [activeIndex, setActiveIndex] = useState(0)
  const [listScrollTop, setListScrollTop] = useState(0)
  const pickerRef = useRef<HTMLDivElement | null>(null)
  const inputRef = useRef<HTMLInputElement | null>(null)
  const triggerRef = useRef<HTMLButtonElement | null>(null)
  const listRef = useRef<HTMLDivElement | null>(null)
  const listboxId = useId()
  const selectedOption = useMemo(() => options.find(option => option.value === value), [options, value])
  const buttonLabel = selectedOption?.label || placeholder
  const normalizedFilter = templateFilter.trim().toLowerCase()
  const filteredOptions = useMemo(() => {
    if (!normalizedFilter) return options
    return options.filter(option => `${option.label} ${option.value}`.toLowerCase().includes(normalizedFilter))
  }, [normalizedFilter, options])
  const emptyOptionVisible = allowEmpty && (!normalizedFilter || placeholder.toLowerCase().includes(normalizedFilter))
  const visibleOptions = useMemo(() => [
    ...(emptyOptionVisible ? [{ value: '', label: placeholder }] : []),
    ...filteredOptions,
  ], [emptyOptionVisible, filteredOptions, placeholder])
  const windowed = visibleOptions.length > 80
  const rowHeight = compact ? 44 : 28
  const firstOption = windowed
    ? Math.max(0, Math.min(visibleOptions.length - TEMPLATE_PICKER_WINDOW_SIZE, Math.floor(listScrollTop / rowHeight) - 4))
    : 0
  const endOption = windowed ? firstOption + TEMPLATE_PICKER_WINDOW_SIZE : visibleOptions.length
  const activeOptionVisible = activeIndex >= firstOption && activeIndex < endOption
  const closePicker = useCallback((restoreFocus = false) => {
    setOpen(false)
    setTemplateFilter('')
    setListScrollTop(0)
    if (restoreFocus) {
      window.setTimeout(() => triggerRef.current?.focus(), 0)
    }
  }, [])

  useEffect(() => {
    if (!open) return

    onOpen()
    setTemplateFilter('')
    const focusTimer = window.setTimeout(() => inputRef.current?.focus(), 0)
    const handlePointerDown = (event: MouseEvent) => {
      const target = event.target as Node | null
      if (target && !pickerRef.current?.contains(target)) {
        closePicker(false)
      }
    }

    document.addEventListener('mousedown', handlePointerDown)
    return () => {
      window.clearTimeout(focusTimer)
      document.removeEventListener('mousedown', handlePointerDown)
    }
  }, [closePicker, onOpen, open])

  useEffect(() => {
    if (!open) return

    const selectedIndex = visibleOptions.findIndex(option => option.value === value)
    setActiveIndex(templateFilter ? 0 : Math.max(0, selectedIndex))
  }, [open, templateFilter, value, visibleOptions])

  useEffect(() => {
    if (!open || !visibleOptions[activeIndex]) return

    const scrollFrame = window.requestAnimationFrame(() => {
      const list = listRef.current
      if (!windowed || !list) {
        document.getElementById(`${listboxId}-option-${activeIndex}`)?.scrollIntoView({ block: 'nearest' })
        return
      }
      const top = activeIndex * rowHeight
      if (top < list.scrollTop) list.scrollTop = top
      else if (top + rowHeight > list.scrollTop + list.clientHeight) list.scrollTop = top + rowHeight - list.clientHeight
      setListScrollTop(list.scrollTop)
    })
    return () => window.cancelAnimationFrame(scrollFrame)
  }, [activeIndex, listboxId, open, rowHeight, visibleOptions, windowed])

  const selectValue = useCallback((nextValue: string) => {
    onChange(nextValue)
    closePicker(true)
  }, [closePicker, onChange])

  const loadFeedback = loadError && (
    <div role="alert" className="flex items-start gap-2 bg-rose-500/10 px-3 py-2 text-xs text-rose-700 dark:text-rose-300">
      <span className="min-w-0 flex-1 break-words">{t('Templates could not be loaded.')} {translateMessage(loadError)}</span>
      <button type="button" disabled={loading} onClick={() => {
        onRetry()
        if (open) inputRef.current?.focus()
      }} className="touch-target min-h-11 shrink-0 rounded-md border border-rose-500/25 px-2 font-medium hover:bg-rose-500/10 disabled:cursor-wait disabled:opacity-60">
        {loading ? t('Retrying...') : t('Retry')}
      </button>
    </div>
  )

  return (
    <div
      ref={pickerRef}
      className="relative w-full min-w-0 min-[701px]:w-auto min-[701px]:min-w-[280px]"
      onBlur={event => {
        if (!event.currentTarget.contains(event.relatedTarget as Node | null)) {
          closePicker(false)
        }
      }}
      onKeyDown={event => {
        if (event.key === 'Escape') {
          event.preventDefault()
          closePicker(true)
          return
        }
        if (event.target !== inputRef.current || !open || visibleOptions.length === 0) {
          return
        }
        if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
          event.preventDefault()
          const direction = event.key === 'ArrowDown' ? 1 : -1
          setActiveIndex(current => (current + direction + visibleOptions.length) % visibleOptions.length)
        } else if (event.key === 'Home') {
          event.preventDefault()
          setActiveIndex(0)
        } else if (event.key === 'End') {
          event.preventDefault()
          setActiveIndex(visibleOptions.length - 1)
        } else if (event.key === 'Enter') {
          event.preventDefault()
          const safeIndex = Math.min(activeIndex, visibleOptions.length - 1)
          selectValue(visibleOptions[safeIndex]?.value || '')
        }
      }}
    >
      <button
        ref={triggerRef}
        type="button"
        aria-haspopup="listbox"
        aria-expanded={open}
        title={buttonLabel}
        onClick={() => setOpen(current => !current)}
        onKeyDown={event => {
          if (!open && (event.key === 'ArrowDown' || event.key === 'ArrowUp')) {
            event.preventDefault()
            setOpen(true)
          }
        }}
        className="touch-target flex h-11 w-full items-center gap-2 rounded-md border border-border-subtle bg-surface-overlay px-3 text-left text-sm text-txt-primary outline-none transition-colors hover:border-border focus-visible:border-accent focus-visible:ring-2 focus-visible:ring-accent/20 disabled:cursor-not-allowed disabled:opacity-50 min-[701px]:h-8 min-[701px]:text-xs"
      >
        <span className="min-w-0 flex-1 truncate">{buttonLabel}</span>
        <ChevronDown className={clsx('h-3 w-3 flex-none text-txt-tertiary transition-transform', open && 'rotate-180')} />
      </button>
      {!open && loadFeedback}

      {open && (
        <div className="absolute left-0 right-0 top-[calc(100%+4px)] z-50 overflow-hidden rounded-md border border-border bg-surface-raised shadow-md">
          <div className="relative border-b border-border-subtle p-2">
            <Search className="pointer-events-none absolute left-4 top-1/2 h-3 w-3 -translate-y-1/2 text-txt-tertiary" />
            <input
              ref={inputRef}
              value={templateFilter}
              onChange={event => setTemplateFilter(event.target.value)}
              placeholder={searchPlaceholder}
              aria-label={searchPlaceholder}
              role="combobox"
              aria-autocomplete="list"
              aria-controls={listboxId}
              aria-expanded={open}
              aria-activedescendant={activeOptionVisible ? `${listboxId}-option-${activeIndex}` : undefined}
              className="touch-input h-11 w-full rounded-md border border-border-subtle bg-surface-overlay px-2 pl-7 text-base text-txt-primary outline-none transition-colors placeholder:text-txt-tertiary focus:border-accent focus:ring-2 focus:ring-accent/15 min-[701px]:h-7 min-[701px]:text-xs"
            />
          </div>
          {loadFeedback}
          {loading && !loadError && <div role="status" className="px-3 py-2 text-xs text-txt-secondary">{t('Loading templates...')}</div>}
          <div ref={listRef} id={listboxId} role="listbox" className="max-h-[min(18rem,50vh)] overflow-y-auto"
            onScroll={event => { if (windowed) setListScrollTop(event.currentTarget.scrollTop) }}>
            {firstOption > 0 && <div aria-hidden="true" style={{ height: firstOption * rowHeight }} />}
            {visibleOptions.length > 0 ? (
              visibleOptions.slice(firstOption, endOption).map((option, offset) => {
                const index = firstOption + offset
                return (
                  <button
                    key={option.value || '__empty__'}
                    id={`${listboxId}-option-${index}`}
                    type="button"
                    role="option"
                    tabIndex={-1}
                    aria-selected={option.value === value}
                    aria-posinset={windowed ? index + 1 : undefined}
                    aria-setsize={windowed ? visibleOptions.length : undefined}
                    title={option.value}
                    style={windowed ? { height: rowHeight } : undefined}
                    onClick={() => selectValue(option.value)}
                    onMouseEnter={() => setActiveIndex(index)}
                    className={clsx(
                      'touch-target block min-h-11 w-full px-3 py-1.5 text-left text-sm transition-colors hover:bg-surface-overlay min-[701px]:min-h-0 min-[701px]:text-xs',
                      index === activeIndex && 'bg-surface-overlay',
                      option.value === value ? 'text-accent' : 'text-txt-primary',
                    )}
                  >
                    <span className="block truncate">{option.label}</span>
                  </button>
                )
              })
            ) : !loading && !loadError && (
              <div className="px-3 py-2 text-xs text-txt-tertiary">{t(emptyLabel)}</div>
            )}
            {endOption < visibleOptions.length && <div aria-hidden="true" style={{ height: (visibleOptions.length - endOption) * rowHeight }} />}
          </div>
        </div>
      )}
    </div>
  )
}

type ParamType = keyof typeof PARAM_TYPE_STYLES

interface PinnedParamRow {
  name: string
  fullKey: string
  path: ConfigPath
  value: any
  declaredType?: ParamType
  batchActive: boolean
}

interface BatchTriggerDetail {
  key: string
  label: string
  value: string
  kind: string
}

interface TreeSectionNode {
  name: string
  path: string
  keys: ConfigPath
  depth: number
  childCount: number
  leafCount: number
}

function parseFormConfig(text: string): { config: ConfigMap | null; error?: string } {
  try {
    const value = parseConfigYaml(text)
    if (value == null) return { config: new Map() }
    return isNestedGroup(value)
      ? { config: value }
      : { config: null, error: 'Form editing requires a YAML mapping at the top level.' }
  } catch (error) {
    return { config: null, error: error instanceof Error ? error.message : 'Could not parse this YAML.' }
  }
}

function inferParamType(value: any): ParamType {
  if (value === null || value === undefined) {
    return 'null'
  }
  if (typeof value === 'boolean') {
    return 'bool'
  }
  if (typeof value === 'bigint') return 'int'
  if (typeof value === 'number') return 'float'
  if (Array.isArray(value)) {
    return 'list'
  }
  return 'str'
}

function buildTypeMap(config: ConfigMap | null, prefix: ConfigPath = []): Record<string, ParamType> {
  if (!config) {
    return {}
  }

  const result: Record<string, keyof typeof PARAM_TYPE_STYLES> = {}
  for (const [key, value] of config) {
    if (String(key).startsWith('_meta')) {
      continue
    }
    const path = [...prefix, key]
    if (isNestedGroup(value)) {
      Object.assign(result, buildTypeMap(value, path))
      continue
    }
    result[configPathId(path)] = inferParamType(value)
  }
  return result
}

function collectPinnedRows(
  data: ConfigMap,
  pinnedParams: string[],
  declaredTypeMap: Record<string, ParamType>,
  batchParams: string[],
) {
  const rows: PinnedParamRow[] = []
  const seen = new Set<string>()
  const batchSet = new Set(batchParams)

  for (const fullKey of pinnedParams) {
    const path = configPathFromId(fullKey)
    if (!path?.length || seen.has(fullKey) || path.some(part => String(part).startsWith('_meta'))) {
      continue
    }
    seen.add(fullKey)

    const value = getConfigValue(data, path)
    if (value === undefined || isNestedGroup(value)) {
      continue
    }

    rows.push({
      name: formatConfigPath(path.slice(-1)),
      fullKey,
      path,
      value,
      declaredType: declaredTypeMap[fullKey],
      batchActive: batchSet.has(fullKey),
    })
  }

  return rows
}

function countLeafParams(data: ConfigMap): number {
  let count = 0
  for (const [key, value] of data) {
    if (String(key).startsWith('_meta')) {
      continue
    }
    if (isNestedGroup(value)) {
      count += countLeafParams(value)
    } else {
      count += 1
    }
  }
  return count
}

function collectTreeSections(data: ConfigMap, prefix: ConfigPath = [], depth = 0): TreeSectionNode[] {
  const sections: TreeSectionNode[] = []
  for (const [key, value] of data) {
    if (String(key).startsWith('_meta') || !isNestedGroup(value)) {
      continue
    }
    const keys = [...prefix, key]
    const childEntries = [...value.keys()].filter(childKey => !String(childKey).startsWith('_meta'))
    sections.push({
      name: formatConfigPath([key]),
      path: configPathId(keys),
      keys,
      depth,
      childCount: childEntries.length,
      leafCount: countLeafParams(value),
    })
    sections.push(...collectTreeSections(value, keys, depth + 1))
  }
  return sections
}

function collectParamRows(
  data: ConfigMap,
  declaredTypeMap: Record<string, ParamType>,
  batchParams: string[],
  prefix: ConfigPath = [],
  batchSet = new Set(batchParams),
) {
  const rows: PinnedParamRow[] = []

  for (const [key, value] of data) {
    if (String(key).startsWith('_meta')) {
      continue
    }
    const path = [...prefix, key]
    const fullKey = configPathId(path)
    if (isNestedGroup(value)) {
      rows.push(...collectParamRows(value, declaredTypeMap, batchParams, path, batchSet))
      continue
    }
    rows.push({
      name: formatConfigPath([key]),
      fullKey,
      path,
      value,
      declaredType: declaredTypeMap[fullKey],
      batchActive: batchSet.has(fullKey),
    })
  }

  return rows
}

export default function GeneratorPage() {
  useTranslation()
  const navigate = useNavigate()
  const workspace = useWorkspaceStore(state => state.workspace)
  const workspaceEpoch = useWorkspaceStore(state => state.workspaceEpoch)
  const theme = useThemeStore(state => state.theme)
  const {
    templates: listedTemplates,
    templateListUpdatedAt,
    selectedTemplate,
    templateContent,
    viewMode,
    yamlText,
    shellText,
    namePrefix,
    appendTimestamp,
    storageOverride,
    setStorageOverride,
    columns,
    pinnedParams,
    dirty,
    loading,
    fetchTemplates,
    invalidateTemplateList,
    loadTemplate,
    clearTemplate,
    setViewMode,
    setYamlText,
    setShellText,
    setNamePrefix,
    setAppendTimestamp,
    setDirty,
    setColumns,
    togglePin,
  } = useGeneratorStore()

  const [previewOpen, setPreviewOpen] = useState(false)
  const [previewData, setPreviewData] = useState<GeneratorPreview | null>(null)
  const [previewSnapshot, setPreviewSnapshot] = useState<PreviewSnapshot | null>(null)
  const [generationStatus, setGenerationStatus] = useState<GenerationStatus>('idle')
  const [createdSummary, setCreatedSummary] = useState<CreatedTaskResult | null>(null)
  const [error, setError] = useState('')
  const [templateLoadError, setTemplateLoadError] = useState('')
  const [templateListLoading, setTemplateListLoading] = useState(false)
  const [formLayoutMode, setFormLayoutMode] = useState<FormLayoutMode>('tree')
  const [treeOpenSignal, setTreeOpenSignal] = useState(0)
  const [treeOpenValue, setTreeOpenValue] = useState(true)
  const [compactGeneratorLayout, setCompactGeneratorLayout] = useState(readCompactGeneratorLayout)
  const [generatorSettingsWidth, setGeneratorSettingsWidth] = useState(readStoredGeneratorSettingsWidth)
  const [resizingGeneratorSettings, setResizingGeneratorSettings] = useState(false)
  const generatorBodyRef = useRef<HTMLDivElement>(null)
  const pendingGeneratorSettingsWidthRef = useRef(generatorSettingsWidth)
  const generatorSettingsResizeFrameRef = useRef<number | null>(null)
  const previewRequestSeqRef = useRef(0)
  const createRequestSeqRef = useRef(0)
  const generationInputKeyRef = useRef('')
  const generationDraftRevisionRef = useRef(0)
  const templateListRequestSeqRef = useRef(0)
  const lastWorkspaceDefaultKeyRef = useRef('')

  const defaultTemplateOption = workspace?.default_template
  const templates = useMemo(() => (
    defaultTemplateOption && listedTemplates.length === 0 && templateListUpdatedAt === null
      ? [defaultTemplateOption] : listedTemplates
  ), [defaultTemplateOption, listedTemplates, templateListUpdatedAt])

  const refreshTemplatesWithFeedback = useCallback(async (reuse = false) => {
    const requestId = ++templateListRequestSeqRef.current
    setTemplateListLoading(true)
    try {
      await fetchTemplates(reuse)
      if (requestId === templateListRequestSeqRef.current) {
        setTemplateLoadError('')
      }
    } catch (err: any) {
      if (requestId === templateListRequestSeqRef.current) {
        setTemplateLoadError(err?.message || 'Could not load templates')
      }
    } finally {
      if (requestId === templateListRequestSeqRef.current) {
        setTemplateListLoading(false)
      }
    }
  }, [fetchTemplates])
  const handleTemplatePickerOpen = useCallback(() => {
    void refreshTemplatesWithFeedback(true)
  }, [refreshTemplatesWithFeedback])

  const confirmTemplateReplacement = useCallback(async () => {
    if (!useGeneratorStore.getState().dirty) {
      return true
    }
    return requestConfirmation({
      title: t('Discard generator draft?'),
      description: t('Discard the current generator draft and load another template?'),
      confirmLabel: t('Discard and Load'),
      confirmVariant: 'danger',
    })
  }, [])

  const loadTemplateWithFeedback = useCallback(async (value: string, content?: TemplateContent) => {
    const epoch = useWorkspaceStore.getState().workspaceEpoch
    if (!(await confirmTemplateReplacement()) || epoch !== useWorkspaceStore.getState().workspaceEpoch) {
      return false
    }
    setError('')
    try {
      await loadTemplate(value, content)
      return true
    } catch (err: any) {
      setError(err?.message || 'Could not load template')
      return false
    }
  }, [confirmTemplateReplacement, loadTemplate])

  const clearTemplateWithConfirmation = useCallback(async () => {
    if (!(await confirmTemplateReplacement())) {
      return false
    }
    clearTemplate()
    return true
  }, [clearTemplate, confirmTemplateReplacement])

  const isShellWorkspace = workspace?.workspace_kind === 'shell'
  const shellRuntime = workspace?.shell_runtime
  const editorMode = isShellWorkspace ? 'shell' : viewMode === 'shell' ? 'form' : viewMode
  const codeMirrorTheme = theme === 'dark' ? 'dark' : 'light'
  const generatorBodyClassName = clsx(
    'flex min-h-0 flex-1',
    compactGeneratorLayout ? 'flex-col overflow-y-auto' : 'overflow-hidden',
  )
  const generatorEditorClassName = clsx(
    'min-w-0 flex flex-col overflow-hidden',
    compactGeneratorLayout ? 'min-h-[20rem] flex-none' : 'flex-1',
  )
  const generatorSettingsClassName = clsx(
    'flex flex-col gap-3 overflow-y-auto bg-surface-raised p-3.5',
    compactGeneratorLayout ? 'w-full flex-none border-t border-border-subtle' : 'flex-none border-l border-border-subtle',
  )

  const resizeGeneratorSettingsByKeyboard = useCallback((event: ReactKeyboardEvent<HTMLButtonElement>) => {
    let nextWidth: number | null = null
    if (event.key === 'ArrowLeft') nextWidth = generatorSettingsWidth + 16
    if (event.key === 'ArrowRight') nextWidth = generatorSettingsWidth - 16
    if (event.key === 'Home') nextWidth = MIN_GENERATOR_SETTINGS_WIDTH
    if (event.key === 'End') nextWidth = MAX_GENERATOR_SETTINGS_WIDTH
    if (nextWidth == null) return

    event.preventDefault()
    const next = clampGeneratorSettingsWidth(nextWidth)
    pendingGeneratorSettingsWidthRef.current = next
    setGeneratorSettingsWidth(next)
    try {
      window.localStorage.setItem(GENERATOR_SETTINGS_WIDTH_STORAGE_KEY, String(next))
    } catch {
      // Keyboard resizing remains usable without persisted preferences.
    }
  }, [generatorSettingsWidth])

  const startGeneratorSettingsResize = useCallback((event: ReactPointerEvent<HTMLButtonElement>) => {
    event.preventDefault()
    if (compactGeneratorLayout) {
      return
    }
    setResizingGeneratorSettings(true)
  }, [compactGeneratorLayout])

  useEffect(() => {
    if (isShellWorkspace || useGeneratorStore.getState().loading) {
      if (viewMode !== 'shell') {
        setViewMode('shell')
      }
      if (DEFAULT_SHELL_TEMPLATE && !shellText.trim()) {
        setShellText(DEFAULT_SHELL_TEMPLATE)
      }
      return
    }

    if (viewMode === 'shell') {
      setViewMode('form')
    }
  }, [isShellWorkspace, setShellText, setViewMode, shellText, viewMode])

  useEffect(() => {
    if (typeof window === 'undefined') {
      return
    }

    const query = window.matchMedia('(max-width: 700px)')
    const handleChange = () => setCompactGeneratorLayout(query.matches)
    handleChange()
    query.addEventListener('change', handleChange)
    return () => query.removeEventListener('change', handleChange)
  }, [])

  useEffect(() => {
    if (!resizingGeneratorSettings) {
      return
    }

    const previousCursor = document.body.style.cursor
    const previousUserSelect = document.body.style.userSelect
    document.body.style.cursor = 'col-resize'
    document.body.style.userSelect = 'none'

    const persistGeneratorSettingsWidth = (next: number) => {
      try {
        window.localStorage.setItem(GENERATOR_SETTINGS_WIDTH_STORAGE_KEY, String(next))
      } catch {
        // Resizing should remain usable even without persisted preferences.
      }
    }

    const applyPendingGeneratorSettingsWidth = () => {
      generatorSettingsResizeFrameRef.current = null
      setGeneratorSettingsWidth(pendingGeneratorSettingsWidthRef.current)
    }

    const handlePointerMove = (event: PointerEvent) => {
      const rect = generatorBodyRef.current?.getBoundingClientRect()
      const right = rect?.right ?? window.innerWidth
      pendingGeneratorSettingsWidthRef.current = clampGeneratorSettingsWidth(right - event.clientX)
      if (generatorSettingsResizeFrameRef.current == null) {
        generatorSettingsResizeFrameRef.current = window.requestAnimationFrame(applyPendingGeneratorSettingsWidth)
      }
    }

    const stopResize = () => {
      if (generatorSettingsResizeFrameRef.current != null) {
        window.cancelAnimationFrame(generatorSettingsResizeFrameRef.current)
        generatorSettingsResizeFrameRef.current = null
      }
      setGeneratorSettingsWidth(pendingGeneratorSettingsWidthRef.current)
      persistGeneratorSettingsWidth(pendingGeneratorSettingsWidthRef.current)
      setResizingGeneratorSettings(false)
    }

    window.addEventListener('pointermove', handlePointerMove)
    window.addEventListener('pointerup', stopResize, { once: true })
    window.addEventListener('pointercancel', stopResize, { once: true })

    return () => {
      window.removeEventListener('pointermove', handlePointerMove)
      window.removeEventListener('pointerup', stopResize)
      window.removeEventListener('pointercancel', stopResize)
      if (generatorSettingsResizeFrameRef.current != null) {
        window.cancelAnimationFrame(generatorSettingsResizeFrameRef.current)
        generatorSettingsResizeFrameRef.current = null
      }
      document.body.style.cursor = previousCursor
      document.body.style.userSelect = previousUserSelect
    }
  }, [resizingGeneratorSettings])

  useEffect(() => {
    templateListRequestSeqRef.current += 1
    setTemplateLoadError('')
    setTemplateListLoading(false)
    // Older servers and workspaces without config_default can still offer a
    // first task config as the starting template.
    if (workspace?.run_root && !isShellWorkspace && !defaultTemplateOption) void refreshTemplatesWithFeedback(true)
  }, [
    defaultTemplateOption,
    isShellWorkspace,
    refreshTemplatesWithFeedback,
    workspace?.config_default_source,
    workspace?.config_default_source_name,
    workspace?.run_root,
  ])

  useEffect(() => {
    if (isShellWorkspace) {
      return
    }

    if (templates.length === 0) {
      if (selectedTemplate && !dirty) {
        clearTemplate()
      }
      return
    }

    const defaultTemplate = templates.find(template => pathLeaf(template.value) === 'config_default.yaml')
    const defaultTemplateValue = defaultTemplate?.value || templates[0].value
    const workspaceDefaultKey = [
      workspace?.run_root || '',
      workspace?.config_default_source || '',
      workspace?.config_default_source_name || '',
    ].join('|')
    const workspaceDefaultChanged = workspaceDefaultKey !== lastWorkspaceDefaultKeyRef.current
    if (workspaceDefaultChanged && dirty) {
      return
    }
    if (workspaceDefaultChanged) {
      lastWorkspaceDefaultKeyRef.current = workspaceDefaultKey
    }

    if (workspaceDefaultChanged && defaultTemplateValue && selectedTemplate !== defaultTemplateValue) {
      void loadTemplateWithFeedback(defaultTemplateValue)
      return
    }

    const selectedStillExists = templates.some(template => template.value === selectedTemplate)
    if (!selectedStillExists && !dirty) {
      void loadTemplateWithFeedback(defaultTemplateValue)
    }
  }, [
    clearTemplate,
    dirty,
    isShellWorkspace,
    loadTemplateWithFeedback,
    selectedTemplate,
    templates,
    workspace?.config_default_source,
    workspace?.config_default_source_name,
    workspace?.run_root,
  ])

  const formConfig = useMemo<ReturnType<typeof parseFormConfig>>(() => {
    if (editorMode !== 'form') {
      return { config: null }
    }

    return parseFormConfig(yamlText)
  }, [editorMode, yamlText])
  const parsedConfig = formConfig.config

  const batchTriggerDetails = useMemo(() => {
    if (!parsedConfig) {
      return [] as BatchTriggerDetail[]
    }

    const result: BatchTriggerDetail[] = []
    const walk = (obj: ConfigMap, prefix: ConfigPath = []) => {
      for (const [key, value] of obj) {
        const path = [...prefix, key]
        if (
          typeof value === 'string'
          && (value.includes('|') || /^\s*-?\d+\s*:\s*-?\d+(?:\s*:\s*-?\d+)?\s*$/.test(value.trim()))
        ) {
          result.push({
            key: configPathId(path),
            label: formatConfigPath(path),
            value,
            kind: getBatchTriggerKind(value),
          })
          continue
        }
        if (isNestedGroup(value)) {
          walk(value, path)
        }
      }
    }

    walk(parsedConfig)
    return result
  }, [parsedConfig])
  const batchParams = useMemo(() => batchTriggerDetails.map(item => item.key), [batchTriggerDetails])
  const declaredTypeMap = useMemo(
    () => buildTypeMap(templateContent ? parseFormConfig(templateContent.content).config : parsedConfig),
    [parsedConfig, templateContent]
  )

  const hasBatchSyntax = editorMode === 'form' && batchParams.length > 0
  const yamlContainsBatchSyntax = editorMode === 'yaml' && hasBatchExpression(yamlText)
  const submitting = generationStatus === 'submitting'
  const generationBusy = submitting || generationStatus === 'creating' || generationStatus === 'previewing'
  const startError = generationStatus === 'error' && createdSummary ? error : ''
  const defaultStorage = workspace?.settings?.task_storage === 'local' ? 'local' : 'shared'
  const taskStorage = storageOverride ?? defaultStorage
  const deviceHost = workspace?.device_host
  const storageDescription = taskStorage === 'local'
    ? t('Runs only on {{host}}.', { host: deviceHost || t('the Pyruns server') })
    : t('Available to all devices in this workspace.')
  const currentGenerationPayload = useMemo<GenerationPayload>(() => Object.freeze({
    name_prefix: namePrefix || 'task',
    mode: editorMode,
    yaml_text: editorMode === 'shell' ? '' : yamlText,
    shell_text: editorMode === 'shell' ? shellText : '',
    template_value: isShellWorkspace ? undefined : selectedTemplate,
    append_timestamp: appendTimestamp,
    task_storage: taskStorage,
  }), [appendTimestamp, editorMode, isShellWorkspace, namePrefix, selectedTemplate, shellText, yamlText, taskStorage])
  const generationInputKey = useMemo(
    () => JSON.stringify(currentGenerationPayload),
    [currentGenerationPayload],
  )
  if (generationInputKeyRef.current !== generationInputKey) {
    generationInputKeyRef.current = generationInputKey
    generationDraftRevisionRef.current += 1
  }
  const markGeneratorDraftEdited = useCallback(() => {
    generationDraftRevisionRef.current += 1
    setDirty(true)
  }, [setDirty])
  const configDefaultSourceName = workspace?.config_default_source_name || ''
  const configDefaultSourcePath = workspace?.config_default_source || ''
  const showImportedConfigSource = Boolean(
    configDefaultSourceName
    && pathLeaf(selectedTemplate) === 'config_default.yaml'
  )
  const selectedTemplateListed = useMemo(
    () => templates.some(template => template.value === selectedTemplate),
    [selectedTemplate, templates],
  )
  const shellTemplateSelectValue = selectedTemplateListed ? selectedTemplate : ''

  useEffect(() => {
    previewRequestSeqRef.current += 1
    setPreviewOpen(false)
    setPreviewData(null)
    setPreviewSnapshot(current => current?.inputKey === generationInputKey ? current : null)
    setGenerationStatus(current => current === 'previewing' ? 'idle' : current)
  }, [generationInputKey, workspaceEpoch])

  useEffect(() => {
    createRequestSeqRef.current += 1
    setGenerationStatus('idle')
    setCreatedSummary(null)
    setError('')
  }, [workspaceEpoch])
  const setAllTreeSections = useCallback((open: boolean) => {
    setTreeOpenValue(open)
    setTreeOpenSignal(signal => signal + 1)
  }, [])
  const handleDisplayModeChange = useCallback((mode: GeneratorDisplayMode) => {
    if (mode === 'yaml') {
      setViewMode('yaml')
      return
    }
    setFormLayoutMode(mode)
    setViewMode('form')
  }, [setViewMode])
  const handlePickShellFile = useCallback(async () => {
    const epoch = useWorkspaceStore.getState().workspaceEpoch
    setError('')
    try {
      const content = await api.pickGeneratorShellFile()
      if (epoch === useWorkspaceStore.getState().workspaceEpoch) await loadTemplateWithFeedback(content.value, content)
    } catch (err: any) {
      if (epoch === useWorkspaceStore.getState().workspaceEpoch) setError(err?.message || 'Failed to load shell script')
    }
  }, [loadTemplateWithFeedback])

  const doCreate = useCallback(async (payload: GenerationPayload, action: 'create' | 'createAndRun' = 'create') => {
    const requestId = ++createRequestSeqRef.current
    const requestInputKey = generationInputKeyRef.current
    const requestDraftRevision = generationDraftRevisionRef.current
    const requestIsCurrent = () => (
      requestId === createRequestSeqRef.current
      && workspaceEpoch === useWorkspaceStore.getState().workspaceEpoch
    )
    setGenerationStatus(action === 'createAndRun' ? 'submitting' : 'creating')
    setCreatedSummary(null)
    setError('')
    try {
      const result = await api.createTasks(payload)
      if (!requestIsCurrent()) {
        return
      }
      if (
        generationInputKeyRef.current === requestInputKey
        && generationDraftRevisionRef.current === requestDraftRevision
      ) {
        setDirty(false)
      }
      setPreviewOpen(false)
      setPreviewData(null)
      setPreviewSnapshot(null)

      const summary: CreatedTaskResult = {
        count: result.count,
        taskKind: result.task_kind === 'shell' ? 'shell task' : 'python task',
        firstTaskName: result.items[0]?.name || '',
        source: result.items[0]?.task_source ?? payload.task_storage,
      }
      setCreatedSummary(summary)
      invalidateTemplateList()
      if (action === 'createAndRun') {
        const runMessage = await submitCreatedShell(result)
        if (!requestIsCurrent()) return
        setCreatedSummary({ ...summary, runMessage })
      }
      setGenerationStatus('created')
    } catch (err: any) {
      if (!requestIsCurrent()) {
        return
      }
      setGenerationStatus('error')
      setError(err.message)
    }
  }, [invalidateTemplateList, setDirty, workspaceEpoch])

  const handleGenerate = useCallback(async () => {
    setError('')

    if (editorMode === 'form' && hasBatchSyntax && !previewOpen) {
      const requestId = ++previewRequestSeqRef.current
      const snapshot: PreviewSnapshot = {
        inputKey: generationInputKey,
        payload: currentGenerationPayload,
      }
      setGenerationStatus('previewing')
      setCreatedSummary(null)
      try {
        const preview = await api.previewTasks({
          mode: snapshot.payload.mode,
          yaml_text: snapshot.payload.yaml_text,
          template_value: snapshot.payload.template_value,
        })
        if (
          requestId !== previewRequestSeqRef.current
          || snapshot.inputKey !== generationInputKeyRef.current
        ) {
          return
        }
        setPreviewData(preview)
        setPreviewSnapshot(snapshot)
        setPreviewOpen(true)
        setGenerationStatus('idle')
      } catch (err: any) {
        if (requestId !== previewRequestSeqRef.current) {
          return
        }
        setGenerationStatus('error')
        setError(err.message)
      }
      return
    }

    await doCreate(currentGenerationPayload)
  }, [currentGenerationPayload, doCreate, editorMode, generationInputKey, hasBatchSyntax, previewOpen])

  return (
    <div className="generator-page flex h-full flex-col overflow-hidden">
      <header className="workspace-header flex shrink-0 flex-wrap items-baseline gap-x-4 gap-y-1 bg-surface-raised px-3 pb-1 pt-4 sm:px-5">
        <h1 className="workspace-heading font-semibold text-txt-primary">{t('Task Generator')}</h1>
      </header>
      <div data-tour="generator-controls" className="generator-toolbar flex flex-col gap-2 border-b border-border-subtle bg-surface-raised px-3 py-3 sm:px-5 min-[701px]:flex-row min-[701px]:items-center">
        <div className="flex w-full min-w-0 flex-wrap items-center gap-2 min-[701px]:flex-1">
          {!isShellWorkspace ? (
            <TemplatePicker
              value={selectedTemplate}
              options={templates}
              placeholder={t('Select template')}
              searchPlaceholder={t('Search templates')}
              compact={compactGeneratorLayout}
              loading={templateListLoading}
              loadError={templateLoadError}
              onOpen={handleTemplatePickerOpen}
              onRetry={refreshTemplatesWithFeedback}
              onChange={value => { void loadTemplateWithFeedback(value) }}
            />
          ) : (
            <>
              <TemplatePicker
                value={shellTemplateSelectValue}
                options={templates}
                placeholder={t('Load task')}
                searchPlaceholder={t('Search tasks')}
                emptyLabel={t('No matching tasks')}
                allowEmpty
                compact={compactGeneratorLayout}
                loading={templateListLoading}
                loadError={templateLoadError}
                onOpen={handleTemplatePickerOpen}
                onRetry={refreshTemplatesWithFeedback}
                onChange={value => {
                  if (value) {
                    void loadTemplateWithFeedback(value)
                  } else {
                    void clearTemplateWithConfirmation()
                  }
                }}
              />
              <button
                type="button"
                onClick={() => void handlePickShellFile()}
                className="touch-target inline-flex h-11 items-center gap-1.5 rounded-md border border-border-subtle bg-surface-overlay px-3 py-1.5 text-xs font-medium text-txt-secondary transition-colors hover:text-txt-primary min-[701px]:h-auto"
              >
                <FileCode className="h-3 w-3" />
                <span>{t('Browse Shell')}</span>
              </button>
            </>
          )}

          {!isShellWorkspace && templateContent?.read_only && (
            <span className="inline-flex items-center gap-1 rounded-md bg-amber-500/10 px-2 py-1 text-2xs text-amber-800 dark:text-amber-300">
              <AlertTriangle className="h-3 w-3" />
              <span title={t('The source template is read-only. Your task draft remains editable.')}>{t('Read-only source template')}</span>
            </span>
          )}

          {showImportedConfigSource && (
            <span
              className="inline-flex min-w-0 max-w-full select-text items-start gap-1 rounded-md border border-border-subtle bg-surface-overlay px-2 py-1 text-2xs text-txt-secondary"
              title={configDefaultSourcePath || configDefaultSourceName}
            >
              <FileCode className="mt-0.5 h-3 w-3 flex-none text-accent" />
              <span className="flex-none">{t('Loaded from')}</span>
              <span className="min-w-0 whitespace-normal break-all font-mono text-txt-primary">{configDefaultSourceName}</span>
            </span>
          )}

          {isShellWorkspace && templateContent?.mode_hint === 'shell' && (
            <span
              className="inline-flex min-w-0 max-w-full select-text items-start gap-1 rounded-md border border-border-subtle bg-surface-overlay px-2 py-1 text-2xs text-txt-secondary"
              title={templateContent.path}
            >
              <FileCode className="mt-0.5 h-3 w-3 flex-none text-accent" />
              <span className="flex-none">{t('Loaded shell')}</span>
              <span className="min-w-0 whitespace-normal break-all font-mono text-txt-primary">{templateContent.label}</span>
            </span>
          )}
        </div>

        {!isShellWorkspace && <div className="flex w-full flex-wrap items-center justify-end gap-2 min-[701px]:ml-auto min-[701px]:w-auto">
          <div aria-label={t('Editor view')} className="inline-flex w-full overflow-hidden rounded-md border border-border-subtle bg-surface-overlay min-[701px]:w-auto">
            {(['grid', 'tree', 'yaml'] as const).map(mode => {
              const active = mode === 'yaml'
                  ? editorMode === 'yaml'
                  : editorMode === 'form' && formLayoutMode === mode
              return (
                <button
                  key={mode}
                  type="button"
                  aria-pressed={active}
                  onClick={() => handleDisplayModeChange(mode)}
                  className={clsx(
                    'touch-target inline-flex min-h-11 flex-1 items-center justify-center gap-1.5 border-l border-border-subtle px-3 py-1.5 text-xs font-medium transition-colors first:border-l-0 min-[701px]:min-h-0 min-[701px]:flex-none',
                    active
                      ? 'bg-surface-raised text-txt-primary'
                      : 'text-txt-secondary hover:bg-surface-raised/55 hover:text-txt-primary',
                  )}
                >
                  {mode === 'grid' && <LayoutGrid className="h-3 w-3" />}
                  {mode === 'tree' && <Workflow className="h-3 w-3" />}
                  {mode === 'yaml' && <FileCode className="h-3 w-3" />}
                  <span>{mode === 'yaml' ? 'YAML' : t(mode.charAt(0).toUpperCase() + mode.slice(1))}</span>
                </button>
              )
            })}
          </div>

          {editorMode === 'form' && formLayoutMode === 'grid' && (
            <div className="relative">
              <select
                aria-label={t('Form columns per row')}
                value={columns}
                onChange={event => setColumns(Number(event.target.value))}
                title={t('Columns per row')}
                className="touch-target h-11 appearance-none rounded-md border border-border-subtle bg-surface-overlay px-2.5 py-1.5 pr-6 text-base text-txt-primary outline-none transition-colors focus:border-border min-[701px]:h-auto min-[701px]:text-xs"
              >
                {[2, 3, 4, 5, 6, 7, 8].map(count => (
                  <option key={count} value={count}>{t(count > 1 ? '{{count}} cols' : '{{count}} col', { count })}</option>
                ))}
              </select>
              <ChevronDown className="pointer-events-none absolute right-1.5 top-1/2 h-3 w-3 -translate-y-1/2 text-txt-tertiary" />
            </div>
          )}

        </div>}
      </div>

      <div ref={generatorBodyRef} className={generatorBodyClassName}>
        <div className={generatorEditorClassName}>
          {!isShellWorkspace && loading ? (
            <div className="flex h-full items-center justify-center">
              <div className="animate-pulse text-xs text-txt-tertiary">{t('Loading template...')}</div>
            </div>
          ) : editorMode === 'form' ? (
            <GeneratorDraftEditContext.Provider value={markGeneratorDraftEdited}>
              <FormEditor
                config={parsedConfig}
                parseError={formConfig.error}
                columns={columns}
                layoutMode={formLayoutMode}
                openSignalValue={treeOpenValue}
                openSignalVersion={treeOpenSignal}
                declaredTypeMap={declaredTypeMap}
                pinnedParams={pinnedParams}
                batchParams={batchParams}
                onTogglePin={togglePin}
                onSetAllSections={setAllTreeSections}
                onChange={data => setYamlText(stringifyConfigYaml(data))}
              />
            </GeneratorDraftEditContext.Provider>
          ) : editorMode === 'yaml' ? (
            <div className="h-full p-3">
              <CodeTextEditor
                language="yaml"
                value={yamlText}
                onChange={setYamlText}
                theme={codeMirrorTheme}
                className="generator-code-editor"
                wrapStorageKey="pyruns.generator.yaml.wrap"
                ariaLabel={t('Task YAML editor')}
              />
            </div>
          ) : (
            <div className="h-full p-3">
              <CodeTextEditor
                language="shell"
                shellKind={shellRuntime?.terminal_kind}
                value={shellText}
                onChange={setShellText}
                theme={codeMirrorTheme}
                className="generator-code-editor"
                wrapStorageKey="pyruns.generator.shell.wrap"
                ariaLabel={t('Task shell editor')}
              />
            </div>
          )}
        </div>

        {!compactGeneratorLayout && (
          <button
            type="button"
            role="separator"
            tabIndex={0}
            aria-label={t('Resize generator settings panel')}
            aria-orientation="vertical"
            aria-valuemin={MIN_GENERATOR_SETTINGS_WIDTH}
            aria-valuemax={clampGeneratorSettingsWidth(MAX_GENERATOR_SETTINGS_WIDTH)}
            aria-valuenow={generatorSettingsWidth}
            onPointerDown={startGeneratorSettingsResize}
            onKeyDown={resizeGeneratorSettingsByKeyboard}
            className={clsx(
              'h-full w-1 flex-none cursor-col-resize touch-none transition-colors focus:outline-none focus:ring-2 focus:ring-accent/35',
              resizingGeneratorSettings ? 'bg-accent/45' : 'bg-transparent hover:bg-accent/25',
            )}
          />
        )}

        <aside
          className={generatorSettingsClassName}
          style={compactGeneratorLayout ? undefined : { width: generatorSettingsWidth }}
        >
          <div className={clsx('generator-fields space-y-3', !compactGeneratorLayout && 'min-h-0 flex-1 overflow-y-auto')}>
            <div className="space-y-1.5">
              <div>
                <label htmlFor="task-prefix" className="block text-sm font-medium text-txt-primary">{t('Task Prefix')}</label>
                <input
                  id="task-prefix"
                  value={namePrefix}
                  onChange={event => setNamePrefix(event.target.value)}
                  placeholder="task"
                  className="mt-1.5 h-11 w-full rounded-md border border-border bg-surface-overlay px-2.5 py-1.5 text-base text-txt-primary outline-none transition-colors focus:border-accent focus-visible:ring-1 focus-visible:ring-accent/30 min-[701px]:h-9 min-[701px]:text-sm"
                />
              </div>
              <label className="flex min-h-11 cursor-pointer items-center gap-2 text-xs text-txt-secondary min-[701px]:min-h-8">
                <input
                  type="checkbox"
                  checked={appendTimestamp}
                  onChange={event => setAppendTimestamp(event.target.checked)}
                  className="h-3.5 w-3.5 rounded border-border accent-accent"
                />
                <span>{t('Append timestamp')}</span>
              </label>
            </div>

            {editorMode === 'form' && batchParams.length > 0 && (
              <CompactSection
                title={t('Pinned Batch Inputs')}
                icon={<Pin className="h-3.5 w-3.5 text-accent" />}
                count={batchParams.length}
                bodyClassName="pt-1"
              >
                <div className="flex flex-wrap gap-1.5">
                  {batchTriggerDetails.map(param => (
                    <span
                      key={param.key}
                      className="rounded-md border border-accent/20 bg-accent/8 px-1.5 py-0.5 font-mono text-2xs text-accent"
                      title={param.label}
                    >
                      {param.label}
                    </span>
                  ))}
                </div>
              </CompactSection>
            )}

            {editorMode === 'form' && (
              <details className="group text-xs text-txt-secondary">
                <summary className="flex min-h-9 cursor-pointer items-center justify-between font-medium text-txt-primary">
                  {t('Batch Syntax')} <ChevronDown aria-hidden="true" className="size-3.5 group-open:rotate-180" />
                </summary>
                <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1.5 py-1 text-2xs">
                  <dt>{t('Product')}</dt><dd><code>lr: 0.001 | 0.01 | 0.1</code></dd>
                  <dt>{t('Zip')}</dt><dd><code>seed: (1 | 2 | 3)</code></dd>
                  <dt>{t('Range')}</dt><dd><code>epoch: 10:100:1</code></dd>
                </dl>
              </details>
            )}

            {editorMode === 'yaml' && (
              <CompactSection title={t('YAML Mode')} bodyClassName="space-y-1.5 p-2">
                <div className="text-2xs leading-relaxed text-txt-secondary">
                  {t('YAML mode creates exactly one config.yaml task.')}
                </div>
                <div className="text-2xs leading-relaxed text-txt-secondary">
                  {t('Batch syntax is disabled here. Switch to Grid or Tree for batch expansion and parameter pinning.')}
                </div>
                {yamlContainsBatchSyntax && (
                  <div className="rounded-md border border-amber-500/20 bg-amber-500/10 px-2.5 py-2 text-2xs text-amber-800 dark:text-amber-300">
                    {t('Batch syntax was detected in YAML mode, but YAML mode only creates one task. Use Grid or Tree mode if you want batch generation.')}
                  </div>
                )}
              </CompactSection>
            )}

            {editorMode === 'shell' && (
              <ShellRuntimePanel runtime={shellRuntime} runRoot={workspace?.run_root} />
            )}

            {error && !startError && (
              <CompactSection title={t('Status')} bodyClassName="space-y-1.5 p-2">
                <div role="alert" className="rounded-md border border-rose-500/20 bg-rose-500/10 px-3 py-2 text-xs text-rose-700 dark:text-rose-300" title={translateMessage(error)}>
                  {translateMessage(error)}
                </div>
              </CompactSection>
            )}

          </div>
          <div data-tour="generator-create" className="mt-auto shrink-0 border-t border-border-subtle bg-surface-raised pt-3">
            <label
              title={storageDescription}
              className={clsx(
                'touch-target mb-2 flex min-h-11 items-center gap-2 rounded-md px-1.5 text-sm font-medium text-txt-primary min-[701px]:min-h-8',
                generationBusy ? 'cursor-not-allowed opacity-60' : 'cursor-pointer hover:bg-surface-overlay',
              )}
            >
              <input
                type="checkbox"
                checked={taskStorage === 'local'}
                disabled={generationBusy}
                aria-labelledby="generator-task-storage-label"
                aria-describedby="generator-task-storage-description"
                onChange={event => {
                  const storage = event.target.checked ? 'local' : 'shared'
                  setStorageOverride(storage === defaultStorage ? null : storage)
                }}
                className="size-4 shrink-0 accent-accent"
              />
              <span id="generator-task-storage-label">{t('This device only')}</span>
              {taskStorage === 'local' && deviceHost && (
                <span className="ml-auto min-w-0 truncate font-mono text-2xs font-normal text-txt-secondary">{deviceHost}</span>
              )}
            </label>
            <span id="generator-task-storage-description" className="sr-only">{storageDescription}</span>
            <ActionButton
              icon={generationBusy && !submitting ? <Loader2 aria-hidden="true" className="h-4 w-4 animate-spin" /> : undefined}
              variant="primary"
              size="md"
              className="w-full"
              onClick={handleGenerate}
              disabled={generationBusy || Boolean(formConfig.error)}
            >
              {generationStatus === 'previewing'
                ? t('Previewing...')
                : generationStatus === 'creating'
                  ? t('Creating...')
                  : editorMode === 'shell' ? t('Create Shell Task') : hasBatchSyntax ? t('Preview Batch Tasks') : t('Generate Tasks')}
            </ActionButton>
            {isShellWorkspace && (
              <ActionButton
                variant="taskTone"
                data-task-tone="pending"
                size="md"
                className="mt-2 w-full"
                icon={submitting
                  ? <Loader2 aria-hidden="true" className="size-4 animate-spin" />
                  : <Play aria-hidden="true" className="size-3.5 fill-current" />}
                onClick={() => doCreate(currentGenerationPayload, 'createAndRun')}
                disabled={generationBusy || loading || !shellText.trim()}
              >
                {submitting ? t('Submitting...') : t('Create & Run')}
              </ActionButton>
            )}
            {startError && (
              <div role="alert" className="mt-2 break-words text-xs text-rose-700 dark:text-rose-300">
                {translateMessage(startError)} {t('Check the task in Manager before retrying.')}
              </div>
            )}
            <div role="status" aria-live="polite" aria-atomic="true">
              {generationBusy && (
                <span className="sr-only">{submitting ? t('Submitting...') : t(generationStatus === 'creating' ? 'Writing task folders...' : 'Preparing batch preview...')}</span>
              )}
              {!generationBusy && createdSummary && (
                <CreatedTaskSummary summary={createdSummary} onOpenManager={() => {
                  const { firstTaskName, source } = createdSummary
                  const { selectedSources, setSelectedSources } = useTaskStore.getState()
                  if (selectedSources && !selectedSources.includes(source)) {
                    setSelectedSources([...selectedSources, source])
                  }
                  navigate(firstTaskName ? `/manager?task=${encodeURIComponent(firstTaskName)}` : '/manager')
                }} />
              )}
            </div>
          </div>
        </aside>
      </div>

      <ConfirmDialog
        open={previewOpen}
        title={t('Batch Preview')}
        description={t('Review the expansion before writing task folders.')}
        confirmLabel={t('Generate All')}
        size="lg"
        onConfirm={() => doCreate(previewSnapshot?.payload || currentGenerationPayload)}
        onCancel={() => {
          setPreviewOpen(false)
          setPreviewData(null)
          setPreviewSnapshot(null)
        }}
      >
        {error && (
          <div
            role="alert"
            className="flex items-start gap-2 rounded-md border border-rose-500/25 bg-rose-500/10 px-3 py-2 text-xs text-rose-700 dark:text-rose-300"
          >
            <AlertTriangle className="mt-0.5 h-3.5 w-3.5 flex-none" />
            <span className="min-w-0 break-words">{translateMessage(error)}</span>
          </div>
        )}
        <BatchPreviewContent preview={previewData} triggers={batchTriggerDetails} />
      </ConfirmDialog>
    </div>
  )
}

function CreatedTaskSummary({
  summary,
  onOpenManager,
}: {
  summary: CreatedTaskResult
  onOpenManager: () => void
}) {
  return (
    <div className="mt-2.5 flex items-start gap-1.5 border-t border-border-subtle pt-2 text-xs text-txt-primary">
      <CheckCircle2 aria-hidden="true" className="mt-0.5 size-4 flex-none text-emerald-700 dark:text-emerald-400" />
      <div className="min-w-0">
        <p className="font-medium" title={summary.firstTaskName || undefined}>
          <span>{summary.runMessage
            ? t(summary.runMessage)
            : t(summary.count > 1 ? 'Created {{count}} {{kind}}s' : 'Created {{count}} {{kind}}', { count: summary.count, kind: t(summary.taskKind) })}</span>
          <span className="font-normal text-txt-secondary"> · {t(summary.source === 'local' ? 'This device' : 'Common tasks')}</span>
        </p>
        <button
          type="button"
          onClick={onOpenManager}
          className="inline-flex min-h-11 items-center gap-1.5 text-xs font-medium text-accent-ink hover:underline sm:min-h-8"
        >
          {t('Open in Manager')} <ArrowRight className="size-3.5" aria-hidden="true" />
        </button>
      </div>
    </div>
  )
}

function BatchPreviewContent({
  preview,
  triggers,
}: {
  preview: GeneratorPreview | null
  triggers: BatchTriggerDetail[]
}) {
  const count = preview?.count || 0

  return (
    <div className="space-y-4">
      <div className="grid gap-2 sm:grid-cols-2">
        <BatchPreviewMetric
          icon={<Hash className="h-3.5 w-3.5" />}
          label={t('Tasks to create')}
          value={count ? String(count) : '-'}
          accent
        />
        <BatchPreviewMetric
          icon={<Workflow className="h-3.5 w-3.5" />}
          label={t('Batch triggers')}
          value={String(triggers.length)}
        />
      </div>

      {triggers.length > 0 && (
        <section className="border-t border-border-subtle pt-3">
          <div className="mb-2 flex items-center gap-1.5 text-xs font-semibold text-txt-primary">
            <Workflow className="h-3.5 w-3.5 text-accent" />
            <span>{t('Batch triggers')}</span>
          </div>
          <div className="grid gap-2 sm:grid-cols-2">
            {triggers.map(item => (
              <div
                key={item.key}
                className="min-w-0 px-0.5 py-1.5"
                title={item.value}
              >
                <div className="flex items-center gap-2">
                  <span className="min-w-0 flex-1 truncate font-mono text-xs font-semibold text-txt-primary">
                    {item.label}
                  </span>
                  <span className="flex-none rounded-md bg-accent/8 px-1.5 py-0.5 text-[10px] font-medium uppercase tracking-[0.12em] text-accent">
                    {formatBatchKind(item.kind)}
                  </span>
                </div>
                <div className="mt-1 truncate font-mono text-2xs text-txt-tertiary">
                  {item.value}
                </div>
              </div>
            ))}
          </div>
        </section>
      )}

      <BatchPreviewList items={preview?.items || []} count={count} />
    </div>
  )
}

function BatchPreviewMetric({
  icon,
  label,
  value,
  accent = false,
}: {
  icon: ReactNode
  label: string
  value: string
  accent?: boolean
}) {
  return (
    <div
      className={clsx(
        'rounded-md px-3 py-2.5',
        accent ? 'bg-accent/8' : 'bg-surface-overlay/60',
      )}
    >
      <div className={clsx('mb-1 flex items-center gap-1.5 text-2xs', accent ? 'text-accent' : 'text-txt-tertiary')}>
        {icon}
        <span>{label}</span>
      </div>
      <div className="text-xl font-semibold leading-none text-txt-primary">{value}</div>
    </div>
  )
}

function BatchPreviewList({
  items,
  count,
}: {
  items: PreviewItem[]
  count: number
}) {
  return (
    <section className="border-t border-border-subtle pt-3">
      <div className="flex items-center justify-between px-0.5 pb-2">
        <div className="flex items-center gap-1.5 text-xs font-semibold text-txt-primary">
          <ListChecks className="h-3.5 w-3.5 text-accent" />
          <span>{t('Task samples')}</span>
        </div>
        <span className="text-2xs text-txt-tertiary">
          {items.length ? t('First {{count}}', { count: items.length }) : t('No preview')}
        </span>
      </div>
      <div className="max-h-[320px] space-y-1 overflow-y-auto">
        {items.map(item => (
          <div
            key={item.index}
            className="grid grid-cols-[56px_minmax(0,1fr)] gap-2 rounded-md px-2 py-2 odd:bg-surface-overlay/40"
            title={item.config_text?.trim() || item.preview}
          >
            <span className="text-center font-mono text-2xs font-semibold text-txt-secondary">
              #{item.index}
            </span>
            <span className="min-w-0 break-words font-mono text-xs leading-relaxed text-txt-secondary">
              {compactPreviewText(item.preview)}
            </span>
          </div>
        ))}
        {count > items.length && (
          <div className="px-2 py-1.5 text-xs text-txt-tertiary">
            {t(count - items.length > 1 ? 'Plus {{count}} more tasks' : 'Plus {{count}} more task', { count: count - items.length })}
          </div>
        )}
      </div>
    </section>
  )
}

function ShellRuntimePanel({
  runtime,
  runRoot,
}: {
  runtime?: ShellRuntimeInfo
  runRoot?: string
}) {
  const currentShell = t(runtime?.display_name || 'Follow current terminal')
  const executable = runtime?.executable || t('Auto-detect')
  const mode = runtime?.mode === 'custom' ? t('Custom') : t('Follow')

  return (
    <details className="group">
      <summary className="flex min-h-11 cursor-pointer list-none items-center gap-2 text-xs min-[701px]:min-h-8">
        <Terminal aria-hidden="true" className="size-4 shrink-0 text-txt-secondary" />
        <span className="shrink-0 font-medium text-txt-primary">{t('Shell Runtime')}</span>
        <span className="ml-auto truncate text-txt-secondary" title={currentShell}>{currentShell}</span>
        <ChevronDown aria-hidden="true" className="size-3.5 shrink-0 text-txt-secondary group-open:rotate-180" />
      </summary>
      <div className="space-y-1.5 py-1.5">
        <ShellRuntimeRow label={t('Resolved file')} value={getShellConfigFilename(runtime)} mono />
        <ShellRuntimeRow label={t('Workspace folder')} value={pathLeaf(runRoot) || '_shell_'} mono />
        <ShellRuntimeRow label={t('Mode')} value={mode} />
        <ShellRuntimeRow label={t('Executable')} value={executable} mono />
      </div>
    </details>
  )
}

function ShellRuntimeRow({
  label,
  value,
  mono = false,
}: {
  label: string
  value: string
  mono?: boolean
}) {
  return (
    <div className="flex items-center justify-between gap-2 text-2xs">
      <span className="text-txt-tertiary">{label}</span>
      <span className={clsx('min-w-0 truncate text-right text-txt-primary', mono && 'font-mono')} title={value}>
        {value}
      </span>
    </div>
  )
}

function SectionExpandControls({
  onSetAllSections,
}: {
  onSetAllSections: (open: boolean) => void
}) {
  return (
    <div className="inline-flex shrink-0 overflow-hidden rounded-md border border-border-subtle bg-surface-overlay">
      <button
        type="button"
        title={t('Expand all sections')}
        aria-label={t('Expand all sections')}
        onClick={() => onSetAllSections(true)}
        className="touch-target inline-flex h-11 w-11 items-center justify-center text-txt-secondary transition-colors hover:bg-surface-raised/60 hover:text-txt-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/25 sm:h-7 sm:w-7"
      >
        <UnfoldVertical className="h-3.5 w-3.5" />
      </button>
      <button
        type="button"
        title={t('Collapse all sections')}
        aria-label={t('Collapse all sections')}
        onClick={() => onSetAllSections(false)}
        className="touch-target inline-flex h-11 w-11 items-center justify-center border-l border-border-subtle text-txt-secondary transition-colors hover:bg-surface-raised/60 hover:text-txt-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/25 sm:h-7 sm:w-7"
      >
        <FoldVertical className="h-3.5 w-3.5" />
      </button>
    </div>
  )
}

function FormEditor({
  config,
  parseError,
  columns,
  layoutMode,
  openSignalValue,
  openSignalVersion,
  declaredTypeMap,
  pinnedParams,
  batchParams,
  onTogglePin,
  onSetAllSections,
  onChange,
}: {
  config: ConfigMap | null
  parseError?: string
  columns: number
  layoutMode: FormLayoutMode
  openSignalValue: boolean
  openSignalVersion: number
  declaredTypeMap: Record<string, keyof typeof PARAM_TYPE_STYLES>
  pinnedParams: string[]
  batchParams: string[]
  onTogglePin: (key: string) => void
  onSetAllSections: (open: boolean) => void
  onChange: (data: ConfigMap) => void
}) {
  const pinnedRows = useMemo(
    () => config ? collectPinnedRows(config, pinnedParams, declaredTypeMap, batchParams) : [],
    [batchParams, config, declaredTypeMap, pinnedParams]
  )
  const pinnedRowKeys = useMemo(() => new Set(pinnedRows.map(row => row.fullKey)), [pinnedRows])

  if (parseError) {
    return (
      <div role="alert" className="h-full overflow-y-auto">
        <EmptyState title={t('Cannot edit this YAML')} description={t('{{error}} Switch to YAML to correct it.', { error: translateMessage(parseError) })} />
      </div>
    )
  }
  if (!config || config.size === 0) {
    return <EmptyState title={t('No parameters')} description={t('Load a template to edit parameters')} />
  }
  const data = config

  const allKeys = [...data.keys()].filter(key => !String(key).startsWith('_meta'))
  const hasNestedSections = allKeys.some(key => isNestedGroup(data.get(key)))

  const handleChange = (key: ConfigKey, value: any) => {
    const next = new Map(data).set(key, value)
    onChange(next)
  }

  const handlePinnedChange = (fullKey: string, value: any) => {
    const path = configPathFromId(fullKey)
    if (!path) return
    const next = updateConfigValue(data, path, value)
    onChange(next)
  }

  if (layoutMode === 'tree') {
    return (
      <TreeParameterExplorer
        data={data}
        openSignalValue={openSignalValue}
        openSignalVersion={openSignalVersion}
        declaredTypeMap={declaredTypeMap}
        pinnedRows={pinnedRows}
        pinnedParams={pinnedParams}
        pinnedRowKeys={pinnedRowKeys}
        batchParams={batchParams}
        onTogglePin={onTogglePin}
        onSetAllSections={onSetAllSections}
        onChangeRoot={handleChange}
        onChangePath={handlePinnedChange}
      />
    )
  }

  const visibleKeys = allKeys.filter(key => !String(key).startsWith('_meta') && !pinnedRowKeys.has(configPathId([key])))
  const gridStyle = buildColumnGridStyle(columns)
  const contentStyle = gridStyle
  const contentClassName = 'grid gap-x-3 gap-y-1.5 overflow-x-auto pb-0.5'
  const childSectionClassName = 'col-span-full'

  return (
    <div className="h-full overflow-y-auto p-3">
      {pinnedRows.length > 0 && (
        <PinnedParameters
          rows={pinnedRows}
          columns={columns}
          layoutMode={layoutMode}
          onTogglePin={onTogglePin}
          onChange={handlePinnedChange}
        />
      )}
      <div className={clsx('mb-2 flex flex-wrap items-center gap-2', pinnedRows.length > 0 && 'mt-3')}>
        <div className="flex items-center gap-1.5 text-2xs font-bold uppercase tracking-[0.16em] text-txt-tertiary">
          <LayoutGrid className="h-3.5 w-3.5" />
          <span>{pinnedRows.length > 0 ? t('All Parameters') : t('Parameters')}</span>
        </div>
        {hasNestedSections && (
          <div className="ml-auto">
            <SectionExpandControls onSetAllSections={onSetAllSections} />
          </div>
        )}
      </div>
      <div
        className={contentClassName}
        style={contentStyle}
      >
        {visibleKeys.map(key => {
          const value = data.get(key)
          if (isNestedGroup(value)) {
            return (
              <div key={configPathId([key])} className={childSectionClassName}>
                <NestedSection
                  name={formatConfigPath([key])}
                  data={value}
                  depth={0}
                  columns={columns}
                  layoutMode={layoutMode}
                  openSignalValue={openSignalValue}
                  openSignalVersion={openSignalVersion}
                  declaredTypeMap={declaredTypeMap}
                  pinnedParams={pinnedParams}
                  pinnedRowKeys={pinnedRowKeys}
                  batchParams={batchParams}
                  prefix={[key]}
                  onTogglePin={onTogglePin}
                  onChange={next => handleChange(key, next)}
                />
              </div>
            )
          }
          return (
            <ParamRow
              key={configPathId([key])}
              name={formatConfigPath([key])}
              value={value}
              declaredType={declaredTypeMap[configPathId([key])]}
              layoutMode={layoutMode}
              pinned={pinnedParams.includes(configPathId([key]))}
              batchActive={batchParams.includes(configPathId([key]))}
              onChange={next => handleChange(key, next)}
              onTogglePin={() => onTogglePin(configPathId([key]))}
            />
          )
        })}
      </div>
    </div>
  )
}

function TreeParameterExplorer({
  data,
  openSignalValue,
  openSignalVersion,
  declaredTypeMap,
  pinnedRows,
  pinnedParams,
  pinnedRowKeys,
  batchParams,
  onTogglePin,
  onSetAllSections,
  onChangeRoot,
  onChangePath,
}: {
  data: ConfigMap
  openSignalValue: boolean
  openSignalVersion: number
  declaredTypeMap: Record<string, keyof typeof PARAM_TYPE_STYLES>
  pinnedRows: PinnedParamRow[]
  pinnedParams: string[]
  pinnedRowKeys: Set<string>
  batchParams: string[]
  onTogglePin: (key: string) => void
  onSetAllSections: (open: boolean) => void
  onChangeRoot: (key: ConfigKey, value: any) => void
  onChangePath: (fullKey: string, value: any) => void
}) {
  const [selectedPath, setSelectedPath] = useState('')
  const [filterText, setFilterText] = useState('')
  const [outlineCollapsed, setOutlineCollapsed] = useState(readCompactGeneratorLayout)
  const [outlineWidth, setOutlineWidth] = useState(readStoredTreeOutlineWidth)
  const [resizingOutline, setResizingOutline] = useState(false)
  const explorerRef = useRef<HTMLDivElement>(null)
  const pendingOutlineWidthRef = useRef(outlineWidth)
  const outlineResizeFrameRef = useRef<number | null>(null)
  const outlineSections = useMemo(() => {
    const rootEntries = [...data.keys()].filter(key => !String(key).startsWith('_meta'))
    return [
      {
        name: 'All parameters',
        path: '',
        keys: [],
        depth: -1,
        childCount: rootEntries.length,
        leafCount: countLeafParams(data),
      },
      ...collectTreeSections(data),
    ]
  }, [data])
  const outlinePathSet = useMemo(() => new Set(outlineSections.map(section => section.path)), [outlineSections])
  const query = filterText.trim().toLowerCase()
  const searchRows = useMemo(() => {
    if (!query) {
      return [] as PinnedParamRow[]
    }
    return collectParamRows(data, declaredTypeMap, batchParams).filter(row => {
      const pathText = formatConfigPath(row.path).toLowerCase()
      const valueText = stringifyEditable(row.value).toLowerCase()
      return pathText.includes(query) || valueText.includes(query)
    })
  }, [batchParams, data, declaredTypeMap, query])
  const selectedSection = outlineSections.find(section => section.path === selectedPath) || outlineSections[0]
  const selectedValue = getConfigValue(data, selectedSection.keys)
  const selectedData = isNestedGroup(selectedValue) ? selectedValue : data
  const selectedCrumbs = selectedPath ? selectedSection.keys.map(key => formatConfigPath([key])) : ['config']

  useEffect(() => {
    const query = window.matchMedia('(max-width: 700px)')
    const handleCompactLayout = () => {
      if (query.matches) {
        setOutlineCollapsed(true)
      }
    }
    handleCompactLayout()
    query.addEventListener('change', handleCompactLayout)
    return () => query.removeEventListener('change', handleCompactLayout)
  }, [])

  useEffect(() => {
    if (!outlinePathSet.has(selectedPath)) {
      setSelectedPath('')
    }
  }, [outlinePathSet, selectedPath])

  const startOutlineResize = useCallback((event: ReactPointerEvent<HTMLButtonElement>) => {
    event.preventDefault()
    setResizingOutline(true)
  }, [])

  useEffect(() => {
    if (!resizingOutline) {
      return
    }

    const previousCursor = document.body.style.cursor
    const previousUserSelect = document.body.style.userSelect
    document.body.style.cursor = 'col-resize'
    document.body.style.userSelect = 'none'

    const persistOutlineWidth = (next: number) => {
      try {
        window.localStorage.setItem(TREE_OUTLINE_WIDTH_STORAGE_KEY, String(next))
      } catch {
        // Keep resizing responsive even if storage is unavailable.
      }
    }

    const applyPendingOutlineWidth = () => {
      outlineResizeFrameRef.current = null
      setOutlineWidth(pendingOutlineWidthRef.current)
    }

    const handlePointerMove = (event: PointerEvent) => {
      const rect = explorerRef.current?.getBoundingClientRect()
      const left = rect?.left ?? 0
      pendingOutlineWidthRef.current = clampTreeOutlineWidth(event.clientX - left)
      if (outlineResizeFrameRef.current == null) {
        outlineResizeFrameRef.current = window.requestAnimationFrame(applyPendingOutlineWidth)
      }
    }

    const stopResize = () => {
      if (outlineResizeFrameRef.current != null) {
        window.cancelAnimationFrame(outlineResizeFrameRef.current)
        outlineResizeFrameRef.current = null
      }
      setOutlineWidth(pendingOutlineWidthRef.current)
      persistOutlineWidth(pendingOutlineWidthRef.current)
      setResizingOutline(false)
    }

    window.addEventListener('pointermove', handlePointerMove)
    window.addEventListener('pointerup', stopResize, { once: true })
    window.addEventListener('pointercancel', stopResize, { once: true })

    return () => {
      window.removeEventListener('pointermove', handlePointerMove)
      window.removeEventListener('pointerup', stopResize)
      window.removeEventListener('pointercancel', stopResize)
      if (outlineResizeFrameRef.current != null) {
        window.cancelAnimationFrame(outlineResizeFrameRef.current)
        outlineResizeFrameRef.current = null
      }
      document.body.style.cursor = previousCursor
      document.body.style.userSelect = previousUserSelect
    }
  }, [resizingOutline])

  return (
    <div
      ref={explorerRef}
      className={clsx(
        'grid h-full min-h-0 p-3',
        outlineCollapsed ? 'grid-cols-[minmax(0,1fr)]' : 'gap-2',
      )}
      style={outlineCollapsed ? undefined : { gridTemplateColumns: `${outlineWidth}px 4px minmax(0,1fr)` }}
    >
      {!outlineCollapsed && (
      <aside className="flex min-h-0 flex-col overflow-hidden rounded-md border border-border-subtle bg-surface-raised/85">
        <div className="border-b border-border-subtle p-2">
          <div className="mb-2 flex items-center justify-between gap-2">
            <span className="text-2xs font-bold uppercase tracking-[0.16em] text-txt-tertiary">{t('Outline')}</span>
            <button
              type="button"
              onClick={() => setOutlineCollapsed(true)}
              className="inline-flex h-6 items-center gap-1 rounded-md px-2 text-2xs font-medium text-txt-tertiary transition-colors hover:bg-surface-overlay hover:text-txt-primary"
            >
              <ChevronLeft className="h-3 w-3" />
              {t('Hide')}
            </button>
          </div>
          <div className="relative">
            <Search className="pointer-events-none absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-txt-tertiary" />
            <input
              value={filterText}
              onChange={event => setFilterText(event.target.value)}
              placeholder={t('Search path or value')}
              className="w-full rounded-md border border-border-subtle bg-surface-overlay py-1.5 pl-7 pr-2 text-xs text-txt-primary outline-none transition-colors placeholder:text-txt-tertiary focus:border-border"
            />
          </div>
        </div>
        <div className="min-h-0 flex-1 overflow-y-auto p-1.5">
          <div className="space-y-0.5">
            {outlineSections.map(section => {
              const active = !query && selectedPath === section.path
              const indent = section.path ? 10 + section.depth * 14 : 8
              return (
                <button
                  key={section.path || '__root__'}
                  type="button"
                  onClick={() => {
                    setFilterText('')
                    setSelectedPath(section.path)
                  }}
                  title={formatConfigPath(section.keys) || t('All parameters')}
                  className={clsx(
                    'flex w-full min-w-0 items-center gap-1.5 rounded-md py-1.5 pr-2 text-left text-xs transition-colors',
                    active
                      ? 'bg-accent/10 text-accent'
                      : 'text-txt-secondary hover:bg-surface-overlay hover:text-txt-primary',
                  )}
                  style={{ paddingLeft: `${indent}px` }}
                >
                  {section.path ? (
                    <ChevronRight className="h-3 w-3 flex-none text-txt-tertiary" />
                  ) : (
                    <Workflow className="h-3 w-3 flex-none" />
                  )}
                  <span className="min-w-0 flex-1 truncate font-semibold">{section.path ? section.name : t(section.name)}</span>
                  <span className="rounded-md bg-surface-overlay px-1.5 py-0.5 text-2xs text-txt-tertiary">
                    {section.leafCount}
                  </span>
                </button>
              )
            })}
          </div>
        </div>
      </aside>
      )}

      {!outlineCollapsed && (
        <button
          type="button"
          aria-label={t('Resize parameter outline')}
          aria-orientation="vertical"
          onPointerDown={startOutlineResize}
          className={clsx(
            'h-full w-1 cursor-col-resize touch-none transition-colors focus:outline-none focus:ring-2 focus:ring-accent/35',
            resizingOutline ? 'bg-accent/45' : 'bg-transparent hover:bg-accent/25',
          )}
        />
      )}

      <section className="flex min-h-0 min-w-0 flex-col overflow-hidden bg-surface-raised">
        <div className="border-b border-border-subtle px-3 py-2">
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            {outlineCollapsed && (
              <button
                type="button"
                onClick={() => setOutlineCollapsed(false)}
                className="inline-flex h-7 items-center gap-1 rounded-md border border-border-subtle bg-surface-overlay px-2 text-xs font-medium text-txt-secondary transition-colors hover:text-txt-primary"
              >
                <Workflow className="h-3.5 w-3.5" />
                {t('Outline')}
              </button>
            )}
            <h3 className="min-w-0 truncate text-sm font-semibold text-txt-primary">
              {query ? t('Search results') : selectedSection.path ? selectedSection.name : t(selectedSection.name)}
            </h3>
            <span className="rounded-md bg-surface-overlay px-1.5 py-0.5 text-2xs text-txt-secondary">
              {query ? searchRows.length : selectedSection.leafCount}
            </span>
            {outlineSections.length > 1 && (
              <div className="ml-auto">
                <SectionExpandControls onSetAllSections={onSetAllSections} />
              </div>
            )}
          </div>
          <div className="mt-1 flex min-w-0 flex-wrap items-center gap-1 text-2xs text-txt-tertiary">
            {(query ? [t('filter'), filterText.trim()] : selectedCrumbs).filter(Boolean).map((crumb, index) => (
              <span key={`${crumb}-${index}`} className="font-mono">
                {index > 0 ? `/ ${crumb}` : crumb}
              </span>
            ))}
          </div>
        </div>

        <div className="min-h-0 flex-1 overflow-y-auto p-2.5">
          {pinnedRows.length > 0 && !query && (
            <PinnedParameters
              rows={pinnedRows}
              columns={1}
              layoutMode="tree"
              onTogglePin={onTogglePin}
              onChange={onChangePath}
            />
          )}

          {query ? (
            <SearchResultRows
              rows={searchRows}
              pinnedParams={pinnedParams}
              onTogglePin={onTogglePin}
              onChange={onChangePath}
            />
          ) : selectedPath ? (
            <NestedSection
              name={selectedSection.name}
              data={selectedData}
              depth={0}
              columns={1}
              layoutMode="tree"
              openSignalValue={openSignalValue}
              openSignalVersion={openSignalVersion}
              declaredTypeMap={declaredTypeMap}
              pinnedParams={pinnedParams}
              pinnedRowKeys={pinnedRowKeys}
              batchParams={batchParams}
              prefix={selectedSection.keys}
              onTogglePin={onTogglePin}
              onChange={next => onChangePath(selectedPath, next)}
            />
          ) : (
            <div className="space-y-4">
              {[...data].filter(([key, value]) => (
                !String(key).startsWith('_meta') && !isNestedGroup(value) && !pinnedRowKeys.has(configPathId([key]))
              )).length > 0 && (
                <div className="space-y-2.5 px-2.5 py-2">
                  <div className="flex items-center gap-1.5 text-2xs font-bold uppercase tracking-[0.16em] text-txt-tertiary">
                    <Workflow className="h-3.5 w-3.5" />
                    <span>{t('Global Parameters')}</span>
                  </div>
                  <div className="space-y-1.5">
                    {[...data].filter(([key, value]) => (
                      !String(key).startsWith('_meta') && !isNestedGroup(value) && !pinnedRowKeys.has(configPathId([key]))
                    )).map(([key, value]) => (
                      <ParamRow
                        key={configPathId([key])}
                        name={formatConfigPath([key])}
                        value={value}
                        declaredType={declaredTypeMap[configPathId([key])]}
                        layoutMode="tree"
                        pinned={pinnedParams.includes(configPathId([key]))}
                        batchActive={batchParams.includes(configPathId([key]))}
                        onChange={next => onChangeRoot(key, next)}
                        onTogglePin={() => onTogglePin(configPathId([key]))}
                      />
                    ))}
                  </div>
                </div>
              )}

              {outlineSections.filter(section => section.path && section.depth === 0).map(section => {
                const sectionData = getConfigValue(data, section.keys)
                if (!isNestedGroup(sectionData)) return null
                return (
                  <NestedSection
                    key={section.path}
                    name={section.name}
                    data={sectionData}
                    depth={0}
                    columns={1}
                    layoutMode="tree"
                    openSignalValue={openSignalValue}
                    openSignalVersion={openSignalVersion}
                    declaredTypeMap={declaredTypeMap}
                    pinnedParams={pinnedParams}
                    pinnedRowKeys={pinnedRowKeys}
                    batchParams={batchParams}
                    prefix={section.keys}
                    onTogglePin={onTogglePin}
                    onChange={next => onChangePath(section.path, next)}
                  />
                )
              })}
            </div>
          )}
        </div>
      </section>
    </div>
  )
}

function RootSectionOverview({
  data,
  sections,
  declaredTypeMap,
  pinnedParams,
  pinnedRowKeys,
  batchParams,
  onTogglePin,
  onChangeRoot,
  onSelectPath,
}: {
  data: ConfigMap
  sections: TreeSectionNode[]
  declaredTypeMap: Record<string, keyof typeof PARAM_TYPE_STYLES>
  pinnedParams: string[]
  pinnedRowKeys: Set<string>
  batchParams: string[]
  onTogglePin: (key: string) => void
  onChangeRoot: (key: ConfigKey, value: any) => void
  onSelectPath: (path: string) => void
}) {
  const scalarEntries = [...data].filter(([key, value]) => (
    !String(key).startsWith('_meta') && !isNestedGroup(value) && !pinnedRowKeys.has(configPathId([key]))
  ))

  return (
    <div className="space-y-3">
      {scalarEntries.length > 0 && (
        <div className="grid gap-2" style={buildColumnGridStyle(1)}>
          {scalarEntries.map(([key, value]) => (
            <ParamRow
              key={configPathId([key])}
              name={formatConfigPath([key])}
              value={value}
              declaredType={declaredTypeMap[configPathId([key])]}
              layoutMode="tree"
              pinned={pinnedParams.includes(configPathId([key]))}
              batchActive={batchParams.includes(configPathId([key]))}
              onChange={next => onChangeRoot(key, next)}
              onTogglePin={() => onTogglePin(configPathId([key]))}
            />
          ))}
        </div>
      )}

      {sections.length > 0 && (
        <div>
          <div className="mb-2 flex items-center gap-1.5 text-2xs font-bold uppercase tracking-[0.16em] text-txt-tertiary">
            <Workflow className="h-3.5 w-3.5" />
            <span>{t('Sections')}</span>
          </div>
          <div className="space-y-2">
            {sections.map(section => (
              <button
                key={section.path}
                type="button"
                onClick={() => onSelectPath(section.path)}
                className="group block w-full min-w-0 rounded-md border border-border bg-surface-raised px-3 py-2 text-left shadow-sm transition-colors hover:border-accent/40 hover:bg-surface-overlay"
              >
                <div className="flex min-w-0 items-center gap-2">
                  <ChevronRight className="h-3.5 w-3.5 flex-none text-txt-tertiary transition-transform group-hover:translate-x-0.5" />
                  <span className="min-w-0 flex-1 truncate text-sm font-semibold text-txt-primary">
                    {section.name}
                  </span>
                  <span className="rounded-md bg-surface-overlay px-1.5 py-0.5 text-2xs text-txt-secondary">
                    {section.leafCount}
                  </span>
                </div>
                <div className="mt-1 truncate font-mono text-2xs text-txt-tertiary" title={formatConfigPath(section.keys)}>
                  {formatConfigPath(section.keys)}
                </div>
              </button>
            ))}
          </div>
        </div>
      )}
    </div>
  )
}

function SearchResultRows({
  rows,
  pinnedParams,
  onTogglePin,
  onChange,
}: {
  rows: PinnedParamRow[]
  pinnedParams: string[]
  onTogglePin: (key: string) => void
  onChange: (fullKey: string, value: any) => void
}) {
  if (rows.length === 0) {
    return (
      <div className="rounded-md border border-dashed border-border-subtle bg-surface-overlay/40 px-3 py-8 text-center text-sm text-txt-tertiary">
        {t('No matching parameters.')}
      </div>
    )
  }

  return (
    <div className="space-y-2">
      {rows.map(row => (
        <div key={row.fullKey} className="rounded-md border border-border bg-surface-raised p-1.5 shadow-sm">
          <div className="mb-1 truncate px-1 font-mono text-2xs text-txt-tertiary" title={formatConfigPath(row.path)}>
            {formatConfigPath(row.path)}
          </div>
          <ParamRow
            name={row.name}
            value={row.value}
            declaredType={row.declaredType}
            layoutMode="tree"
            pinned={pinnedParams.includes(row.fullKey)}
            batchActive={row.batchActive}
            onChange={next => onChange(row.fullKey, next)}
            onTogglePin={() => onTogglePin(row.fullKey)}
          />
        </div>
      ))}
    </div>
  )
}

function PinnedParameters({
  rows,
  columns,
  layoutMode,
  onTogglePin,
  onChange,
}: {
  rows: PinnedParamRow[]
  columns: number
  layoutMode: FormLayoutMode
  onTogglePin: (key: string) => void
  onChange: (fullKey: string, value: any) => void
}) {
  const gridStyle = buildColumnGridStyle(columns)
  const contentStyle = gridStyle
  const contentClassName = 'grid gap-2 overflow-x-auto pb-1'

  return (
    <CompactSection
      title={t('Pinned Parameters')}
      count={rows.length}
      icon={<Pin className="h-3.5 w-3.5 text-accent" />}
      accent
      className="mb-3 rounded-md border border-accent/20 bg-accent/5 p-2"
      bodyClassName="pt-0"
    >
      <div
        className={contentClassName}
        style={contentStyle}
      >
        {rows.map(row => (
          <ParamRow
            key={row.fullKey}
            name={formatConfigPath(row.path)}
            value={row.value}
            declaredType={row.declaredType}
            layoutMode={layoutMode}
            pinned
            batchActive={row.batchActive}
            onChange={next => onChange(row.fullKey, next)}
            onTogglePin={() => onTogglePin(row.fullKey)}
          />
        ))}
      </div>
    </CompactSection>
  )
}

function NestedSection({
  name,
  data,
  depth,
  columns,
  layoutMode,
  openSignalValue,
  openSignalVersion,
  declaredTypeMap,
  pinnedParams,
  pinnedRowKeys,
  batchParams,
  prefix,
  onTogglePin,
  onChange,
}: {
  name: string
  data: ConfigMap
  depth: number
  columns: number
  layoutMode: FormLayoutMode
  openSignalValue: boolean
  openSignalVersion: number
  declaredTypeMap: Record<string, keyof typeof PARAM_TYPE_STYLES>
  pinnedParams: string[]
  pinnedRowKeys: Set<string>
  batchParams: string[]
  prefix: ConfigPath
  onTogglePin: (key: string) => void
  onChange: (data: ConfigMap) => void
}) {
  const [open, setOpen] = useState(true)
  const visibleEntries = [...data].filter(([key]) => !String(key).startsWith('_meta'))
  const treeSection = layoutMode === 'tree'
  const treeConnector = treeSection && depth > 0
  const effectiveColumns = Math.max(1, columns)
  const gridStyle = buildColumnGridStyle(effectiveColumns)
  const contentStyle = layoutMode === 'tree' ? undefined : gridStyle
  const contentClassName = layoutMode === 'tree' ? 'space-y-1.5' : 'grid gap-x-3 gap-y-1.5 overflow-x-auto pb-0.5'
  const childSectionClassName = layoutMode === 'tree' ? 'w-full' : 'col-span-full'

  useEffect(() => {
    setOpen(openSignalValue)
  }, [openSignalValue, openSignalVersion])

  const handleChange = (key: ConfigKey, value: any) => {
    onChange(new Map(data).set(key, value))
  }

  return (
    <div
      className={clsx(
        'relative box-border transition-colors',
        treeSection
          ? 'overflow-hidden bg-transparent'
          : 'relative',
        !treeSection && depth === 0 && 'overflow-hidden rounded-md border border-border bg-surface-raised shadow-sm',
        !treeSection && depth > 0 && 'border-l-2 border-border pl-3',
      )}
    >
      {treeConnector && (
        <div className="pointer-events-none absolute bottom-0 left-0 top-4 border-l border-dashed border-border-strong/60" />
      )}
      <button
        type="button"
        onClick={() => setOpen(!open)}
        aria-expanded={open}
        className={clsx(
          'relative flex min-h-8 w-full items-center gap-1.5 text-left transition-colors group',
          treeSection
            ? 'px-2.5 py-1.5 hover:bg-surface-overlay/70 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/25'
            : 'px-2.5 py-1.5 hover:bg-surface-overlay',
          treeSection && depth === 0 && open && 'border-b border-border-subtle',
          treeSection && depth > 0 && 'rounded-md',
          !treeSection && depth === 0 && open && 'border-b border-border bg-surface-overlay/55',
          !treeSection && depth > 0 && 'rounded-md bg-surface-base',
        )}
        title={t('{{path}} ({{count}} fields)', { path: formatConfigPath(prefix), count: data.size })}
      >
        {treeConnector && (
          <span className="absolute left-0 top-1/2 w-2 border-t border-dashed border-border-strong/60" />
        )}
        {open ? <ChevronDown className="h-3.5 w-3.5 text-txt-tertiary group-hover:text-accent transition-colors" /> : <ChevronRight className="h-3.5 w-3.5 text-txt-tertiary group-hover:text-accent transition-colors" />}
        <span className="truncate text-sm font-semibold text-txt-primary group-hover:text-accent transition-colors" title={name}>{name}</span>
        {depth > 0 && (
          <span className="min-w-0 truncate font-mono text-2xs text-txt-tertiary">
            {formatConfigPath(prefix)}
          </span>
        )}
        <span className="rounded-md bg-surface-overlay px-1.5 py-0.5 text-2xs font-medium text-txt-secondary">
          {visibleEntries.length}
        </span>
      </button>
      {open && (
        <div className={treeSection ? 'ml-4 border-l border-dashed border-border-strong/60 pb-1 pl-4 pt-1' : (depth === 0 ? 'p-1.5' : 'pb-1 pl-3 pt-0.5')}>
          <div
            className={contentClassName}
            style={contentStyle}
          >
            {visibleEntries.map(([key, value]) => {
              const path = [...prefix, key]
              const fullKey = configPathId(path)
              if (isNestedGroup(value)) {
                return (
                  <div key={configPathId([key])} className={childSectionClassName}>
                    <NestedSection
                      name={formatConfigPath([key])}
                      data={value}
                      depth={depth + 1}
                      columns={columns}
                      layoutMode={layoutMode}
                      openSignalValue={openSignalValue}
                      openSignalVersion={openSignalVersion}
                      declaredTypeMap={declaredTypeMap}
                      pinnedParams={pinnedParams}
                      pinnedRowKeys={pinnedRowKeys}
                      batchParams={batchParams}
                      prefix={path}
                      onTogglePin={onTogglePin}
                      onChange={next => handleChange(key, next)}
                    />
                  </div>
                )
              }
              if (pinnedRowKeys.has(fullKey)) {
                return null
              }
              return (
                <ParamRow
                  key={configPathId([key])}
                  name={formatConfigPath([key])}
                  value={value}
                  declaredType={declaredTypeMap[fullKey]}
                  layoutMode={layoutMode}
                  pinned={pinnedParams.includes(fullKey)}
                  batchActive={batchParams.includes(fullKey)}
                  onChange={next => handleChange(key, next)}
                  onTogglePin={() => onTogglePin(fullKey)}
                />
              )
            })}
          </div>
        </div>
      )}
    </div>
  )
}

function ParamRow({
  name,
  value,
  declaredType,
  layoutMode,
  pinned,
  batchActive,
  onChange,
  onTogglePin,
}: {
  name: string
  value: any
  declaredType?: keyof typeof PARAM_TYPE_STYLES
  layoutMode?: FormLayoutMode
  pinned?: boolean
  batchActive?: boolean
  onChange: (value: any) => void
  onTogglePin: () => void
}) {
  const inferredType = declaredType || inferParamType(value)
  const editingRef = useRef(false)
  const originalTypeRef = useRef(inferredType)
  if (!editingRef.current) {
    originalTypeRef.current = inferredType
  }
  const originalType = editingRef.current ? originalTypeRef.current : inferredType
  const treeParamRow = layoutMode === 'tree'
  const markDraftEdited = useContext(GeneratorDraftEditContext)

  const [localValue, setLocalValue] = useState(stringifyEditable(value))

  useEffect(() => {
    setLocalValue(stringifyEditable(value))
  }, [value])

  const hasBatch = localValue.includes('|') || /^\s*-?\d+\s*:\s*-?\d+(?:\s*:\s*-?\d+)?\s*$/.test(localValue.trim())

  const handleLocalValueChange = (nextValue: string) => {
    setLocalValue(nextValue)
    markDraftEdited()
    onChange(nextValue)
  }

  const commitValue = () => {
    const next = localValue.trim()
    if (originalType === 'bool' && !hasBatch) {
      if (next === 'true' || next === 'True' || next === '1') {
        onChange(true)
        return
      }
      if (next === 'false' || next === 'False' || next === '0') {
        onChange(false)
        return
      }
    }
    if (!hasBatch && next !== '') {
      if (originalType === 'int') {
        const integer = parseIntegerInput(next)
        if (integer !== null) {
          onChange(integer)
          return
        }
      } else if (originalType === 'float' && (!Number.isNaN(Number(next)) || /^\.?nan$/i.test(next))) {
        onChange(Number(next))
        return
      }
    }
    if (originalType === 'list') {
      try {
        const parsed = parseConfigYaml(localValue)
        if (Array.isArray(parsed)) {
          onChange(parsed)
          return
        }
      } catch {
        // Fall back to string if the edited value is not a valid YAML list.
      }
    }
    if (originalType === 'null' && !hasBatch && next === '') {
      onChange(null)
      return
    }
    onChange(localValue)
  }

  if (!treeParamRow) {
    return (
      <div
        className={clsx(
          'group grid min-h-7 grid-cols-[minmax(9.5rem,0.68fr)_minmax(10rem,1.32fr)] items-center gap-2 rounded-md border border-border bg-surface-raised px-1.5 py-0.5 shadow-sm transition-all hover:border-border-strong hover:bg-surface-hover focus-within:border-accent/60 focus-within:bg-surface-raised focus-within:ring-2 focus-within:ring-accent/15',
          pinned ? 'border-l-2 border-l-accent border-y-accent/20 border-r-accent/20 bg-accent/[0.03] ring-1 ring-accent/20' : '',
          (hasBatch || batchActive) && 'border-l-2 border-l-amber-500 border-y-amber-500/20 border-r-amber-500/20 bg-amber-500/[0.03] ring-1 ring-amber-500/20',
        )}
      >
        <div className="flex min-w-0 items-center gap-1.5">
          <button
            type="button"
            onClick={event => {
              event.stopPropagation()
              onTogglePin()
            }}
            title={pinned ? t('Unpin') : t('Pin')}
            aria-label={t(pinned ? 'Unpin {{name}}' : 'Pin {{name}}', { name })}
            className={clsx(
              'touch-target flex h-4.5 w-4.5 flex-none items-center justify-center rounded transition-colors',
              pinned ? 'text-accent' : 'text-txt-tertiary hover:text-accent'
            )}
          >
            <Pin className="h-2.5 w-2.5" />
          </button>

          <span className="min-w-0 truncate text-xs font-semibold text-txt-primary" title={name}>
            {name}
          </span>

          <span className={clsx(
            'flex-none rounded-md px-1.5 py-0 text-[10px] leading-4 font-mono',
            PARAM_TYPE_STYLES[originalType]
          )}>
            {originalType}
          </span>

          {pinned && (
            <span className="rounded-md bg-accent/10 px-1.5 py-0.5 text-2xs font-semibold uppercase text-accent">
              {t('Pin')}
            </span>
          )}

          {(hasBatch || batchActive) && (
            <span className="rounded-md bg-amber-500/10 px-1.5 py-0.5 text-2xs font-semibold uppercase text-amber-800 dark:text-amber-300">
              {t('Batch')}
            </span>
          )}
        </div>

        <div className="min-w-0 w-full">
          {originalType === 'bool' && !hasBatch ? (
            <div
              className={clsx(
                'touch-input flex h-6 w-full items-center justify-between gap-2 rounded-md border bg-[var(--input-bg)] px-2 transition-colors focus-within:border-accent focus-within:bg-surface-raised focus-within:ring-2 focus-within:ring-accent/15',
                batchActive ? 'border-amber-500/40' : 'border-border',
              )}
            >
              <span className="min-w-0 truncate text-xs font-mono text-txt-secondary" title={String(value)}>{String(value)}</span>
              <ToggleSwitch
                checked={Boolean(value)}
                onChange={onChange}
                label={name}
                title={t('Toggle {{name}}', { name })}
              />
            </div>
          ) : (
            <input
              type="text"
              aria-label={t('{{name}} parameter value', { name })}
              value={localValue}
              onFocus={() => { editingRef.current = true }}
              onChange={event => handleLocalValueChange(event.target.value)}
              onBlur={() => {
                commitValue()
                editingRef.current = false
              }}
              onKeyDown={event => {
                if (event.key === 'Enter') {
                  event.preventDefault()
                  commitValue()
                }
              }}
              spellCheck={false}
              title={localValue}
              className={clsx(
                'touch-input h-6 w-full rounded-md border bg-[var(--input-bg)] px-2 text-xs font-mono leading-4 text-txt-primary outline-none transition-colors hover:border-border-strong focus:border-accent focus:bg-surface-raised focus:ring-2 focus:ring-accent/15',
                hasBatch || batchActive ? 'border-amber-500/40' : 'border-border',
              )}
            />
          )}
        </div>
      </div>
    )
  }

  return (
    <div
      className={clsx(
        'generator-param-row grid min-h-10 grid-cols-[24px_minmax(0,1fr)] min-w-0 items-center gap-2 rounded-md border border-border bg-surface-raised px-2.5 py-1.5 shadow-sm transition-colors hover:border-border-strong hover:bg-surface-hover focus-within:border-accent/60 focus-within:bg-surface-raised focus-within:ring-2 focus-within:ring-accent/20 sm:grid-cols-[24px_minmax(150px,0.95fr)_minmax(150px,1.05fr)]',
        pinned && 'border-l-2 border-l-accent border-y-accent/20 border-r-accent/20 bg-accent/[0.04]',
        (hasBatch || batchActive) && 'border-l-2 border-l-amber-500 border-y-amber-500/20 border-r-amber-500/20 bg-amber-500/[0.04]',
      )}
    >
      <button
        type="button"
        onClick={event => {
          event.stopPropagation()
          onTogglePin()
        }}
        title={pinned ? t('Unpin') : t('Pin')}
        aria-label={t(pinned ? 'Unpin {{name}}' : 'Pin {{name}}', { name })}
        className={clsx(
          'touch-target flex h-6 w-6 flex-none items-center justify-center rounded-md transition-colors',
          pinned ? 'text-accent' : 'text-txt-tertiary hover:text-accent'
        )}
      >
        <Pin className="h-3 w-3" />
      </button>

      <div className={clsx('flex min-w-0 items-center gap-1.5', treeParamRow ? 'min-w-0' : 'flex-1')}>
        <span className="min-w-0 truncate text-xs font-semibold text-txt-primary" title={name}>
          {name}
        </span>

        {pinned && (
          <span className="flex-none rounded-md bg-accent/10 px-1.5 py-0.5 text-2xs font-semibold uppercase text-accent">
            {t('Pinned')}
          </span>
        )}

        {(hasBatch || batchActive) && (
          <span className="flex-none rounded-md bg-amber-500/10 px-1.5 py-0.5 text-2xs font-semibold uppercase text-amber-800 dark:text-amber-300">
            {t('Batch')}
          </span>
        )}

        <span className={clsx(
          'flex-none rounded-md px-1.5 py-0.5 text-[10px] font-mono',
          PARAM_TYPE_STYLES[originalType]
        )}>
          {originalType}
        </span>
      </div>

      {originalType === 'bool' && !hasBatch ? (
        <div
          className={clsx(
            'col-start-2 flex min-w-0 items-center gap-1.5 sm:col-start-auto',
            treeParamRow ? 'min-w-0 justify-start' : 'flex-none justify-end',
          )}
        >
          <ToggleSwitch
            checked={Boolean(value)}
            onChange={onChange}
            label={name}
            title={t('Toggle {{name}}', { name })}
          />
          <span className="min-w-0 truncate text-xs font-mono text-txt-secondary" title={String(value)}>{String(value)}</span>
        </div>
      ) : (
        <input
          type="text"
          aria-label={t('{{name}} parameter value', { name })}
          value={localValue}
          onFocus={() => { editingRef.current = true }}
          onChange={event => handleLocalValueChange(event.target.value)}
          onBlur={() => {
            commitValue()
            editingRef.current = false
          }}
          onKeyDown={event => {
            if (event.key === 'Enter') {
              event.preventDefault()
              commitValue()
            }
          }}
          spellCheck={false}
          title={localValue}
          className={clsx(
            'touch-input rounded-md border bg-[var(--input-bg)] px-1.5 py-1 text-xs font-mono text-txt-primary outline-none transition-colors hover:border-border-strong focus:border-accent focus:bg-surface-raised focus:ring-2 focus:ring-accent/15',
            treeParamRow ? 'col-start-2 min-w-0 w-full sm:col-start-auto' : 'ml-auto min-w-0 flex-1',
            hasBatch || batchActive ? 'border-amber-500/40' : 'border-border',
          )}
        />
      )}
    </div>
  )
}

function stringifyEditable(value: any) {
  if (Array.isArray(value)) {
    try {
      return stringifyConfigYaml(value, { collectionStyle: 'flow', lineWidth: 0 }).trim()
    } catch {
      return String(value)
    }
  }
  return Object.is(value, -0) ? '-0.0' : String(value ?? '')
}
