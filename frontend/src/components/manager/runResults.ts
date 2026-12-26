import type { RunResult } from '@/api'

export interface Statistic { count: number; mean: number; sd: number }
export interface ResultGroup {
  id: string
  rows: RunResult[]
  stats: ReadonlyMap<string, Statistic>
}
export type Criterion = { field: string; query: string }
const noStats = new Map<string, Statistic>()
const collator = new Intl.Collator(undefined, { numeric: true })

export function resultKeys(rows: RunResult[]) {
  const keys = new Set<string>()
  const numeric = new Set<string>()
  for (const row of rows) {
    for (const [key, value] of Object.entries(row.record)) {
      keys.add(key)
      if (Number.isFinite(value)) numeric.add(key)
    }
  }
  return { keys: Array.from(keys), numeric }
}

export function fieldValue(row: RunResult, key: string): unknown {
  return Object.prototype.hasOwnProperty.call(row.record, key) ? row.record[key] : undefined
}

export function formatField(value: unknown): string {
  if (value === undefined) return '—'
  return typeof value === 'object' ? JSON.stringify(value) : String(value)
}

function matcher(query: string): (value: unknown) => boolean {
  const text = query.trim()
  if (!text) return () => true
  const match = /^(>=|<=|!=|>|<|=)\s*(.*)$/.exec(text)
  if (!match) {
    const needle = text.toLowerCase()
    return value => value != null && formatField(value).toLowerCase().includes(needle)
  }
  const [, op, operand] = match
  const n = Number(operand)
  if (op === '=' || op === '!=') {
    return value => value != null && (typeof value === 'number' ? operand !== '' && n === value :
      formatField(value) === operand) === (op === '=')
  }
  if (!operand || !Number.isFinite(n)) return () => false
  return value => typeof value === 'number' && (op === '>=' ? value >= n : op === '<=' ? value <= n : op === '>' ? value > n : value < n)
}

export function matchesField(value: unknown, query: string) {
  return matcher(query)(value)
}

export function filterResults(rows: RunResult[], status: string, criteria: Criterion[]) {
  const tests = criteria.filter(c => c.query.trim()).map(c => ({ field: c.field, matches: matcher(c.query) }))
  return rows.filter(row => (!status || row.status === status) &&
    tests.every(c => c.matches(c.field ? fieldValue(row, c.field) : row.task)))
}

// Missing keys, explicit nulls, strings and numbers are distinct group values.
export function groupResults(rows: RunResult[], group: string[], metrics: string[]): ResultGroup[] {
  if (!group.length) return rows.map(row => ({ id: row.task + '@' + row.run, rows: [row], stats: noStats }))
  const grouped = new Map<string, ResultGroup & { stats: Map<string, Statistic> }>()
  for (const row of rows) {
    const id = JSON.stringify(group.map(key => JSON.stringify(fieldValue(row, key))))
    let item = grouped.get(id)
    if (!item) {
      item = { id, rows: [], stats: new Map() }
      grouped.set(id, item)
    }
    item.rows.push(row)
    for (const key of metrics) {
      const value = fieldValue(row, key)
      if (typeof value !== 'number' || !Number.isFinite(value)) continue
      const stat = item.stats.get(key) ?? { count: 0, mean: 0, sd: 0 }
      const delta = value - stat.mean
      stat.mean += delta / ++stat.count
      stat.sd += delta * (value - stat.mean)
      item.stats.set(key, stat)
    }
  }
  for (const item of grouped.values()) {
    for (const [key, stat] of item.stats) {
      if (!Number.isFinite(stat.sd)) {
        // Recompute only exceptional groups whose squared deviations overflow.
        const values = item.rows.map(r => fieldValue(r, key)).filter(Number.isFinite) as number[]
        const scale = values.reduce((max, v) => Math.max(max, Math.abs(v)), 0)
        const mean = values.reduce((sum, v) => sum + v / scale, 0) / stat.count
        stat.mean = mean * scale
        stat.sd = Math.min(1, Math.sqrt(values.reduce((sum, v) => sum + (v / scale - mean) ** 2, 0) / stat.count)) * scale
      } else stat.sd = Math.sqrt(Math.max(0, stat.sd / stat.count))
    }
  }
  return Array.from(grouped.values())
}

export type Order = { key: string; desc: boolean; field?: boolean }

export function sortResults(items: ResultGroup[], order: Order, group: string[]) {
  const by = ({ rows, stats }: ResultGroup) => {
    if (order.field) return group.length && !group.includes(order.key) ? stats.get(order.key)?.mean : fieldValue(rows[0], order.key)
    if (order.key === 'count') return rows.length
    return rows[0][order.key as 'task' | 'status' | 'start_time' | 'duration_seconds']
  }
  return [...items].sort((a, b) => {
    const left = by(a), right = by(b)
    if ((left == null) !== (right == null)) return left == null ? 1 : -1
    const delta = left === right ? 0 : typeof left === 'number' && typeof right === 'number' ? left - right :
      typeof left === 'number' ? -1 : typeof right === 'number' ? 1 : collator.compare(formatField(left), formatField(right))
    const result = delta || (a.rows[0].task === b.rows[0].task ? a.rows[0].run - b.rows[0].run :
      collator.compare(a.rows[0].task, b.rows[0].task))
    return result * (order.desc ? -1 : 1)
  })
}

function csvCell(value: unknown) {
  if (value === undefined) return ''
  if (typeof value === 'number') return String(value)
  let text = formatField(value)
  if (/^(?:[\t\r\n]|\s*[=+\-@])/.test(text)) text = "'" + text
  return /[",\n\r]/.test(text) ? '"' + text.replace(/"/g, '""') + '"' : text
}

// Export the filtered, sorted view across all pages without touching the server.
export function resultsCsv(items: ResultGroup[], group: string[], fields: string[]) {
  const header = group.length ?
    ['runs', ...group.map(k => 'group.' + k), ...fields.flatMap(k => ['mean.' + k, 'sd.' + k, 'n.' + k])] :
    ['task', 'run', 'status', 'start_time', 'duration_seconds', ...fields.map(k => 'record.' + k)]
  const lines = [header.map(csvCell).join(',')]
  for (const { rows, stats } of items) {
    const r = rows[0]
    const cells = group.length ? [rows.length, ...group.map(k => fieldValue(r, k)), ...fields.flatMap(k => {
      const s = stats.get(k)
      return [s?.mean, s?.sd, s?.count ?? 0]
    })] : [r.task, r.run, r.status, r.start_time ?? undefined, r.duration_seconds ?? undefined, ...fields.map(k => fieldValue(r, k))]
    lines.push(cells.map(csvCell).join(','))
  }
  return lines.join('\r\n') + '\r\n'
}
