export const historyFields = ['cpu_percent', 'ram_percent', 'gpu_percent', 'vram_percent', 'disk_read_Bps', 'disk_write_Bps', 'network_recv_Bps', 'network_send_Bps'] as const
export type HistoryField = typeof historyFields[number]
export type HostFrame = { time: number } & Partial<Record<HistoryField, number>>

export function parseHostRecording(text: string): HostFrame[] {
  const [header, ...lines] = text.trim().split(/\r?\n/)
  if (header !== ['utc', ...historyFields].join(',') || !lines.length) throw new Error('format')
  return lines.map(line => {
    const [utc, ...fields] = line.split(',')
    const time = Date.parse(utc)
    if (!Number.isFinite(time) || fields.length !== historyFields.length) throw new Error('format')
    const row: HostFrame = { time }
    for (const [i, field] of historyFields.entries()) {
      if (!fields[i]) continue
      const value = Number(fields[i])
      if (!Number.isFinite(value) || value < 0 || (i < 4 && value > 100)) throw new Error('format')
      row[field] = value
    }
    return row
  })
}

/** Draw min/max per pixel column so a long recording retains short spikes. */
export function trendPath(rows: HostFrame[], field: HistoryField, maxGap: number, ceiling?: number) {
  if (!rows.length) return ''
  const width = 400, height = 56
  const span = Math.max(1, rows[rows.length - 1].time - rows[0].time)
  const scale = ceiling ?? (field.endsWith('_percent') ? 100 : rows.reduce((max, r) => Math.max(max, r[field] ?? 0), 1))
  const commands: string[] = []
  const columns = new Map<number, { low: number; high: number; move: boolean }>()
  let gap = true
  for (const [i, row] of rows.entries()) {
    const value = row[field]
    if (value == null || (i && row.time - rows[i - 1].time > maxGap)) gap = true
    if (value == null) continue
    const x = Math.round((row.time - rows[0].time) / span * width)
    const y = Math.round((1 - value / scale) * height)
    const column = columns.get(x)
    if (column) {
      column.low = Math.min(column.low, y)
      column.high = Math.max(column.high, y)
    } else columns.set(x, { low: y, high: y, move: gap })
    gap = false
  }
  for (const [x, { low, high, move }] of columns) {
    commands.push(`${move ? 'M' : 'L'}${x},${low}`)
    if (low !== high) commands.push(`L${x},${high}`)
    else if (move) commands.push('h0.35')
  }
  return commands.join(' ')
}
