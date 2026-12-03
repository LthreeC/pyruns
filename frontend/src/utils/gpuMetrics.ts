import type { GPUMetric } from '@/types'

type GpuMemory = Pick<GPUMetric, 'mem_used' | 'mem_total'>

export interface GpuHistoryFrame {
  time: number
  received: number
  cards: Record<string, { compute: number | null; memory: number | null }>
}

export function appendGpuHistory(history: GpuHistoryFrame[], gpus: GPUMetric[], received: number) {
  const time = gpus[0]?.sampled_at
  if (time == null || !Number.isFinite(time)) return []
  const last = history[history.length - 1]
  if (last?.time === time) return history
  const cards = Object.fromEntries(gpus.map(gpu => [gpu.uuid || String(gpu.id), {
    compute: gpu.util != null && gpu.util >= 0 && gpu.util <= 100 ? gpu.util : null,
    memory: gpuMemoryUsedPercent(gpu),
  }]))
  const recent = history.filter(frame => frame.time < time && time - frame.time <= 120)
  return [...recent.slice(-119), { time, received, cards }]
}

function memoryValues(gpu: GpuMemory): [number, number] | null {
  const used = gpu.mem_used
  const total = gpu.mem_total
  return used != null && total != null
    && Number.isFinite(used) && Number.isFinite(total)
    && total > 0 && used >= 0 && used <= total
    ? [used, total]
    : null
}

export function gpuMemoryUsedPercent(gpu: GpuMemory): number | null {
  const values = memoryValues(gpu)
  return values ? (values[0] / values[1]) * 100 : null
}

export function gpuFreeMemoryMb(gpu: GpuMemory): number | null {
  const values = memoryValues(gpu)
  return values ? values[1] - values[0] : null
}

export function summarizeGpuMetrics(gpus: GPUMetric[]) {
  const utils = gpus.map(gpu => gpu.util)
  const totals = gpus.map(gpu => gpu.mem_total)
  const memory = gpus.map(memoryValues)
  const averageUtil = utils.length > 0
    && utils.every((value): value is number => value != null && Number.isFinite(value) && value >= 0 && value <= 100)
    ? utils.reduce((sum, value) => sum + value, 0) / utils.length
    : null
  const largestMemoryGiB = totals.length > 0
    && totals.every((value): value is number => value != null && Number.isFinite(value) && value > 0)
    ? Math.max(...totals) / 1024
    : null
  const memoryPercent = memory.length > 0 && memory.every((value): value is [number, number] => value != null)
    ? memory.reduce((sum, value) => sum + value[0], 0) / memory.reduce((sum, value) => sum + value[1], 0) * 100
    : null
  return { averageUtil, memoryPercent, largestMemoryGiB }
}
