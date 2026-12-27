import { expect, test, type Locator, type Page } from '@playwright/test'

test('the production sidebar groups update and restart in the header', async ({ page, isMobile }) => {
  if (!isMobile) await page.addInitScript(() => localStorage.setItem('pyruns.sidebarWidth', '336'))
  await page.goto('/?token=pyruns-e2e-access-token')
  const header = page.locator('[data-sidebar-header]')
  const restart = header.getByRole('button', { name: 'Restart UI', exact: true })
  const update = header.getByRole('button', { name: /Check for Pyruns updates/ })
  await expect(restart).toBeEnabled()
  await expect(update).toBeEnabled()
  const checkLayout = async () => {
    const updateBox = (await update.boundingBox())!
    const restartBox = (await restart.boundingBox())!
    const headerBox = (await header.boundingBox())!
    expect(restartBox.x + restartBox.width).toBeLessThanOrEqual(headerBox.x + headerBox.width)
    if (isMobile) {
      expect(updateBox.x).toBe(restartBox.x)
      expect(updateBox.y + updateBox.height).toBeLessThanOrEqual(restartBox.y)
      expect(Math.min(restartBox.width, restartBox.height, updateBox.width, updateBox.height)).toBeGreaterThanOrEqual(44)
    } else {
      expect(updateBox.y).toBe(restartBox.y)
      expect(updateBox.x + updateBox.width).toBeLessThanOrEqual(restartBox.x)
      expect(headerBox.x + headerBox.width - restartBox.x - restartBox.width).toBeLessThanOrEqual(12)
    }
  }
  await checkLayout()
  if (!isMobile) {
    const info = await (await page.request.get('/api/system/info')).json()
    await expect(update).toHaveText(`v${info.version}`)
    await expect(restart).toHaveText('Restart UI')
    const resizer = page.getByRole('separator', { name: 'Resize navigation sidebar' })
    await resizer.press('Home')
    await expect(resizer).toHaveAttribute('aria-valuenow', '180')
    await checkLayout()
  }
  await restart.click()
  const dialog = page.getByRole('dialog', { name: /Restart .*UI|Restart Pyruns/ })
  await expect(dialog.getByRole('button', { name: 'Restart UI', exact: true })).toBeVisible()
  await dialog.getByRole('button', { name: 'Cancel', exact: true }).click()
})

test('the sidebar keeps its version and controls visible while shared updates are unavailable', async ({ page, isMobile }) => {
  if (isMobile) await page.setViewportSize({ width: 375, height: 667 })
  else await page.addInitScript(() => localStorage.setItem('pyruns.sidebarWidth', '336'))
  let finishStatus!: () => void
  const statusReady = new Promise<void>(resolve => { finishStatus = resolve })
  const reason = 'Pyruns updates are unavailable on this server.'
  const runningVersion = '0.3.24.1'
  let installedVersion = runningVersion
  let available = false
  let updateChecks = 0
  await page.route('**/api/system/info', async route => {
    await statusReady
    const restartRequired = installedVersion !== runningVersion
    await route.fulfill({ json: {
      version: runningVersion, installed_version: installedVersion, restart_required: restartRequired,
      restart_supported: true, instance_id: 'shared-instance', update_supported: available,
      update_state: restartRequired ? 'restart_required' : available ? 'idle' : 'unavailable',
      last_update: null,
    } })
  })
  await page.route('**/api/system/update/check', route => {
    updateChecks += 1
    return route.fulfill({ json: { current_version: '0.3.24.1', latest_version: '0.3.24.1', update_available: false } })
  })

  await page.goto('/generator?token=pyruns-e2e-access-token')
  const header = page.locator('[data-sidebar-header]')
  const restart = header.getByRole('button', { name: 'Restart UI', exact: true })
  const loading = header.getByRole('button', { name: 'Reading Pyruns status…', exact: true })
  try {
    await expect(loading).toBeVisible()
    await expect(loading).toBeDisabled()
    await expect(restart).toBeDisabled()
  } finally {
    finishStatus()
  }

  const unavailable = header.getByRole('button', { name: 'Pyruns updates unavailable, running version 0.3.24.1' })
  await expect(unavailable).toBeVisible()
  await expect(unavailable).toBeDisabled()
  await expect(unavailable).toHaveAccessibleDescription(reason)
  await expect(restart).toBeEnabled()
  if (!isMobile) await expect(unavailable).toHaveText('v0.3.24.1')
  const unavailableBox = await unavailable.boundingBox()
  const restartBox = await restart.boundingBox()

  await unavailable.focus()
  await expect(unavailable).toBeFocused()
  await page.keyboard.press('Enter')
  expect(updateChecks).toBe(0)

  available = true
  const update = header.getByRole('button', { name: 'Check for Pyruns updates, installed version 0.3.24.1' })
  await expect(update).toBeEnabled({ timeout: 10_000 })
  expect(await update.boundingBox()).toEqual(unavailableBox)
  expect(await restart.boundingBox()).toEqual(restartBox)
  await expect(update).toBeFocused()
  await update.click()
  await expect(page.getByText('Pyruns is up to date')).toBeVisible()
  expect(updateChecks).toBe(1)

  available = false
  installedVersion = '0.3.24.2'
  await expect(restart).toHaveAttribute('title',
    `Restart Pyruns to load installed version ${installedVersion}; this interface is running ${runningVersion}`,
    { timeout: 10_000 })
  await expect(restart).toBeEnabled()
  await expect(unavailable).toBeDisabled()
})

test('idle UI update confirms, waits for a new instance, and reloads', async ({ page, isMobile }) => {
  let restarted = false
  let updateChecks = 0
  let updateRequests = 0

  await page.route('**/api/system/info', route => route.fulfill({
    json: {
      version: restarted ? '0.4.0' : '0.3.0',
      installed_version: restarted ? '0.4.0' : '0.3.0',
      restart_required: false,
      instance_id: restarted ? 'new-instance' : 'old-instance',
      restart_supported: true, update_supported: true,
      update_state: 'idle',
      last_update: restarted
        ? {
            ok: true,
            previous_version: '0.3.0',
            installed_version: '0.4.0',
            exit_code: 0,
          }
        : null,
    },
  }))
  await page.route('**/api/system/update/check', route => {
    updateChecks += 1
    return route.fulfill({
      json: {
        current_version: '0.3.0',
        latest_version: '0.4.0',
        update_available: true,
      },
    })
  })
  await page.route('**/api/system/update', route => {
    updateRequests += 1
    expect(route.request().postDataJSON()).toEqual({ target_version: '0.4.0', defer_if_busy: true })
    restarted = true
    return route.fulfill({
      status: 202,
      json: {
        ok: true,
        instance_id: 'old-instance',
        version: '0.3.0',
        state: 'restarting',
      },
    })
  })

  await page.goto('/?token=pyruns-e2e-access-token')
  const updateButton = page.getByRole('button', { name: /Check for Pyruns updates.*0\.3\.0/ })
  const restartButton = page.locator('[data-sidebar-header]').getByRole('button', { name: 'Restart UI', exact: true })
  await expect(restartButton).toBeEnabled()
  const homeLink = page.getByRole('link', { name: 'Home' })
  await expect(updateButton).toBeVisible()
  const updateBox = await updateButton.boundingBox()
  const homeBox = await homeLink.boundingBox()
  const sidebarBox = await page.locator('aside').boundingBox()
  if (!updateBox || !homeBox || !sidebarBox) throw new Error('Sidebar controls must have stable layout boxes')
  expect(updateBox.width).toBeLessThanOrEqual(isMobile ? 44 : 80)
  expect(updateBox.height).toBeGreaterThanOrEqual(40)
  expect(updateBox.height).toBeLessThanOrEqual(44)
  expect(updateBox.x + updateBox.width).toBeLessThanOrEqual(sidebarBox.x + sidebarBox.width + 0.5)
  expect(updateBox.y).toBeLessThan(homeBox.y)
  await updateButton.click()
  const confirmation = page.getByRole('dialog', { name: 'Update Pyruns to v0.4.0?' })
  await expect(confirmation).toBeVisible()
  await confirmation.getByRole('button', { name: 'Update and Restart' }).click()

  await expect(page.getByRole('dialog', { name: 'Updating Pyruns' })).toBeVisible()
  await expect(page.getByText('Pyruns updated')).toBeVisible()
  await expect(page.getByRole('button', { name: /Check for Pyruns updates.*0\.4\.0/ })).toBeVisible()
  expect(updateChecks).toBe(1)
  expect(updateRequests).toBe(1)
})

test('busy update is refused without waiting and can be retried after tasks finish', async ({ page }) => {
  await page.clock.install()
  let active = true
  let restarted = false
  let updateRequests = 0
  await page.route('**/api/system/info', route => route.fulfill({
    json: {
      version: restarted ? '0.4.0' : '0.3.0',
      installed_version: restarted ? '0.4.0' : '0.3.0',
      restart_required: false,
      instance_id: restarted ? 'new-instance' : 'old-instance',
      restart_supported: true, update_supported: true, update_state: 'idle', last_update: null,
    },
  }))
  await page.route('**/api/system/update/check', route => route.fulfill({
    json: { current_version: '0.3.0', latest_version: '0.4.0', update_available: true },
  }))
  await page.route('**/api/system/update', route => {
    updateRequests++
    if (active) return route.fulfill({
      status: 409,
      json: { detail: 'Pyruns can update or restart only while idle; 2 queued or running tasks remain. Wait for them to finish, then retry. No update or restart has been scheduled.' },
    })
    restarted = true
    return route.fulfill({
      status: 202,
      json: { ok: true, instance_id: 'old-instance', version: '0.3.0', state: 'restarting' },
    })
  })
  await page.goto('/?token=pyruns-e2e-access-token')
  await page.getByRole('button', { name: /Check for Pyruns updates.*0\.3\.0/ }).click()
  const confirmation = page.getByRole('dialog', { name: 'Update Pyruns to v0.4.0?' })
  await expect(confirmation).toContainText('Tasks continue running.')
  await confirmation.getByRole('button', { name: 'Update and Restart' }).click()
  const failure = page.getByRole('dialog', { name: 'Could not update Pyruns' })
  await expect(failure).toContainText('2 queued or running tasks')
  await expect(failure).toContainText('No update or restart has been scheduled')
  await expect(page.getByRole('dialog', { name: 'Updating Pyruns' })).toBeHidden()
  expect(restarted).toBe(false)

  active = false
  await page.clock.fastForward(10_000)
  await expect(failure).toBeVisible()
  expect(updateRequests).toBe(1)
  expect(restarted).toBe(false)
  await failure.getByRole('button', { name: 'Retry', exact: true }).click()
  await confirmation.getByRole('button', { name: 'Update and Restart' }).click()
  await expect(page.getByRole('button', { name: /Check for Pyruns updates.*0\.4\.0/ })).toBeVisible()
  expect(updateRequests).toBe(2)
})

test('scheduled restart leaves the UI available and can be cancelled before it starts', async ({ page }) => {
  await page.clock.install()
  const scheduled = { id: 'scheduled-restart', operation: 'restart', target_version: '' }
  let state = 'restart_required'
  let restartRequests = 0
  let cancellations = 0
  await page.route('**/api/system/info', route => route.fulfill({
    json: {
      version: state === 'idle' ? '0.4.0' : '0.3.0',
      installed_version: '0.4.0',
      restart_required: state !== 'idle',
      instance_id: state === 'idle' ? 'new-instance' : 'old-instance',
      restart_supported: true, update_supported: true, update_state: state, last_update: null,
      scheduled_operation: state === 'waiting' ? scheduled : null,
    },
  }))
  await page.route('**/api/system/restart', route => {
    expect(route.request().postDataJSON()).toEqual({ defer_if_busy: true })
    restartRequests++
    state = 'waiting'
    return route.fulfill({
      status: 202,
      json: { ok: true, instance_id: 'old-instance', version: '0.3.0', state, scheduled_operation: scheduled },
    })
  })
  await page.route('**/api/system/update/pending/scheduled-restart', route => {
    expect(route.request().method()).toBe('DELETE')
    cancellations++
    state = 'restart_required'
    return route.fulfill({ json: { ok: true } })
  })
  await page.goto('/?token=pyruns-e2e-access-token')
  const restartButton = page.getByRole('button', { name: 'Restart UI', exact: true })
  const scheduledButton = page.getByRole('button', { name: 'Restart scheduled', exact: true })
  const scheduleRestart = async () => {
    await restartButton.click()
    await page.getByRole('dialog', { name: 'Restart this Web UI?' })
      .getByRole('button', { name: 'Restart UI', exact: true }).click()
    await expect(scheduledButton).toBeEnabled()
  }
  await scheduleRestart()
  await expect(page.getByRole('dialog', { name: 'Restarting Pyruns' })).toBeHidden()
  await page.getByRole('link', { name: 'Manager' }).click()
  await expect(page).toHaveURL(/\/manager/)
  await page.clock.fastForward(9 * 60_000)
  await expect(scheduledButton).toBeEnabled()
  await page.reload()
  await scheduledButton.click()
  await page.getByRole('dialog', { name: 'Restart scheduled', exact: true })
    .getByRole('button', { name: 'Cancel schedule' }).click()
  await expect(restartButton).toBeEnabled()
  expect(cancellations).toBe(1)

  await scheduleRestart()
  state = 'idle'
  await page.clock.fastForward(6_000)
  await expect(page.getByRole('button', { name: /Check for Pyruns updates.*0\.4\.0/ })).toBeEnabled()
  await expect(page).toHaveURL(/\/manager/)
  expect(restartRequests).toBe(2)
})

test('update wait stops when the same server returns to idle', async ({ page }) => {
  await page.route('**/api/system/info', route => route.fulfill({
    json: {
      version: '0.3.0', installed_version: '0.3.0', restart_required: false,
      instance_id: 'same-instance', restart_supported: true, update_supported: true, update_state: 'idle', last_update: null,
    },
  }))
  await page.route('**/api/system/update/check', route => route.fulfill({
    json: { current_version: '0.3.0', latest_version: '0.4.0', update_available: true },
  }))
  await page.route('**/api/system/update', route => route.fulfill({
    status: 202,
    json: { ok: true, instance_id: 'same-instance', version: '0.3.0', state: 'restarting' },
  }))
  await page.goto('/?token=pyruns-e2e-access-token')
  const button = page.getByRole('button', { name: /Check for Pyruns updates.*0\.3\.0/ })
  await button.click()
  await page.getByRole('dialog', { name: 'Update Pyruns to v0.4.0?' })
    .getByRole('button', { name: 'Update and Restart' }).click()
  await expect(page.getByText('Could not update Pyruns')).toBeVisible()
  await expect(page.getByText(/stopped the update before restarting/)).toBeVisible()
  await expect(page.getByRole('dialog', { name: 'Updating Pyruns' })).toBeHidden()
  await page.getByRole('dialog', { name: 'Could not update Pyruns' }).getByRole('button', { name: 'Close', exact: true }).click()
  await expect(page.getByRole('button', { name: 'View update failure details' })).toBeEnabled()
})

test('failed update keeps copyable details across closing and reload, then allows retry', async ({ page }, testInfo) => {
  await page.clock.install()
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', { value: { writeText: async (value: string) => { (window as any).copiedFailure = value } } })
  })
  let checks = 0
  await page.route('**/api/system/update/check', route => {
    checks++
    return route.fulfill({ json: { current_version: '0.3.0', latest_version: '0.3.0', update_available: false } })
  })
  await page.route('**/api/system/info', route => route.fulfill({
    json: {
      version: '0.3.0', installed_version: '0.3.0', restart_required: false,
      instance_id: 'failed-instance', restart_supported: true, update_supported: true, update_state: 'idle',
      last_update: {
        ok: false, previous_version: '0.3.0', installed_version: '0.3.0', exit_code: 1,
        error: 'No matching distribution found for pyruns>=0.4.0',
      },
    },
  }))
  await page.goto('/?token=pyruns-e2e-access-token')
  await expect(page.getByText('Pyruns update failed')).toBeVisible()
  await expect(page.getByText(/No matching distribution found/)).toBeVisible()
  const failure = page.getByRole('dialog', { name: 'Pyruns update failed' })
  await page.clock.fastForward(7_000)
  await expect(failure).toBeVisible()
  await failure.getByRole('button', { name: 'Copy failure details' }).click()
  await expect.poll(() => page.evaluate(() => (window as any).copiedFailure)).toContain('No matching distribution found')
  await page.screenshot({ path: testInfo.outputPath('update-failure.png') })
  await failure.getByRole('button', { name: 'Close', exact: true }).click()
  const details = page.getByRole('button', { name: 'View update failure details' })
  await expect(details).toBeFocused()
  await details.click()
  await expect(failure).toBeVisible()
  await page.reload()
  await expect(details).toBeVisible()
  await expect(failure).toBeHidden()
  await details.click()
  await expect(failure.getByText(/No matching distribution found/)).toBeVisible()
  await failure.getByRole('button', { name: 'Retry', exact: true }).click()
  await expect(page.getByText('Pyruns is up to date', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: /Check for Pyruns updates/ })).toBeEnabled()
  expect(checks).toBe(1)
})

test('update wait exits with a retryable error when the backend never restarts', async ({ page }) => {
  await page.clock.install({ time: new Date('2026-08-31T00:00:00Z') })
  let updateStarted = false
  let resolveRestartPoll!: () => void
  const restartPoll = new Promise<void>(resolve => {
    resolveRestartPoll = resolve
  })
  await page.route('**/api/system/info', route => {
    if (updateStarted) resolveRestartPoll()
    return route.fulfill({
      json: {
        version: '0.3.3',
        installed_version: '0.3.3',
        restart_required: false,
        instance_id: 'stuck-instance',
        restart_supported: true, update_supported: true,
      update_state: updateStarted ? 'restarting' : 'idle',
        last_update: null,
      },
    })
  })
  await page.route('**/api/system/update/check', route => route.fulfill({
    json: {
      current_version: '0.3.3',
      latest_version: '0.4.0',
      update_available: true,
    },
  }))
  await page.route('**/api/system/update', route => {
    updateStarted = true
    return route.fulfill({
      status: 202,
      json: {
        ok: true,
        instance_id: 'stuck-instance',
        version: '0.3.3',
        state: 'restarting',
      },
    })
  })

  await page.goto('/?token=pyruns-e2e-access-token')
  await page.getByRole('button', { name: /Check for Pyruns updates.*0\.3\.3/ }).click()
  await page.getByRole('dialog', { name: 'Update Pyruns to v0.4.0?' })
    .getByRole('button', { name: 'Update and Restart' })
    .click()
  const progress = page.getByRole('dialog', { name: 'Updating Pyruns' })
  await expect(progress).toBeVisible()

  await page.clock.fastForward(500)
  await restartPoll
  await page.clock.fastForward(480_500)

  await expect(progress).toBeHidden()
  await expect(page.getByText('Could not update Pyruns')).toBeVisible()
  await expect(page.getByText(/did not restart within 8 minutes/)).toBeVisible()
  const failure = page.getByRole('dialog', { name: 'Could not update Pyruns' })
  await expect(failure.getByRole('button', { name: 'Retry', exact: true })).toBeDisabled()
  await failure.getByRole('button', { name: 'Close', exact: true }).click()
  await page.getByRole('button', { name: 'View update failure details' }).click()
  await expect(failure).toBeVisible()
  updateStarted = false
  await page.clock.fastForward(5_000)
  await expect(failure.getByRole('button', { name: 'Retry', exact: true })).toBeEnabled()
})

test('update progress shows acknowledged and disconnected stages with elapsed time', async ({ page }, testInfo) => {
  await page.clock.install()
  let started = false
  let disconnected = false
  await page.route('**/api/system/info', route => disconnected ? route.abort('connectionrefused') : route.fulfill({ json: {
    version: '0.3.0', installed_version: '0.3.0', restart_required: false,
    instance_id: 'progress-instance', restart_supported: true, update_supported: true,
    update_state: started ? 'restarting' : 'idle', last_update: null,
  } }))
  await page.route('**/api/system/update/check', route => route.fulfill({ json: {
    current_version: '0.3.0', latest_version: '0.4.0', update_available: true,
  } }))
  await page.route('**/api/system/update', route => {
    started = true
    return route.fulfill({ status: 202, json: { ok: true, instance_id: 'progress-instance', state: 'restarting' } })
  })
  await page.goto('/?token=pyruns-e2e-access-token')
  await page.getByRole('button', { name: /Check for Pyruns updates/ }).click()
  await page.getByRole('dialog', { name: 'Update Pyruns to v0.4.0?' }).getByRole('button', { name: 'Update and Restart' }).click()
  const progress = page.getByRole('dialog', { name: 'Updating Pyruns' })
  await expect(progress.getByText('Request accepted. Waiting for installation and restart…')).toBeVisible()
  disconnected = true
  await page.clock.fastForward(1_000)
  await expect(progress.getByText('The service is temporarily unreachable. Waiting to reconnect…')).toBeVisible()
  await page.clock.fastForward(91_000)
  await expect(progress.getByRole('button', { name: 'Reload interface' })).toBeVisible()
  await expect(progress.getByText(/Target v0\.4\.0 · Waited \d+s/)).toBeVisible()
  await page.screenshot({ path: testInfo.outputPath('update-progress.png') })
})

test('update control reports the current PyPI release without restarting', async ({ page }) => {
  let updateRequests = 0
  let releaseVersionCheck!: () => void
  const versionCheckGate = new Promise<void>(resolve => {
    releaseVersionCheck = resolve
  })
  await page.route('**/api/system/info', route => route.fulfill({
    json: {
      version: '0.3.0',
      installed_version: '0.3.0',
      restart_required: false,
      instance_id: 'current-instance',
      restart_supported: true, update_supported: true,
      update_state: 'idle',
      last_update: null,
    },
  }))
  await page.route('**/api/system/update/check', async route => {
    await versionCheckGate
    return route.fulfill({
      json: {
        current_version: '0.3.0',
        latest_version: '0.3.0',
        update_available: false,
      },
    })
  })
  await page.route('**/api/system/update', route => {
    updateRequests += 1
    return route.fulfill({ status: 500, json: { detail: 'Update should not start' } })
  })

  await page.goto('/?token=pyruns-e2e-access-token')
  await page.getByRole('button', { name: /Check for Pyruns updates.*0\.3\.0/ }).click()
  await expect(page.getByRole('button', { name: 'Checking for Pyruns updates' })).toBeDisabled()
  releaseVersionCheck()

  await expect(page.getByText('Pyruns is up to date')).toBeVisible()
  await expect(page.getByText('v0.3.0 is the latest version on PyPI.')).toBeVisible()
  expect(updateRequests).toBe(0)
})

for (const installed of ['0.3.0', '0.4.0']) test(`manual restart loads disk files at v${installed}`, async ({ page }) => {
  let restarted = false
  let restartRequests = 0
  let updateChecks = 0
  let updateRequests = 0

  await page.route('**/api/system/info', route => route.fulfill({
    json: {
      version: restarted ? installed : '0.3.0',
      installed_version: installed,
      restart_required: !restarted && installed !== '0.3.0',
      instance_id: restarted ? 'restarted-instance' : 'stale-instance',
      update_supported: installed !== '0.3.0' || restarted,
      restart_supported: true,
      update_state: restarted || installed === '0.3.0' ? 'idle' : 'restart_required',
      last_update: null,
    },
  }))
  await page.route('**/api/system/update/check', route => {
    updateChecks += 1
    return route.fulfill({ status: 500, json: { detail: 'Version check should not run' } })
  })
  await page.route('**/api/system/update', route => {
    updateRequests += 1
    return route.fulfill({ status: 500, json: { detail: 'Update should not run' } })
  })
  await page.route('**/api/system/restart', route => {
    expect(route.request().method()).toBe('POST')
    expect(route.request().postDataJSON()).toEqual({ defer_if_busy: true })
    restartRequests += 1
    restarted = true
    return route.fulfill({
      status: 202,
      json: {
        ok: true,
        instance_id: 'stale-instance',
        version: '0.3.0',
        state: 'restarting',
        operation: 'restart',
        target_version: '',
      },
    })
  })

  await page.goto('/?token=pyruns-e2e-access-token')
  const restartButton = page.getByRole('button', { name: 'Restart UI', exact: true })
  await expect(restartButton).toBeVisible()
  await restartButton.click()

  const confirmation = page.getByRole('dialog', { name: 'Restart this Web UI?' })
  await expect(confirmation).toBeVisible()
  await confirmation.getByRole('button', { name: 'Restart UI', exact: true }).click()

  const progress = page.getByRole('dialog', { name: 'Restarting Pyruns' })
  await expect(progress.getByText(/^Waited \d+s$/)).toBeVisible()
  await expect(page.getByRole('button', { name: `Check for Pyruns updates, installed version ${installed}` })).toBeVisible()
  expect(restartRequests).toBe(1)
  expect(updateChecks).toBe(0)
  expect(updateRequests).toBe(0)
})

test('restart errors show the server detail and offer the right retry', async ({ page }) => {
  const status = 503
  const detail = 'This Pyruns interface is already shutting down.'
  let updateChecks = 0
  await page.route('**/api/system/info', route => route.fulfill({ json: {
    version: '0.3.0', installed_version: '0.3.0', restart_required: false,
    instance_id: 'unavailable-instance', restart_supported: true, update_supported: true, update_state: 'idle', last_update: null,
  } }))
  await page.route('**/api/system/restart', route => route.fulfill({ status, json: { detail } }))
  await page.route('**/api/system/update/check', route => {
    updateChecks += 1
    return route.fulfill({ json: { current_version: '0.3.0', latest_version: '0.3.0', update_available: false } })
  })

  await page.goto('/?token=pyruns-e2e-access-token')
  const restart = page.getByRole('button', { name: 'Restart UI', exact: true })
  await expect(restart).toBeEnabled()
  await restart.click()
  await page.getByRole('dialog', { name: 'Restart this Web UI?' })
    .getByRole('button', { name: 'Restart UI', exact: true }).click()
  const failure = page.getByRole('dialog', { name: 'Could not restart Pyruns' })
  await expect(failure).toContainText(detail)
  await expect(failure.getByRole('button', { name: 'Retry' })).toBeEnabled()
  expect(updateChecks).toBe(0)
  await failure.getByRole('button', { name: 'Close' }).click()
  await expect(restart).toBeFocused()
  await page.getByRole('button', { name: /Check for Pyruns updates/ }).click()
  await expect(page.getByText('Pyruns is up to date')).toBeVisible()
  expect(updateChecks).toBe(1)
})

test('the sidebar respects explicitly unsupported UI restarts', async ({ page }) => {
  await page.route('**/api/system/info', route => route.fulfill({ json: {
    version: '0.3.0', installed_version: '0.3.0', restart_required: false, restart_supported: false,
    instance_id: 'no-restart', update_supported: true, update_state: 'idle', last_update: null,
  } }))
  await page.goto('/?token=pyruns-e2e-access-token')
  const restart = page.getByRole('button', { name: 'Restart UI', exact: true })
  await expect(restart).toBeDisabled()
  await expect(restart).toHaveAttribute('title', 'UI restart is unavailable on this server.')
})

test('update switches to local restart progress when the shared release was already installed', async ({ page }) => {
  let started = false
  await page.route('**/api/system/info', route => route.fulfill({ json: {
    version: '0.3.0', installed_version: '0.3.0', restart_required: false, restart_supported: true,
    instance_id: 'old-instance', update_supported: true, update_state: started ? 'restarting' : 'idle', last_update: null,
  } }))
  await page.route('**/api/system/update/check', route => route.fulfill({ json: {
    current_version: '0.3.0', latest_version: '0.4.0', update_available: true,
  } }))
  await page.route('**/api/system/update', route => {
    started = true
    return route.fulfill({ status: 202, json: {
      ok: true, instance_id: 'old-instance', state: 'restarting', operation: 'restart', target_version: '0.4.1',
    } })
  })

  await page.goto('/?token=pyruns-e2e-access-token')
  await page.getByRole('button', { name: /Check for Pyruns updates/ }).click()
  await page.getByRole('dialog', { name: 'Update Pyruns to v0.4.0?' }).getByRole('button', { name: 'Update and Restart' }).click()
  const progress = page.getByRole('dialog', { name: 'Restarting Pyruns' })
  await expect(progress.getByText('Request accepted. Waiting for this interface to restart…')).toBeVisible()
  await expect(progress.getByText(/Target v0\.4\.1/)).toBeVisible()
  await expect(progress.getByText(/Live pip progress/)).toHaveCount(0)
})

test('a shared backend restart reloads a non-initiating interface', async ({ page }) => {
  let restarted = false
  await page.route('**/api/system/info', route => route.fulfill({
    json: {
      version: restarted ? '0.4.0' : '0.3.0',
      installed_version: restarted ? '0.4.0' : '0.3.0',
      restart_required: false,
      instance_id: restarted ? 'shared-new-instance' : 'shared-old-instance',
      restart_supported: true, update_supported: true,
      update_state: 'idle',
      last_update: null,
    },
  }))

  await page.goto('/?token=pyruns-e2e-access-token')
  await expect(page.getByRole('button', { name: /Check for Pyruns updates.*0\.3\.0/ })).toBeVisible()

  restarted = true
  const reloaded = page.waitForEvent('load')
  await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
  await reloaded

  await expect(page.getByRole('button', { name: /Check for Pyruns updates.*0\.4\.0/ })).toBeVisible()
})

test('launcher, navigation, and theme work without browser errors', async ({ page }, testInfo) => {
  const browserErrors: string[] = []
  page.on('console', message => {
    if (message.type() === 'error') browserErrors.push(message.text())
  })
  page.on('pageerror', error => browserErrors.push(error.message))

  const response = await page.goto('/launcher?token=pyruns-e2e-access-token')
  expect(response?.ok()).toBe(true)
  await expect(page).toHaveTitle('Choose Workspace · Pyruns')
  await expect(page).toHaveURL(/\/launcher$/)

  const launcher = page.getByRole('dialog', { name: 'Launch Workspace' })
  await expect(launcher).toBeVisible()
  await expect(launcher.getByText('Choose a workspace type')).toBeVisible()
  await expect(launcher).toHaveAccessibleDescription('Choose a workspace type')
  await expect(launcher).toHaveAttribute('aria-modal', 'true')
  const pythonChoice = launcher.getByRole('button', { name: 'Python', exact: true })
  const shellChoice = launcher.getByRole('button', { name: 'Shell', exact: true })
  const cancelLauncher = launcher.getByRole('button', { name: 'Cancel', exact: true })
  await expect(pythonChoice).toBeFocused()
  await page.keyboard.press('Shift+Tab')
  await expect(cancelLauncher).toBeFocused()
  await page.keyboard.press('Tab')
  await expect(pythonChoice).toBeFocused()
  await page.keyboard.press('Tab')
  await expect(shellChoice).toBeFocused()
  await page.keyboard.press('Enter')
  await expect(shellChoice).toHaveAttribute('aria-pressed', 'true')
  await expect(shellChoice).toBeFocused()

  await page.keyboard.press('Escape')
  await expect(launcher).toBeHidden()
  await expect(page.getByRole('heading', { name: 'Dashboard' })).toBeVisible()
  await expect(page.getByRole('main')).toBeFocused()

  const launchTrigger = page.locator('[data-launcher-trigger="true"]')
  await launchTrigger.focus()
  await page.keyboard.press('Enter')
  await expect(launcher).toBeVisible()
  await expect(pythonChoice).toBeFocused()
  await cancelLauncher.click()
  await expect(launcher).toBeHidden()
  await expect(launchTrigger).toBeFocused()

  const lightMode = page.getByRole('button', { name: 'Light Mode' })
  const darkMode = page.getByRole('button', { name: 'Dark Mode' })
  if (await lightMode.isVisible().catch(() => false)) {
    await lightMode.click()
    await expect(darkMode).toBeVisible()
  } else {
    await darkMode.click()
    await expect(lightMode).toBeVisible()
  }

  await page.getByRole('link', { name: 'Manager' }).click()
  await expect(page.getByRole('heading', { name: 'Task Manager' })).toBeVisible()
  const managerSearch = page.getByRole('textbox', { name: 'Search tasks' })
  await expect(managerSearch).toHaveJSProperty('tagName', 'TEXTAREA')

  await page.getByRole('link', { name: 'Monitor' }).click()
  const monitorSearch = page.getByRole('textbox', { name: 'Search monitor tasks' })
  await expect(monitorSearch).toHaveJSProperty('tagName', 'TEXTAREA')
  expect(await monitorSearch.evaluate(element => element.scrollHeight <= element.clientHeight)).toBe(true)
  for (const theme of ['light', 'dark']) {
    const toggle = page.getByRole('button', { name: theme === 'light' ? 'Light Mode' : 'Dark Mode' })
    if (await toggle.isVisible()) await toggle.click()
    for (const [link, ready] of [
      ['Home', page.getByRole('heading', { name: 'Dashboard', exact: true })],
      ['Generator', page.getByRole('textbox', { name: 'Task Prefix' })],
      ['Manager', managerSearch],
      ['Monitor', monitorSearch],
    ] as const) {
      await page.getByRole('link', { name: link, exact: true }).click()
      await expect(ready).toBeVisible()
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
      await page.screenshot({ path: testInfo.outputPath(`${link}-${theme}.png`) })
    }
  }
  expect(browserErrors).toEqual([])
})

test('GPU card opens detailed device and process information', async ({ page, isMobile }, testInfo) => {
  if (isMobile) await page.setViewportSize({ width: 375, height: 667 })
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText: async (value: string) => { sessionStorage.setItem('gpu-test-clipboard', value) } },
    })
  })
  const dragSelect = async (text: Locator, expected: string) => {
    await text.scrollIntoViewIfNeeded()
    const { left, right, y } = await text.evaluate(element => {
      const range = document.createRange()
      range.selectNodeContents(element)
      const box = range.getBoundingClientRect()
      return { left: box.left + 1, right: box.right - 1, y: box.y + box.height / 2 }
    })
    await page.mouse.move(left, y)
    await page.mouse.down()
    await page.mouse.move(right, y, { steps: 8 })
    await page.mouse.up()
    await expect.poll(() => page.evaluate(() => window.getSelection()?.toString())).toBe(expected)
    await page.evaluate(() => window.getSelection()?.removeAllRanges())
  }
  let detailRequests = 0
  let processDetailRequests = 0
  let releaseProcessDetails!: () => void
  const processDetailsReady = new Promise<void>(resolve => {
    releaseProcessDetails = resolve
  })
  await page.route('**/api/system/metrics**', route => {
    const searchParams = new URL(route.request().url()).searchParams
    const includeProcesses = searchParams.get('include_processes') === 'true'
    const includeDetail = searchParams.get('detail') === 'true'
    if (includeProcesses) detailRequests += 1
    return route.fulfill({
      json: {
        cpu_percent: 18,
        mem_percent: 42,
        gpus: [{
          id: 0,
          index: 0,
          name: 'NVIDIA RTX 5090',
          uuid: 'GPU-DETAIL-AAA',
          util: 75,
          mem_used: 8192,
          mem_total: 24576,
          ...(includeDetail ? {
            mem_util: 42,
            mem_free: 16384,
            temperature_c: 67,
            fan_speed_pct: 35,
            power_draw_w: 210.5,
            power_limit_w: 575,
            performance_state: 'P2',
            compute_mode: 'Default',
            graphics_clock_mhz: 2520,
            memory_clock_mhz: 14001,
            pci_bus_id: '00000000:2B:00.0',
            driver_version: '590.12',
          } : {}),
          processes: includeProcesses
            ? [{
                pid: 4321,
                name: '/usr/bin/python',
                user: 'researcher',
                memory_mb: 4096,
              }]
            : [],
        }],
      },
    })
  })
  await page.route('**/api/system/processes/4321', async route => {
    processDetailRequests += 1
    if (processDetailRequests === 2) {
      return route.fulfill({
        status: 503,
        json: { detail: 'Process metadata is temporarily unavailable.' },
      })
    }
    await processDetailsReady
    return route.fulfill({
      json: {
        pid: 4321,
        available: true,
        user: 'researcher',
        process_name: 'python',
        status: 'sleeping',
        executable: '/usr/bin/python',
        command_line: 'python train.py --epochs 10',
        command_line_truncated: false,
        working_directory: '/workspace',
        created_at: 1_725_000_000,
        host_memory_mb: 1536,
        host_memory_percent: 6.25,
        thread_count: 12,
        parent_pid: 1000,
      },
    })
  })

  await page.goto('/?token=pyruns-e2e-access-token')
  const gpuCard = page.getByRole('button', { name: 'View details for GPU 0 NVIDIA RTX 5090' })
  await expect(gpuCard).toBeVisible()
  await gpuCard.click()

  const dialog = page.getByRole('dialog', { name: 'GPU 0 | NVIDIA RTX 5090' })
  await expect(dialog).toBeVisible()
  await expect(dialog.getByRole('heading', { name: 'GPU metrics', exact: true })).toBeVisible()
  await expect(dialog.getByRole('heading', { name: 'Device information' })).toBeVisible()
  await expect(dialog.getByRole('heading', { name: 'GPU processes' })).toBeVisible()
  await expect(dialog.getByText('67 °C')).toBeVisible()
  await expect(dialog.getByText('00000000:2B:00.0')).toBeVisible()
  await expect(dialog.getByText('python')).toBeVisible()
  await expect.poll(() => detailRequests).toBe(1)
  expect(processDetailRequests).toBe(0)
  await expect(dialog.getByText('researcher')).toBeVisible()
  await expect(dialog.getByText('python train.py --epochs 10')).toBeHidden()

  const processRow = dialog.getByRole('button', { name: /details for process 4321 .*python/ })
  const pid = dialog.getByText('4321', { exact: true })
  await dialog.getByRole('button', { name: 'Copy PID 4321' }).click()
  await expect.poll(() => page.evaluate(() => sessionStorage.getItem('gpu-test-clipboard'))).toBe('4321')
  await expect(processRow).toHaveAttribute('aria-expanded', 'false')
  if (!isMobile) await dragSelect(pid, '4321')
  await expect(processRow).toHaveAttribute('aria-expanded', 'false')
  await pid.click()
  await expect(processRow).toHaveAttribute('aria-expanded', 'true')
  await expect(dialog.getByText('Loading process details...')).toBeVisible()
  expect(processDetailRequests).toBe(1)
  releaseProcessDetails()
  await expect(dialog.getByText('python train.py --epochs 10')).toBeVisible()
  const runtime = dialog.locator('dl > div').filter({ has: page.getByText('Time since process start', { exact: true }) }).locator('dd')
  await expect(runtime).toBeVisible()
  await page.clock.install()
  const previousRuntime = await runtime.textContent()
  await page.clock.fastForward(2000)
  await expect(runtime).not.toHaveText(previousRuntime!)
  expect(processDetailRequests).toBe(1)
  await expect(dialog.getByText('researcher')).toBeVisible()
  await expect(dialog.getByText('/workspace')).toBeVisible()
  await expect(dialog.getByText('1000', { exact: true })).toBeVisible()
  await expect(dialog.getByText('1.5 GiB (6.3% RAM)')).toBeVisible()
  await expect(dialog.getByRole('button', { name: 'Copy command line for PID 4321' })).toBeVisible()
  expect(await dialog.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true)
  const command = dialog.getByText('python train.py --epochs 10')
  if (!isMobile) await dragSelect(command, 'python train.py --epochs 10')
  const commandBox = await command.boundingBox()
  const dialogBox = await dialog.boundingBox()
  expect(commandBox!.x + commandBox!.width).toBeLessThanOrEqual(dialogBox!.x + dialogBox!.width)
  await command.scrollIntoViewIfNeeded()
  await page.screenshot({ path: testInfo.outputPath('gpu-process-details.png') })
  await processRow.click()
  await processRow.click()
  await expect(dialog.getByText('python train.py --epochs 10')).toBeVisible()
  expect(processDetailRequests).toBe(1)

  await page.evaluate(() => {
    const originalFetch = window.fetch.bind(window)
    const testWindow = window as typeof window & {
      __gpuDetailsAborts: number
      __processDetailsAborts: number
      __stallNextGpuDetails: boolean
      __stallNextProcessDetails: boolean
    }
    testWindow.__gpuDetailsAborts = 0
    testWindow.__processDetailsAborts = 0
    testWindow.__stallNextGpuDetails = true
    testWindow.__stallNextProcessDetails = false
    window.fetch = ((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string'
        ? input
        : input instanceof URL
          ? input.href
          : input.url
      if (testWindow.__stallNextGpuDetails && url.includes('/api/system/metrics?include_processes=true')) {
        testWindow.__stallNextGpuDetails = false
        return new Promise<Response>((_resolve, reject) => {
          const abort = () => {
            testWindow.__gpuDetailsAborts += 1
            reject(new DOMException('The operation was aborted.', 'AbortError'))
          }
          if (init?.signal?.aborted) {
            abort()
          } else {
            init?.signal?.addEventListener('abort', abort, { once: true })
          }
        })
      }
      if (testWindow.__stallNextProcessDetails && url.includes('/api/system/processes/4321')) {
        testWindow.__stallNextProcessDetails = false
        return new Promise<Response>((_resolve, reject) => {
          const abort = () => {
            testWindow.__processDetailsAborts += 1
            reject(new DOMException('The operation was aborted.', 'AbortError'))
          }
          if (init?.signal?.aborted) {
            abort()
          } else {
            init?.signal?.addEventListener('abort', abort, { once: true })
          }
        })
      }
      return originalFetch(input, init)
    }) as typeof window.fetch
  })

  const refreshDetails = dialog.getByRole('button', { name: 'Refresh GPU details' })
  await refreshDetails.click()
  await expect(refreshDetails).toBeDisabled()
  await page.clock.fastForward(10_000)
  await expect(dialog.getByRole('alert')).toContainText('GPU process details timed out. Check the connection and retry.')
  await expect(refreshDetails).toBeEnabled()

  await dialog.getByRole('button', { name: 'Retry' }).click()
  await expect.poll(() => detailRequests).toBe(2)
  await expect(dialog.getByRole('alert')).toBeHidden()

  await processRow.click()
  await expect(dialog.getByRole('alert')).toContainText('Process metadata is temporarily unavailable.')
  expect(processDetailRequests).toBe(2)
  await dialog.getByRole('button', { name: 'Retry' }).click()
  await expect(dialog.getByText('python train.py --epochs 10')).toBeVisible()
  expect(processDetailRequests).toBe(3)

  await page.evaluate(() => {
    const testWindow = window as typeof window & { __stallNextGpuDetails: boolean }
    testWindow.__stallNextGpuDetails = true
  })
  await refreshDetails.click()
  await expect(refreshDetails).toBeDisabled()
  await dialog.getByRole('button', { name: 'Close GPU details' }).click()
  await expect(dialog).toBeHidden()
  await expect.poll(() => page.evaluate(() => (
    window as typeof window & { __gpuDetailsAborts: number }
  ).__gpuDetailsAborts)).toBe(2)
  await page.clock.runFor(20)
  await expect(gpuCard).toBeFocused()

  await gpuCard.click()
  await expect(dialog).toBeVisible()
  await expect.poll(() => detailRequests).toBe(3)
  await page.evaluate(() => {
    const testWindow = window as typeof window & { __stallNextProcessDetails: boolean }
    testWindow.__stallNextProcessDetails = true
  })
  await processRow.click()
  await expect(dialog.getByText('Loading process details...')).toBeVisible()
  await dialog.getByRole('button', { name: 'Close GPU details' }).click()
  await expect(dialog).toBeHidden()
  await expect.poll(() => page.evaluate(() => (
    window as typeof window & { __processDetailsAborts: number }
  ).__processDetailsAborts)).toBe(1)
})

test('GPU process query failures are distinct from an empty list and can recover', async ({ page, isMobile }, testInfo) => {
  if (isMobile) await page.setViewportSize({ width: 375, height: 667 })
  let processError = 'NVIDIA process query timed out after 5s. Retry to refresh.'
  let processes: { pid: number; name: string; memory_mb: number }[] = []
  let detailRequests = 0
  let releaseRetry!: () => void
  const retryReady = new Promise<void>(resolve => { releaseRetry = resolve })
  await page.route('**/api/system/metrics**', async route => {
    const includeProcesses = new URL(route.request().url()).searchParams.get('include_processes') === 'true'
    if (includeProcesses) detailRequests += 1
    if (includeProcesses && detailRequests === 2) await retryReady
    return route.fulfill({ json: {
      cpu_percent: 10, mem_percent: 20,
      gpus: [{
        id: 0, index: 0, uuid: 'GPU-TEST', name: 'Test GPU', util: 70,
        mem_used: 8192, mem_total: 24576,
        processes: includeProcesses ? processes : [],
        ...(includeProcesses && processError ? { processes_error: processError } : {}),
      }],
    } })
  })
  await page.goto('/?token=pyruns-e2e-access-token')
  await page.getByRole('button', { name: 'View details for GPU 0 Test GPU' }).click()
  const dialog = page.getByRole('dialog', { name: 'GPU 0 | Test GPU' })
  await expect(dialog.getByRole('alert')).toContainText(processError)
  await expect(dialog.getByText('No compute processes', { exact: false })).toHaveCount(0)
  await expect(dialog.getByText('0 reported')).toHaveCount(0)
  await page.screenshot({ path: testInfo.outputPath('gpu-query-failure.png') })
  processError = ''
  processes = [{ pid: 4321, name: 'python', memory_mb: 2048 }]
  const retry = dialog.getByRole('button', { name: 'Retry', exact: true })
  await retry.click()
  await expect(retry).toBeDisabled()
  await expect(dialog.getByRole('button', { name: 'Refresh GPU details' })).toBeDisabled()
  releaseRetry()
  await expect(dialog.getByRole('alert')).toHaveCount(0)
  const row = dialog.getByRole('button', { name: /details for process 4321/ })
  await expect(row).toBeVisible()
  processError = 'Could not query NVIDIA processes: Insufficient Permissions'
  await dialog.getByRole('button', { name: 'Refresh GPU details' }).click()
  await expect(dialog.getByRole('alert')).toContainText('Showing the last successful process list.')
  await expect(row).toBeVisible()
  processError = ''
  processes = []
  await dialog.getByRole('button', { name: 'Retry', exact: true }).click()
  await expect(dialog.getByRole('alert')).toHaveCount(0)
  await expect(dialog.getByText('No compute processes', { exact: false })).toBeVisible()
  await expect(row).toHaveCount(0)
  expect(detailRequests).toBe(4)
})

test('navigation keeps the sidebar mounted across lazy routes', async ({ page }) => {
  await page.goto('/manager?token=pyruns-e2e-access-token')
  await expect(page.getByRole('heading', { name: 'Task Manager', exact: true })).toBeVisible()
  const sidebar = page.locator('.app-navigation')
  await sidebar.evaluate(element => element.setAttribute('data-test-original', 'true'))
  let documentRequests = 0
  page.on('request', request => { if (request.resourceType() === 'document') documentRequests++ })
  await page.getByRole('link', { name: 'Monitor', exact: true }).click()
  await expect(page.getByRole('textbox', { name: 'Search monitor tasks' })).toBeVisible()
  await expect(sidebar).toHaveAttribute('data-test-original', 'true')
  await page.getByRole('link', { name: 'Manager', exact: true }).click()
  await expect(page.getByRole('heading', { name: 'Task Manager', exact: true })).toBeVisible()
  await expect(sidebar).toHaveAttribute('data-test-original', 'true')
  expect(documentRequests).toBe(0)
})

test('runtime reuses the environment editor and inserts a draft variable once', async ({ page }, testInfo) => {
  await page.goto('/manager?token=pyruns-e2e-access-token')
  const response = page.waitForResponse(result => new URL(result.url()).pathname === '/api/runtime' && result.request().method() === 'GET')
  await page.getByRole('button', { name: 'Runtime', exact: true }).click()
  expect(new URL((await response).url()).searchParams.get('refresh_providers')).toBe('false')
  const dialog = page.getByRole('dialog', { name: 'Runtime settings' })
  await expect(dialog.getByRole('tab')).toHaveCount(2)
  await expect(dialog.getByRole('button', { name: 'Copy Python path' })).toBeVisible()
  await dialog.getByRole('tab', { name: 'Env', exact: true }).click()
  const editor = dialog.locator('.cm-editor')
  await expect(editor).toBeVisible()
  await editor.evaluate(element => element.setAttribute('data-test-original', 'true'))
  const examples = dialog.getByRole('combobox', { name: 'Insert environment variable' })
  await examples.selectOption('OMP_NUM_THREADS')
  await expect(editor).toContainText('OMP_NUM_THREADS=1')
  await expect(examples.getByRole('option', { name: 'OMP_NUM_THREADS', exact: true })).toBeDisabled()
  await dialog.getByRole('tab', { name: 'Python', exact: true }).click()
  await expect(editor).toBeHidden()
  await dialog.getByRole('tab', { name: /^Env/ }).click()
  await expect(editor).toHaveAttribute('data-test-original', 'true')
  await dialog.screenshot({ path: testInfo.outputPath('runtime-env.png') })
})

test('runtime GPU preview cancels hidden requests and recovers from timeout', async ({ page }) => {
  await page.clock.install()
  await page.addInitScript(() => {
    const originalFetch = window.fetch.bind(window)
    const state = { requests: 0, aborts: 0, stall: true }
    Object.assign(window, { gpuPreviewTest: state })
    window.fetch = ((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).includes('/api/system/metrics')) {
        state.requests += 1
        if (state.stall) {
          return new Promise<Response>((_resolve, reject) => {
            const abort = () => {
              state.aborts += 1
              reject(new DOMException('Aborted', 'AbortError'))
            }
            if (init?.signal?.aborted) abort()
            else init?.signal?.addEventListener('abort', abort, { once: true })
          })
        }
      }
      return originalFetch(input, init)
    }) as typeof window.fetch
  })
  await page.route('**/api/system/metrics**', route => route.fulfill({ json: {
    cpu_percent: 5, mem_percent: 10,
    gpus: [{ id: 0, index: 0, name: 'Test GPU', uuid: 'GPU-TEST', util: 5, mem_used: 100, mem_total: 24576, processes: [] }],
  } }))
  await page.goto('/manager?token=pyruns-e2e-access-token')
  await page.getByRole('button', { name: 'Runtime', exact: true }).click()
  const panel = page.getByRole('dialog', { name: 'GPU Queue', exact: true })
  // Rule validation may remain visible after the preview request recovers.
  const previewAlert = panel.getByRole('alert').filter({
    has: page.getByRole('button', { name: 'Retry', exact: true }),
  })
  const previewState = () => page.evaluate(() => (window as typeof window & {
    gpuPreviewTest: { requests: number; aborts: number; stall: boolean }
  }).gpuPreviewTest)
  expect((await previewState()).requests).toBe(0)
  await page.getByRole('button', { name: 'GPU Queue', exact: true }).click()
  await expect.poll(async () => (await previewState()).requests).toBe(1)
  await page.getByRole('button', { name: 'Runtime', exact: true }).click()
  await expect.poll(async () => (await previewState()).aborts).toBe(1)
  await page.getByRole('button', { name: 'GPU Queue', exact: true }).click()
  await expect.poll(async () => (await previewState()).requests).toBe(2)
  await page.clock.fastForward(10_001)
  await expect(previewAlert).toContainText('GPU preview timed out.')
  await page.evaluate(() => { (window as typeof window & { gpuPreviewTest: { stall: boolean } }).gpuPreviewTest.stall = false })
  await previewAlert.getByRole('button', { name: 'Retry', exact: true }).click()
  await expect(previewAlert).toBeHidden()
  await expect(panel.getByRole('button', { name: /GPU 0 · Test GPU/ })).toBeVisible()
  await page.route('**/api/system/metrics**', route => route.fulfill({ status: 503, json: { detail: 'Preview unavailable' } }))
  await panel.getByRole('button', { name: 'Refresh GPU preview' }).click()
  await expect(previewAlert).toContainText('Showing the last available GPU values.')
  await expect(panel.getByRole('button', { name: /GPU 0 · Test GPU/ })).toBeVisible()
})

test('long error notifications remain readable while focused', async ({ page }, testInfo) => {
  await page.clock.install()
  const detail = 'Cannot contact the package index. '.repeat(25) + 'Check the connection and retry.'
  await page.route('**/api/tasks?*', route => route.fulfill({ json: {
    items: [{ name: 'error-task', status: 'pending', created_at: '2026-11-15_12-00-00',
      task_kind: 'shell', dir: '/tmp/error-task', config_file: 'config.sh', config_text: 'echo test',
      config: {}, env: {}, notes: '', progress: 0, run_index: 0,
      start_times: [], finish_times: [], pids: [], records: [], tracks: [],
    }],
    total: 1, offset: 0, limit: 50, has_more: false,
    status_counts: { pending: 1, queued: 0, running: 0, completed: 0, failed: 0, cancelled: 0 },
  } }))
  await page.route('**/api/tasks/error-task?*', route => route.fulfill({ status: 503, json: { detail } }))
  await page.goto('/manager?token=pyruns-e2e-access-token')
  await page.getByRole('button', { name: 'Open details for error-task' }).click()
  const notification = page.getByRole('alert').filter({ hasText: detail })
  const content = notification.locator('[aria-label="Notification details"]')
  await expect(content).toHaveText(detail)
  expect(await notification.evaluate(element => getComputedStyle(element).pointerEvents)).toBe('none')
  await notification.getByRole('button', { name: 'Expand notification details' }).click()
  expect(await content.evaluate(element => getComputedStyle(element).overflowY)).toBe('auto')
  await content.focus()
  await page.clock.fastForward(10_000)
  await expect(notification).toBeVisible()
  await content.press('End')
  await page.screenshot({ path: testInfo.outputPath('notification-details.png') })
  await notification.getByRole('button', { name: 'Dismiss notification' }).click()
  await expect(notification).toBeHidden()
})

test('monitor terminal search stays responsive with a large scrollback buffer', async ({ page }, testInfo) => {
  const lineCount = 12_050
  const logContent = Array.from(
    { length: lineCount },
    (_, index) => `terminal line ${String(index).padStart(5, '0')}${index === lineCount - 1 ? ' terminal-target' : ''}`,
  ).join('\n')
  const task = {
    name: 'large-log',
    status: 'completed',
    task_kind: 'shell',
    dir: '/tmp/large-log',
    config_file: '/tmp/large-log/task.sh',
    config: {},
    config_text: '',
    created_at: '2026-08-23T00:00:00Z',
    run_index: 1,
    pinned: false,
    env: {},
    start_times: [],
    finish_times: [],
    pids: [],
    durations: [],
    exit_codes: [],
    source_states: [],
    records: [],
    tracks: [],
    notes: '',
    preview_text: '',
    search_text: '',
  }

  await page.route('**/api/tasks?*', route => route.fulfill({ json: {
    items: [task],
    total: 1,
    offset: 0,
    limit: 200,
    has_more: false,
    status_counts: {
      pending: 0,
      queued: 0,
      running: 0,
      completed: 1,
      failed: 0,
      cancelled: 0,
    },
  } }))
  await page.route('**/api/tasks/large-log/logs?*', route => route.fulfill({ json: {
    task_name: 'large-log',
    selected_log: 'run1.log',
    available_logs: ['run1.log'],
    content: logContent,
    offset: logContent.length,
    log_identity: 'large-log-v1',
    tail_truncated: false,
    tail_limit_bytes: 0,
  } }))

  await page.goto('/monitor?token=pyruns-e2e-access-token')
  const terminal = page.getByRole('region', { name: 'Read-only logs for large-log' })
  await expect(terminal.locator('.xterm-rows')).toContainText('terminal-target', { timeout: 10_000 })
  await terminal.click()
  await page.keyboard.press('Control+f')

  const search = page.getByRole('textbox', { name: 'Search terminal logs' })
  await expect(search).toBeFocused()
  const typingStarted = Date.now()
  await search.pressSequentially('terminal-target')
  expect(Date.now() - typingStarted).toBeLessThan(1_000)
  await expect(search).toHaveValue('terminal-target')

  const searchForm = page.getByRole('search')
  await expect(searchForm.getByRole('status')).toHaveText('Match', { timeout: 3_000 })
  await page.keyboard.press('F3')
  await expect(searchForm.getByRole('status')).toHaveText('Match')
  for (const size of [{ width: 375, height: 667 }, { width: 667, height: 375 }]) {
    await page.setViewportSize(size)
    await expect.poll(async () => (await terminal.boundingBox())?.height ?? 0).toBeGreaterThan(120)
    const terminalBox = (await terminal.boundingBox())!
    const searchBox = (await searchForm.boundingBox())!
    expect(searchBox.y + searchBox.height).toBeLessThanOrEqual(terminalBox.y + terminalBox.height)
    expect(searchBox.x + searchBox.width).toBeLessThanOrEqual(terminalBox.x + terminalBox.width)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    await page.screenshot({ path: testInfo.outputPath(`monitor-search-${size.width}.png`) })
  }
  await page.keyboard.press('Escape')
  await expect(search).toBeHidden()
  await expect(page.getByRole('textbox', { name: 'Read-only task log output' })).toBeFocused()
})

test('opening the workspace launcher preserves unsaved runtime edits', async ({ page }) => {
  await page.goto('/manager?token=pyruns-e2e-access-token')
  await page.getByRole('button', { name: 'Runtime' }).click()
  await page.getByRole('button', { name: 'Path', exact: true }).click()

  const pythonPath = page.getByRole('textbox', { name: 'Python executable path' })
  await pythonPath.fill('D:\\tools\\python.exe')
  await expect(page.getByRole('tab', { name: /Python.*unsaved changes/ })).toBeVisible()

  await page.locator('[data-launcher-trigger="true"]').click()
  const discardDialog = page.getByRole('dialog', { name: 'Discard unsaved runtime changes?' })
  await expect(discardDialog).toBeVisible()
  await page.keyboard.press('Escape')

  const launcher = page.getByRole('dialog', { name: 'Launch Workspace' })
  await expect(launcher).toBeVisible()
  await launcher.getByRole('button', { name: 'Cancel' }).click()
  await expect(page.getByRole('dialog', { name: 'Runtime settings' })).toBeVisible()
  await expect(pythonPath).toHaveValue('D:\\tools\\python.exe')
})

for (const editor of ['runtime', 'launcher'] as const) {
  test(`recovering an expired session preserves ${editor} edits and focus`, async ({ page }) => {
    await page.goto('/manager?token=pyruns-e2e-access-token')
    const launcher = editor === 'launcher'
    const panel = page.getByRole('dialog', { name: launcher ? 'Launch Workspace' : 'Runtime settings' })
    const pythonPath = panel.getByRole('textbox', { name: launcher ? 'Python script path' : 'Python executable path' })
    const draft = launcher ? 'unsubmitted.py' : 'D:\\drafts\\python.exe'
    const unauthorized = { status: 401, json: { detail: 'Unauthorized' } }
    if (launcher) {
      await page.locator('[data-launcher-trigger="true"]').click()
      await panel.getByRole('button', { name: 'Python', exact: true }).click()
      await page.route('**/api/launcher/validate-path?*', route => route.fulfill(unauthorized), { times: 1 })
    } else {
      await page.getByRole('button', { name: 'Runtime' }).click()
      await panel.getByRole('button', { name: 'Path', exact: true }).click()
      await page.route('**/api/runtime?*', route => route.request().method() === 'PATCH'
        ? route.fulfill(unauthorized)
        : route.continue())
    }
    await pythonPath.fill(draft)
    if (!launcher) await panel.getByRole('button', { name: 'Save', exact: true }).click()

    const recovery = page.getByRole('alertdialog', { name: 'Session expired' })
    await expect(recovery).toBeVisible()
    const retryConnection = recovery.getByRole('button', { name: 'Retry connection' })
    await expect(retryConnection).toBeFocused()
    await page.keyboard.press('Tab')
    await expect(retryConnection).toBeFocused()
    await page.keyboard.press('Shift+Tab')
    await expect(retryConnection).toBeFocused()
    await page.keyboard.press('Enter')

    await expect(recovery).toBeHidden()
    await expect(panel).toBeVisible()
    await expect(pythonPath).toHaveValue(draft)
    expect(await panel.evaluate(element => element.contains(document.activeElement))).toBe(true)
    if (launcher) {
      await expect(pythonPath).toBeFocused()
      await page.keyboard.press('Escape')
      await expect(panel).toBeHidden()
      await expect(page.locator('[data-launcher-trigger="true"]')).toBeFocused()
    }
  })
}

test('reconnect requires explicit discard when the server workspace changed', async ({ page }) => {
  let returnChangedWorkspace = false
  let changedWorkspace: Record<string, unknown> | null = null
  await page.route('**/api/workspace', async route => {
    if (!returnChangedWorkspace || !changedWorkspace) {
      await route.continue()
      return
    }
    await route.fulfill({ json: changedWorkspace })
  })

  const initialWorkspaceResponse = page.waitForResponse(response => (
    new URL(response.url()).pathname === '/api/workspace'
      && response.request().method() === 'GET'
  ))
  await page.goto('/manager?token=pyruns-e2e-access-token')
  const workspace = await (await initialWorkspaceResponse).json()
  changedWorkspace = {
    ...workspace,
    run_root: `${workspace.run_root}-changed`,
  }
  await page.getByRole('button', { name: 'Runtime' }).click()
  const runtimePanel = page.getByRole('dialog', { name: 'Runtime settings' })
  await runtimePanel.getByRole('button', { name: 'Path', exact: true }).click()
  const pythonPath = runtimePanel.getByRole('textbox', { name: 'Python executable path' })
  await pythonPath.fill('D:\\drafts\\workspace-change.exe')

  await page.route('**/api/runtime?*', async route => {
    if (route.request().method() === 'PATCH') {
      await route.fulfill({
        status: 401,
        contentType: 'application/json',
        body: JSON.stringify({ detail: 'Unauthorized' }),
      })
      return
    }
    await route.continue()
  })

  await runtimePanel.getByRole('button', { name: 'Save', exact: true }).click()
  const expired = page.getByRole('alertdialog', { name: 'Session expired' })
  await expect(expired).toBeVisible()
  returnChangedWorkspace = true
  await expired.getByRole('button', { name: 'Retry connection' }).click()

  const changed = page.getByRole('alertdialog', { name: 'Workspace changed' })
  await expect(changed).toBeVisible()
  await expect(page.locator('input[aria-label="Python executable path"]'))
    .toHaveValue('D:\\drafts\\workspace-change.exe')
  await expect(page.locator('dialog[open]')).toHaveCount(0)
  const discard = changed.getByRole('button', { name: 'Discard drafts and reconnect' })
  await expect(discard).toBeFocused()
  await page.keyboard.press('Tab')
  await expect(discard).toBeFocused()
  await discard.click()
  await expect(changed).toBeHidden()
})

test('launcher stays open while switching and ignores launch-history storage failures', async ({ page }) => {
  await page.addInitScript(() => {
    const originalSetItem = Storage.prototype.setItem
    Storage.prototype.setItem = function setItem(key: string, value: string) {
      if (key.startsWith('pyruns.launcher.history.')) {
        throw new DOMException('Storage is unavailable', 'QuotaExceededError')
      }
      return originalSetItem.call(this, key, value)
    }
  })

  let releaseRequest!: () => void
  const requestGate = new Promise<void>(resolve => { releaseRequest = resolve })
  await page.route('**/api/launcher/open-shell-root', async route => {
    await requestGate
    await route.continue()
  })

  await page.goto('/launcher?token=pyruns-e2e-access-token')
  const launcher = page.getByRole('dialog', { name: 'Launch Workspace' })
  await launcher.getByRole('button', { name: 'Shell' }).click()
  // Use the test server's temporary workspace, not local project data under cwd.
  const workspace = await (await page.request.get('/api/workspace')).json()
  await launcher.getByRole('textbox').fill(workspace.run_root)
  const openButton = launcher.getByRole('button', { name: 'Open Folder Path' })
  await expect(openButton).toBeEnabled()
  await openButton.click()

  const cancelButton = launcher.getByRole('button', { name: 'Cancel' })
  await expect(cancelButton).toBeDisabled()
  await page.keyboard.press('Escape')
  await page.mouse.click(2, 2)
  await expect(launcher).toBeVisible()

  releaseRequest()
  await expect(page).toHaveURL(/\/generator$/)
  await expect(launcher).toBeHidden()
})

test('browser navigation cannot discard unsaved task details without confirmation', async ({ page, isMobile }) => {
  const browserErrors: string[] = []
  page.on('console', message => {
    if (message.type() === 'error') browserErrors.push(message.text())
  })
  page.on('pageerror', error => browserErrors.push(error.message))

  if (isMobile) {
    await page.setViewportSize({ width: 320, height: 568 })
  }
  const task = {
    name: 'alpha',
    status: 'pending',
    task_kind: 'shell',
    dir: '/tmp/alpha',
    config_file: '/tmp/alpha/task.sh',
    config_text: 'echo alpha',
    preview_text: 'echo alpha',
    created_at: '2026-08-09T00:00:00Z',
    run_index: 1,
    pinned: false,
    notes: '',
    env: {},
  }
  await page.route('**/api/tasks?*', route => route.fulfill({
    json: {
      items: [task],
      total: 1,
      offset: 0,
      limit: 50,
      has_more: false,
      status_counts: {
        pending: 1,
        queued: 0,
        running: 0,
        completed: 0,
        failed: 0,
        cancelled: 0,
      },
    },
  }))
  await page.route('**/api/tasks/alpha?*', route => route.fulfill({ json: task }))

  await page.goto('/?token=pyruns-e2e-access-token')
  await page.getByRole('link', { name: 'Manager' }).click()
  await page.getByRole('button', { name: 'Open details for alpha' }).click()
  if (isMobile) {
    const panel = page.getByRole('dialog', { name: 'Task details for alpha' })
    const box = await panel.boundingBox()
    expect(box?.width).toBeLessThanOrEqual(320)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
  }
  await page.getByRole('tab', { name: 'Notes' }).click()
  const notes = page.getByRole('textbox', { name: 'Task notes' })
  await notes.fill('keep this draft')

  await page.evaluate(() => window.history.back())
  const discardDialog = page.getByRole('dialog', { name: 'Discard unsaved task details?' })
  await expect(discardDialog).toBeVisible()
  await discardDialog.getByRole('button', { name: 'Cancel' }).click()

  await expect(page).toHaveURL(/\/manager$/)
  await expect(notes).toHaveValue('keep this draft')
  expect(browserErrors).toEqual([])
})

test('monitor task details stay stable after the full task loads', async ({ page }, testInfo) => {
  const browserErrors: string[] = []
  page.on('console', message => {
    if (message.type() === 'error') browserErrors.push(message.text())
  })
  page.on('pageerror', error => browserErrors.push(error.message))

  const task = {
    name: 'alpha',
    status: 'pending',
    task_kind: 'shell',
    dir: '/tmp/alpha',
    config_file: 'config.sh',
    config_text: 'echo alpha',
    preview_text: 'echo alpha',
    created_at: '2026-08-09T00:00:00Z',
    run_index: 1,
    pinned: false,
    notes: 'keep monitor notes',
    env: { MODE: 'review' },
    run_statuses: ['cancelled'],
    launch_command: "bash '/tmp/alpha/.pyruns-input-captured.sh'",
    launch_run_index: 1,
    launch_workdir: '/tmp',
    pid_create_times: [123.5],
    run_environments: [{ host: 'recorded-host', system: 'Linux', launcher: 'shell',
      cuda_visible_devices: null, assigned_gpu_ids: [], gpu_scope: 'detected', gpu_status: 'ok', gpus: [] }],
    start_times: ['2026-08-09T00:01:00Z'],
    finish_times: [],
    pids: [1234],
    durations: [],
    exit_codes: [],
    source_states: ['clean'],
    records: [{ loss: 0.5 }],
    tracks: [{ step: 1 }],
  }
  const compactTask = {
    ...task,
    config: {},
    config_text: '',
    env: {},
    run_statuses: [],
    pid_create_times: [],
    run_environments: [],
    start_times: [],
    finish_times: [],
    pids: [],
    durations: [],
    exit_codes: [],
    source_states: [],
    records: [],
    tracks: [],
    notes: '',
    preview_text: '',
    search_text: '',
  }
  await page.route('**/api/tasks?*', route => {
    const query = new URL(route.request().url()).searchParams.get('query') || ''
    const visibleTasks = query === 'hidden' ? [] : [{
      ...compactTask,
      search_matches: query ? [
        {
          field: 'name',
          location: '',
          snippet: 'alpha',
          match_start: 0,
          match_end: 5,
        },
        {
          field: 'notes',
          location: 'Line 2',
          snippet: 'Review alpha before launch',
          match_start: 7,
          match_end: 12,
        },
      ] : undefined,
      search_match_count: query ? 5 : undefined,
    }]
    return route.fulfill({ json: {
      items: visibleTasks,
      total: visibleTasks.length,
      offset: 0,
      limit: 200,
      has_more: false,
      status_counts: {
        pending: 1,
        queued: 0,
        running: 0,
        completed: 0,
        failed: 0,
        cancelled: 0,
      },
    } })
  })
  await page.route('**/api/tasks/alpha/logs?*', route => route.fulfill({
    json: {
      task_name: 'alpha',
      selected_log: '',
      available_logs: [],
      content: '',
      offset: 0,
      log_identity: '',
      tail_truncated: false,
      tail_limit_bytes: 0,
    },
  }))
  await page.route('**/api/tasks/alpha?*', route => {
    expect(new URL(route.request().url()).searchParams.get('include_tracks')).toBe('false')
    return route.fulfill({ json: task })
  })

  await page.goto('/monitor?token=pyruns-e2e-access-token')
  await page.getByRole('button', { name: 'View alpha, pending' }).click()
  const logActions = page.getByRole('toolbar', { name: 'Log actions', exact: true })
  await expect(logActions).toBeVisible()
  expect(await logActions.evaluate(element => {
    const toolbarBounds = element.getBoundingClientRect()
    const controls = element.querySelectorAll('button, select')
    return toolbarBounds.left >= 0
      && toolbarBounds.right <= window.innerWidth
      && Array.from(controls).every(control => {
        const bounds = control.getBoundingClientRect()
        return bounds.left >= toolbarBounds.left && bounds.right <= toolbarBounds.right
      })
  })).toBe(true)
  await page.keyboard.press('Control+Shift+F')
  await expect(page.getByRole('textbox', { name: 'Search monitor tasks' })).toBeFocused()
  await page.getByRole('button', { name: 'View Details' }).click()
  await expect(page.getByRole('dialog', { name: 'Task details for alpha' })).toBeVisible()
  await page.getByRole('tab', { name: 'Notes' }).click()
  const notes = page.getByRole('textbox', { name: 'Task notes' })
  await expect(notes).toHaveValue('keep monitor notes')
  await notes.fill('local monitor draft')

  const hiddenTasks = page.waitForResponse(response => {
    const url = new URL(response.url())
    return url.pathname === '/api/tasks' && url.searchParams.get('query') === 'hidden'
  })
  await page.getByRole('textbox', { name: 'Search monitor tasks' }).fill('hidden')
  await hiddenTasks
  await expect(page.getByRole('dialog', { name: 'Task details for alpha' })).toBeVisible()
  await expect(notes).toHaveValue('local monitor draft')
  const monitorSidebar = page.getByRole('complementary', { name: 'Task monitor sidebar' })
  await expect(monitorSidebar.getByText('Current Task', { exact: true })).toHaveCount(0)
  await expect(monitorSidebar.getByText('Search Results', { exact: true })).toBeVisible()

  const refreshedTasks = page.waitForResponse(response => {
    const url = new URL(response.url())
    return url.pathname === '/api/tasks' && url.searchParams.get('query') === 'alpha'
  })
  await page.getByRole('textbox', { name: 'Search monitor tasks' }).fill('alpha')
  await refreshedTasks
  await expect(notes).toHaveValue('local monitor draft')
  await expect(monitorSidebar.getByText('5 matches in 1 task', { exact: true })).toBeVisible()
  const nameMatch = monitorSidebar.getByRole('button', { name: /View Name match in alpha:/ })
  const notesMatch = monitorSidebar.getByRole('button', { name: /View Notes match in alpha at Line 2:/ })
  await expect(monitorSidebar.getByText('Name', { exact: true })).toBeVisible()
  await expect(nameMatch.locator('mark')).toHaveText('alpha')
  await expect(monitorSidebar.getByText('Notes: Line 2', { exact: true })).toBeVisible()
  await expect(notesMatch.locator('mark')).toHaveText('alpha')
  await expect(monitorSidebar.getByText('Showing 2 of 5 matches', { exact: true })).toBeVisible()

  await page.getByRole('tab', { name: 'Environment' }).click()
  await expect(page.getByRole('textbox', { name: 'Environment variable key' })).toHaveValue('MODE')
  await expect(page.getByRole('textbox', { name: 'Environment variable value' })).toHaveValue('review')
  await page.getByRole('tab', { name: 'Info' }).click()
  await expect(page.getByRole('region', { name: 'Run History', exact: true })).toContainText('cancelled')
  const detail = page.getByRole('dialog', { name: 'Task details for alpha' })
  await expect(detail.getByText('recorded-host', { exact: true })).toBeVisible()
  await expect(detail.getByText('config.sh', { exact: true })).toBeVisible()
  await expect(detail.getByText(task.launch_command, { exact: true })).toBeHidden()
  await detail.screenshot({ path: testInfo.outputPath('task-info.png') })
  await detail.getByText('Launch details', { exact: true }).click()
  await expect(detail.getByText(task.launch_command, { exact: true })).toBeVisible()
  await expect(detail.getByText('The runner executed a snapshot of config.sh captured at launch.', { exact: true })).toBeVisible()
  expect(await detail.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true)
  await page.getByRole('region', { name: 'Run History', exact: true }).locator('summary').filter({ hasText: 'Run #1' }).click()
  await expect(page.getByText('2026-08-09T00:01:00Z')).toBeVisible()
  await expect(page.getByText('1234')).toBeVisible()
  await page.getByRole('tab', { name: 'Config' }).click()
  await expect(page.getByText('Payload File', { exact: true })).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Copy payload path' })).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Copy script' })).toBeVisible()

  expect(browserErrors).toEqual([])
})

for (const workspaceKind of ['script', 'shell'] as const) {
  test(`Monitor and Manager combine search fields and match options in ${workspaceKind} workspaces`, async ({ page, isMobile }, testInfo) => {
    if (isMobile) await page.setViewportSize({ width: 375, height: 667 })
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    const contentField = workspaceKind === 'shell' ? 'script' : 'config'
    const fields = ['name', 'notes', contentField, 'env', 'log']
    let lastSearch = new URLSearchParams()
    const task = { name: 'needle-demo', dir: '/tmp/needle-demo', status: 'completed', task_kind: workspaceKind === 'shell' ? 'shell' : 'config', run_index: 1, notes: '' }
    await page.route('**/api/workspace', async route => {
      const response = await route.fetch()
      await route.fulfill({ response, json: { ...await response.json(), workspace_kind: workspaceKind } })
    })
    await page.route('**/api/tasks?*', route => {
      const params = new URL(route.request().url()).searchParams
      if (params.get('query')) lastSearch = params
      if (params.get('use_regex') && params.get('query') === '(') {
        return route.fulfill({ status: 422, json: { detail: 'Invalid regular expression: missing )' } })
      }
      const field = params.get('search_field')
      const matches = params.get('query') ? fields.filter(value => field === 'all' || value === field).map(value => ({
        field: value, location: '', snippet: `needle in ${value}`, match_start: 0, match_end: 6,
      })) : []
      return route.fulfill({ json: { items: [{ ...task, search_matches: matches, search_match_count: matches.length }], total: 1, has_more: false } })
    })
    await page.route('**/api/tasks/needle-demo?*', route => route.fulfill({ json: task }))
    await page.route('**/api/tasks/needle-demo/logs?*', route => route.fulfill({ json: {
      available_logs: ['run1.log'], selected_log: 'run1.log', content: 'needle\n', offset: 7,
    } }))
    await page.goto('/monitor?token=pyruns-e2e-access-token')
    for (const view of ['Monitor', 'Manager']) {
      if (view === 'Manager') await page.getByRole('link', { name: 'Manager', exact: true }).click()
      const selector = page.getByRole('combobox', { name: 'Search field', exact: true })
      const search = page.getByRole('textbox', { name: view === 'Monitor' ? 'Search monitor tasks' : 'Search tasks', exact: true })
      const filters = page.getByRole('toolbar', { name: 'Search filters', exact: true })
      const searchControl = filters.locator('..')
      const filterTrigger = page.getByRole('button', { name: 'Search filters', exact: true })
      await expect(search).toBeVisible()
      const compactFilters = await filterTrigger.isVisible()
      if (compactFilters) {
        await filterTrigger.click()
        await expect(filters).toBeVisible()
        await expect(filters).toBeInViewport({ ratio: 1 })
        await page.screenshot({ path: testInfo.outputPath(`${view}-search-filters-open.png`), animations: 'disabled' })
        const filterPopover = page.getByRole('dialog', { name: 'Search filters', exact: true })
        await page.keyboard.press('Escape')
        await expect(filterPopover).toBeHidden()
        await expect(filterTrigger).toBeFocused()
        await filterTrigger.click()
      }
      await expect(selector).toHaveValue('all')
      const filterBounds = await filters.boundingBox()
      const controlBounds = await searchControl.boundingBox()
      const selectorBounds = await selector.boundingBox()
      const searchBounds = await search.boundingBox()
      const matchBounds = await page.getByRole('button', { name: 'Match case', exact: true }).boundingBox()
      const regexBounds = await page.getByRole('button', { name: 'Use regular expression', exact: true }).boundingBox()
      expect(filterBounds).not.toBeNull()
      expect(controlBounds).not.toBeNull()
      expect(selectorBounds).not.toBeNull()
      expect(searchBounds).not.toBeNull()
      expect(matchBounds).not.toBeNull()
      expect(regexBounds).not.toBeNull()
      expect(searchBounds!.width).toBeGreaterThanOrEqual(compactFilters ? 120 : 32)
      if (compactFilters) {
        expect(filterBounds!.x).toBeGreaterThanOrEqual(0)
        expect(filterBounds!.y).toBeGreaterThan(searchBounds!.y + searchBounds!.height)
        expect(matchBounds!.x).toBeGreaterThanOrEqual(filterBounds!.x)
        expect(regexBounds!.x + regexBounds!.width).toBeLessThanOrEqual(filterBounds!.x + filterBounds!.width + 1)
      } else {
        expect(Math.abs(matchBounds!.y - searchBounds!.y)).toBeLessThanOrEqual(1)
        expect(Math.abs(matchBounds!.y - selectorBounds!.y)).toBeLessThanOrEqual(1)
        expect(matchBounds!.x - (selectorBounds!.x + selectorBounds!.width)).toBeLessThanOrEqual(2)
        expect(filterBounds!.width).toBeLessThanOrEqual(260)
        expect(filterBounds!.x).toBeGreaterThan(searchBounds!.x)
        expect(filterBounds!.y + filterBounds!.height).toBeLessThanOrEqual(searchBounds!.y + searchBounds!.height + 1)
        expect(regexBounds!.x + regexBounds!.width).toBeLessThanOrEqual(controlBounds!.x + controlBounds!.width + 1)
      }
      await expect(selector.locator('option')).toHaveText(['All fields', 'Task name', 'Notes', 'Logs', 'Env', workspaceKind === 'shell' ? 'Shell script' : 'Config'])
      await expect(selector).toHaveAttribute('title', `Names, notes, ${workspaceKind === 'shell' ? 'shell scripts' : 'config'}, task env and full log files`)
      await search.fill('needle')
      const group = page.getByLabel('Matches in needle-demo', { exact: true })
      await expect(group.locator('mark')).toHaveCount(fields.length)
      for (const field of [...fields, 'all']) {
        await selector.selectOption(field)
        await expect(group.locator('mark')).toHaveCount(field === 'all' ? fields.length : 1)
        await expect.poll(() => lastSearch.get('search_field')).toBe(field)
        if (field !== 'all') await expect(group).toContainText(`needle in ${field}`)
        await expect(search).toHaveValue('needle')
      }
      for (const [label, param] of [['Match case', 'match_case'], ['Match whole word', 'whole_word'], ['Use regular expression', 'use_regex']]) {
        const button = page.getByRole('button', { name: label, exact: true })
        await expect(button).toHaveAttribute('aria-pressed', 'false')
        await button.click()
        await expect(button).toHaveAttribute('aria-pressed', 'true')
        await expect.poll(() => lastSearch.get(param)).toBe('true')
      }
      await search.focus()
      await search.press('Alt+C')
      await expect.poll(() => lastSearch.has('match_case')).toBe(false)
      await search.fill(' needle ')
      await expect.poll(() => lastSearch.get('query')).toBe(' needle ')
      await search.fill('(')
      await expect(page.getByRole('alert')).toContainText('Invalid regular expression')
      await expect(group).toHaveCount(0)
      await search.fill('needle')
      await expect(group.locator('mark')).toHaveCount(fields.length)
      await page.screenshot({ path: testInfo.outputPath(`${view}-search-fields-before-theme-toggle.png`), animations: 'disabled' })
      await page.getByRole('button', { name: /^(Dark|Light) Mode$/ }).click()
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
      await page.screenshot({ path: testInfo.outputPath(`${view}-search-fields.png`), animations: 'disabled' })
      if (view === 'Monitor' && isMobile) {
        const firstMatch = group.getByRole('button').first()
        await expect(firstMatch).toBeInViewport({ ratio: 1 })
        const lastMatch = group.getByRole('button').last()
        await lastMatch.scrollIntoViewIfNeeded()
        await expect(lastMatch).toBeInViewport({ ratio: 1 })
        await firstMatch.click()
        await expect(page.getByRole('complementary', { name: 'Task monitor sidebar' })).toBeHidden()
        await page.getByRole('button', { name: 'Search results', exact: true }).click()
        await expect(group).toBeVisible()
      }
      await page.getByRole('button', { name: 'Clear search', exact: true }).click()
      await expect(search).toHaveValue('')
      await expect(group).toHaveCount(0)
    }
    expect(errors).toEqual([])
  })
}

test('Preferences keeps advanced settings out of search and persists across views', async ({ page, isMobile }, testInfo) => {
  if (isMobile) await page.setViewportSize({ width: 375, height: 667 })
  const queries: URLSearchParams[] = []
  await page.route('**/api/tasks?*', route => {
    const params = new URL(route.request().url()).searchParams
    if (params.get('query')) queries.push(params)
    const result = { items: [], total: 0, offset: 0, limit: 50, has_more: false,
      search_limit_hit: Boolean(params.get('query')) && params.get('max_results') === '2', search_complete: false }
    return params.get('stream')
      ? route.fulfill({ contentType: 'application/x-ndjson', body: JSON.stringify({ type: 'complete', page: result }) + '\n' })
      : route.fulfill({ json: result })
  })
  await page.goto('/manager?token=pyruns-e2e-access-token')
  await page.clock.install()
  const filterTrigger = page.getByRole('button', { name: 'Search filters', exact: true })
  await filterTrigger.click()
  await expect(page.getByLabel('Search as you type')).toHaveCount(0)
  await expect(page.getByLabel('Typing delay (ms)')).toHaveCount(0)
  await page.getByRole('button', { name: 'Search preferences…', exact: true }).click()
  const preferences = page.getByRole('dialog', { name: 'Preferences', exact: true })
  await expect(preferences).toBeVisible()
  await expect(page.getByRole('dialog', { name: 'Search filters', exact: true })).toHaveCount(0)
  await expect(page.getByLabel('Search as you type')).toBeChecked()
  await expect(page.getByLabel('Typing delay (ms)')).toBeHidden()
  await page.screenshot({ path: testInfo.outputPath('preferences-light.png'), animations: 'disabled' })
  await preferences.getByRole('button', { name: 'Dark', exact: true }).click()
  await expect(page.locator('html')).toHaveClass(/dark/)
  await page.screenshot({ path: testInfo.outputPath('preferences-dark.png'), animations: 'disabled' })
  await preferences.getByText('Advanced search', { exact: true }).click()
  await expect(page.getByLabel('Typing delay (ms)')).toHaveValue('300')
  await expect(page.getByLabel('Match limit (blank for unlimited)')).toHaveValue('20000')
  await page.getByLabel('Search as you type').uncheck()
  await page.getByLabel('Match limit (blank for unlimited)').fill('2')
  await page.getByLabel('Match limit (blank for unlimited)').press('Enter')
  expect(await preferences.evaluate(element => {
    const bounds = element.getBoundingClientRect()
    return bounds.top >= 0 && bounds.bottom <= innerHeight && bounds.left >= 0 && bounds.right <= innerWidth
  })).toBe(true)
  await page.screenshot({ path: testInfo.outputPath('preferences-advanced.png'), animations: 'disabled' })
  // Escape must save a number that has not lost focus yet.
  await page.getByLabel('Typing delay (ms)').fill('450')
  await page.keyboard.press('Escape')
  await expect(preferences).toBeHidden()
  await expect(filterTrigger).toBeFocused()
  expect(await page.evaluate(() => JSON.parse(localStorage.getItem('pyruns_search_settings') || '{}').searchOnTypeDebouncePeriod)).toBe(450)
  const search = page.getByRole('textbox', { name: 'Search tasks', exact: true })
  await search.fill('first\nsecond')
  await page.clock.fastForward(1_000)
  expect(queries).toHaveLength(0)
  await search.press('Enter')
  await expect.poll(() => queries.at(-1)?.get('query')).toBe('first\nsecond')
  await expect(page.getByText('Match limit reached.', { exact: false })).toBeVisible()
  await page.getByRole('button', { name: 'Search without limit', exact: true }).click()
  await expect.poll(() => queries.at(-1)?.get('max_results')).toBe('0')
  await page.reload()
  await page.getByRole('link', { name: 'Monitor', exact: true }).click()
  await page.getByRole('button', { name: 'Preferences', exact: true }).click()
  await expect(page.getByLabel('Search as you type')).not.toBeChecked()
  await preferences.getByText('Advanced search', { exact: true }).click()
  await expect(page.getByLabel('Match limit (blank for unlimited)')).toHaveValue('')
  await expect(page.getByLabel('Typing delay (ms)')).toHaveValue('450')
  await expect(preferences.getByRole('button', { name: 'Dark', exact: true })).toHaveAttribute('aria-pressed', 'true')
  // On a short screen the body scrolls while the close and Done buttons remain reachable.
  const viewport = page.viewportSize()!
  await page.setViewportSize({ width: isMobile ? 667 : viewport.width, height: 375 })
  await expect(preferences.getByRole('button', { name: 'Close preferences', exact: true })).toBeInViewport({ ratio: 1 })
  await expect(preferences.getByRole('button', { name: 'Done', exact: true })).toBeInViewport({ ratio: 1 })
  await page.getByRole('button', { name: 'Reset search settings', exact: true }).click()
  await expect(page.getByLabel('Search as you type')).toBeChecked()
  await page.screenshot({ path: testInfo.outputPath('preferences-short-screen.png'), animations: 'disabled' })
  await preferences.getByRole('button', { name: 'Done', exact: true }).click()
  await expect(page.getByRole('button', { name: 'Preferences', exact: true })).toBeFocused()
  await page.setViewportSize(viewport)
  await page.clock.pauseAt(await page.evaluate(() => Date.now() + 100))
  const previous = queries.length
  const monitorSearch = page.getByRole('textbox', { name: 'Search monitor tasks', exact: true })
  await monitorSearch.fill('  ')
  await page.clock.fastForward(299)
  expect(queries).toHaveLength(previous)
  await page.clock.fastForward(1)
  await expect.poll(() => queries.at(-1)?.get('query')).toBe('  ')
  expect(queries.at(-1)?.get('max_results')).toBe('20000')
  expect(await page.evaluate(() => JSON.parse(localStorage.getItem('pyruns_search_history') || '[]'))).not.toContain('  ')
  await page.clock.fastForward(2_001)
  expect(await page.evaluate(() => JSON.parse(localStorage.getItem('pyruns_search_history') || '[]')[0])).toBe('  ')
})

test('task search shares keyboard history without taking over multiline editing or dialogs', async ({ page }) => {
  const queries: string[] = []
  await page.route('**/api/tasks?*', route => {
    const query = new URL(route.request().url()).searchParams.get('query')
    if (query) queries.push(query)
    return route.fulfill({ json: { items: [], total: 0, offset: 0, limit: 50, has_more: false } })
  })
  await page.goto('/manager?token=pyruns-e2e-access-token')
  await expect(page.getByRole('textbox', { name: 'Search tasks', exact: true })).toBeVisible()
  await page.clock.install()
  await page.keyboard.press('ControlOrMeta+,')
  const preferences = page.getByRole('dialog', { name: 'Preferences', exact: true })
  await expect(preferences).toBeVisible()
  await page.getByLabel('Search as you type').uncheck()
  await page.keyboard.press('ControlOrMeta+Shift+f')
  await expect(page.getByRole('textbox', { name: 'Search tasks', exact: true })).not.toBeFocused()
  await page.keyboard.press('ControlOrMeta+,')
  await expect(preferences).toHaveCount(1)
  await page.keyboard.press('Escape')
  const search = page.getByRole('textbox', { name: 'Search tasks', exact: true })
  await page.keyboard.press('ControlOrMeta+Shift+f')
  await expect(search).toBeFocused()
  for (const query of ['first\nsecond', 'needle']) {
    await search.fill(query)
    await search.press('Enter')
    await expect.poll(() => queries.at(-1)).toBe(query)
  }
  await search.fill('draft\nlast')
  await search.press('ArrowUp')
  await expect(search).toHaveValue('draft\nlast')
  await search.evaluate((input: HTMLTextAreaElement) => input.setSelectionRange(0, 0))
  await search.press('ArrowUp')
  await expect(search).toHaveValue('needle')
  await page.clock.pauseAt(await page.evaluate(() => Date.now() + 1000))
  await search.press('ArrowUp')
  await expect(search).toHaveValue('first\nsecond')
  await search.evaluate((input: HTMLTextAreaElement) => input.setSelectionRange(input.value.length, input.value.length))
  // Recalling history must not defer a caret reset that overwrites this move.
  await page.clock.runFor(20)
  await page.clock.resume()
  await search.press('ArrowDown')
  await expect(search).toHaveValue('needle')
  await search.press('ArrowDown')
  await expect(search).toHaveValue('draft\nlast')
  await search.dispatchEvent('compositionstart')
  await search.fill('ime draft')
  await search.press('Enter')
  expect(queries).toEqual(['first\nsecond', 'needle'])
  await search.dispatchEvent('compositionend')
  await search.press('Escape')
  await expect(search).toHaveValue('needle')

  await page.locator('[data-launcher-trigger="true"]').click()
  const launcher = page.getByRole('dialog', { name: 'Launch Workspace' })
  await expect(launcher).toBeVisible()
  await page.keyboard.press('ControlOrMeta+Shift+f')
  await expect(search).not.toBeFocused()
  await page.keyboard.press('ControlOrMeta+,')
  await expect(preferences).toHaveCount(0)
  await page.keyboard.press('Escape')
  await page.getByRole('link', { name: 'Monitor', exact: true }).click()
  const monitorSearch = page.getByRole('textbox', { name: 'Search monitor tasks', exact: true })
  await expect(monitorSearch).toBeVisible()
  await page.keyboard.press('ControlOrMeta+Shift+f')
  await expect(monitorSearch).toBeFocused()
  await monitorSearch.press('ArrowUp')
  await expect(monitorSearch).toHaveValue('needle')
  await monitorSearch.press('Enter')
  await monitorSearch.press('ArrowUp')
  await expect(monitorSearch).toHaveValue('first\nsecond')
  await page.keyboard.press('ControlOrMeta+,')
  await page.getByRole('button', { name: 'Clear search history', exact: true }).click()
  await page.keyboard.press('Escape')
  await expect(monitorSearch).toBeFocused()
  await monitorSearch.evaluate((input: HTMLTextAreaElement) => input.setSelectionRange(input.value.length, input.value.length))
  await monitorSearch.press('ArrowDown')
  await expect(monitorSearch).toHaveValue('first\nsecond')
  await page.clock.fastForward(3_000)
  expect(await page.evaluate(() => localStorage.getItem('pyruns_search_history'))).toBe('[]')
  // Manager retains its query across routes; returning must not re-record it.
  await page.getByRole('link', { name: 'Manager', exact: true }).click()
  await expect(search).toHaveValue('needle')
  await page.clock.fastForward(3_000)
  expect(await page.evaluate(() => localStorage.getItem('pyruns_search_history'))).toBe('[]')
  await page.reload()
  await page.getByRole('button', { name: 'Preferences', exact: true }).click()
  await expect(page.getByRole('button', { name: 'Clear search history', exact: true })).toBeDisabled()
})

test('Monitor and Manager group full log matches and load context only on demand', async ({ page, isMobile }, testInfo) => {
  if (isMobile) await page.setViewportSize({ width: 375, height: 667 })
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: async () => { throw new Error('permission denied') } },
    })
    // Exercise real modal focus and selection; intercept only the OS clipboard write.
    document.execCommand = command => {
      const input = document.activeElement
      if (command !== 'copy' || !(input instanceof HTMLTextAreaElement)) return false
      ;(window as Window & { copiedLog?: string }).copiedLog = input.value.slice(input.selectionStart, input.selectionEnd)
      return true
    }
  })
  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  let contextRequests = 0
  let searchRequests = 0
  const searchRefreshes: (string | null)[] = []
  const searchForces: (string | null)[] = []
  let missingLog = false
  let emptyIdentity = false
  const task = {
    name: 'search-demo', status: 'completed', task_kind: 'shell', dir: '/tmp/search-demo',
    config_file: '/tmp/search-demo/task.sh', config_text: 'echo training', created_at: '',
    run_index: 2, pinned: false, notes: '', preview_text: 'echo training',
    search_matches: [
      { field: 'log', location: 'run1.log:42', log_file: 'run1.log', line: 42, offset: 1024,
        log_identity: 'fixture-log', snippet: 'step 42: needle found in old history', match_start: 9, match_end: 15 },
      { field: 'log', location: 'run2.log:3', log_file: 'run2.log', line: 3, offset: 0,
        log_identity: 'fixture-log', snippet: 'needle in second run', match_start: 0, match_end: 6 },
    ], search_match_count: 2,
  }
  await page.route('**/api/tasks?*', route => {
    const params = new URL(route.request().url()).searchParams
    if (params.get('query')) {
      expect(params.get('include_logs')).toBe('true')
      searchRequests++
      searchRefreshes.push(params.get('refresh'))
      searchForces.push(params.get('force_refresh'))
    }
    return route.fulfill({ json: { items: [task], total: 1, offset: 0, limit: 50, has_more: false } })
  })
  await page.route('**/api/tasks/search-demo?*', route => route.fulfill({ json: task }))
  await page.route('**/api/tasks/search-demo/logs?*', route => {
    const params = new URL(route.request().url()).searchParams
    const context = params.get('chunk_size') === '32768'
    if (context) {
      contextRequests++
      expect(params.get('log_file_name')).toBe('run1.log')
      expect(params.get('offset')).toBe('1024')
      expect(params.get('log_identity')).toBe('fixture-log')
    }
    return route.fulfill({ json: {
      task_name: task.name, selected_log: context ? 'run1.log' : 'run2.log',
      available_logs: missingLog ? [] : ['run1.log', 'run2.log'], content: context ? 'before\nneedle found in old history\nafter\n'.repeat(30) : 'latest output\n',
      offset: 32768, log_identity: emptyIdentity ? '' : 'fixture-log', reset: false,
    } })
  })
  await page.goto('/monitor?token=pyruns-e2e-access-token')
  await page.clock.install()
  for (const view of ['Monitor', 'Manager']) {
    if (view === 'Manager') await page.getByRole('link', { name: 'Manager', exact: true }).click()
    await page.getByRole('textbox', { name: view === 'Monitor' ? 'Search monitor tasks' : 'Search tasks', exact: true }).fill('needle')
    const group = page.getByLabel('Matches in search-demo', { exact: true })
    const match = group.getByRole('button', { name: /View Log match in search-demo at run1.log:42/ })
    await expect(match.locator('mark')).toHaveText('needle')
    const searchesBeforeIdle = searchRequests
    await page.clock.fastForward(60_001)
    expect(searchRequests).toBe(searchesBeforeIdle)
    const searchesAfterIdle = searchRequests
    const refreshedSearch = page.waitForResponse(response => {
      const url = new URL(response.url())
      return url.pathname === '/api/tasks' && url.searchParams.get('query') === 'needle'
    })
    await page.getByRole('button', { name: 'Refresh search results', exact: true }).click()
    await refreshedSearch
    await expect.poll(() => searchForces.at(-1)).toBe('true')
    expect(searchRefreshes.at(-1)).not.toBe('false')
    await expect(page.getByRole('button', { name: 'Refresh search results', exact: true })).toBeVisible()
    expect(searchRequests).toBe(searchesAfterIdle + 1)
    const source = group.locator('summary').filter({ hasText: 'run1.log' })
    await source.click()
    await expect(match).toBeHidden()
    await source.click()
    expect(contextRequests).toBe(view === 'Monitor' ? 0 : 1)
    await page.screenshot({ path: testInfo.outputPath(`${view}-search.png`) })
    await match.click()
    const dialog = page.getByRole('dialog', { name: 'Log match in search-demo' })
    if (view === 'Monitor') {
      await expect(dialog).toBeHidden()
      await expect(page.getByLabel('Selected log match')).toContainText('run1.log:42')
      const terminal = page.getByRole('region', { name: 'Read-only logs for search-demo' })
      await expect(terminal).toContainText('needle found in old history')
      if (isMobile) {
        await expect(page.getByLabel('Task monitor sidebar')).toBeHidden()
        expect((await terminal.boundingBox())!.height).toBeGreaterThan(200)
      }
      await expect(page.getByRole('combobox', { name: 'Select task log file' })).toHaveValue('run1.log')
      await page.screenshot({ path: testInfo.outputPath(`${view}-context.png`) })
      await page.getByRole('button', { name: 'Back to latest log' }).click()
      await expect(page.getByLabel('Selected log match')).toBeHidden()
      await expect(terminal).toContainText('latest output')
      await page.keyboard.press('ControlOrMeta+Shift+f')
      await expect(page.getByLabel('Task monitor sidebar')).toBeVisible()
      await expect(page.getByRole('textbox', { name: 'Search monitor tasks', exact: true })).toBeFocused()
    } else {
      await expect(dialog.getByLabel('Log context', { exact: true })).toContainText('needle found in old history')
      await expect(dialog.getByRole('button', { name: 'Copy log context' })).toBeEnabled()
      await dialog.getByRole('button', { name: 'Copy log context' }).click()
      await expect(dialog.getByRole('button', { name: 'Copied', exact: true })).toBeFocused()
      expect(await page.evaluate(() => (window as Window & { copiedLog?: string }).copiedLog))
        .toBe('before\nneedle found in old history\nafter\n'.repeat(30))
      await page.screenshot({ path: testInfo.outputPath(`${view}-context.png`) })
      await page.keyboard.press('Escape')
      await expect(dialog).toBeHidden()
      await expect(match).toBeFocused()
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
  }
  expect(contextRequests).toBe(2)
  await page.getByRole('button', { name: 'Dark Mode', exact: true }).click()
  if (isMobile) await page.setViewportSize({ width: 667, height: 375 })
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await page.evaluate(() => { document.documentElement.style.fontSize = '20px' })
  await page.screenshot({ path: testInfo.outputPath('Manager-search-dark.png') })
  missingLog = true
  await page.getByRole('button', { name: /View Log match in search-demo at run1.log:42/ }).click()
  const dialog = page.getByRole('dialog', { name: 'Log match in search-demo' })
  await expect(dialog.getByRole('alert')).toContainText('This log changed')
  await expect(dialog.getByRole('button', { name: 'Copy log context' })).toBeDisabled()
  missingLog = false
  emptyIdentity = true
  await dialog.getByRole('button', { name: 'Retry', exact: true }).click()
  const content = dialog.getByLabel('Log context', { exact: true })
  await expect(content).toContainText('needle found in old history')
  expect(await content.evaluate(element => element.scrollHeight > element.clientHeight)).toBe(true)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
  await page.screenshot({ path: testInfo.outputPath('Manager-context-dark.png') })
  await dialog.getByRole('button', { name: 'Close log preview' }).click()
  await expect(dialog).toBeHidden()
  expect(errors).toEqual([])
})

test('Monitor search holds a running log at the match and resumes live output', async ({ page, isMobile }) => {
  if (isMobile) await page.setViewportSize({ width: 375, height: 667 })
  let logReads = 0
  let connections = 0
  let sendLog!: (value: string) => void
  let sendTaskEvent!: (value: string) => void
  const taskReads: string[] = []
  const task = {
    name: 'running-search', status: 'running', run_index: 1, task_kind: 'shell',
    search_matches: [{ field: 'log', log_file: 'run1.log', location: 'run1.log:42', line: 42,
      offset: 1024, log_identity: 'same-log', snippet: 'needle history', match_start: 0, match_end: 6 }],
  }
  await page.route('**/api/workspace', async route => {
    const response = await route.fetch()
    const workspace = await response.json()
    await route.fulfill({ json: { ...workspace, settings: { ...workspace.settings, monitor_scrollback: 1 } } })
  })
  await page.route('**/api/tasks?*', route => route.fulfill({ json: { items: [task], total: 1, has_more: false } }))
  await page.route('**/api/tasks/running-search?*', route => {
    taskReads.push(new URL(route.request().url()).searchParams.get('summary') || '')
    return route.fulfill({ json: task })
  })
  await page.routeWebSocket('**/api/tasks/events?*', socket => {
    sendTaskEvent = value => socket.send(value)
    socket.send(JSON.stringify({ type: 'ready' }))
  })
  await page.route('**/api/tasks/running-search/logs?*', route => {
    logReads++
    const context = new URL(route.request().url()).searchParams.get('chunk_size') === '32768'
    return route.fulfill({ json: { selected_log: 'run1.log', available_logs: ['run1.log'],
      content: context ? 'needle history\n' + 'after match\n'.repeat(500) : 'latest output\n',
      log_identity: 'same-log', offset: context ? 7040 : 10000 } })
  })
  await page.routeWebSocket('**/api/tasks/running-search/logs/stream?*', socket => {
    connections++
    sendLog = value => socket.send(value)
  })
  await page.goto('/monitor?token=pyruns-e2e-access-token')
  const terminal = page.getByRole('region', { name: 'Read-only logs for running-search' })
  await expect.poll(() => connections).toBeGreaterThan(0)
  sendLog(JSON.stringify({ type: 'chunk', task_name: task.name, log_file_name: 'run1.log', content: 'live connected\n', offset: 10015 }))
  await expect(terminal).toContainText('live connected')
  await page.getByRole('textbox', { name: 'Search monitor tasks', exact: true }).fill('needle')
  await page.getByRole('button', { name: /View Log match in running-search at run1.log:42/ }).click()
  await expect(terminal).toContainText('needle history')
  const previousTaskReads = taskReads.length
  sendTaskEvent(JSON.stringify({ type: 'changed' }))
  await expect.poll(() => taskReads.length).toBeGreaterThan(previousTaskReads)
  expect(taskReads.at(-1)).toBe('true')
  const readsAtMatch = logReads
  const connectionsAtMatch = connections
  await page.clock.install()
  await page.clock.fastForward(15_001)
  expect(logReads).toBe(readsAtMatch)
  expect(connections).toBe(connectionsAtMatch)
  await expect(terminal).toContainText('needle history')
  await page.getByRole('button', { name: 'Back to latest log' }).click()
  await expect.poll(() => connections).toBeGreaterThan(connectionsAtMatch)
  sendLog(JSON.stringify({ type: 'chunk', task_name: task.name, log_file_name: 'run1.log', content: 'resumed output\n', offset: 10030 }))
  await expect(terminal).toContainText('resumed output')
  await expect(page.getByLabel('Selected log match')).toBeHidden()
  if (isMobile) {
    await page.getByRole('button', { name: 'Search results', exact: true }).click()
    await expect(page.getByRole('textbox', { name: 'Search monitor tasks', exact: true })).toHaveValue('needle')
  }
})

test('task detail conflicts and session recovery preserve local drafts', async ({ page }) => {
  let latestNotes = ''
  let latestEnv: Record<string, string> = {}
  let rejectEnvWith401 = false
  const task = {
    name: 'alpha',
    status: 'pending',
    task_kind: 'shell',
    dir: '/tmp/alpha',
    config_file: '/tmp/alpha/task.sh',
    config_text: 'echo alpha',
    preview_text: 'echo alpha',
    created_at: '2026-08-09T00:00:00Z',
    run_index: 1,
    pinned: false,
  }
  let recordStart: number | undefined
  const taskPayload = () => ({ ...task, notes: latestNotes, record_notes_start: recordStart, env: latestEnv })
  await page.route('**/api/tasks?*', route => route.fulfill({
    json: {
      items: [taskPayload()],
      total: 1,
      offset: 0,
      limit: 50,
      has_more: false,
      status_counts: {
        pending: 1,
        queued: 0,
        running: 0,
        completed: 0,
        failed: 0,
        cancelled: 0,
      },
    },
  }))
  await page.route('**/api/tasks/alpha?*', route => route.fulfill({ json: taskPayload() }))
  const writes: { notes: string; expected_notes: string; save_id: string }[] = []
  let finishMergedSave!: () => void
  const mergedSave = new Promise<void>(resolve => { finishMergedSave = resolve })
  const runNote = '\n\n[Run #1]\nValidation finished.'
  await page.route('**/api/tasks/alpha/notes?*', async route => {
    const payload = route.request().postDataJSON() as typeof writes[number]
    writes.push(payload)
    if (writes.length === 1) {
      latestNotes = 'newer remote notes'
      return route.fulfill({
        status: 409,
        contentType: 'application/json',
        body: JSON.stringify({ detail: 'Task notes changed since they were loaded.' }),
      })
    }
    if (writes.length >= 3) {
      if (writes.length === 3) await mergedSave
      latestNotes = payload.notes + runNote
      recordStart = payload.notes.length
      if (writes.length === 5) return route.abort('failed')
      return route.fulfill({ json: { ok: true, task: taskPayload() } })
    }
    latestNotes = payload.notes
    const savedTask = taskPayload()
    latestNotes = 'newer remote notes'
    return route.fulfill({ json: { ok: true, task: savedTask } })
  })
  const envWrites: { env: Record<string, string>; expected_env: Record<string, string> }[] = []
  await page.route('**/api/tasks/alpha/env?*', async route => {
    if (rejectEnvWith401) {
      return route.fulfill({
        status: 401,
        contentType: 'application/json',
        body: JSON.stringify({ detail: 'UI authentication required' }),
      })
    }
    const payload = route.request().postDataJSON() as {
      env: Record<string, string>
      expected_env: Record<string, string>
    }
    envWrites.push(payload)
    if (envWrites.length === 1) {
      latestEnv = { REMOTE: 'newer' }
      return route.fulfill({
        status: 409,
        contentType: 'application/json',
        body: JSON.stringify({ detail: 'Task environment changed since it was loaded.' }),
      })
    }
    latestEnv = payload.env
    const savedTask = taskPayload()
    latestEnv = { REMOTE: 'newer' }
    return route.fulfill({ json: { ok: true, task: savedTask } })
  })

  await page.goto('/manager?token=pyruns-e2e-access-token')
  await page.getByRole('button', { name: 'Open details for alpha' }).click()
  await page.getByRole('tab', { name: 'Notes' }).click()
  const notes = page.getByRole('textbox', { name: 'Task notes' })
  await notes.fill('local draft')
  await page.getByRole('button', { name: 'Save Notes' }).click()

  const conflictAlert = page.getByText('Another editor saved changes. Choose a version or edit your draft to merge.')
  await expect(conflictAlert).toBeVisible()
  await expect(page.getByRole('radio', { name: 'Combine separate edits' })).toHaveCount(0)
  await expect(notes).toHaveValue('local draft')
  await expect(page.getByText('newer remote notes', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Choose a version' })).toBeDisabled()
  await page.getByRole('radio', { name: 'Saved version' }).check()
  await expect(notes).toHaveValue('local draft')
  await notes.fill('newer remote notes + local observation')
  await expect(page.getByRole('radio', { name: 'My draft' })).toBeChecked()
  expect(writes).toMatchObject([{ notes: 'local draft', expected_notes: '', save_id: expect.any(String) }])

  await page.getByRole('button', { name: 'Replace saved notes with draft' }).click()
  await expect(page.getByRole('button', { name: 'Save Notes' })).toBeVisible()
  await expect(conflictAlert).toBeHidden()
  await expect(notes).toHaveValue('newer remote notes')
  expect(writes).toMatchObject([
    { notes: 'local draft', expected_notes: '' },
    { notes: 'newer remote notes + local observation', expected_notes: 'newer remote notes' },
  ])

  await notes.fill('first edit')
  await page.getByRole('button', { name: 'Save Notes' }).click()
  await expect.poll(() => writes.length).toBe(3)
  await notes.fill('continued typing')
  finishMergedSave()
  await page.getByRole('button', { name: 'Save Notes' }).click()
  await expect(notes).toHaveValue('continued typing')
  await expect(page.getByRole('region', { name: 'Script records' })).toContainText('Validation finished.')
  expect(writes[3]).toMatchObject({ notes: 'continued typing', expected_notes: 'first edit' })
  expect(new Set(writes.map(write => write.save_id)).size).toBe(4)

  await notes.fill('retry this edit')
  await page.getByRole('button', { name: 'Save Notes' }).click()
  await expect(page.getByRole('alert').filter({ hasText: 'Could not save notes' })).toBeVisible()
  await page.getByRole('button', { name: 'Save Notes' }).click()
  await expect(notes).toHaveValue('retry this edit')
  expect(writes[4].expected_notes).toBe('continued typing')
  expect(writes[5]).toEqual(writes[4])

  await page.getByRole('tab', { name: 'Environment' }).click()
  await page.getByRole('button', { name: 'Add environment variable' }).click()
  const envKey = page.getByRole('textbox', { name: 'Environment variable key' })
  const envValue = page.getByRole('textbox', { name: 'Environment variable value' })
  await envKey.fill('LOCAL')
  await envValue.fill('draft')
  await page.getByRole('button', { name: 'Save', exact: true }).click()

  const envConflict = page.getByText('Another editor saved newer environment variables. Your draft is unchanged.')
  await expect(envConflict).toBeVisible()
  await expect(envKey).toHaveValue('LOCAL')
  await expect(envValue).toHaveValue('draft')
  expect(envWrites).toEqual([{ env: { LOCAL: 'draft' }, expected_env: {} }])

  await page.getByRole('button', { name: 'Replace Env' }).click()
  await expect(envConflict).toBeHidden()
  await expect(envKey).toHaveValue('REMOTE')
  await expect(envValue).toHaveValue('newer')
  expect(envWrites).toEqual([
    { env: { LOCAL: 'draft' }, expected_env: {} },
    { env: { LOCAL: 'draft' }, expected_env: { REMOTE: 'newer' } },
  ])

  await envKey.fill('LOCAL')
  await envValue.fill('draft after expiry')
  rejectEnvWith401 = true
  await page.getByRole('button', { name: 'Save', exact: true }).click()
  const recovery = page.getByRole('alertdialog', { name: 'Session expired' })
  await expect(recovery).toBeVisible()
  await recovery.getByRole('button', { name: 'Retry connection' }).click()

  await expect(recovery).toBeHidden()
  await expect(page.getByRole('dialog', { name: 'Task details for alpha' })).toBeVisible()
  await expect(envKey).toHaveValue('LOCAL')
  await expect(envValue).toHaveValue('draft after expiry')
  expect(await page.getByRole('dialog', { name: 'Task details for alpha' })
    .evaluate(panel => panel.contains(document.activeElement))).toBe(true)
})

test('task detail only offers conflict choices after loading the newer value', async ({ page }) => {
  let latestNotes = ''
  let latestEnv: Record<string, string> = {}
  let failNextDetailRead = false
  let notesWrites = 0
  let envWrites = 0
  const task = {
    name: 'alpha',
    status: 'pending',
    task_kind: 'shell',
    dir: '/tmp/alpha',
    config_file: '/tmp/alpha/task.sh',
    config_text: 'echo alpha',
    preview_text: 'echo alpha',
    created_at: '2026-08-09T00:00:00Z',
    run_index: 1,
    pinned: false,
  }
  const taskPayload = () => ({ ...task, notes: latestNotes, env: latestEnv })

  await page.route('**/api/tasks?*', route => route.fulfill({
    json: {
      items: [taskPayload()],
      total: 1,
      offset: 0,
      limit: 50,
      has_more: false,
      status_counts: {
        pending: 1,
        queued: 0,
        running: 0,
        completed: 0,
        failed: 0,
        cancelled: 0,
      },
    },
  }))
  await page.route('**/api/tasks/alpha?*', route => {
    if (failNextDetailRead) {
      failNextDetailRead = false
      return route.fulfill({
        status: 503,
        contentType: 'application/json',
        body: JSON.stringify({ detail: 'Task detail temporarily unavailable.' }),
      })
    }
    return route.fulfill({ json: taskPayload() })
  })
  await page.route('**/api/tasks/alpha/notes?*', route => {
    notesWrites += 1
    latestNotes = 'newer remote notes'
    failNextDetailRead = notesWrites === 1
    return route.fulfill({
      status: 409,
      contentType: 'application/json',
      body: JSON.stringify({ detail: 'Task notes changed since they were loaded.' }),
    })
  })
  await page.route('**/api/tasks/alpha/env?*', route => {
    envWrites += 1
    latestEnv = { REMOTE: 'newer' }
    failNextDetailRead = envWrites === 1
    return route.fulfill({
      status: 409,
      contentType: 'application/json',
      body: JSON.stringify({ detail: 'Task environment changed since it was loaded.' }),
    })
  })

  await page.goto('/manager?token=pyruns-e2e-access-token')
  await page.getByRole('button', { name: 'Open details for alpha' }).click()
  await page.getByRole('tab', { name: 'Notes' }).click()
  const notes = page.getByRole('textbox', { name: 'Task notes' })
  await notes.fill('local draft')
  await page.getByRole('button', { name: 'Save Notes' }).click()

  await expect(page.getByText(
    'Newer notes exist, but their latest version could not be loaded. Your draft is safe. Retry Save Notes before replacing anything.',
  )).toBeVisible()
  await expect(notes).toHaveValue('local draft')
  await expect(page.getByRole('radio', { name: 'Saved version' })).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Save Notes' })).toBeVisible()
  await expect(page.getByText('Could not load newer notes', { exact: true })).toHaveCount(0)

  await page.getByRole('button', { name: 'Save Notes' }).click()
  await expect(page.getByRole('button', { name: 'Choose a version' })).toBeDisabled()
  await page.getByRole('radio', { name: 'My draft' }).check()
  await expect(page.getByRole('button', { name: 'Replace saved notes with draft' })).toBeEnabled()
  await page.getByRole('radio', { name: 'Saved version' }).check()
  latestNotes = 'another update after the comparison opened'
  failNextDetailRead = true
  const useSaved = page.getByRole('button', { name: 'Discard draft and use saved version' })
  await useSaved.click()
  await expect(page.getByRole('alert')).toContainText('Could not load saved notes')
  await expect(notes).toHaveValue('local draft')
  await useSaved.click()
  await expect(notes).toHaveValue(latestNotes)
  await expect(page.getByRole('button', { name: 'Save Notes' })).toBeDisabled()
  expect(notesWrites).toBe(2)

  await page.getByRole('tab', { name: 'Environment' }).click()
  await page.getByRole('button', { name: 'Add environment variable' }).click()
  const envKey = page.getByRole('textbox', { name: 'Environment variable key' })
  const envValue = page.getByRole('textbox', { name: 'Environment variable value' })
  await envKey.fill('LOCAL')
  await envValue.fill('draft')
  await page.getByRole('button', { name: 'Save', exact: true }).click()

  await expect(page.getByText(
    'Newer environment variables exist, but their latest version could not be loaded. Your draft is safe. Retry Save before replacing anything.',
  )).toBeVisible()
  await expect(envKey).toHaveValue('LOCAL')
  await expect(envValue).toHaveValue('draft')
  await expect(page.getByRole('button', { name: 'Replace Env' })).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Save', exact: true })).toBeVisible()
  await expect(page.getByText('Could not load newer environment', { exact: true })).toHaveCount(0)

  await page.getByRole('button', { name: 'Save', exact: true }).click()
  await expect(page.getByText('Another editor saved newer environment variables. Your draft is unchanged.')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Replace Env' })).toBeVisible()
})

test('mobile navigation and runtime controls stay touch friendly without overflow', async ({ page, isMobile }) => {
  test.skip(!isMobile, 'Mobile viewport contract')
  await page.setViewportSize({ width: 375, height: 667 })
  await page.goto('/manager?token=pyruns-e2e-access-token')

  const sidebarTargets = [
    page.getByRole('link', { name: 'Home' }),
    page.getByRole('link', { name: 'Generator' }),
    page.getByRole('link', { name: 'Manager' }),
    page.getByRole('link', { name: 'Monitor' }),
    page.locator('[data-launcher-trigger="true"]'),
    page.getByRole('button', { name: 'Runtime' }),
    page.getByRole('button', { name: 'Preferences', exact: true }),
    page.getByRole('button', { name: /Mode$/ }),
  ]
  for (const target of sidebarTargets) {
    const box = await target.boundingBox()
    expect(box?.width).toBeGreaterThanOrEqual(44)
    expect(box?.height).toBeGreaterThanOrEqual(44)
  }
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)

  await page.locator('[data-launcher-trigger="true"]').click()
  const launcher = page.getByRole('dialog', { name: 'Launch Workspace' })
  await launcher.getByRole('button', { name: 'Python', exact: true }).click()
  const launcherTargets = [
    launcher.getByRole('button', { name: 'Python', exact: true }),
    launcher.getByRole('button', { name: 'Shell', exact: true }),
    launcher.getByRole('textbox', { name: 'Python script path' }),
    launcher.getByRole('button', { name: /Browse/ }),
    launcher.getByRole('button', { name: 'Select Script Path' }),
    launcher.getByRole('button', { name: 'Cancel' }),
  ]
  for (const target of launcherTargets) {
    const box = await target.boundingBox()
    expect(box?.width).toBeGreaterThanOrEqual(44)
    expect(box?.height).toBeGreaterThanOrEqual(44)
  }
  const launcherInputFontSize = await launcher
    .getByRole('textbox', { name: 'Python script path' })
    .evaluate(element => Number.parseFloat(window.getComputedStyle(element).fontSize))
  expect(launcherInputFontSize).toBeGreaterThanOrEqual(16)
  await launcher.getByRole('button', { name: 'Cancel' }).click()

  await page.getByRole('button', { name: 'Runtime' }).click()
  const runtimeTargets = [
    page.getByRole('tab', { name: 'Python' }),
    page.getByRole('tab', { name: 'Env' }),
    page.getByRole('button', { name: 'Reload runtime' }),
    page.getByRole('button', { name: 'Close runtime panel' }),
    page.getByRole('button', { name: 'Follow' }),
    page.getByRole('button', { name: 'Conda', exact: true }),
    page.getByRole('button', { name: 'Path', exact: true }),
  ]
  for (const target of runtimeTargets) {
    const box = await target.boundingBox()
    expect(box?.width).toBeGreaterThanOrEqual(44)
    expect(box?.height).toBeGreaterThanOrEqual(44)
  }
  await page.getByRole('button', { name: 'Close runtime panel' }).click()
  await page.getByRole('button', { name: 'GPU Queue', exact: true }).click()
  const gpuScheduler = page.getByRole('switch', { name: 'Enable GPU Queue' })
  const gpuSchedulerBox = await gpuScheduler.boundingBox()
  expect(gpuSchedulerBox?.width).toBeGreaterThanOrEqual(44)
  expect(gpuSchedulerBox?.height).toBeGreaterThanOrEqual(44)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)

  await page.getByRole('button', { name: 'Close GPU Queue' }).click()
  await page.getByRole('link', { name: 'Generator' }).click()
  const taskPrefix = page.getByRole('textbox', { name: 'Task Prefix' })
  const editorViewButtons = await page.locator('[aria-label="Editor view"] button').all()
  const generatorTargets = [
    page.locator('button[aria-haspopup="listbox"]').first(),
    ...editorViewButtons,
    taskPrefix,
    page.locator('label').filter({ hasText: 'Append timestamp' }),
    page.getByRole('button', { name: /^(Create Shell Task|Generate Tasks|Preview Batch Tasks)$/ }),
  ]
  for (const target of generatorTargets) {
    const box = await target.boundingBox()
    expect(box?.width).toBeGreaterThanOrEqual(44)
    expect(box?.height).toBeGreaterThanOrEqual(44)
  }
  const taskPrefixFontSize = await taskPrefix.evaluate(
    element => Number.parseFloat(window.getComputedStyle(element).fontSize),
  )
  expect(taskPrefixFontSize).toBeGreaterThanOrEqual(16)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)

  await page.getByRole('link', { name: 'Monitor' }).click()
  const monitorSearch = page.getByRole('textbox', { name: 'Search monitor tasks' })
  const monitorSearchBox = await monitorSearch.boundingBox()
  expect(monitorSearchBox?.height).toBeGreaterThanOrEqual(44)
  const monitorSearchFontSize = await monitorSearch.evaluate(
    element => Number.parseFloat(window.getComputedStyle(element).fontSize),
  )
  expect(monitorSearchFontSize).toBeGreaterThanOrEqual(16)
  const exportBox = await page.getByRole('button', { name: 'Export' }).boundingBox()
  expect(exportBox?.height).toBeGreaterThanOrEqual(44)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)

  await page.setViewportSize({ width: 667, height: 375 })
  await page.getByRole('link', { name: 'Manager' }).click()
  const landscapeSearch = page.getByRole('textbox', { name: 'Search tasks' })
  const landscapeSearchBox = await landscapeSearch.boundingBox()
  expect(landscapeSearchBox?.height).toBeGreaterThanOrEqual(44)
  expect(await landscapeSearch.evaluate(
    element => Number.parseFloat(window.getComputedStyle(element).fontSize),
  )).toBeGreaterThanOrEqual(16)
  await page.getByRole('button', { name: 'Runtime' }).click()
  for (const target of [
    page.getByRole('tab', { name: 'Python' }),
    page.getByRole('tab', { name: 'Env' }),
    page.getByRole('button', { name: 'Reload runtime' }),
    page.getByRole('button', { name: 'Close runtime panel' }),
  ]) {
    const box = await target.boundingBox()
    expect(box?.width).toBeGreaterThanOrEqual(44)
    expect(box?.height).toBeGreaterThanOrEqual(44)
  }
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
})

test('a stalled workspace connection times out and can be retried', async ({ page }) => {
  await page.clock.install()
  let stalled = true
  let requests = 0
  await page.route('**/api/workspace', route => {
    requests++
    if (!stalled) return route.continue()
  })
  await page.goto('/?token=pyruns-e2e-access-token')
  await expect.poll(() => requests).toBe(1)
  await expect(page.getByText('Connecting to the Pyruns server...', { exact: true })).toBeVisible()
  await page.clock.fastForward(30_001)
  await expect(page.getByRole('heading', { name: 'Unable to connect', exact: true })).toBeVisible()
  await expect(page.getByText('The connection timed out. Please try again.', { exact: true })).toBeVisible()
  stalled = false
  await page.getByRole('button', { name: 'Retry connection', exact: true }).click()
  await expect(page.getByRole('heading', { name: 'Dashboard', exact: true })).toBeVisible()
  expect(requests).toBe(2)
})

test('authentication failures show a recoverable session screen', async ({ page }) => {
  let rejectWorkspace = true
  await page.route('**/api/workspace', route => {
    if (rejectWorkspace) {
      return route.fulfill({
        status: 401,
        contentType: 'application/json',
        body: JSON.stringify({ detail: 'UI authentication required' }),
      })
    }
    return route.continue()
  })

  await page.goto('/?token=pyruns-e2e-access-token')
  await expect(page.getByRole('heading', { name: 'Session expired' })).toBeVisible()
  await expect(page).toHaveTitle('Session expired · Pyruns')
  await expect(page.getByText('This browser no longer has access')).toBeVisible()

  rejectWorkspace = false
  await page.getByRole('button', { name: 'Retry connection' }).click()
  await expect(page.getByRole('heading', { name: 'Dashboard' })).toBeVisible()

  await page.route('**/api/runtime?refresh_providers=false', route => route.fulfill({
    status: 401,
    contentType: 'application/json',
    body: JSON.stringify({ detail: 'UI authentication required' }),
  }))
  await page.getByRole('button', { name: 'Runtime' }).click()
  await expect(page.getByRole('heading', { name: 'Session expired' })).toBeVisible()
})

test('a stale session cookie is recovered after the UI process restarts', async ({ page }) => {
  let workspaceRequests = 0
  let recoveryRequests = 0
  await page.route('**/api/workspace', route => {
    workspaceRequests += 1
    if (workspaceRequests === 1) {
      return route.fulfill({
        status: 401,
        contentType: 'application/json',
        body: JSON.stringify({ detail: 'UI authentication required' }),
      })
    }
    return route.continue()
  })
  await page.route('**/session/recover', route => {
    recoveryRequests += 1
    expect(route.request().method()).toBe('POST')
    return route.continue()
  })

  await page.goto('/?token=pyruns-e2e-access-token')
  await expect(page.getByRole('heading', { name: 'Dashboard' })).toBeVisible()
  expect(recoveryRequests).toBe(1)
})

async function mockReadyShellWorkspace(page: Page) {
  await page.route('**/api/workspace', async route => {
    const response = await route.fetch()
    await route.fulfill({
      response,
      json: { ...await response.json(), workspace_kind: 'shell', workspace_ready: true, script_name: 'Shell' },
    })
  })
}

test('template picker keeps the current option active when reopened', async ({ page }) => {
  await mockReadyShellWorkspace(page)
  await page.addInitScript(() => {
    const testWindow = window as typeof window & { __templateScrollTargets?: string[] }
    testWindow.__templateScrollTargets = []
    Element.prototype.scrollIntoView = function scrollIntoView() {
      testWindow.__templateScrollTargets?.push((this as HTMLElement).id)
    }
  })
  const templates = [
    { value: 'task-a', label: 'Task A' },
    { value: 'task-b', label: 'Task B' },
  ]
  await page.route('**/api/templates', route => route.fulfill({ json: { items: templates } }))
  await page.route('**/api/templates/content?*', route => {
    const value = new URL(route.request().url()).searchParams.get('value') || ''
    const label = templates.find(option => option.value === value)?.label || value
    return route.fulfill({
      json: {
        value,
        label,
        path: `/tmp/${value}.sh`,
        content: `echo ${value}`,
        read_only: false,
        mode_hint: 'shell',
        parsed_config: null,
      },
    })
  })

  await page.goto('/generator?token=pyruns-e2e-access-token')
  await expect(page.getByRole('textbox', { name: 'Task Prefix' })).toBeVisible()
  await page.getByRole('button', { name: /^(Load task|Select template|Task A)$/ }).click()
  await page.getByRole('option', { name: 'Task B' }).click()
  await expect(page.getByRole('button', { name: 'Task B' })).toBeVisible()

  await page.getByRole('button', { name: 'Task B' }).click()
  const templateSearch = page.getByRole('combobox', { name: /^Search (tasks|templates)$/ })
  const options = page.getByRole('listbox').getByRole('option')
  await expect(options).toHaveCount(3)
  expect(await options.evaluateAll(elements => elements.every(element => element.tabIndex === -1))).toBe(true)

  await templateSearch.press('Home')
  await expect(templateSearch).toHaveAttribute('aria-activedescendant', /option-0$/)
  await expect.poll(() => page.evaluate(() => (
    window as typeof window & { __templateScrollTargets?: string[] }
  ).__templateScrollTargets?.at(-1))).toMatch(/option-0$/)

  await templateSearch.press('End')
  await expect(templateSearch).toHaveAttribute('aria-activedescendant', /option-2$/)
  await expect.poll(() => page.evaluate(() => (
    window as typeof window & { __templateScrollTargets?: string[] }
  ).__templateScrollTargets?.at(-1))).toMatch(/option-2$/)

  await templateSearch.press('Enter')
  await expect(page.getByRole('button', { name: 'Task B' })).toBeVisible()

  await page.getByRole('button', { name: 'Task B' }).click()
  await page.getByRole('combobox', { name: /^Search (tasks|templates)$/ }).press('Tab')
  await expect(page.getByRole('listbox')).toBeHidden()
})

test('template list load failure has a retry that clears the error', async ({ page }) => {
  await mockReadyShellWorkspace(page)
  let attempts = 0
  const templates = [{ value: 'task-a', label: 'Task A' }]
  await page.route('**/api/templates', route => {
    attempts += 1
    if (attempts === 1) {
      return route.fulfill({
        status: 503,
        contentType: 'application/json',
        body: JSON.stringify({ detail: 'Template service temporarily unavailable.' }),
      })
    }
    return route.fulfill({ json: { items: templates } })
  })
  await page.route('**/api/templates/content?*', route => route.fulfill({
    json: {
      value: 'task-a',
      label: 'Task A',
      path: '/tmp/task-a.yaml',
      content: 'name: task-a',
      read_only: false,
      mode_hint: 'form',
      parsed_config: { name: 'task-a' },
    },
  }))

  await page.goto('/generator?token=pyruns-e2e-access-token')
  await expect(page.getByRole('textbox', { name: 'Task Prefix' })).toBeVisible()
  expect(attempts).toBe(0)
  await page.getByRole('button', { name: 'Load task' }).click()
  const templateError = page.getByRole('alert').filter({ hasText: 'Templates could not be loaded.' })
  await expect(templateError).toBeVisible()
  await templateError.getByRole('button', { name: 'Retry' }).click()

  await expect(templateError).toBeHidden()
  await expect(page.getByRole('option', { name: 'Task A' })).toBeVisible()
  expect(attempts).toBe(2)
})

test('large template pickers keep keyboard selection and search across the full list', async ({ page }) => {
  await mockReadyShellWorkspace(page)
  const items = Array.from({ length: 1200 }, (_, index) => ({ value: `task-${index}`, label: `Task ${index}` }))
  let listReads = 0
  await page.route('**/api/templates', route => {
    listReads += 1
    return route.fulfill({ json: { items } })
  })
  await page.route('**/api/templates/content?*', route => {
    const value = new URL(route.request().url()).searchParams.get('value') || ''
    return route.fulfill({ json: { value, label: items.find(item => item.value === value)?.label,
      path: `/tmp/${value}.sh`, content: 'echo ready', mode_hint: 'shell', read_only: false, parsed_config: null } })
  })

  await page.goto('/generator?token=pyruns-e2e-access-token')
  await page.getByRole('button', { name: 'Load task' }).click()
  const box = page.getByRole('listbox')
  const search = page.getByRole('combobox', { name: 'Search tasks' })
  await expect(box.getByRole('option', { name: 'Task 0', exact: true })).toBeVisible()
  await expect(box.getByRole('option')).toHaveCount(24)
  await search.press('End')
  const last = box.getByRole('option', { name: 'Task 1199', exact: true })
  await expect(last).toBeInViewport()
  await expect(last).toHaveAttribute('aria-setsize', '1201')
  await expect(search).toHaveAttribute('aria-activedescendant', /option-1200$/)
  await search.press('Enter')

  await page.getByRole('button', { name: 'Task 1199', exact: true }).click()
  await search.fill('Task 675')
  await expect(box.getByRole('option')).toHaveCount(1)
  await box.getByRole('option', { name: 'Task 675', exact: true }).click()
  await expect(page.getByRole('button', { name: 'Task 675', exact: true })).toBeVisible()
  expect(listReads).toBe(1)
})

test('Generator reads the workspace default without loading the template catalog', async ({ page }) => {
  const defaultValue = '/work/config_default.yaml'
  let catalogReads = 0
  await page.route('**/api/workspace', route => route.fulfill({ json: {
    run_root: '/work', tasks_dir: '/work/tasks', workspace_kind: 'script', workspace_ready: true,
    script_path: '/work/train.py', script_name: 'train', settings: {}, templates: [],
    default_template: { value: defaultValue, label: 'config_default.yaml' },
  } }))
  await page.route('**/api/templates', route => {
    catalogReads += 1
    return route.fulfill({ json: { items: [{ value: defaultValue, label: 'config_default.yaml' }] } })
  })
  await page.route('**/api/templates/content?*', route => {
    expect(new URL(route.request().url()).searchParams.get('value')).toBe(defaultValue)
    return route.fulfill({ json: { value: defaultValue, label: 'config_default.yaml', path: defaultValue,
      content: 'lr: 0.01\n', mode_hint: 'yaml', read_only: true, parsed_config: { lr: 0.01 } } })
  })
  await page.goto('/generator?token=pyruns-e2e-access-token')
  await expect(page.getByRole('textbox', { name: 'lr parameter value', exact: true })).toHaveValue('0.01')
  expect(catalogReads).toBe(0)
  await page.getByRole('button', { name: 'config_default.yaml', exact: true }).click()
  await expect.poll(() => catalogReads).toBe(1)
})

test('generator keeps shell scripts scrollable and preserves drafts across navigation', async ({ page, isMobile }) => {
  const viewport = { width: isMobile ? 375 : 1024, height: isMobile ? 568 : 480 }
  await page.setViewportSize(viewport)
  let activeWorkspace: Record<string, unknown> = {
    run_root: 'C:/pyruns-e2e/shell-workspace',
    working_root: 'C:/pyruns-e2e',
    tasks_dir: 'C:/pyruns-e2e/shell-workspace/tasks',
    workspace_kind: 'shell',
    workspace_ready: true,
    script_path: '',
    script_name: 'Shell',
    native_file_picker: false,
    settings: {},
    templates: [],
    shell_runtime: {
      mode: 'follow',
      source: 'test',
      terminal_kind: 'powershell',
      display_name: 'PowerShell',
      executable: 'powershell.exe',
    },
  }
  await page.route('**/api/workspace', route => route.fulfill({ json: activeWorkspace }))
  await page.route('**/api/templates', route => route.fulfill({
    json: { items: [{ value: 'default.yaml', label: 'Default' }] },
  }))
  await page.route('**/api/templates/content?*', route => route.fulfill({
    json: {
      value: 'default.yaml',
      label: 'Default',
      path: 'C:/pyruns-e2e/default.yaml',
      content: 'epochs: 10\n',
      parsed_config: { epochs: 10 },
      read_only: false,
      mode_hint: 'form',
    },
  }))

  await page.goto('/generator?token=pyruns-e2e-access-token')
  const shellEditor = page.getByRole('textbox', { name: 'Task shell editor' })
  await expect(shellEditor).toBeVisible()
  const longShellScript = Array.from({ length: 160 }, (_, index) => `echo line-${index + 1}`).join('\n')
  await shellEditor.fill(longShellScript)
  await expect(page.getByText('Unsaved', { exact: true })).toHaveCount(0)
  const shellScrollport = page.locator('.generator-code-editor .cm-scroller')
  await shellScrollport.evaluate(element => { element.scrollTop = 0 })
  await shellScrollport.hover()
  await page.mouse.wheel(0, 640)
  await expect.poll(() => shellScrollport.evaluate(element => element.scrollTop)).toBeGreaterThan(0)
  if (!isMobile) {
    const editorBox = await page.locator('.generator-code-editor').boundingBox()
    if (!editorBox) throw new Error('Shell editor must have a stable layout box')
    expect(editorBox.y + editorBox.height).toBeLessThanOrEqual(viewport.height + 0.5)
  }
  // Select the complete editor document, including lines outside the rendered viewport.
  await shellEditor.press('ControlOrMeta+a')
  await shellEditor.pressSequentially('echo shell-draft-kept')

  await page.getByRole('link', { name: 'Manager' }).click()
  await page.getByRole('link', { name: 'Generator' }).click()
  await expect(page.getByRole('textbox', { name: 'Task shell editor' })).toContainText('echo shell-draft-kept')

  activeWorkspace = {
    run_root: 'C:/pyruns-e2e/script-workspace',
    working_root: 'C:/pyruns-e2e',
    tasks_dir: 'C:/pyruns-e2e/script-workspace/tasks',
    workspace_kind: 'script',
    workspace_ready: true,
    script_path: 'C:/pyruns-e2e/train.py',
    script_name: 'train.py',
    native_file_picker: false,
    settings: {},
    templates: [],
  }

  await page.reload()
  const epochs = page.getByRole('textbox', { name: 'epochs parameter value' })
  await expect(epochs).toHaveValue('10')
  await epochs.fill('27')
  await page.getByRole('link', { name: 'Manager' }).evaluate((link: HTMLElement) => link.click())
  await page.getByRole('link', { name: 'Generator' }).click()

  const restoredEpochs = page.getByRole('textbox', { name: 'epochs parameter value' })
  await expect(restoredEpochs).toHaveValue('27')
  await restoredEpochs.focus()
  await page.getByRole('button', { name: 'YAML' }).click()
  await expect(page.getByRole('textbox', { name: 'Task YAML editor' })).toContainText('epochs: 27')
})

test('generator preserves inferred parameter types without a template', async ({ page }) => {
  await page.route('**/api/workspace', route => route.fulfill({
    json: {
      run_root: 'C:/pyruns-e2e/script-workspace',
      working_root: 'C:/pyruns-e2e',
      tasks_dir: 'C:/pyruns-e2e/script-workspace/tasks',
      workspace_kind: 'script',
      workspace_ready: true,
      script_path: 'C:/pyruns-e2e/train.py',
      script_name: 'train.py',
      native_file_picker: false,
      settings: {},
      templates: [],
    },
  }))
  await page.route('**/api/templates', route => route.fulfill({ json: { items: [] } }))

  await page.goto('/generator?token=pyruns-e2e-access-token')
  await page.getByRole('button', { name: 'YAML', exact: true }).click()
  const yamlEditor = page.getByRole('textbox', { name: 'Task YAML editor' })
  await yamlEditor.fill('epochs: 10\nrate: 1.0\n')

  await page.getByRole('button', { name: 'Grid', exact: true }).click()
  const epochs = page.getByRole('textbox', { name: 'epochs parameter value' })
  await expect(epochs).toHaveValue('10')
  await epochs.fill('27')
  const rate = page.getByRole('textbox', { name: 'rate parameter value', exact: true })
  await rate.fill('1.25')
  await page.getByRole('button', { name: 'YAML', exact: true }).click()

  await expect(page.getByRole('textbox', { name: 'Task YAML editor' })).toContainText('epochs: 27')
  await expect(page.getByRole('textbox', { name: 'Task YAML editor' })).toContainText('rate: 1.25')
})

test('manager applies and remembers the selected card order', async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 })
  const baseTask = {
    status: 'pending',
    dir: '',
    config: {},
    config_text: '',
    config_file: '',
    task_kind: 'shell',
    pinned: false,
    notes: '',
    env: {},
    created_at: '2026-08-23_10-00-00',
    start_times: [],
    finish_times: [],
    pids: [],
    progress: 0,
    run_index: 0,
    preview_text: '',
    search_text: '',
    records: [],
    tracks: [],
  }
  const tasks = ['alpha', 'beta', 'gamma'].map(name => ({ ...baseTask, name }))
  await page.route('**/api/tasks?*', route => {
    const sort = new URL(route.request().url()).searchParams.get('sort')
    const items = sort === 'name_desc' ? [...tasks].reverse() : tasks
    return route.fulfill({
      json: {
        items,
        total: items.length,
        offset: 0,
        limit: 50,
        has_more: false,
        status_counts: { pending: 3, queued: 0, running: 0, completed: 0, failed: 0, cancelled: 0 },
      },
    })
  })

  await page.goto('/manager?token=pyruns-e2e-access-token')
  const sortSelect = page.getByRole('combobox', { name: 'Sort task cards' })
  await expect.poll(() => sortSelect.evaluate(element => {
    const select = element as HTMLSelectElement
    const style = window.getComputedStyle(select)
    const context = document.createElement('canvas').getContext('2d')
    if (!context) return false
    context.font = `${style.fontWeight} ${style.fontSize} ${style.fontFamily}`
    const widestOption = Math.max(...Array.from(select.options, option => context.measureText(option.text).width))
    const availableWidth = select.clientWidth
      - Number.parseFloat(style.paddingLeft)
      - Number.parseFloat(style.paddingRight)
    return widestOption <= availableWidth
  })).toBe(true)
  await sortSelect.selectOption('name_desc')
  await expect(page.locator('[data-task-card]')).toHaveCount(3)
  await expect.poll(() => page.locator('[data-task-card]').evaluateAll(cards => (
    cards.map(card => card.getAttribute('data-task-card'))
  ))).toEqual(['gamma', 'beta', 'alpha'])

  await page.getByRole('link', { name: 'Generator' }).click()
  await page.getByRole('link', { name: 'Manager' }).click()
  await expect(page.getByRole('combobox', { name: 'Sort task cards' })).toHaveValue('name_desc')
})
