import { expect, test, type Page } from '@playwright/test'

const counts = { pending: 0, queued: 0, running: 0, completed: 0, failed: 0, cancelled: 0 }
const gpu = { id: 0, index: 0, uuid: 'GPU-HOME', name: 'Home Test GPU', util: 11, mem_used: 1024, mem_total: 24576, processes: [] }

interface HomeReads {
  stallDashboard: boolean
  stallMetrics: boolean
  dashboard: number
  metrics: number
  aborts: number
  releaseMetrics?: () => void
}

async function prepareHome(page: Page, stalled: 'dashboard' | 'metrics' | '' = '', interval = 60) {
  const now = new Date()
  await page.clock.install({ time: now })
  await page.clock.pauseAt(new Date(now.getTime() + 100))
  await page.addInitScript(endpoint => {
    const original = window.fetch.bind(window)
    const state: HomeReads = { stallDashboard: endpoint === 'dashboard', stallMetrics: endpoint === 'metrics', dashboard: 0, metrics: 0, aborts: 0 }
    Object.assign(window, { homeReads: state })
    window.fetch = ((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      const kind = url.startsWith('/api/dashboard?') ? 'dashboard'
        : url.startsWith('/api/system/metrics?') ? 'metrics' : ''
      if (kind) {
        state[kind]++
        if (kind === 'dashboard' ? state.stallDashboard : state.stallMetrics) {
          return new Promise<void>((resolve, reject) => {
            const abort = () => { state.aborts++; reject(init?.signal?.reason) }
            if (init?.signal?.aborted) abort()
            else init?.signal?.addEventListener('abort', abort, { once: true })
            if (kind === 'metrics') state.releaseMetrics = () => {
              init?.signal?.removeEventListener('abort', abort)
              resolve()
            }
          }).then(() => original(input, init))
        }
      }
      return original(input, init)
    }) as typeof window.fetch
  }, stalled)
  await page.route('**/api/workspace', async route => {
    const response = await route.fetch()
    const workspace = await response.json()
    await route.fulfill({ json: { ...workspace, settings: { ...workspace.settings, header_refresh_interval: interval } } })
  })
  await page.route('**/api/dashboard?*', route => {
    expect(new URL(route.request().url()).searchParams.get('include_workspace')).toBe('false')
    return route.fulfill({ json: {
      summary: { total: 0, ...counts }, recent_tasks: [], active_task: null,
    } })
  })
  await page.route('**/api/tasks?*', route => route.fulfill({ json: {
    items: [], total: 0, offset: 0, limit: 50, has_more: false, status_counts: counts,
  } }))
  await page.routeWebSocket('**/api/tasks/events?*', () => {})
  return () => page.evaluate(() => {
    const { dashboard, metrics, aborts } = (window as typeof window & { homeReads: HomeReads }).homeReads
    return { dashboard, metrics, aborts }
  })
}

test('Home resource cards open details without adding background requests', async ({ page, isMobile }) => {
  if (isMobile) await page.setViewportSize({ width: 375, height: 670 })
  const reads = await prepareHome(page)
  let cpuReads = 0
  await page.route('**/api/system/metrics?*', route => {
    expect(new URL(route.request().url()).searchParams.get('include_processes')).toBe('false')
    return route.fulfill({ json: {
      host: 'metrics-host', cpu_percent: 25, mem_percent: 25,
      mem_total_bytes: 32 * 1024 ** 3, mem_available_bytes: 24 * 1024 ** 3,
      memory_details: {
        cached_bytes: 4 * 1024 ** 3, buffers_bytes: 64 * 1024 ** 2,
        swap_used_bytes: 512 * 1024 ** 2, swap_total_bytes: 2 * 1024 ** 3,
      },
      gpus: [
        { ...gpu, util: 20, mem_used: 4096, mem_total: 8192 },
        { ...gpu, id: 1, index: 1, uuid: 'GPU-HOME-2', name: 'Second GPU', util: 80, mem_used: 20480 },
      ],
    } })
  })
  await page.route('**/api/system/metrics/cpu', route => {
    cpuReads++
    return route.fulfill({ json: { per_core_percent: [10, 40] } })
  })
  await page.goto('/?token=pyruns-e2e-access-token')

  const checkDetails = async (label: string, expected: string[]) => {
    const button = page.getByRole('button', { name: `View details for ${label}`, exact: true })
    if (isMobile) await button.tap()
    else {
      await button.focus()
      await button.press('Enter')
    }
    const dialog = page.getByRole('dialog', { name: `${label} details`, exact: true })
    await expect(dialog).toContainText('metrics-host')
    for (const text of expected) await expect(dialog).toContainText(text)
    expect(await dialog.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true)
    const close = dialog.getByRole('button', { name: 'Close', exact: true })
    await expect(close).toBeFocused()
    if (isMobile) await close.tap()
    else {
      await page.keyboard.press('Escape')
      await expect(button).toBeFocused()
    }
    await expect(dialog).toBeHidden()
  }
  await checkDetails('RAM', ['8 GiB · 25%', '24 GiB', '32 GiB', '4 GiB', '64 MiB', '512 MiB / 2 GiB'])
  await checkDetails('GPU Avg', ['50%', '20%', '80%', 'Second GPU'])
  await checkDetails('GPU VRAM', ['75%', '4 GiB / 8 GiB', '20 GiB / 24 GiB'])
  expect(cpuReads).toBe(0)
  await checkDetails('CPU', ['Logical cores (2)', 'Core 0', '40%'])
  expect(cpuReads).toBe(1)
  expect((await reads()).metrics).toBe(1)
})

test('Home places whole-cell diagnostics below GPUs and samples only the open detail', async ({ page, isMobile }, testInfo) => {
  if (isMobile) await page.setViewportSize({ width: 375, height: 812 })
  await prepareHome(page, '', 3)
  const calls = { network: 0, disk: 0, host: 0, ranking: 0 }
  let sensorReads = 0, processReads = 0, gpuDetailReads = 0
  let sampleTime = 100
  let compute = 11
  await page.route('**/api/system/metrics?*', route => route.fulfill({ json: {
    cpu_percent: 25, mem_percent: 40, host: 'compute-01', gpus: [{ ...gpu, sampled_at: sampleTime, util: compute }],
  } }))
  page.on('request', req => { if (req.url().includes('/api/system/metrics?include_processes=true')) gpuDetailReads++ })
  await page.route('**/api/system/metrics/host/temperatures', route => {
    sensorReads++
    return route.fulfill({ json: [{ chip: 'coretemp', label: 'Package', current: 57.2, high: null, critical: 100 }] })
  })
  await page.route('**/api/system/processes/127', route => {
    processReads++
    return route.fulfill({ json: { pid: 127, available: true, process_name: 'trainer', user: 'researcher',
      status: 'running', parent_pid: 45, thread_count: 8, host_memory_mb: 1024, command_line: 'python train.py' } })
  })
  await page.route('**/api/system/metrics/devices/network?*', route => {
    const n = ++calls.network
    const snapshot = (i: number) => ({ time: 3 * i, devices: { eth0: {
      bytes_recv: 3 * i * 1024 ** 2, bytes_sent: 0, packets_recv: 12 * i, packets_sent: 0,
      errin: 4, errout: 0, dropin: 2, dropout: 0,
    } } })
    expect(new URL(route.request().url()).searchParams.get('initial')).toBe(String(n === 1))
    return route.fulfill({ json: { current: snapshot(n), previous: n === 1 ? snapshot(0) : null,
      ...(n === 1 && { links: { eth0: { up: true, speed_mbps: 1000, mtu: 1500 } } }) } })
  })
  await page.route('**/api/system/metrics/devices/disk?*', route => {
    calls.disk++
    const snapshot = (i: number) => ({ time: 3 * i, devices: { nvme0n1: {
      read_bytes: 1024 * i, write_bytes: 0, read_count: 10 * i, write_count: 0, read_time: 35 * i, write_time: 0, busy_time: 750 * i,
    } } })
    return route.fulfill({ json: { current: snapshot(1), previous: snapshot(0) } })
  })
  await page.route('**/api/system/metrics/disk-io*', route => route.fulfill({ json: null }))
  await page.route('**/api/system/metrics/host', route => {
    calls.host++
    return route.fulfill({ json: { os: 'Linux', architecture: 'x86_64', logical_cpus: 32,
      uptime_seconds: 86_400, load_average: [1, 2, 3], pressure: { io: { avg10: 4.75, avg60: 1, avg300: 0 } } } })
  })
  await page.route('**/api/system/metrics/cpu', route => route.fulfill({ json: { per_core_percent: [42], time_percent: { iowait: 16.8 } } }))
  await page.route('**/api/system/metrics/cpu/processes', route => {
    calls.ranking++
    return route.fulfill({ json: [{ pid: 127, name: 'trainer', cpu_percent: 205 }] })
  })
  await page.goto('/?token=pyruns-e2e-access-token')
  const strip = page.getByRole('group', { name: 'Host diagnostics' })
  await expect(strip.getByRole('button')).toHaveCount(3)
  const [gpus, group, tasks] = await Promise.all([
    page.locator('.dashboard-gpu-list').boundingBox(), strip.boundingBox(),
    page.getByLabel('Tasks', { exact: true }).boundingBox(),
  ])
  expect(gpus!.y + gpus!.height).toBeLessThanOrEqual(group!.y)
  expect(group!.y + group!.height).toBeLessThanOrEqual(tasks!.y)
  expect(group!.width).toBe(tasks!.width)
  for (const cell of await strip.getByRole('button').all()) {
    const box = (await cell.boundingBox())!
    expect(Math.abs(box.width - (group!.width - 2) / 3)).toBeLessThan(1)
    expect(await cell.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
  }
  await page.screenshot({ path: testInfo.outputPath('home-diagnostics.png') })
  await page.clock.runFor(12_001)
  expect(calls).toEqual({ network: 0, disk: 0, host: 0, ranking: 0 })
  const dialog = page.getByRole('dialog')
  const close = dialog.getByRole('button', { name: 'Close', exact: true })
  await strip.getByRole('button', { name: 'Network' }).click({ position: { x: 3, y: 5 } })
  const nic = dialog.getByRole('button', { name: /eth0/ })
  await expect(nic).toContainText('1.0 MiB/s')
  await nic.click()
  await expect(dialog).toContainText('Total drops')
  await page.clock.runFor(3_001)
  await expect.poll(() => calls.network).toBe(2)
  await expect(dialog).toContainText('6 MiB')
  await expect(dialog).toContainText('MTU 1500')
  await expect(dialog).toContainText('256 KiB')
  const curves = dialog.getByRole('figure', { name: 'Recent throughput' }).locator('svg path')
  await expect(curves).toHaveCount(2)
  await expect(curves.first()).not.toHaveAttribute('stroke-dasharray')
  await expect(curves.last()).toHaveAttribute('stroke-dasharray', '5 3')
  await close.click()
  await strip.getByRole('button', { name: 'Disk I/O' }).click()
  const devices = dialog.getByRole('button', { name: 'Individual devices' })
  await expect(devices).toBeVisible()
  expect(calls.disk).toBe(0)
  await devices.click()
  await dialog.getByRole('button', { name: /nvme0n1/ }).click()
  await expect(dialog).toContainText('3.5 ms')
  await expect(dialog).toContainText('25.0%')
  await close.click()
  await strip.getByRole('button', { name: 'Host', exact: true }).click()
  await expect(dialog).toContainText('4.75%')
  await expect(dialog).toContainText('1.00 / 2.00 / 3.00')
  expect(sensorReads).toBe(0)
  await dialog.getByRole('button', { name: 'Temperature sensors' }).click()
  await expect(dialog).toContainText('57.2 °C')
  await close.click()
  await page.getByRole('button', { name: 'View details for CPU' }).click()
  await expect(dialog).toContainText('42%')
  await expect(dialog).toContainText('16.8%')
  expect(calls.ranking).toBe(0)
  await dialog.getByRole('button', { name: 'Top CPU processes' }).click()
  await expect(dialog).toContainText('205%')
  expect(processReads).toBe(0)
  const trainer = dialog.getByRole('button', { name: /127 trainer 205%/ })
  await trainer.click()
  await expect(dialog).toContainText('python train.py')
  await dialog.getByRole('button', { name: 'Close process details' }).click()
  await expect(trainer).toBeFocused()
  await close.click()
  await page.clock.runFor(12_001)
  expect(calls).toEqual({ network: 2, disk: 1, host: 1, ranking: 1 })
  expect([sensorReads, processReads, gpuDetailReads]).toEqual([1, 1, 0])
  const gpuSummary = page.getByRole('button', { name: 'View details for GPU Avg' })
  await gpuSummary.click()
  await dialog.getByRole('button', { name: /GPU 0 Home Test GPU/ }).click()
  await expect(page.getByRole('dialog', { name: 'GPU 0 | Home Test GPU' })).toBeVisible()
  const trend = page.getByRole('region', { name: 'Recent GPU activity' })
  await expect(trend.locator('svg line')).toHaveCount(2)
  sampleTime += 3
  compute = 70
  await page.clock.runFor(3_001)
  await expect(trend).toContainText('Observed range: 11–70%')
  await expect(page.getByRole('region', { name: 'GPU metrics', exact: true })).toContainText('70%')
  await expect(trend.locator('svg line')).toHaveCount(4)
  await page.clock.runFor(3_001)
  await expect(trend.locator('svg line')).toHaveCount(4)
  expect(gpuDetailReads).toBe(1)
  for (const value of [65, 81, 88, 80, 25, 0, 32, 50, 70]) {
    sampleTime += value === 25 ? 20 : 3
    compute = value
    await page.clock.runFor(3_001)
    await expect(trend.locator('figcaption').first()).toContainText(`${value}%`)
  }
  expect((await trend.locator('path').first().getAttribute('d'))?.match(/M/g)).toHaveLength(2)
  expect(gpuDetailReads).toBe(1)
  await trend.scrollIntoViewIfNeeded()
  await page.screenshot({ path: testInfo.outputPath('gpu-activity.png') })
  const liveGpu = page.getByRole('checkbox', { name: 'Auto-refresh processes' })
  await liveGpu.check()
  await page.clock.runFor(10_001)
  await expect.poll(() => gpuDetailReads).toBe(2)
  await liveGpu.uncheck()
  await page.clock.runFor(12_001)
  expect(gpuDetailReads).toBe(2)
  await page.getByRole('button', { name: 'Close GPU details' }).click()
  await page.clock.runFor(20)
  await expect(gpuSummary).toBeFocused()
})

test('process inspection stays at the selected row and freezes sampling until closed', async ({ page, isMobile }, testInfo) => {
  if (isMobile) await page.setViewportSize({ width: 375, height: 812 })
  await prepareHome(page, '', 3)
  const createdAt = Math.floor(Date.now() / 1000) - 86_400
  const processes = Array.from({ length: 10 }, (_, i) => ({
    pid: 64100 + i, name: i === 1 ? 'worker-with-a-long-name.exe' : `task-${i}`, rss_bytes: (10 - i) * 1024 ** 2,
  }))
  let rankings = 0
  const details: number[] = []
  let releaseRanking!: () => void
  let releaseDetail!: () => void
  await page.route('**/api/system/metrics?*', route => route.fulfill({ json: { cpu_percent: 25, mem_percent: 50, gpus: [] } }))
  await page.route('**/api/system/metrics/memory/processes', async route => {
    if (++rankings === 2) await new Promise<void>(resolve => { releaseRanking = resolve })
    await route.fulfill({ json: rankings === 1 ? processes : [...processes].reverse() })
  })
  await page.route('**/api/system/processes/*', async route => {
    const pid = Number(route.request().url().split('/').pop())
    details.push(pid)
    if (pid === 64100) await new Promise<void>(resolve => { releaseDetail = resolve })
    await route.fulfill({ json: { pid, available: true, process_name: processes[pid - 64100].name,
      user: 'researcher', status: 'running', created_at: createdAt, host_memory_mb: 1050, host_memory_percent: 2,
      command_line: `experiment-${pid}` } })
  })
  await page.goto('/?token=pyruns-e2e-access-token')
  await page.getByRole('button', { name: 'View details for RAM' }).click()
  const dialog = page.getByRole('dialog', { name: 'RAM details' })
  await dialog.getByRole('button', { name: 'Top memory processes' }).click()
  const rows = dialog.locator('button[data-rank-row]')
  await expect(rows).toHaveCount(10)
  await page.clock.runFor(5_001)
  await expect.poll(() => rankings).toBe(2)
  await rows.first().focus()
  await rows.first().press('ArrowDown')
  await expect(rows.nth(1)).toBeFocused()
  expect(details).toHaveLength(0)
  await rows.first().click()
  await expect.poll(() => details.length).toBe(1)
  if (isMobile) await rows.nth(1).tap()
  else await rows.nth(1).press('Space')
  const detail = dialog.getByRole('region', { name: 'PID 64101' })
  await expect(detail).toContainText('experiment-64101')
  releaseDetail()
  releaseRanking()
  await expect(dialog.getByRole('row').nth(2).getByRole('region')).toContainText('Ranking paused')
  const started = detail.locator('dt').filter({ hasText: /^Started$/ }).locator('+ dd')
  await expect(started).toHaveText(await page.evaluate(ts => new Date(ts * 1000).toLocaleString(), createdAt))
  const elapsed = detail.locator('dt').filter({ hasText: 'Time since process start' }).locator('+ dd')
  const before = await elapsed.innerText()
  await page.clock.runFor(11_000)
  await expect(elapsed).not.toHaveText(before)
  expect(rankings).toBe(2)
  expect(details).toEqual([64100, 64101])
  expect(await detail.locator('dd').evaluateAll(fields => fields.every(el => el.scrollWidth <= el.clientWidth && el.scrollHeight <= el.clientHeight))).toBe(true)
  await page.screenshot({ path: testInfo.outputPath('inline-process-details.png') })
  await rows.nth(1).focus()
  await page.keyboard.press('Escape')
  await expect(dialog).toBeVisible()
  await expect(detail).toHaveCount(0)
  await expect(rows.nth(1)).toBeFocused()
  const filter = dialog.getByRole('searchbox')
  for (const value of ['WORKER', '64101']) {
    await filter.fill(value)
    await expect(rows).toHaveCount(1)
    await expect(rows).toContainText('worker-with-a-long-name.exe')
  }
  await filter.fill('missing')
  await expect(dialog.getByRole('status')).toContainText('No matching process')
  await filter.fill('')
  expect(rankings).toBe(2)
  await page.clock.runFor(5_001)
  await expect(rows.first()).toContainText('64109')
  expect(rankings).toBe(3)
})

test('host snapshots and offline replay only read the requested resource', async ({ page, isMobile }, testInfo) => {
  if (isMobile) await page.setViewportSize({ width: 375, height: 812 })
  else await page.addInitScript(() => localStorage.setItem('pyruns_theme', 'dark'))
  await prepareHome(page, '', 3)
  let scans = 0, volumes = 0
  await page.route('**/api/system/metrics?*', r => r.fulfill({ json: { cpu_percent: 10, mem_percent: 20, gpus: [] } }))
  await page.route('**/api/system/metrics/host', r => r.fulfill({ json: { os: 'Linux', pressure: {} } }))
  const list = Array.from({ length: 90 }, (_, i) => ({ pid: i + 1, parent_pid: i === 89 ? 40 : 0,
    name: i === 89 ? 'trainer' : 'shell-' + i, rss_bytes: 1000 * i, cpu_percent: i, created_at: i + 1 }))
  await page.route('**/api/system/processes', r => { scans++; return r.fulfill({ json: list }) })
  await page.route('**/api/system/processes/90', r => r.fulfill({ json: { available: true, pid: 90, created_at: 500 } }))
  await page.route('**/api/system/metrics/filesystems', r => { volumes++; return r.fulfill({ json: [{ mount: '/data', kind: 'xfs', free: 2 ** 30, total: 4 * 2 ** 30 }] }) })
  await page.goto('/?token=pyruns-e2e-access-token')
  const dialog = page.getByRole('dialog')
  await page.getByRole('button', { name: 'Host', exact: true }).click()
  await dialog.getByRole('button', { name: 'Host history' }).click()
  const picker = dialog.locator('input[type=file]')
  const csv = 'utc,cpu_percent,ram_percent,gpu_percent,vram_percent,disk_read_Bps,disk_write_Bps,network_recv_Bps,network_send_Bps\n' +
    '2026-01-01T00:00:00Z,35,25,,,0,100,20,20\n2026-01-01T00:01:00Z,99,50,,,12,10,0,10\n'
  await picker.setInputFiles({ name: 'night.csv', mimeType: 'text/csv', buffer: Buffer.from(csv) })
  await expect(dialog.locator('figcaption')).toContainText('99%')
  await dialog.getByRole('slider', { name: 'Recording time' }).press('Home')
  await expect(dialog.locator('figcaption')).toContainText('35%')
  await dialog.getByLabel('History metric').selectOption('disk_read_Bps')
  await expect(dialog.locator('figcaption')).toContainText('0 B/s')
  await dialog.getByRole('button', { name: 'Back to live' }).click()
  await expect(dialog.locator('figcaption')).toContainText('10%')
  expect([scans, volumes]).toEqual([0, 0])
  await dialog.getByRole('button', { name: 'All processes' }).click()
  await dialog.getByRole('button', { name: 'Next', exact: true }).click()
  await expect(dialog.getByRole('button', { name: /90.*trainer/ })).toBeVisible()
  await dialog.getByRole('searchbox').fill('trainer')
  const parent = dialog.getByRole('button', { name: /40.*shell-39/ })
  const trainer = dialog.getByRole('button', { name: /90.*trainer/ })
  await expect(parent).toBeVisible()
  const right = (el: typeof trainer) => el.evaluate(node => node.getBoundingClientRect().right)
  for (const metric of ['CPU', 'RSS']) {
    const cell = (row: typeof trainer) => row.locator('span.text-right').filter({ hasText: metric })
    expect(await right(cell(parent))).toBe(await right(cell(trainer)))
    const heading = dialog.locator('div.grid > span.text-right').filter({ hasText: new RegExp('^' + metric + '$') })
    expect(await right(heading)).toBe(await right(cell(trainer)))
  }
  await dialog.getByLabel('Process order').selectOption('rss_bytes')
  await expect(parent).toHaveCount(0)
  await trainer.focus()
  await trainer.press('Enter')
  await expect(dialog.getByRole('alert')).toContainText('This PID has been reused')
  await trainer.press('Escape')
  await expect(trainer).toHaveAttribute('aria-expanded', 'false')
  await expect(trainer).toBeFocused()
  await page.clock.runFor(30_001)
  expect(scans).toBe(1)
  await dialog.getByRole('button', { name: 'Refresh snapshot' }).click()
  await expect.poll(() => scans).toBe(2)
  await dialog.getByRole('searchbox').fill('')
  await dialog.getByRole('searchbox').scrollIntoViewIfNeeded()
  expect(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
  await page.screenshot({ path: testInfo.outputPath('host-snapshots.png') })
  await dialog.getByRole('button', { name: 'Close', exact: true }).click()
  await page.getByRole('button', { name: 'Disk I/O', exact: true }).click()
  expect(volumes).toBe(0)
  await dialog.getByRole('button', { name: 'Local filesystem capacity' }).click()
  await expect(dialog.getByRole('row', { name: /data.*xfs/ })).toContainText('1 GiB')
  await dialog.getByRole('button', { name: 'Close', exact: true }).click()
  await page.clock.runFor(30_001)
  expect([scans, volumes]).toEqual([2, 1])
})

test('RAM process ranking and disk activity are requested only on demand', async ({ page, isMobile }, testInfo) => {
  if (isMobile) await page.setViewportSize({ width: 375, height: 670 })
  await prepareHome(page, '', 3)
  let memoryReads = 0
  let processReads = 0
  let diskReads = 0
  let swapUsed = 0
  await page.route('**/api/system/metrics?*', route => route.fulfill({ json: {
    cpu_percent: 25, mem_percent: 25, gpus: [], memory_details: {
      cached_bytes: null, buffers_bytes: null, swap_used_bytes: swapUsed, swap_total_bytes: swapUsed,
    },
  } }))
  page.on('request', request => { if (request.url().endsWith('/metrics/memory')) memoryReads++ })
  await page.route('**/api/system/metrics/memory/processes', route => {
    processReads++
    return route.fulfill({ json: [{ pid: 1234, name: 'trainer', rss_bytes: processReads * 512 * 1024 ** 2 }] })
  })
  await page.route('**/api/system/metrics/disk-io*', route => {
    diskReads++
    const countersOnly = new URL(route.request().url()).searchParams.has('counters_only')
    // Returning from a hidden tab needs a fresh baseline for that tab.
    expect(countersOnly).toBe(diskReads !== 1 && diskReads !== 3)
    const counters = { time: 3 * diskReads, read_bytes: 0, reads: 0,
      write_bytes: (diskReads >= 4 ? diskReads - 4 : diskReads) * 6 * 1024 ** 2, writes: diskReads * 9 }
    return route.fulfill({ json: diskReads === 6 ? null : {
      counters, ...(!countersOnly && {
        read_bytes_per_sec: 0, write_bytes_per_sec: 1024 ** 2, reads_per_sec: 0, writes_per_sec: 4,
      }),
    } })
  })
  await page.goto('/?token=pyruns-e2e-access-token')
  await expect(page.getByRole('button', { name: 'Disk I/O', exact: true })).toBeVisible()
  expect([memoryReads, processReads, diskReads]).toEqual([0, 0, 0])
  await page.getByRole('button', { name: 'View details for RAM' }).click()
  const ram = page.getByRole('dialog', { name: 'RAM details' })
  await expect(ram.getByText('Disabled', { exact: true })).toBeVisible()
  await expect(ram.getByText('Cache', { exact: true })).toHaveCount(0)
  swapUsed = 2 * 1024 ** 3
  await page.clock.runFor(3_001)
  await expect(ram).toContainText('2 GiB / 2 GiB')
  expect([memoryReads, processReads, diskReads]).toEqual([0, 0, 0])
  const top = ram.getByRole('button', { name: 'Top memory processes' })
  await top.click()
  await expect(ram.getByRole('row', { name: /1234 trainer 512 MiB/ })).toBeVisible()
  await page.clock.runFor(5_001)
  await expect(ram.getByRole('row', { name: /1234 trainer 1 GiB/ })).toBeVisible()
  await top.click()
  await page.clock.runFor(6_001)
  expect(processReads).toBe(2)
  await ram.getByRole('button', { name: 'Close', exact: true }).click()

  await page.getByRole('button', { name: 'Disk I/O', exact: true }).click()
  const disk = page.getByRole('dialog', { name: 'Disk I/O details' })
  await expect(disk.getByText('0 B/s', { exact: true })).toBeVisible()
  await expect(disk.getByText('1.0 MiB/s', { exact: true })).toBeVisible()
  await page.clock.runFor(3_001)
  await expect(disk.getByText('2.0 MiB/s', { exact: true })).toBeVisible()
  await page.screenshot({ path: testInfo.outputPath('disk-activity.png') })
  const setVisibility = (state: string) => page.evaluate(value => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => value })
    document.dispatchEvent(new Event('visibilitychange'))
  }, state)
  await setVisibility('hidden')
  await page.clock.runFor(10_000)
  expect(diskReads).toBe(2)
  await setVisibility('visible')
  await expect(disk.getByText('1.0 MiB/s', { exact: true })).toBeVisible()
  await page.clock.runFor(3_001)
  await expect(disk.getByRole('status')).toContainText('Sampling disk I/O')
  await page.clock.runFor(3_001)
  await expect(disk.getByText('2.0 MiB/s', { exact: true })).toBeVisible()
  await page.clock.runFor(3_001)
  await expect(disk.getByRole('status')).toContainText('This host did not report disk I/O counters.')
  await disk.getByRole('button', { name: 'Close', exact: true }).click()
  await page.clock.runFor(6_001)
  expect([memoryReads, processReads, diskReads]).toEqual([0, 2, 6])
})

test('old metrics service keeps RAM totals and explains a missing process endpoint once', async ({ page }) => {
  await prepareHome(page, '', 3)
  await page.route('**/api/system/metrics?*', route => route.fulfill({ json: {
    cpu_percent: 25, mem_percent: 25, mem_total_bytes: 32 * 1024 ** 3, mem_available_bytes: 24 * 1024 ** 3, gpus: [],
  } }))
  let requests = 0
  await page.route('**/api/system/metrics/memory/processes', route => {
    requests++
    return route.fulfill({ status: 404, json: { detail: 'Not Found' } })
  })
  await page.goto('/?token=pyruns-e2e-access-token')
  await page.getByRole('button', { name: 'View details for RAM' }).click()
  const ram = page.getByRole('dialog', { name: 'RAM details' })
  await expect(ram).toContainText('24 GiB')
  await ram.getByRole('button', { name: 'Top memory processes' }).click()
  await expect(ram.getByRole('status')).toContainText('Restart it after updating Pyruns.')
  await page.clock.runFor(15_001)
  expect(requests).toBe(1)
})

test('installed UI can read live host memory without an active workspace', async ({ page }, testInfo) => {
  await page.goto('/?token=pyruns-e2e-access-token')
  await page.getByRole('button', { name: 'View details for RAM' }).click()
  const ram = page.getByRole('dialog', { name: 'RAM details' })
  await expect(ram).toContainText('RAM total')
  await ram.getByRole('button', { name: 'Top memory processes' }).click()
  await expect(ram.getByRole('row').nth(1)).toContainText(/\d+\s*.+(KiB|MiB|GiB)/)
  expect(await ram.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true)
  await page.screenshot({ path: testInfo.outputPath('ram-processes.png') })
})

test('closing and reopening RAM aborts an unfinished ranking without starting extra scans', async ({ page }) => {
  await prepareHome(page, '', 3)
  await page.addInitScript(() => {
    const stats = { started: 0, aborted: 0 }
    Object.assign(window, { rankingReads: stats })
    const original = window.fetch.bind(window)
    window.fetch = (input, init) => {
      if (!String(input).endsWith('/metrics/memory/processes')) return original(input, init)
      stats.started++
      return new Promise<Response>((_, reject) => init?.signal?.addEventListener('abort', () => {
        stats.aborted++
        reject(init.signal?.reason)
      }, { once: true }))
    }
  })
  const reads = () => page.evaluate(() => (window as typeof window & {
    rankingReads: { started: number; aborted: number }
  }).rankingReads)
  await page.goto('/?token=pyruns-e2e-access-token')
  const open = page.getByRole('button', { name: 'View details for RAM' })
  const ram = page.getByRole('dialog', { name: 'RAM details' })
  for (const n of [1, 2]) {
    await open.click()
    await ram.getByRole('button', { name: 'Top memory processes' }).click()
    await page.clock.runFor(6_000)
    expect(await reads()).toEqual({ started: n, aborted: n - 1 })
    await ram.getByRole('button', { name: 'Close', exact: true }).click()
    await expect.poll(reads).toEqual({ started: n, aborted: n })
  }
  await page.clock.runFor(10_000)
  expect(await reads()).toEqual({ started: 2, aborted: 2 })
})

test('Home displays and keeps refreshing GPUs while the task summary is stalled', async ({ page }) => {
  const reads = await prepareHome(page, 'dashboard', 3)
  let version = 0
  await page.route('**/api/system/metrics?*', route => route.fulfill({ json: {
    cpu_percent: 5, mem_percent: 10, gpus: [{ ...gpu, util: ++version * 11 }],
  } }))
  await page.goto('/?token=pyruns-e2e-access-token')
  const card = page.getByRole('button', { name: 'View details for GPU 0 Home Test GPU' })
  await expect(card).toBeVisible()
  await expect(card).toContainText('11%')
  await expect.poll(reads).toEqual({ dashboard: 1, metrics: 1, aborts: 0 })
  await page.clock.runFor(3_001)
  await expect(card).toContainText('22%')
  await expect.poll(reads).toEqual({ dashboard: 1, metrics: 2, aborts: 0 })

  const visibility = (state: string) => page.evaluate(value => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => value })
    document.dispatchEvent(new Event('visibilitychange'))
  }, state)
  await visibility('hidden')
  await page.clock.runFor(3_001)
  expect(await reads()).toMatchObject({ dashboard: 1, metrics: 2 })
  await visibility('visible')
  await expect(card).toContainText('33%')
  await expect.poll(reads).toMatchObject({ dashboard: 1, metrics: 3 })
  await page.getByRole('link', { name: 'Manager', exact: true }).click()
  await expect.poll(reads).toEqual({ dashboard: 1, metrics: 3, aborts: 1 })
  await page.clock.runFor(30_001)
  expect(await reads()).toEqual({ dashboard: 1, metrics: 3, aborts: 1 })
})

test('Home distinguishes loading and unavailable metrics from a confirmed empty GPU list', async ({ page }) => {
  await prepareHome(page, 'metrics')
  let unavailable = true
  await page.route('**/api/system/metrics?*', route => route.fulfill(unavailable
    ? { status: 503, json: { detail: 'Metrics temporarily offline' } }
    : { json: { cpu_percent: 5, mem_percent: 10, gpus: [] } }))
  await page.goto('/?token=pyruns-e2e-access-token')
  const resources = page.getByRole('region', { name: 'GPU & System', exact: true })
  await expect(resources.getByText('Loading system metrics...')).toBeVisible()
  await expect(resources.getByText('0 GPUs', { exact: true })).toBeHidden()
  await expect(resources.getByText('No NVIDIA GPU metrics detected.')).toBeHidden()
  await page.evaluate(() => {
    const state = (window as typeof window & { homeReads: HomeReads }).homeReads
    state.stallMetrics = false
    state.releaseMetrics?.()
  })
  await expect(resources.getByRole('alert')).toContainText('Metrics temporarily offline')
  await expect(resources.getByText('0 GPUs', { exact: true })).toBeHidden()
  await expect(resources.getByText('No NVIDIA GPU metrics detected.')).toBeHidden()
  unavailable = false
  await page.getByRole('button', { name: 'Refresh dashboard', exact: true }).click()
  await expect(resources.getByText('0 GPUs', { exact: true })).toBeVisible()
  await expect(resources.getByText('No NVIDIA GPU metrics detected.')).toBeVisible()
  await expect(resources.getByRole('alert')).toBeHidden()
})

test('Home retains its last GPU snapshot on return and through a refresh timeout', async ({ page }, testInfo) => {
  const reads = await prepareHome(page)
  let util = 11
  await page.route('**/api/system/metrics?*', route => route.fulfill({ json: {
    host: 'gpu-worker-01', cpu_percent: 5, mem_percent: 10, gpus: [{ ...gpu, util }],
  } }))
  await page.goto('/?token=pyruns-e2e-access-token')
  const card = page.getByRole('button', { name: 'View details for GPU 0 Home Test GPU' })
  await expect(card).toBeVisible()
  await expect(card).toContainText('11%')
  await page.getByRole('link', { name: 'Manager', exact: true }).click()
  await page.evaluate(() => { (window as typeof window & { homeReads: HomeReads }).homeReads.stallMetrics = true })
  await page.getByRole('link', { name: 'Home', exact: true }).click()
  await expect.poll(reads).toMatchObject({ dashboard: 2, metrics: 2 })
  await expect(card).toBeVisible()
  await expect(card).toContainText('11%')
  const resources = page.getByRole('region', { name: 'GPU & System', exact: true })
  await expect(resources.getByText(/Last updated/)).toContainText('Refreshing')
  await expect(resources.getByText('Loading system metrics...')).toBeHidden()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
  await page.screenshot({ path: testInfo.outputPath('home-cached-metrics.png') })
  await page.clock.runFor(10_001)
  await expect.poll(reads).toMatchObject({ aborts: 1 })
  await expect(resources.getByText('Metrics refresh failed. Showing last values.')).toBeVisible()
  await expect(card).toContainText('11%')
  await page.evaluate(() => { (window as typeof window & { homeReads: HomeReads }).homeReads.stallMetrics = false })
  util = 44
  await page.getByRole('button', { name: 'Refresh dashboard', exact: true }).click()
  await expect(card).toContainText('44%')
  await expect(resources.getByText('Metrics refresh failed. Showing last values.')).toBeHidden()
  await expect(resources.getByText(/Last updated/)).not.toContainText('Refreshing')
  await expect(page.getByText('Dashboard refreshed', { exact: true })).toBeVisible()
})
