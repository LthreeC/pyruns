import { t } from '@/i18n'

export function formatMemoryBytes(bytes: number | null | undefined) {
  if (bytes != null && bytes >= 0 && bytes < 1024) return `${Math.round(bytes)} B`
  if (bytes != null && bytes >= 1024 ** 4) return `${Number((bytes / 1024 ** 4).toFixed(1))} TiB`
  return formatMemory(bytes == null ? null : bytes / (1024 * 1024))
}

export function formatByteRate(value: number) {
  const units = ['B/s', 'KiB/s', 'MiB/s', 'GiB/s']
  const unit = Math.min(units.length - 1, Math.floor(Math.log(Math.max(1, value)) / Math.log(1024)))
  return `${(value / 1024 ** unit).toFixed(unit === 0 ? 0 : 1)} ${units[unit]}`
}

export function formatMemory(memoryMb: number | null | undefined): string {
  if (memoryMb == null || !Number.isFinite(memoryMb)) {
    return t('Unknown')
  }
  if (memoryMb <= 0) {
    return '0 MiB'
  }
  if (memoryMb >= 1024) {
    return `${Number((memoryMb / 1024).toFixed(1))} GiB`
  }
  if (memoryMb < 1) return `${Math.round(memoryMb * 1024)} KiB`
  return `${Number(memoryMb.toFixed(1))} MiB`
}
