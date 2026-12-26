import { expect, test } from '@playwright/test'
import { execFile } from 'node:child_process'
import { copyFile, mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { delimiter, dirname, isAbsolute, join, resolve } from 'node:path'
import { promisify } from 'node:util'

test('notifications stay idle until enabled and observe a transition once', async ({ page, isMobile }) => {
  test.skip(isMobile, 'Desktop notifications')
  let state = 'running'
  let requests = 0, positions = 0
  await page.route('**/api/results?*', route => {
    requests++
    return route.fulfill({ json: { total: 1, next: 1, items: [{ task: 'quiet-demo', status: state, run: 1, warnings: [] }] } })
  })
  await page.route('**/api/monitor/log-positions', route => {
    positions++
    return route.fulfill({ json: { items: [] } })
  })
  await page.clock.install()
  await page.goto('/manager?token=pyruns-e2e-access-token')
  const prefs = page.getByRole('button', { name: 'Preferences', exact: true })
  await prefs.click()
  await page.getByText('Run notifications', { exact: false }).click()
  const option = page.getByLabel('Run completed', { exact: true })
  await expect(option).not.toBeChecked()
  await page.clock.fastForward(16_000)
  expect(requests).toBe(0)
  await option.check()
  await expect.poll(() => requests).toBe(1)
  await page.getByRole('button', { name: 'Done', exact: true }).click()
  state = 'completed'
  await page.clock.fastForward(16_000)
  await expect.poll(() => requests).toBe(2)
  await expect(page.getByText('quiet-demo #1')).toBeVisible()
  await page.clock.fastForward(16_000)
  await expect.poll(() => requests).toBe(3)
  await expect(page.getByText('quiet-demo #1')).toHaveCount(0)
  await page.reload()
  await prefs.click()
  await page.getByText('Run notifications', { exact: false }).click()
  await expect(option).toBeChecked()
  await option.uncheck()
  const stopped = requests
  await page.clock.fastForward(16_000)
  expect(requests).toBe(stopped)
  expect(positions).toBe(0)
})


test('Results previews a page, combines filters and exports all matching rows without loading curves', async ({ page, isMobile }, info) => {
  test.skip(isMobile, 'Desktop results workspace')
  await page.setViewportSize({ width: 1360, height: 820 })
  const rows = Array.from({ length: 240 }, (_, i) => ({
    task: 'transfer-' + String(i + 1).padStart(3, '0'), run: 1, status: 'completed', warnings: [], checkpoints: [],
    duration_seconds: 140 + i, start_time: '2026-12-14_12-00-00',
    record: { method: i % 2 ? 'LoRA' : 'Baseline', score: i / 250, seed: i + 7, lr: 0.001 },
  }))
  const offsets: number[] = []
  let release!: () => void
  const gate = new Promise<void>(resolve => { release = resolve })
  await page.route('**/api/results?*', async route => {
    const params = new URL(route.request().url()).searchParams
    const offset = Number(params.get('offset'))
    offsets.push(offset)
    if (offset) await gate
    const next = Math.min(rows.length, offset + Number(params.get('limit')))
    await route.fulfill({ json: { items: rows.slice(offset, next), total: rows.length, next } })
  })
  let reads = 0
  page.on('request', r => { if (r.url().includes('/tracks?')) reads++ })
  await page.goto('/manager?token=pyruns-e2e-access-token')
  await page.getByRole('button', { name: 'Results', exact: true }).click()
  const panel = page.locator('.results-dialog')
  const csv = panel.getByRole('button', { name: 'CSV', exact: true })
  try {
    await expect(panel.locator('tbody tr')).toHaveCount(40)
    await expect(panel.locator('.result-progress')).toContainText('100 / 240')
    await expect(csv).toBeDisabled()
  } finally { release() }
  await expect(csv).toBeEnabled()
  const filter = panel.getByLabel('Filter results')
  await panel.getByLabel('Filter field').selectOption('method')
  await filter.fill('=LoRA')
  await filter.press('Enter')
  await panel.getByLabel('Filter field').selectOption('score')
  await filter.fill('>= 0.5')
  await panel.getByRole('button', { name: 'score', exact: true }).click()
  await expect(panel.locator('.result-footer')).toContainText('58 runs')
  const download = page.waitForEvent('download')
  await csv.click()
  const text = await readFile(await (await download).path(), 'utf8')
  expect(text.trim().split('\n')).toHaveLength(59)
  expect(text.split('\n')[1]).toContain('transfer-240')
  expect(text).not.toContain('Baseline')
  expect(offsets).toEqual([0, 100])
  expect(reads).toBe(0)
  await page.screenshot({ path: info.outputPath('filtered.png') })
  await panel.getByRole('button', { name: 'Clear filters' }).click()
  await expect(panel.locator('.result-footer')).toContainText('240 runs')
})

test('long results tables scroll independently, with chart requests only on demand', async ({ page, isMobile }) => {
  test.skip(isMobile, 'Desktop results workspace')
  await page.setViewportSize({ width: 1120, height: 680 })
  const items = Array.from({ length: 83 }, (_, i) => ({
    task: 'group-A', run: i + 1, status: 'completed', warnings: [], checkpoints: [],
    start_time: '2026-12-14_12-00-00', record: { score: i / 100, source: 'large-history-test' },
  }))
  await page.route('**/api/results?*', route => route.fulfill({ json: { total: 1, next: 1, items } }))
  let requested = 0
  await page.route('**/runs/*/tracks?*', route => {
    requested++
    return route.fulfill({ json: { cursor: 'x', more: false, reset: true, series: { loss: [null] } } })
  })
  await page.goto('/manager?token=pyruns-e2e-access-token')
  await page.getByRole('button', { name: 'Results', exact: true }).click()
  const panel = page.locator('.results-dialog')
  const table = panel.locator('.result-table')
  await expect(table.locator('tbody tr')).toHaveCount(40)
  expect(await table.evaluate(el => el.scrollHeight > el.clientHeight)).toBe(true)
  await expect(panel.locator('.result-footer')).toBeInViewport({ ratio: 1 })
  await table.evaluate(el => { el.scrollTop = el.scrollHeight })
  await expect(table.locator('thead th').first()).toBeInViewport()
  await panel.getByRole('button', { name: 'Next page' }).click()
  await panel.getByRole('button', { name: 'Next page' }).click()
  await expect(table.locator('tbody tr')).toHaveCount(3)
  expect(requested).toBe(0)
  await table.getByRole('checkbox').first().check()
  await panel.getByRole('button', { name: 'Compare runs' }).click()
  await expect(panel.getByRole('button', { name: /Raw curves · CSV/ })).toBeVisible()
  expect(requested).toBe(1)
  await panel.getByRole('button', { name: 'Back to results' }).click()
  await expect(table.locator('tbody tr')).toHaveCount(3)
  await page.keyboard.press('Escape')
  await expect(panel).toHaveCount(0)
})

test('a later run can supply the chart and a failed refresh keeps its last good samples', async ({ page, isMobile }) => {
  test.skip(isMobile, 'Desktop results workspace')
  await page.clock.install()
  const items = ['empty', 'peer'].map(task => ({ task, run: 1, status: 'completed', record: {}, checkpoints: [], warnings: [] }))
  await page.route('**/api/results?*', route => route.fulfill({ json: { items, next: 2, total: 2 } }))
  let reads = 0, emptyReads = 0
  await page.route('**/runs/*/tracks?*', route => {
    if (route.request().url().includes('/empty/')) {
      emptyReads++
      return route.fulfill({ json: { cursor: 'empty', reset: true, more: false, live: false, series: {} } })
    }
    reads++
    if (reads === 2) return route.fulfill({ status: 503, json: { detail: 'Temporarily offline' } })
    return route.fulfill({ json: {
      cursor: 'v' + reads, reset: reads === 1, more: false, live: reads === 1,
      series: reads === 1 ? { step: [1, 2], score: [3, 5] } : { step: [3], score: [7] },
    } })
  })
  await page.goto('/manager?token=pyruns-e2e-access-token')
  await page.getByRole('button', { name: 'Results', exact: true }).click()
  const panel = page.locator('.results-dialog')
  for (const { task } of items) await panel.getByLabel(task + ' #1', { exact: true }).check()
  await panel.getByRole('button', { name: 'Compare runs' }).click()
  const card = panel.locator('.track-card')
  await expect(card.locator('select')).toHaveValue('score')
  await expect(card.locator('.track-position')).toHaveText('step 2')
  await page.clock.fastForward(1500)
  await expect(panel.locator('.track-controls')).toContainText('Temporarily offline')
  await expect(card.locator('.track-position')).toHaveText('step 2')
  await expect(card.locator('canvas')).toBeVisible()
  await page.clock.fastForward(4100)
  await expect(card.locator('.track-position')).toHaveText('step 3')
  await expect(panel.locator('.track-controls')).not.toContainText('Temporarily offline')
  await page.clock.fastForward(10_000)
  expect([emptyReads, reads]).toEqual([1, 3])
})

test('elapsed time is opt-in, respects pause and never invents times for imported samples', async ({ page, isMobile }) => {
  test.skip(isMobile, 'Desktop results workspace')
  const items = [{ task: 'active', run: 1, status: 'running', record: {}, checkpoints: [], warnings: [] }]
  await page.route('**/api/results?*', route => route.fulfill({ json: { items, next: 1, total: 1 } }))
  const requests: boolean[] = []
  await page.route('**/runs/*/tracks?*', route => {
    requests.push(new URL(route.request().url()).searchParams.get('timed') === 'true')
    return route.fulfill({ json: { cursor: 'v1', reset: true, more: false, live: true, series: { step: [1, 2], loss: [3, 2] } } })
  })
  await page.goto('/manager?token=pyruns-e2e-access-token')
  await page.getByRole('button', { name: 'Results', exact: true }).click()
  const panel = page.locator('.results-dialog')
  await panel.getByLabel('Run status').selectOption('running')
  await panel.getByRole('checkbox').check()
  await panel.getByRole('button', { name: 'Compare runs' }).click()
  await panel.getByLabel('Pause charts').click()
  await panel.getByLabel('Chart settings').click()
  await page.getByText('Axis settings', { exact: true }).click()
  await page.getByLabel('X axis', { exact: true }).selectOption({ label: 'Elapsed time (s)' })
  await page.getByRole('button', { name: 'Apply', exact: true }).click()
  await expect(panel.getByText('Resume charts to load elapsed time.')).toBeVisible()
  expect(requests).not.toContain(true)
  await panel.getByLabel('Resume charts').click()
  await expect(panel.getByText('No complete timeline. Choose step or sample.')).toBeVisible()
  expect(requests.at(-1)).toBe(true)
  await panel.getByLabel('Chart settings', { exact: true }).first().click()
  await page.getByLabel('X axis', { exact: true }).selectOption({ label: 'Sample' })
  await page.getByRole('button', { name: 'Apply', exact: true }).click()
  await expect(panel.locator('.track-position')).toHaveText('Sample 2')
  await expect.poll(() => requests.at(-1)).toBe(false)
})


test('real Shell metrics support ranked results, checkpoints, raw statistics and downloads', async ({ page, isMobile }, info) => {
  test.skip(isMobile, 'Desktop results workspace')
  test.setTimeout(120_000)
  const root = await mkdtemp(join(tmpdir(), 'pyruns-results-'))
  const repo = resolve(import.meta.dirname, '../..')
  const python = process.env.PYRUNS_E2E_PYTHON || 'python'
  const options = {
    cwd: root, windowsHide: true,
    env: { ...process.env, PYTHONPATH: repo, PYTHONDONTWRITEBYTECODE: '1', CUDA_VISIBLE_DEVICES: '',
      PATH: isAbsolute(python) ? dirname(python) + delimiter + process.env.PATH : process.env.PATH,
      PYRUNS_UI_SESSION_STATE_DIR: join(root, '.sessions') },
  }
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto('/?token=pyruns-e2e-access-token')
  const original = await (await page.request.get('/api/workspace')).json()
  try {
    await writeFile(join(root, 'train.py'), `import math, sys
from pathlib import Path
import pyruns as p
i = int(sys.argv[1])
method = "Baseline" if i < 2 else "Adapted"
p.record(method=method, seed=42 + i % 2, lr=0.001)
for step in range(1, 241):
    loss = (1 + 0.05*i) * math.exp(-step/(70+6*i)) + 0.03*math.sin(step/5+i)
    p.track(step=step, loss=loss if step != 50 or i != 2 else float("nan"), accuracy=1-step**(-0.4-0.02*i),
            title={"loss":"Training loss", "accuracy":"Validation accuracy"})
path = Path(p.artifact_dir()) / "best.json"
path.write_text("{}", encoding="utf-8")
p.record("finished", checkpoint=path, step=240, score=[0.8,0.82,0.89,0.91][i])
`)
    for (const [i, name] of ['baseline-42', 'baseline-43', 'adapted-42', 'adapted-43'].entries()) {
      await promisify(execFile)(python, ['-m', 'pyruns.cli.app', 'exec', '-n', name, '-c', 'python train.py ' + i], options)
    }
    const opened = await page.request.post('/api/launcher/open-shell-root', { data: { path: root } })
    expect(opened.ok(), await opened.text()).toBe(true)
    let results = 0, curves = 0
    page.on('request', request => {
      if (request.url().includes('/api/results?')) results++
      if (request.url().includes('/tracks?')) curves++
    })
    await page.goto('/manager')
    const open = page.getByRole('button', { name: 'Results', exact: true })
    await expect(open).toBeVisible()
    expect([results, curves]).toEqual([0, 0])
    await open.click()
    const panel = page.locator('.results-dialog')
    await expect(panel.locator('tbody tr')).toHaveCount(4)
    await expect(panel).toHaveCSS('border-radius', '0px')
    await expect(panel.locator('.result-search')).toHaveCSS('border-radius', '0px')
    await expect(panel.getByRole('button', { name: 'Columns', exact: true })).toHaveCSS('border-radius', '0px')
    expect(curves).toBe(0)
    expect(await panel.evaluate(el => el.clientHeight)).toBeLessThan(500)
    const initialFilterTop = (await panel.getByLabel('Filter results').boundingBox())!.y
    await panel.getByRole('button', { name: 'score', exact: true }).click()
    await expect(panel.locator('tbody tr').first()).toContainText('adapted-43')
    await panel.getByLabel('Filter field').selectOption('score')
    await panel.getByLabel('Filter results').fill('>= 0.89')
    await expect(panel.locator('tbody tr')).toHaveCount(2)
    expect((await panel.getByLabel('Filter results').boundingBox())!.y).toBe(initialFilterTop)
    await panel.getByLabel('Filter results').clear()
    await panel.getByRole('button', { name: 'Columns', exact: true }).click()
    await panel.locator('.result-fields').getByLabel('lr', { exact: true }).uncheck()
    await panel.getByRole('button', { name: 'Columns', exact: true }).click()
    await expect(panel.getByRole('columnheader', { name: 'lr', exact: true })).toHaveCount(0)
    await page.screenshot({ path: info.outputPath('results.png') })
    await panel.getByRole('button', { name: 'Group by' }).click()
    await panel.locator('.result-fields').getByLabel('method', { exact: true }).check()
    await expect(panel.locator('tbody tr')).toHaveCount(2)
    await expect(panel.locator('tbody')).toContainText('0.81 ± 0.01')
    await expect(panel.locator('tbody')).toContainText('0.9 ± 0.01')
    await panel.getByRole('button', { name: 'Columns', exact: true }).click()
    for (const key of ['seed', 'step']) await panel.locator('.result-fields').getByLabel(key, { exact: true }).uncheck()
    await panel.getByRole('button', { name: 'Columns', exact: true }).click()
    await page.screenshot({ path: info.outputPath('grouped.png') })
    await panel.getByRole('button', { name: 'Columns', exact: true }).click()
    for (const key of ['seed', 'step']) await panel.locator('.result-fields').getByLabel(key, { exact: true }).check()
    await panel.getByRole('button', { name: 'Group by' }).click()
    await panel.locator('.result-fields').getByLabel('method', { exact: true }).uncheck()
    await panel.getByRole('button', { name: 'Group by' }).click()
    await panel.locator('.result-run').filter({ hasText: 'adapted-42' }).click()
    await expect(panel.locator('.result-checkpoint')).toContainText('best.json')
    await expect(panel.locator('.result-checkpoint')).toContainText('0.89')
    const detail = panel.locator('.result-detail')
    await expect(detail).toHaveCSS('border-radius', '0px')
    await expect(detail.getByText('NaN or infinity saved as a gap')).toBeVisible()
    await page.screenshot({ path: info.outputPath('checkpoints.png') })
    const fromDetail = page.waitForEvent('download')
    await detail.getByRole('button', { name: 'Raw curves · CSV' }).click()
    const detailCsv = await readFile(await (await fromDetail).path(), 'utf8')
    expect(detailCsv.trim().split('\n')).toHaveLength(721)
    await page.keyboard.press('Escape')
    await expect(detail).toHaveCount(0)
    await panel.getByLabel('adapted-42 #1', { exact: true }).check()
    await panel.getByLabel('baseline-42 #1', { exact: true }).check()
    await panel.getByRole('button', { name: 'Parameters & results' }).click()
    const summary = panel.locator('.result-comparison')
    await expect(summary.locator('tbody tr').filter({ hasText: 'score' })).toContainText('Δ -0.09')
    await summary.getByRole('combobox', { name: 'Baseline', exact: true }).selectOption('baseline-42 #1', { timeout: 5000 })
    await expect(summary.locator('tbody tr').filter({ hasText: 'score' })).toContainText('Δ +0.09')
    await summary.getByLabel('Show differences only').check()
    await expect(summary.getByRole('rowheader', { name: 'seed', exact: true })).toHaveCount(0)
    const checkpoints = summary.locator('tbody tr').filter({ hasText: 'checkpoint' })
    await expect(checkpoints).toContainText('baseline-42/artifacts/run1/best.json')
    await expect(checkpoints).toContainText('adapted-42/artifacts/run1/best.json')
    await page.screenshot({ path: info.outputPath('baseline.png') })
    await page.keyboard.press('Escape')
    await expect(summary).toHaveCount(0)
    expect(curves).toBe(0)
    await panel.getByRole('button', { name: 'Compare runs' }).click()
    const loss = panel.locator('.track-card').first()
    await expect(loss.locator('.track-legend button')).toHaveCount(2)
    await expect(loss.locator('canvas')).toBeVisible()
    expect(curves).toBe(2)
    await page.screenshot({ path: info.outputPath('compare.png') })
    const lossPlot = loss.locator('canvas')
    const chartArea = (await lossPlot.boundingBox())!
    await page.mouse.move(chartArea.x + chartArea.width * 0.57, chartArea.y + chartArea.height * 0.6)
    await expect(panel.locator('.track-guide')).toHaveCount(2)
    await expect(panel.locator('.track-tooltip')).toHaveCount(1)
    await page.screenshot({ path: info.outputPath('linked.png') })
    expect(curves).toBe(2)
    await loss.getByLabel('Statistics and export').click()
    const stats = loss.locator('.track-summary')
    await expect(stats.locator('tbody tr')).toHaveCount(2)
    await expect(stats.locator('tbody tr').first().locator('td').nth(4)).toHaveText('239')
    await expect(stats.locator('tbody tr').first().locator('td').last()).toHaveText('1')
    await page.screenshot({ path: info.outputPath('statistics.png') })
    const svg = page.waitForEvent('download')
    await stats.getByText('Save SVG').click()
    const xml = await readFile(await (await svg).path(), 'utf8')
    expect(xml).toContain('<path')
    expect(xml).not.toContain('<image')
    expect(xml).toContain('Training loss')
    expect(await page.evaluate(text => new DOMParser().parseFromString(text, 'image/svg+xml').querySelector('parsererror')?.textContent, xml)).toBeUndefined()
    const csv = page.waitForEvent('download')
    await stats.getByRole('button', { name: 'adapted-42 #1' }).click()
    const raw = await readFile(await (await csv).path(), 'utf8')
    expect(raw).toBe(detailCsv)
    expect(raw).toContain('loss,50,,')
    expect(raw.trim().split('\n')).toHaveLength(721)
    await stats.locator('tbody tr').first().locator('td button').first().click()
    await expect(loss.locator('.track-tooltip')).toBeVisible()
    await loss.getByLabel('Chart settings').click()
    await page.getByText('Axis settings', { exact: true }).click()
    await page.getByLabel('X axis', { exact: true }).selectOption({ label: 'Elapsed time (s)' })
    await page.getByRole('button', { name: 'Apply', exact: true }).click()
    await expect(loss.locator('.track-position')).toContainText('Elapsed time (s)')
    await expect(loss.locator('.track-legend button')).toHaveCount(2)
    await panel.getByRole('button', { name: 'Back to results' }).click()
    await expect(panel.locator('tbody tr')).toHaveCount(4)
    await page.evaluate(() => { localStorage.setItem('pyruns_language', 'zh-CN'); localStorage.setItem('pyruns_theme', 'dark') })
    await page.reload()
    await page.getByRole('button', { name: '运行结果', exact: true }).click()
    await expect(panel.locator('tbody tr')).toHaveCount(4)
    await expect(panel.getByRole('columnheader', { name: 'lr', exact: true })).toHaveCount(0)
    await page.screenshot({ path: info.outputPath('results-dark.png') })

    // Use the actual documented two-phase example in the same Shell workspace.
    await mkdir(join(root, 'example'))
    for (const file of ['groups.py', 'train.py']) {
      await copyFile(join(repo, 'examples', '8_live_metrics', file), join(root, 'example', file))
    }
    await promisify(execFile)(python, ['-m', 'pyruns.cli.app', 'exec', '-n', 'groups', '-c', 'python example/groups.py'], options)
    await panel.getByLabel('刷新结果').click()
    const groupRun = panel.locator('.result-run').filter({ hasText: 'groups' })
    await expect(groupRun).toBeVisible()
    await groupRun.click()
    await expect(detail).toContainText('A_score')
    await expect(detail).toContainText('B_score')
    await detail.getByRole('button', { name: '图表', exact: true }).click()
    await expect(loss.locator('.track-position')).toHaveText('step 100')
    await expect(loss.locator('select')).toHaveValue('A/loss')
    await loss.getByLabel('图表设置').click()
    await page.getByRole('checkbox', { name: 'B/loss', exact: true }).check()
    await page.getByRole('button', { name: '应用', exact: true }).click()
    await expect(loss.locator('.track-legend button')).toHaveCount(2)
    await expect(loss.locator('.track-legend')).toContainText('A/loss')
    await expect(loss.locator('.track-legend')).toContainText('B/loss')
    await loss.getByLabel('放大这张图').click()
    await expect(loss.locator('canvas')).toBeVisible()
    await expect.poll(() => loss.locator('canvas').evaluate(el => el.clientWidth)).toBeGreaterThan(1100)
    await page.screenshot({ path: info.outputPath('groups.png') })
  } finally {
    await page.request.post('/api/workspace/run-root', { data: { path: original.run_root } })
    await rm(root, { recursive: true, force: true, maxRetries: 3 })
  }
})
