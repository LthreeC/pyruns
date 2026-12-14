import type { RunResult } from '@/api'

export interface Statistic { count: number; mean: number; sd: number }
export interface ResultGroup {
  id: string
  rows: RunResult[]
  stats: Map<string, Statistic>
}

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
  if (value == null) return '—'
  return typeof value === 'object' ? JSON.stringify(value) : String(value)
}

export function matchesField(value: unknown, query: string) {
  if (!query.trim()) return true
  if (value == null) return false
  const match = /^(>=|<=|!=|>|<|=)\s*(.*)$/.exec(query.trim())
  if (!match) return formatField(value).toLowerCase().includes(query.trim().toLowerCase())
  const [, op, operand] = match
  const n = Number(operand)
  if (op === '=' || op === '!=') {
    const match = typeof value === 'number' ? operand !== '' && n === value : formatField(value) === operand
    return match === (op === '=')
  }
  if (!operand || !Number.isFinite(n) || typeof value !== 'number') return false
  return op === '>=' ? value >= n : op === '<=' ? value <= n : op === '>' ? value > n : value < n
}

// Distinguish strings from numbers. Do not group missing fields with a literal "—".
export function groupResults(rows: RunResult[], group: string[], metrics: string[]): ResultGroup[] {
  if (!group.length) return rows.map(row => ({ id: row.task + '@' + row.run, rows: [row], stats: new Map() }))
  const grouped = new Map<string, ResultGroup>()
  for (const row of rows) {
    const id = JSON.stringify(group.map(key => fieldValue(row, key)))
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
    for (const stat of item.stats.values()) stat.sd = Math.sqrt(Math.max(0, stat.sd / stat.count))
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
  const collator = new Intl.Collator(undefined, { numeric: true })
  return [...items].sort((a, b) => {
    const left = by(a), right = by(b)
    if (left == null || right == null) return Number(left == null) - Number(right == null)
    const delta = typeof left === 'number' && typeof right === 'number' ? left - right :
      collator.compare(formatField(left), formatField(right))
    return (delta || (a.rows[0].task === b.rows[0].task ? a.rows[0].run - b.rows[0].run : 0)) * (order.desc ? -1 : 1)
  })
}
