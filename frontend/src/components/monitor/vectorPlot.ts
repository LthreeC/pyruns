// The chart renderer draws the same axes, lines, and bins into both formats.
// Keep SVG text selectable, and never interpolate user content as markup.
function escapeText(text: string) {
  return text.replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f]/g, '')
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
}

const n = (value: number) => Math.round(value * 1000) / 1000

export class VectorPlot {
  private body: string[] = []
  private path = ''
  private dash = ''
  private measure = document.createElement('canvas').getContext('2d')!
  fillStyle: string | CanvasGradient = ''
  strokeStyle = ''
  lineWidth = 1
  lineJoin = 'round'
  textAlign = 'left'
  textBaseline = 'alphabetic'
  font = ''

  measureText(text: string) {
    this.measure.font = this.font
    return this.measure.measureText(text)
  }
  fillText(text: string, x: number, y: number, maxWidth?: number) {
    const anchor = this.textAlign === 'right' ? 'end' : 'start'
    const fit = maxWidth && this.measureText(text).width > maxWidth ? ` textLength="${maxWidth}" lengthAdjust="spacingAndGlyphs"` : ''
    this.body.push(`<text x="${n(x)}" y="${n(y)}" text-anchor="${anchor}" dominant-baseline="${this.textBaseline}"${fit} fill="${this.fillStyle}" style="font:${this.font.replace(/"/g, "'")}">${escapeText(text)}</text>`)
  }
  translate(x: number, y: number) { this.body.push(`<g transform="translate(${x} ${y})">`) }
  save() { this.body.push('<g>') }
  restore() { this.body.push('</g>') }
  beginPath() { this.path = '' }
  moveTo(x: number, y: number) { this.path += `M${n(x)} ${n(y)}` }
  lineTo(x: number, y: number) { this.path += (this.path ? 'L' : 'M') + n(x) + ' ' + n(y) }
  closePath() { this.path += 'Z' }
  rect(x: number, y: number, w: number, h: number) {
    this.path = `M${n(x)} ${n(y)}h${n(w)}v${n(h)}h${n(-w)}Z`
  }
  fillRect(x: number, y: number, w: number, h: number) {
    this.body.push(`<rect x="${n(x)}" y="${n(y)}" width="${n(w)}" height="${n(h)}" fill="${this.fillStyle}"/>`)
  }
  clip() {
    this.body.push(`<defs><clipPath id="plot"><path d="${this.path}"/></clipPath></defs></g><g clip-path="url(#plot)">`)
  }
  // The marker in drawPlot is a complete circle.
  arc(x: number, y: number, r: number) {
    const half = `a${r} ${r} 0 1 0 `
    this.path = `M${n(x - r)} ${n(y)}${half}${2 * r} 0${half}${-2 * r} 0Z`
  }
  setLineDash(segments: number[]) { this.dash = segments.length ? ` stroke-dasharray="${segments.join(' ')}"` : '' }
  stroke() {
    this.body.push(`<path fill="none" stroke="${this.strokeStyle}" stroke-width="${this.lineWidth}" stroke-linejoin="${this.lineJoin}"${this.dash} d="${this.path}"/>`)
  }
  fill() {
    this.body.push(`<path fill="${typeof this.fillStyle === 'string' ? this.fillStyle : 'url(#shade)'}" d="${this.path}"/>`)
  }
  createLinearGradient(_x: number, y: number, _x2: number, y2: number): CanvasGradient {
    const stops: string[] = []
    return { addColorStop: (offset, color) => {
      stops.push(`<stop offset="${offset}" stop-color="${color}"/>`)
      if (offset === 1) this.body.push(`<defs><linearGradient id="shade" gradientUnits="userSpaceOnUse" x1="0" y1="${y}" x2="0" y2="${y2}">${stops.join('')}</linearGradient></defs>`)
    } }
  }
  file(width: number, height: number) {
    return new Blob([`<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}">`,
      ...this.body, '</g></svg>'], { type: 'image/svg+xml;charset=utf-8' })
  }
}
