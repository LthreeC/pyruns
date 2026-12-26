import { afterEach, describe, expect, it, vi } from 'vitest'

import {
  ApiError,
  beginAuthorizationAttempt,
  batchRunTasks,
  checkPyrunsUpdate,
  createLogStream,
  createTaskEventStream,
  exportTasksCsv,
  fetchRunResults,
  getDashboard,
  getTaskLogs,
  getTasks,
  getSystemInfo,
  getWorkspace,
  recoverSession,
  restartPyruns,
  setWorkspaceContext,
  subscribeUnauthorized,
  subscribeWorkspaceChanged,
  updatePyruns,
  updateEnv,
  updateNotes,
} from './api'

afterEach(() => {
  setWorkspaceContext('')
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

it('previews one page and fetches the rest of a 10k task table in large batches', async () => {
  const fetchMock = vi.fn(async (url: string) => {
    const params = new URL(url, 'http://localhost').searchParams
    const offset = Number(params.get('offset'))
    const next = Math.min(10_000, offset + Number(params.get('limit')))
    return Response.json({ total: 10_000, next, items: Array.from({ length: next - offset }, (_, i) => ({ task: 'job' + (offset + i), run: 1 })) })
  })
  vi.stubGlobal('fetch', fetchMock)
  const progress = vi.fn()
  const rows = await fetchRunResults(false, ['local'], new AbortController().signal, progress)
  expect(rows).toHaveLength(10_000)
  expect(progress.mock.calls.filter(call => call[2])).toHaveLength(1)
  expect(progress.mock.calls[0][2]).toHaveLength(100)
  expect(fetchMock).toHaveBeenCalledTimes(11)
  expect(fetchMock.mock.calls.every(([url]) => url.includes('sources=local'))).toBe(true)
})

it('does not merge shifted pages or continue after closing the results dialog', async () => {
  const controller = new AbortController()
  const first = () => Response.json({ total: 2, next: 1, items: [{ task: 'a', run: 1 }] })
  const fetchMock = vi.fn().mockResolvedValueOnce(first())
    .mockResolvedValueOnce(Response.json({ total: 2, next: 2, items: [{ task: 'a', run: 1 }] }))
    .mockResolvedValueOnce(first())
  vi.stubGlobal('fetch', fetchMock)
  await expect(fetchRunResults(false, null, controller.signal)).rejects.toMatchObject({ status: 409 })
  await expect(fetchRunResults(false, null, controller.signal, () => controller.abort())).rejects.toMatchObject({ name: 'AbortError' })
  expect(fetchMock).toHaveBeenCalledTimes(3)
})

it('rejects a reordered result set with identical total and no duplicate rows', async () => {
  vi.stubGlobal('fetch', vi.fn()
    .mockResolvedValueOnce(Response.json({ total: 2, next: 1, order: 'a,b', items: [{ task: 'a', run: 1 }] }))
    .mockResolvedValueOnce(Response.json({ total: 2, next: 2, order: 'b,c', items: [{ task: 'c', run: 1 }] })))
  await expect(fetchRunResults(false, null, new AbortController().signal)).rejects.toMatchObject({ status: 409 })
})

it('Home requests only dashboard data and preserves cancellation', async () => {
  const fetchMock = vi.fn().mockResolvedValue(new Response('{}'))
  vi.stubGlobal('fetch', fetchMock)
  const controller = new AbortController()
  await getDashboard(true, 6, controller.signal)
  expect(fetchMock).toHaveBeenCalledWith(
    '/api/dashboard?refresh=true&recent_limit=6&include_workspace=false',
    expect.objectContaining({ signal: controller.signal }),
  )
})

it('reuses only validated preview text, preserving fresh log options and workspace isolation', async () => {
  const body = { content: 'original\rprogress', selected_log: 'run1.log', available_logs: ['run1.log'],
    offset: 17, tail_truncated: true, preview_revision: 'first' }
  const fetchMock = vi.fn()
    .mockResolvedValueOnce(Response.json(body))
    .mockResolvedValueOnce(Response.json({ ...body, content: '', preview_unchanged: true,
      tail_truncated: false, available_logs: ['run1.log', 'error.log'] }))
    .mockResolvedValueOnce(Response.json({ ...body, content: 'rewritten', preview_revision: 'next' }))
    .mockResolvedValueOnce(Response.json(body))
  vi.stubGlobal('fetch', fetchMock)
  setWorkspaceContext('/a')
  const tail = () => getTaskLogs('alpha', { tailLines: 1000 })
  await tail()
  expect(await tail()).toMatchObject({ content: body.content, tail_truncated: true, available_logs: ['run1.log', 'error.log'] })
  expect((await tail()).content).toBe('rewritten')
  setWorkspaceContext('/b')
  await tail()
  expect(fetchMock.mock.calls.map(([url]) => new URL(url, 'http://localhost').searchParams.get('known_preview')))
    .toEqual(['', 'first', 'first', ''])
})

it('revalidates six large previews without downloading the log bodies again', async () => {
  setWorkspaceContext('/large-previews')
  const content = 'x'.repeat(1_500_000)
  const fetchMock = vi.fn(async (url: string) => {
    const known = new URL(url, 'http://localhost').searchParams.get('known_preview')
    return Response.json({ preview_revision: 'v1', preview_unchanged: known === 'v1', content: known ? '' : content })
  })
  vi.stubGlobal('fetch', fetchMock)
  const read = (index: number) => getTaskLogs('large-' + index, { tailLines: 1000 })
  for (let i = 0; i < 6; i++) await read(i)
  expect((await read(0)).content.length).toBe(content.length)
  await read(6)
  await read(1)
  const validators = fetchMock.mock.calls.map(([url]) => new URL(url, 'http://localhost').searchParams.get('known_preview'))
  expect(validators.slice(6)).toEqual(['v1', '', ''])
})

it('publishes the recent tail before history and revalidates the complete snapshot on return', async () => {
  setWorkspaceContext('/progressive')
  const body = { selected_log: 'run1.log', available_logs: ['run1.log'], log_identity: 'inode',
    log_revision: 'rev', offset: 90000, tail_truncated: true }
  const recent = { ...body, content: 'latest', preview_revision: 'small', tail_byte_limited: true, tail_limit_bytes: 65536 }
  const full = { ...body, content: 'earlier\nlatest', preview_revision: 'full', tail_byte_limited: false, tail_limit_bytes: 4194304 }
  const seen = vi.fn()
  const fetchMock = vi.fn().mockResolvedValueOnce(Response.json(recent)).mockImplementationOnce(async () => {
    expect(seen).toHaveBeenCalledWith(recent)
    return Response.json(full)
  }).mockResolvedValueOnce(Response.json({ ...recent, content: '', preview_unchanged: true,
    available_logs: ['run1.log', 'error.log'] }))
  vi.stubGlobal('fetch', fetchMock)
  const read = () => getTaskLogs('alpha', { tailLines: 1000 }, undefined, seen)
  expect(await read()).toEqual(full)
  expect(await read()).toMatchObject({ content: full.content, tail_byte_limited: false, tail_limit_bytes: 4194304,
    available_logs: ['run1.log', 'error.log'] })
  expect(seen).toHaveBeenCalledTimes(1)
  expect(fetchMock.mock.calls.map(([url]) => {
    const query = new URL(url, 'http://localhost').searchParams
    return [query.get('tail_bytes'), query.get('known_preview')]
  })).toEqual([['65536', ''], [null, ''], ['65536', 'small']])
})

it('does not pair a recent validator with history read after a same-size rewrite', async () => {
  setWorkspaceContext('/rewrite')
  const recent = { selected_log: 'run1.log', log_identity: 'inode', log_revision: 'one', offset: 80000,
    preview_revision: 'before', content: 'before', tail_byte_limited: true }
  const fetchMock = vi.fn().mockResolvedValueOnce(Response.json(recent))
    .mockResolvedValueOnce(Response.json({ ...recent, log_revision: 'two', preview_revision: 'after', content: 'after' }))
    .mockResolvedValueOnce(Response.json({ ...recent, content: 'small', preview_revision: 'three', tail_byte_limited: false }))
  vi.stubGlobal('fetch', fetchMock)
  const seen = vi.fn()
  const read = () => getTaskLogs('alpha', { tailLines: 1000 }, undefined, seen)
  expect((await read()).content).toBe('after')
  expect((await read()).content).toBe('small')
  expect(fetchMock.mock.calls[2][0]).toMatch(/known_preview=$/)
  expect(seen).toHaveBeenCalledTimes(1)
})

it('skips the older disk read when the user leaves during the first paint', async () => {
  const controller = new AbortController()
  const recent = { content: 'recent', tail_byte_limited: true }
  const fetchMock = vi.fn().mockResolvedValueOnce(Response.json(recent))
  vi.stubGlobal('fetch', fetchMock)
  await getTaskLogs('abandoned', { tailLines: 1000 }, controller.signal, () => controller.abort())
  expect(fetchMock).toHaveBeenCalledTimes(1)
})

it('reuses the live log list only for a validated file and periodically requests the full list', async () => {
  setWorkspaceContext('/monitor')
  const clock = vi.spyOn(performance, 'now').mockReturnValue(100)
  const queries: (string | null)[] = []
  let names = ['run1.log']
  let revision = 'r1'
  vi.stubGlobal('fetch', async (url: string) => {
    const known = new URL(url, 'http://localhost').searchParams.get('known_log_options')
    queries.push(known)
    return Response.json({ selected_log: 'run1.log', available_logs: known === revision ? [] : names,
      log_options_revision: revision, content: 'new bytes', offset: 2 })
  })
  let current = ['run1.log']
  const read = async (file = 'run1.log') => {
    const logs = await getTaskLogs('alpha', { logFileName: file, offset: 1, currentLogOptions: current })
    current = logs.available_logs
    return logs
  }
  try {
    const first = await read()
    const warm = await read()
    expect(warm.available_logs).toBe(first.available_logs)
    expect(warm.content).toBe('new bytes')
    names = ['run1.log', 'run2.log']
    revision = 'r2'
    expect((await read()).available_logs).toEqual(names)
    // A user-requested refresh can discover entries before a coarse directory timestamp changes.
    current = [...names, 'error.log']
    names = current
    expect((await read()).available_logs).toEqual(current)
    clock.mockReturnValue(31_000)
    await read()
    await read('run2.log')
    setWorkspaceContext('/another')
    await read('run2.log')
    expect(queries).toEqual(['', 'r1', 'r1', '', '', '', ''])
  } finally {
    clock.mockRestore()
  }
})

it('batch run preserves Manager options and only binds identities for newly created batches', async () => {
  const fetchMock = vi.fn().mockImplementation(() => Promise.resolve(new Response('{}')))
  vi.stubGlobal('fetch', fetchMock)
  await batchRunTasks(['existing'], 3)
  await batchRunTasks(['created'], undefined, { created: 'creation-identity' })
  expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ task_names: ['existing'], max_workers: 3 })
  expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual({
    task_names: ['created'], created_task_identities: { created: 'creation-identity' },
  })
})

describe('workspace request context', () => {
  const root = 'D:\\实验 100%\\runs'
  const changed = { code: 'workspace_changed', detail: 'Workspace changed. Reconnect.' }
  const conflict = () => new Response(JSON.stringify(changed), { status: 409 })

  it('binds JSON, search, and export requests while leaving workspace discovery unconstrained', async () => {
    setWorkspaceContext(root)
    const fetchMock = vi.fn().mockImplementation(() => Promise.resolve(new Response('{}')))
    vi.stubGlobal('fetch', fetchMock)
    await getWorkspace()
    await updateNotes('shared', 'draft', '')
    await getTasks({ query: 'needle', onProgress: vi.fn() })
    await exportTasksCsv(['shared'])
    expect(fetchMock.mock.calls[0][1].headers).not.toHaveProperty('X-Pyruns-Workspace')
    for (const [, init] of fetchMock.mock.calls.slice(1)) {
      expect(init.headers['X-Pyruns-Workspace']).toBe(encodeURIComponent(root))
    }
  })

  it('notifies once for the current workspace without replaying a rejected write', async () => {
    setWorkspaceContext(root)
    const fetchMock = vi.fn().mockImplementation(() => Promise.resolve(conflict()))
    vi.stubGlobal('fetch', fetchMock)
    const listener = vi.fn()
    const unsubscribe = subscribeWorkspaceChanged(listener)
    try {
      await expect(updateNotes('shared', 'draft', '')).rejects.toMatchObject({ status: 409, body: changed })
      await expect(exportTasksCsv(['shared'])).rejects.toMatchObject({ status: 409 })
      expect(listener).toHaveBeenCalledOnce()
      expect(fetchMock).toHaveBeenCalledTimes(2)
    } finally { unsubscribe() }
  })

  it('ignores late conflicts after accepting a new workspace snapshot', async () => {
    setWorkspaceContext(root)
    let resolve!: (response: Response) => void
    vi.stubGlobal('fetch', vi.fn().mockImplementation(() => new Promise<Response>(done => { resolve = done })))
    const listener = vi.fn()
    const unsubscribe = subscribeWorkspaceChanged(listener)
    try {
      const pending = getTasks().catch(error => error)
      setWorkspaceContext('/new-workspace')
      resolve(conflict())
      expect(await pending).toMatchObject({ status: 409 })
      expect(listener).not.toHaveBeenCalled()
    } finally { unsubscribe() }
  })

  it('distinguishes workspace changes in streamed errors from ordinary editing conflicts', async () => {
    setWorkspaceContext(root)
    vi.stubGlobal('fetch', vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({ detail: 'Notes changed' }), { status: 409 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ type: 'error', status: 409, ...changed }) + '\n', {
        headers: { 'Content-Type': 'application/x-ndjson' },
      })))
    const listener = vi.fn()
    const unsubscribe = subscribeWorkspaceChanged(listener)
    try {
      await expect(updateNotes('shared', 'draft', '')).rejects.toMatchObject({ status: 409 })
      expect(listener).not.toHaveBeenCalled()
      await expect(getTasks({ query: 'needle', onProgress: vi.fn() })).rejects.toMatchObject({ status: 409 })
      expect(listener).toHaveBeenCalledOnce()
    } finally { unsubscribe() }
  })

  it('binds websocket handshakes and recognizes workspace rejection only for the current context', () => {
    class Socket extends EventTarget { constructor(readonly url: string) { super() } }
    vi.stubGlobal('WebSocket', Socket)
    vi.stubGlobal('location', { protocol: 'http:', host: 'localhost:8099' })
    setWorkspaceContext(root)
    const eventSocket = createTaskEventStream()
    const logSocket = createLogStream('shared', { offset: 123, logIdentity: 'file-id' })
    expect(new URL(eventSocket.url).searchParams.get('expected_workspace')).toBe(root)
    expect(new URL(logSocket.url).searchParams.get('expected_workspace')).toBe(root)
    expect(new URL(logSocket.url).searchParams.get('offset')).toBe('123')
    const listener = vi.fn()
    const unsubscribe = subscribeWorkspaceChanged(listener)
    try {
      setWorkspaceContext(root)
      eventSocket.dispatchEvent(Object.assign(new Event('close'), { code: 4409 }))
      expect(listener).toHaveBeenCalledOnce()
      setWorkspaceContext('/new-workspace')
      logSocket.dispatchEvent(Object.assign(new Event('close'), { code: 4409 }))
      expect(listener).toHaveBeenCalledOnce()
    } finally { unsubscribe() }
  })
})

describe('API errors', () => {
  it('aborts a stalled workspace connection and permits a fresh retry', async () => {
    vi.useFakeTimers()
    let signal: AbortSignal | null | undefined
    const fetchMock = vi.fn().mockImplementationOnce((_url, init: RequestInit) => new Promise((_resolve, reject) => {
      signal = init.signal
      signal?.addEventListener('abort', () => reject(init.signal!.reason), { once: true })
    })).mockResolvedValue(new Response('{}'))
    vi.stubGlobal('fetch', fetchMock)
    const result = getWorkspace().catch(error => error)
    await vi.advanceTimersByTimeAsync(30_001)
    expect(signal?.aborted).toBe(true)
    expect(await result).toMatchObject({ message: 'The connection timed out. Please try again.' })
    await expect(getWorkspace()).resolves.toEqual({})
    expect(fetchMock).toHaveBeenCalledTimes(2)
    expect(vi.getTimerCount()).toBe(0)
  })

  it('releases a stalled shared session recovery so the next attempt can succeed', async () => {
    vi.useFakeTimers()
    const fetchMock = vi.fn().mockImplementationOnce((_url, init: RequestInit) => new Promise((_resolve, reject) => {
      init.signal?.addEventListener('abort', () => reject(init.signal!.reason), { once: true })
    })).mockResolvedValue(new Response('{}'))
    vi.stubGlobal('fetch', fetchMock)
    const first = recoverSession()
    expect(recoverSession()).toBe(first)
    let settled = false
    void first.then(() => { settled = true })
    await vi.advanceTimersByTimeAsync(30_001)
    expect(settled).toBe(true)
    expect(await first).toBe(false)
    await expect(recoverSession()).resolves.toBe(true)
    expect(fetchMock).toHaveBeenCalledTimes(2)
    expect(vi.getTimerCount()).toBe(0)
  })

  it('delivers search progress across byte chunks before completion', async () => {
    let stream!: ReadableStreamDefaultController<Uint8Array>
    const body = new ReadableStream<Uint8Array>({ start(controller) { stream = controller } })
    const fetchMock = vi.fn().mockResolvedValue(new Response(body, { headers: { 'Content-Type': 'application/x-ndjson' } }))
    vi.stubGlobal('fetch', fetchMock)
    const onProgress = vi.fn()
    const pending = getTasks({ query: '文本', maxResults: null, onProgress })
    const page = { items: [{ name: '文本' }], total: 1, search_complete: false }
    const bytes = new TextEncoder().encode(JSON.stringify({ type: 'progress', page }) + '\n')
    for (const byte of bytes) stream.enqueue(new Uint8Array([byte]))
    await vi.waitFor(() => expect(onProgress).toHaveBeenCalledWith(page))
    const complete = { ...page, search_complete: true }
    stream.enqueue(new TextEncoder().encode(JSON.stringify({ type: 'complete', page: complete }) + '\n'))
    await expect(pending).resolves.toEqual(complete)
    expect(fetchMock.mock.calls[0][0]).toContain('max_results=0&stream=true')
  })

  it('accepts a complete NDJSON record without a trailing newline', async () => {
    const page = { items: [{ name: 'final-record' }], total: 1, search_complete: true }
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(
      JSON.stringify({ type: 'complete', page }),
      { headers: { 'Content-Type': 'application/x-ndjson' } },
    )))

    await expect(getTasks({ query: 'final-record', onProgress: vi.fn() })).resolves.toEqual(page)
  })

  it.each([
    ['error event', JSON.stringify({ type: 'error', status: 422, detail: 'Invalid regex' }) + '\n', 'Invalid regex'],
    ['closed connection', '', 'before completion'],
  ])('reports an unfinished search: %s', async (_name, body, message) => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(body, { headers: { 'Content-Type': 'application/x-ndjson' } })))
    await expect(getTasks({ query: '(', onProgress: vi.fn() })).rejects.toThrow(message)
  })

  it('recovers a stale local UI session through the same-origin handoff', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(
      JSON.stringify({ ok: true }),
      { status: 200, headers: { 'Content-Type': 'application/json' } },
    ))
    vi.stubGlobal('fetch', fetchMock)

    await expect(recoverSession()).resolves.toBe(true)

    expect(fetchMock).toHaveBeenCalledWith('/session/recover', expect.objectContaining({
      method: 'POST',
      credentials: 'same-origin',
      body: '{}',
    }))
  })

  it('shares one in-flight session recovery request', async () => {
    let resolveResponse!: (response: Response) => void
    const fetchMock = vi.fn().mockImplementation(() => new Promise<Response>(resolve => {
      resolveResponse = resolve
    }))
    vi.stubGlobal('fetch', fetchMock)

    const first = recoverSession()
    const second = recoverSession()
    expect(fetchMock).toHaveBeenCalledOnce()
    resolveResponse(new Response(JSON.stringify({ ok: true }), { status: 200 }))

    await expect(first).resolves.toBe(true)
    await expect(second).resolves.toBe(true)
  })

  it('sends the selected Manager card order to the task endpoint', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(
      JSON.stringify({ items: [], total: 0, offset: 0, limit: 50, has_more: false }),
      { status: 200, headers: { 'Content-Type': 'application/json' } },
    ))
    vi.stubGlobal('fetch', fetchMock)

    await getTasks({ sort: 'name_desc', offset: 50, limit: 50 })

    expect(fetchMock).toHaveBeenCalledWith(
      '/api/tasks?offset=50&limit=50&sort=name_desc',
      expect.any(Object),
    )
  })

  it('sends the notes version used for optimistic concurrency', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(
      JSON.stringify({ ok: true, task: { name: 'alpha', notes: 'next' } }),
      { status: 200, headers: { 'Content-Type': 'application/json' } },
    ))
    vi.stubGlobal('fetch', fetchMock)

    await updateNotes('alpha', 'next', 'previous')

    expect(fetchMock).toHaveBeenCalledOnce()
    expect(fetchMock).toHaveBeenCalledWith('/api/tasks/alpha/notes?include_tracks=false', expect.objectContaining({
      method: 'PATCH',
      body: JSON.stringify({ notes: 'next', expected_notes: 'previous' }),
    }))
  })

  it('sends the environment version used for optimistic concurrency', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(
      JSON.stringify({ ok: true, task: { name: 'alpha', env: { NEXT: '2' } } }),
      { status: 200, headers: { 'Content-Type': 'application/json' } },
    ))
    vi.stubGlobal('fetch', fetchMock)

    await updateEnv('alpha', { NEXT: '2' }, { PREVIOUS: '1' })

    expect(fetchMock).toHaveBeenCalledOnce()
    expect(fetchMock).toHaveBeenCalledWith('/api/tasks/alpha/env?include_tracks=false', expect.objectContaining({
      method: 'PATCH',
      body: JSON.stringify({ env: { NEXT: '2' }, expected_env: { PREVIOUS: '1' } }),
    }))
  })

  it('uses dedicated system endpoints for full-process updates', async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({
        version: '0.3.0',
        installed_version: '0.3.0',
        restart_required: false,
        instance_id: 'old-instance',
        update_supported: true,
        update_state: 'idle',
        last_update: null,
      }), { status: 200, headers: { 'Content-Type': 'application/json' } }))
      .mockResolvedValueOnce(new Response(JSON.stringify({
        current_version: '0.3.0',
        latest_version: '0.4.0',
        update_available: true,
      }), { status: 200, headers: { 'Content-Type': 'application/json' } }))
      .mockResolvedValueOnce(new Response(JSON.stringify({
        ok: true,
        instance_id: 'old-instance',
        version: '0.3.0',
        state: 'restarting',
      }), { status: 202, headers: { 'Content-Type': 'application/json' } }))
      .mockResolvedValueOnce(new Response(JSON.stringify({
        ok: true,
        instance_id: 'old-instance',
        version: '0.3.0',
        state: 'restarting',
      }), { status: 202, headers: { 'Content-Type': 'application/json' } }))
    vi.stubGlobal('fetch', fetchMock)

    await getSystemInfo()
    await checkPyrunsUpdate()
    await updatePyruns('0.4.0')
    await restartPyruns()

    expect(fetchMock).toHaveBeenNthCalledWith(1, '/api/system/info', expect.any(Object))
    expect(fetchMock).toHaveBeenNthCalledWith(2, '/api/system/update/check', expect.any(Object))
    expect(fetchMock).toHaveBeenNthCalledWith(3, '/api/system/update', expect.objectContaining({
      method: 'POST',
      body: JSON.stringify({ target_version: '0.4.0', defer_if_busy: true }),
    }))
    expect(fetchMock).toHaveBeenNthCalledWith(4, '/api/system/restart', expect.objectContaining({
      method: 'POST',
      body: JSON.stringify({ defer_if_busy: true }),
    }))
  })

  it('preserves the HTTP status and response body', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(
      JSON.stringify({ detail: 'Workspace is unavailable' }),
      { status: 503, headers: { 'Content-Type': 'application/json' } },
    )))

    const error = await getWorkspace().catch(value => value)

    expect(error).toBeInstanceOf(ApiError)
    expect(error).toMatchObject({
      status: 503,
      message: 'Workspace is unavailable',
      body: { detail: 'Workspace is unavailable' },
    })
  })

  it('notifies subscribers when a JSON request loses authorization', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(
      JSON.stringify({ detail: 'UI authentication required' }),
      { status: 401, headers: { 'Content-Type': 'application/json' } },
    )))
    const listener = vi.fn()
    const unsubscribe = subscribeUnauthorized(listener)

    const error = await getWorkspace().catch(value => value)
    unsubscribe()

    expect(error).toBeInstanceOf(ApiError)
    expect(error).toMatchObject({ status: 401, message: 'UI authentication required' })
    expect(listener).toHaveBeenCalledOnce()
    expect(listener).toHaveBeenCalledWith(error)
  })

  it('uses the same authorization contract for file exports', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(
      JSON.stringify({ detail: 'UI authentication required' }),
      { status: 401, headers: { 'Content-Type': 'application/json' } },
    )))
    const listener = vi.fn()
    const unsubscribe = subscribeUnauthorized(listener)

    const error = await exportTasksCsv(['alpha']).catch(value => value)
    unsubscribe()

    expect(error).toBeInstanceOf(ApiError)
    expect(error).toMatchObject({ status: 401 })
    expect(listener).toHaveBeenCalledOnce()
  })

  it('ignores a late 401 from an authorization epoch that already expired', async () => {
    let resolveFirst!: (response: Response) => void
    let resolveSecond!: (response: Response) => void
    const first = new Promise<Response>(resolve => { resolveFirst = resolve })
    const second = new Promise<Response>(resolve => { resolveSecond = resolve })
    vi.stubGlobal('fetch', vi.fn()
      .mockImplementationOnce(() => first)
      .mockImplementationOnce(() => second)
      .mockResolvedValueOnce(new Response(JSON.stringify({}), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })))
    const listener = vi.fn()
    const unsubscribe = subscribeUnauthorized(listener)
    const firstRequest = getWorkspace().catch(value => value)
    const secondRequest = getWorkspace().catch(value => value)

    resolveFirst(new Response(JSON.stringify({ detail: 'UI authentication required' }), {
      status: 401,
      headers: { 'Content-Type': 'application/json' },
    }))
    await firstRequest
    expect(listener).toHaveBeenCalledOnce()

    await getWorkspace()
    resolveSecond(new Response(JSON.stringify({ detail: 'stale authentication failure' }), {
      status: 401,
      headers: { 'Content-Type': 'application/json' },
    }))
    await secondRequest
    unsubscribe()

    expect(listener).toHaveBeenCalledOnce()
  })

  it('ignores a request from before a successful reconnection attempt', async () => {
    let resolveStale!: (response: Response) => void
    const staleResponse = new Promise<Response>(resolve => { resolveStale = resolve })
    vi.stubGlobal('fetch', vi.fn()
      .mockImplementationOnce(() => staleResponse)
      .mockResolvedValueOnce(new Response(JSON.stringify({}), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })))
    const listener = vi.fn()
    const unsubscribe = subscribeUnauthorized(listener)
    const staleRequest = getWorkspace().catch(value => value)

    beginAuthorizationAttempt()
    await getWorkspace()
    resolveStale(new Response(JSON.stringify({ detail: 'stale authentication failure' }), {
      status: 401,
      headers: { 'Content-Type': 'application/json' },
    }))
    await staleRequest
    unsubscribe()

    expect(listener).not.toHaveBeenCalled()
  })
})
