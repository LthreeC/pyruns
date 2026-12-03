import type { HostProcess } from '@/types'

export type ProcessOrder = 'tree' | 'cpu_percent' | 'rss_bytes' | 'pid' | 'name'

export function processRows(processes: HostProcess[], query: string, order: ProcessOrder) {
  const needle = query.trim().toLowerCase()
  const matches = (p: HostProcess) => String(p.pid).includes(needle) || p.name.toLowerCase().includes(needle)
  if (order !== 'tree') {
    return processes.filter(matches).sort((a, b) => {
      if (order === 'name') return a.name.localeCompare(b.name) || a.pid - b.pid
      if (order === 'pid') return a.pid - b.pid
      return (b[order] ?? -1) - (a[order] ?? -1) || a.pid - b.pid
    }).map(process => ({ process, depth: 0 }))
  }
  const byPid = new Map(processes.map(p => [p.pid, p]))
  const children = new Map<number, HostProcess[]>()
  const parentOf = (p: HostProcess) => {
    const parent = byPid.get(p.parent_pid ?? -1)
    if (parent && parent !== p && !(parent.created_at != null && p.created_at != null && parent.created_at > p.created_at)) return parent
  }
  const included = new Set<number>()
  for (const process of processes.filter(matches)) {
    let p: HostProcess | undefined = process
    while (p && !included.has(p.pid)) {
      included.add(p.pid)
      p = parentOf(p)
    }
  }
  const sorted = processes.filter(p => included.has(p.pid)).sort((a, b) => a.pid - b.pid)
  for (const process of sorted) {
    const key = parentOf(process)?.pid ?? -1
    if (!children.has(key)) children.set(key, [])
    children.get(key)!.push(process)
  }
  const result: { process: HostProcess; depth: number }[] = []
  const seen = new Set<number>()
  // Visit real roots first. A stale or cyclic parent chain still appears once.
  for (const root of [...(children.get(-1) ?? []), ...sorted]) {
    if (seen.has(root.pid)) continue
    const stack = [{ process: root, depth: 0 }]
    while (stack.length) {
      const entry = stack.pop()!
      if (seen.has(entry.process.pid)) continue
      seen.add(entry.process.pid)
      result.push(entry)
      const descendants = children.get(entry.process.pid) ?? []
      for (let i = descendants.length - 1; i >= 0; i--) stack.push({ process: descendants[i], depth: entry.depth + 1 })
    }
  }
  return result
}
