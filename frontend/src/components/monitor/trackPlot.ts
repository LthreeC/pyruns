import type { Card, Curve, Zoom } from './trackView'
import { VectorPlot } from './vectorPlot'
import { axisValue, type Series, type TrackPoint } from './trackSeries'

const light = ['#315ed4', '#007566', '#8650c9', '#a65315', '#c13e66', '#147899']
const dark = ['#80a8ff', '#48d2b7', '#b79aff', '#ffb575', '#ff89aa', '#5fc9eb']

export function lineColor(index: number, isDark: boolean) {
  return (isDark ? dark : light)[index % light.length]
}

export function formatValue(n: number, digits = 5) {
  if (n === 0) return '0'
  if (Math.abs(n) >= 1e6 || Math.abs(n) < 0.0001) return n.toExponential(digits - 1)
  return String(Number(n.toPrecision(digits)))
}

export const dashes = [[], [7, 3], [2, 3], [8, 3, 2, 3], [12, 4], [4, 3, 1, 3]]

// Choose readable multiples for linear axes and powers of ten for wide log ranges.
// Generate a bounded number even when adjacent large floats are almost identical.
function ticks(min: number, max: number, target: number, log: boolean) {
  if (max === min) return [min]
  const stride = (max - min) / target
  const unit = 10 ** Math.floor(Math.log10(stride))
  const step = log && max - min >= 2 ? Math.ceil(stride) :
    ([1, 2, 2.5, 5, 10].find(n => n * unit >= stride) ?? 10) * unit
  const first = Math.ceil(min / step - 1e-10)
  const result: number[] = []
  for (let i = 0; i <= target + 1; i++) {
    const v = (first + i) * step
    if (v > max + step * 1e-10) break
    if (Number.isFinite(v) && v !== result[result.length - 1]) result.push(v)
  }
  return result.length ? result : [min, max]
}

export function drawPlot(
  ctx: CanvasRenderingContext2D | VectorPlot, width: number, height: number, lines: Curve[],
  card: Card, index: number, isDark: boolean, zoom?: Zoom,
) {
  const sx = card.logX ? Math.log10 : (n: number) => n
  const sy = card.logY ? Math.log10 : (n: number) => n
  const unX = (n: number) => card.logX ? 10 ** n : n
  const unY = (n: number) => card.logY ? 10 ** n : n
  let min = Infinity, max = -Infinity, xMin = Infinity, xMax = -Infinity
  for (const line of lines) {
    for (const s of [line.series, line.raw]) {
      if (!s?.points.length) continue
      xMin = Math.min(xMin, sx(axisValue(s, s.points[0])))
      xMax = Math.max(xMax, sx(axisValue(s, s.points[s.points.length - 1])))
      for (const p of s.points) {
        const low = p.y - (p.sd ?? 0)
        min = Math.min(min, sy(card.logY && low <= 0 ? p.y : low))
        max = Math.max(max, sy(p.y + (p.sd ?? 0)))
      }
    }
  }
  if (card.histogram) {
    const points = lines[0].series.points
    xMin = points[0].bin!.from
    xMax = points[points.length - 1].bin!.to
    min = 0
  }
  if (zoom) { xMin = sx(zoom.left); xMax = sx(zoom.right) }
  const span = max - min || (card.logY ? 1 : Math.abs(min) * .1 || 1)
  const padding = span * (min === max ? .5 : .055)
  let yMin = min - padding, yMax = max + padding
  if (!card.logY && min !== max) {
    if (min >= 0) yMin = Math.max(0, yMin)
    if (max <= 0) yMax = Math.min(0, yMax)
  }
  if (zoom?.bottom !== undefined && zoom.top !== undefined) {
    yMin = sy(zoom.bottom); yMax = sy(zoom.top)
  }
  const yTicks = ticks(yMin, yMax, Math.min(6, Math.max(2, Math.floor(height / 46))), !!card.logY)
  const labels = yTicks.map(v => formatValue(unY(v)) + (card.histogram ? '%' : ''))
  const font = height >= 300 ? 14 : 12
  ctx.font = font + 'px "Segoe UI", sans-serif'
  const left = Math.min(width * 0.3, Math.ceil(Math.max(...labels.map(s => ctx.measureText(s).width))) + 12)
  const top = 10, right = width - 11, bottom = height - font - 12
  const x = (v: number) => xMax === xMin ? (left + right) / 2 :
    left + (sx(v) - xMin) / (xMax - xMin) * (right - left)
  const y = (v: number) => bottom - (sy(v) - yMin) / (yMax - yMin) * (bottom - top)
  const valueAt = (pos: number) => unX(xMin + (pos - left) * (xMax - xMin) / (right - left))
  const yAt = (pos: number) => unY(yMax - (pos - top) * (yMax - yMin) / (bottom - top))
  ctx.fillStyle = isDark ? '#a6b1c2' : '#606d81'
  ctx.strokeStyle = isDark ? '#323b4c' : '#e4e9f0'
  ctx.lineWidth = 1
  ctx.textAlign = 'right'
  ctx.textBaseline = 'middle'
  for (let i = 0; i < yTicks.length; i++) {
    const pos = y(unY(yTicks[i]))
    ctx.fillText(labels[i], left - 9, pos, left - 10)
    ctx.beginPath()
    ctx.moveTo(left, Math.round(pos) + 0.5)
    ctx.lineTo(right, Math.round(pos) + 0.5)
    ctx.stroke()
  }
  let previousRight = -Infinity
  const xTicks = ticks(xMin, xMax, Math.min(10, Math.max(3, Math.floor((right - left) / 70))), !!card.logX)
  for (const tick of xTicks) {
    const label = formatValue(unX(tick), 7)
    const size = ctx.measureText(label).width
    const pos = Math.max(left - 2, Math.min(x(unX(tick)) - size / 2, width - size - 2))
    if (pos < previousRight + 8) continue
    ctx.textAlign = 'left'
    ctx.fillText(label, pos, height - font / 2 - 2)
    previousRight = pos + size
  }
  ctx.save()
  ctx.beginPath()
  ctx.rect(left - 3, top - 3, right - left + 6, bottom - top + 6)
  ctx.clip()
  ctx.lineJoin = 'round'
  for (const [i, { series, raw, slot, mean }] of lines.entries()) {
    const color = lineColor(index + slot, isDark)
    const { points } = series
    const at = (p: TrackPoint) => x(axisValue(series, p))
    if (card.histogram) {
      ctx.fillStyle = color
      for (const point of points) {
        const { from, to } = point.bin!
        const band = (x(to) - x(from)) * .86 / lines.length
        const start = x(from) + (x(to) - x(from)) * .07 + i * band
        ctx.fillRect(start, y(point.y), Math.max(.5, band - .5), bottom - y(point.y))
      }
      continue
    }
    if (mean) {
      ctx.beginPath()
      for (let start = 0; start < points.length;) {
        let end = start
        ctx.moveTo(at(points[start]), y(points[start].y + points[start].sd!))
        while (++end < points.length && !points[end].gap) {
          const p = points[end]
          ctx.lineTo(at(p), y(p.y + p.sd!))
        }
        for (let i = end - 1; i >= start; i--) {
          const p = points[i], low = p.y - p.sd!
          ctx.lineTo(at(p), card.logY && low <= 0 ? bottom : y(low))
        }
        ctx.closePath()
        start = end
      }
      ctx.fillStyle = color + '30'
      ctx.fill()
    }
    const stroke = (s: Series, faint: boolean) => {
      ctx.beginPath()
      for (const p of s.points) {
        if (p.gap) ctx.moveTo(at(p), y(p.y))
        else ctx.lineTo(at(p), y(p.y))
      }
      ctx.lineWidth = faint ? 1 : height >= 300 ? 2.3 : 1.8
      ctx.strokeStyle = faint ? color + '44' : color
      ctx.setLineDash(faint ? [] : dashes[slot])
      ctx.stroke()
    }
    if (raw) stroke(raw, true)
    stroke(series, false)
    const last = points[points.length - 1]
    if (lines.length === 1 && !mean && !raw && !card.logY && !points.some(p => p.gap)) {
      ctx.lineTo(at(last), bottom)
      ctx.lineTo(at(points[0]), bottom)
      ctx.closePath()
      const wash = ctx.createLinearGradient(0, top, 0, bottom)
      wash.addColorStop(0, color + '22')
      wash.addColorStop(1, color + '02')
      ctx.fillStyle = wash
      ctx.fill()
    }
    ctx.beginPath()
    ctx.arc(at(last), y(last.y), 3, 0, Math.PI * 2)
    ctx.fillStyle = color
    ctx.fill()
  }
  ctx.restore()
  return { x, y, valueAt, yAt, left, right, top, bottom }
}

export function downloadChartFile(blob: Blob, filename: string, extension: 'svg' | 'png' | 'csv') {
  const link = document.createElement('a')
  link.href = URL.createObjectURL(blob)
  link.download = filename.replace(/[\\/:*?"<>|]/g, '-').slice(0, 150) + '.' + extension
  link.click()
  window.setTimeout(() => URL.revokeObjectURL(link.href), 30_000)
}

export function savePlot(lines: Curve[], card: Card, index: number, title: string, label: string, filename: string, zoom?: Zoom, svg = false) {
  const canvas = document.createElement('canvas')
  const extra = 22 * Math.ceil(lines.length / 2)
  canvas.width = 1800
  canvas.height = (500 + extra) * 2
  const ctx = svg ? new VectorPlot() : canvas.getContext('2d')!
  if (!svg) canvas.getContext('2d')!.scale(2, 2)
  ctx.fillStyle = '#ffffff'
  ctx.fillRect(0, 0, 900, 500 + extra)
  ctx.fillStyle = '#202938'
  ctx.font = '600 24px "Segoe UI", sans-serif'
  ctx.fillText(title, 28, 43, 844)
  ctx.fillStyle = '#505d70'
  ctx.font = '14px "Segoe UI", sans-serif'
  ctx.fillText(label, 28, 69, 844)
  lines.forEach(({ series, slot, label }, i) => {
    const x = 28 + i % 2 * 422, y = 90 + Math.floor(i / 2) * 22
    ctx.strokeStyle = ctx.fillStyle = lineColor(index + slot, false)
    ctx.setLineDash(card.histogram ? [] : dashes[slot])
    ctx.lineWidth = 2
    ctx.beginPath(); ctx.moveTo(x, y); ctx.lineTo(x + 24, y); ctx.stroke()
    const tail = series.points[series.points.length - 1]
    const text = card.histogram ? 'n=' + series.count :
      formatValue(tail.y) + (tail.sd === undefined ? '' : ' ± ' + formatValue(tail.sd)) + '  @' + formatValue(axisValue(series, tail), 8)
    ctx.fillText(label + '   ' + text, x + 32, y + 4, 370)
  })
  ctx.setLineDash([])
  ctx.translate(28, 91 + extra)
  drawPlot(ctx, 844, 380, lines, card, index, false, zoom)
  if (ctx instanceof VectorPlot) downloadChartFile(ctx.file(900, 500 + extra), filename, 'svg')
  else canvas.toBlob(blob => { if (blob) downloadChartFile(blob, filename, 'png') }, 'image/png')
}
