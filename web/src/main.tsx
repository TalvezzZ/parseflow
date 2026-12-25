import { ChangeEvent, DragEvent, FormEvent, KeyboardEvent, type CSSProperties, useEffect, useMemo, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import './styles.css'
import './dashboard.css'
import { ServiceSelect } from './ServiceSelect'
import './product.css'
import { ApiError, api, errorMessage } from './api'
import { version as appVersion } from '../package.json'

type Json = Record<string, unknown>
type TaskStatus = 'queued' | 'planning' | 'running' | 'cancelling' | 'succeeded' | 'partial' | 'failed' | 'cancelled' | 'interrupted'
type Artifact = { artifact_id: string; filename: string; content_type?: string; size_bytes?: number; kind?: string; download_url?: string }
type ResultRef = { schema_version: 1; storage_key: 'result/manifest.json'; manifest_url: string; document_url: string; preview_truncated: boolean; artifact_count?: number; artifacts_url?: string }
type ResultUnit = { unit_id: string; kind: string; label: string; record_count: number }
type ResultManifest = { schema_version: number; document_type: string; units: ResultUnit[] }
type ResultRecords = { unit_id: string; records: unknown[]; next_offset: number | null }
function storedSpreadsheet(table: Json) { return table.data_ref === 'workbook.sqlite' || table.data_ref === 'workbook/manifest.json' }
type TaskResult = { result_ref?: ResultRef; status: 'succeeded' | 'partial' | 'failed'; document?: Json; artifacts: Artifact[]; steps: Json[]; conversion?: Json; warnings: string[]; metrics: Json; quality?: Json; provenance?: Json; error?: Json }
export type MediaOptions = { audioMode: 'auto' | 'skip' | 'normalize'; subtitleMode: 'auto' | 'skip' | 'extract'; audioIndex: string; subtitleIndex: string; subtitleLanguage: string }
const defaultMediaOptions: MediaOptions = { audioMode: 'auto', subtitleMode: 'auto', audioIndex: '', subtitleIndex: '', subtitleLanguage: '' }
export function mediaKind(filename: string): 'audio' | 'video' | null { const suffix = filename.split('.').pop()?.toLowerCase() || ''; return ['mp4', 'mov', 'mkv', 'avi', 'webm'].includes(suffix) ? 'video' : ['mp3', 'wav', 'm4a', 'aac', 'flac', 'ogg'].includes(suffix) ? 'audio' : null }
export function appendMediaOptions(form: FormData, filename: string, options: MediaOptions) {
  if (!mediaKind(filename)) return
  form.append('media_audio_mode', options.audioMode); form.append('media_subtitle_mode', options.subtitleMode)
  for (const [key, value] of [['audio_stream_index', options.audioMode === 'skip' ? '' : options.audioIndex], ['subtitle_stream_index', options.subtitleMode === 'skip' ? '' : options.subtitleIndex]]) {
    if (!value.trim()) continue
    const index = Number(value)
    if (!/^\d+$/.test(value.trim()) || !Number.isSafeInteger(index) || index < 0) throw new Error('音轨和字幕轨编号必须为非负整数')
    form.append(key, String(index))
  }
  const language = options.subtitleMode === 'skip' ? '' : options.subtitleLanguage.trim()
  if (language.length > 32) throw new Error('字幕语言最多填写 32 个字符')
  if (language) form.append('subtitle_language', language)
}
type MediaCursor = { after_ms: number; after_index: number }
type MediaSegment = { start_ms: number; end_ms: number; text: string; source: string; stream_index?: number; cue_index: number }
type MediaTimelinePage = { segments: MediaSegment[]; next_cursor: MediaCursor | null }
function mediaOf(document?: Json): Json | undefined { const value = (document?.metadata as Json | undefined)?.media; return value && typeof value === 'object' && !Array.isArray(value) ? value as Json : undefined }
export type ParseMode = 'auto' | 'standard' | 'enhanced'
const parseModeOptions: { value: ParseMode; label: string; hint: string; glyph: string }[] = [
  { value: 'auto', label: '智能默认', hint: '自动选择最佳路径', glyph: '⌁' },
  { value: 'standard', label: '标准解析', hint: '原生快速提取', glyph: '≡' },
  { value: 'enhanced', label: '增强解析', hint: 'OCR 与复杂版面优先', glyph: '✦' },
]
type Task = { task_id: string; file_id: string; filename?: string; content_type?: string; status: TaskStatus; data_id?: string; goal?: string; parse_mode?: ParseMode; retry_of?: string; created_at: string; updated_at?: string; started_at?: string; finished_at?: string; duration_ms?: number; error?: Json; plan?: Json; result?: TaskResult; warnings?: string[] }
type TaskEvent = { sequence: number; type: string; at: string; step?: string; message?: string; details: Json }
type SubmittedTask = { task_id: string; file_id: string; status: 'queued'; created_at: string }
type Capabilities = { allowed_suffixes: string[]; max_upload_bytes: number; max_upload_bytes_by_suffix?: Record<string, number>; max_result_bytes: number; task_filters: string[]; parse_modes?: ParseMode[] }
type SpreadsheetCell = { coordinate: string; row: number; column: number; value: unknown; formula?: string | null }
type SpreadsheetRow = { row: number; cells: SpreadsheetCell[] }
type SpreadsheetPage = { sheet_id: number; sheet_name: string; rows: SpreadsheetRow[]; next_after_row: number | null; preview_truncated?: boolean }
type SpreadsheetColumn = { column?: number; label: string }
const spreadsheetPageSize = 100
function spreadsheetColumnName(index: number) { let label = ''; for (let n = index; n > 0; n = Math.floor((n - 1) / 26)) label = String.fromCharCode(65 + (n - 1) % 26) + label; return label }
function spreadsheetColumns(rows: SpreadsheetRow[]): SpreadsheetColumn[] {
  const occupied = [...new Set(rows.flatMap((row) => row.cells.map((cell) => cell.column).filter((column) => Number.isSafeInteger(column) && column > 0)))].sort((a, b) => a - b)
  const columns: SpreadsheetColumn[] = []
  let previous = 0
  for (const column of occupied) {
    const missing = column - previous - 1
    if (missing <= 12) for (let gap = previous + 1; gap < column; gap++) columns.push({ column: gap, label: spreadsheetColumnName(gap) })
    else columns.push({ label: `${spreadsheetColumnName(previous + 1)}–${spreadsheetColumnName(column - 1)}（空列）` })
    columns.push({ column, label: spreadsheetColumnName(column) })
    previous = column
  }
  return columns
}
type Filters = { status: string; fileType: string; provider: string; errorCode: string; query: string; createdAfter: string; createdBefore: string }
const emptyFilters: Filters = { status: '', fileType: '', provider: '', errorCode: '', query: '', createdAfter: '', createdBefore: '' }
const terminal = new Set<TaskStatus>(['succeeded', 'partial', 'failed', 'cancelled', 'interrupted'])

const stepLabels: Record<string, string> = { succeeded: '成功', failed: '失败', running: '执行中', pending: '待执行', skipped: '已跳过', cancelled: '已取消' }
const stepLabel = (status: string) => stepLabels[status] || status
const statusLabels: Record<TaskStatus, string> = { queued: '等待处理', planning: '正在制定解析方案', running: '正在执行解析', cancelling: '正在取消', succeeded: '解析完成', partial: '部分完成', failed: '解析失败', cancelled: '已取消', interrupted: '服务中断' }

function upload(form: FormData, progress: (value: number) => void, register: (xhr: XMLHttpRequest) => void): Promise<SubmittedTask> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest(); register(xhr); xhr.open('POST', '/api/v1/tasks/parse'); xhr.responseType = 'json'
    xhr.upload.onprogress = (event) => { if (event.lengthComputable) progress(Math.round(event.loaded / event.total * 100)) }
    xhr.onload = () => { const detail = xhr.response?.detail || {}; xhr.status >= 200 && xhr.status < 300 ? resolve(xhr.response as SubmittedTask) : reject(new ApiError(detail.message || `上传失败：${xhr.status}`, xhr.status, detail.code || 'upload_failed', xhr.getResponseHeader('x-request-id') || undefined)) }
    xhr.onerror = () => reject(new Error('上传网络连接失败')); xhr.onabort = () => reject(new Error('上传已取消')); xhr.send(form)
  })
}
function taskLoadError(error: unknown) { return error instanceof ApiError && error.status === 404 ? `任务已删除或过期，无法恢复。${error.requestId ? `（请求 ID：${error.requestId}）` : ''}` : errorMessage(error) }
function documentOf(task?: Task | null): Json | undefined { return task?.result?.document }
function artifactsOf(task?: Task | null): Artifact[] { return task?.result?.artifacts || [] }
function representationsOf(document?: Json): Json {
  const raw = document?.representations
  const representations = raw && typeof raw === 'object' && !Array.isArray(raw) ? raw as Json : {}
  const pageText = Array.isArray(document?.pages) ? document.pages
    .filter((page): page is Json => Boolean(page) && typeof page === 'object' && !Array.isArray(page))
    .map((page) => String(page.text || ''))
    .filter(Boolean)
    .join('\n\n') : ''
  return { ...representations, plain_text: representations.plain_text || pageText, markdown: representations.markdown || pageText }
}
function formatDate(value?: string) { return value ? new Intl.DateTimeFormat('zh-CN', { dateStyle: 'short', timeStyle: 'medium' }).format(new Date(value)) : '—' }
function fileSize(bytes: number) { return bytes < 1024 * 1024 ? `${Math.ceil(bytes / 1024)} KB` : `${(bytes / 1024 / 1024).toFixed(1)} MB` }
function formatDuration(milliseconds?: number) {
  if (milliseconds === undefined || !Number.isFinite(milliseconds) || milliseconds < 0) return '—'
  const seconds = Math.floor(milliseconds / 1000)
  if (seconds < 60) return `${seconds}.${Math.floor((milliseconds % 1000) / 100)} 秒`
  const minutes = Math.floor(seconds / 60)
  return `${minutes} 分 ${seconds % 60} 秒`
}
function taskDuration(task: Task) {
  if (task.duration_ms !== undefined) return formatDuration(task.duration_ms)
  const createdAt = Date.parse(task.created_at)
  return Number.isNaN(createdAt) ? '—' : formatDuration(Date.now() - createdAt)
}
function taskFilename(task: Task) { const source = task.result?.document?.source_file as Json | undefined; return String(task.filename || source?.filename || task.data_id || task.task_id) }
function filterUrl(filters: Filters) { const params = new URLSearchParams(); const entries: [string,string][] = [['status',filters.status],['file_type',filters.fileType],['provider',filters.provider],['error_code',filters.errorCode],['query',filters.query],['created_after',filters.createdAfter],['created_before',filters.createdBefore]]; entries.forEach(([key,value]) => { if (value) params.set(key,value) }); return params.toString() ? `/?${params}` : '/' }
function taskQuery(filters: Filters, cursor?: string) {
  const params = new URLSearchParams({ limit: '20', sort: 'created_desc' })
  const iso = (value: string) => value ? new Date(value).toISOString() : ''
  const entries: [string, string][] = [['status', filters.status], ['file_type', filters.fileType], ['provider', filters.provider], ['error_code', filters.errorCode], ['query', filters.query], ['created_after', iso(filters.createdAfter)], ['created_before', iso(filters.createdBefore)]]
  entries.forEach(([key, value]) => { if (value) params.set(key, value) }); if (cursor) params.set('cursor', cursor)
  return `/api/v1/tasks?${params}`
}

export function App() {
  const [file, setFile] = useState<File | null>(null)
  const [goal, setGoal] = useState('')
  const [parseMode, setParseMode] = useState<ParseMode>('auto')
  const [mediaOptions, setMediaOptions] = useState<MediaOptions>(defaultMediaOptions)
  const [parseMenuOpen, setParseMenuOpen] = useState(false)
  const [task, setTask] = useState<Task | null>(null)
  const [taskLoading, setTaskLoading] = useState(() => /^\/tasks\/task_[0-9a-f]{32}$/.test(window.location.pathname))
  const [taskCenterOpen, setTaskCenterOpen] = useState(() => new URLSearchParams(window.location.search).get('view') === 'tasks')
  const [recent, setRecent] = useState<Task[]>([])
  const [listLoading, setListLoading] = useState(true)
  const [activeTab, setActiveTab] = useState<'overview' | 'text' | 'tables' | 'markdown' | 'ocr' | 'html' | 'json' | 'artifacts' | 'details' | 'timeline'>('overview')
  const [error, setError] = useState('')
  const [events, setEvents] = useState<TaskEvent[]>([])
  const [submitting, setSubmitting] = useState(false)
  const [uploadProgress, setUploadProgress] = useState(0)
  const [stale, setStale] = useState(false)
  const [filters, setFilters] = useState<Filters>(() => { const p = new URLSearchParams(window.location.search); return { status: p.get('status') || '', fileType: p.get('file_type') || '', provider: p.get('provider') || '', errorCode: p.get('error_code') || '', query: p.get('query') || '', createdAfter: p.get('created_after') || '', createdBefore: p.get('created_before') || '' } })
  const [nextCursor, setNextCursor] = useState<string | undefined>()
  const [capabilities, setCapabilities] = useState<Capabilities | null>(null)
  const inputRef = useRef<HTMLInputElement>(null)
  const headingRef = useRef<HTMLHeadingElement>(null)
  const uploadRef = useRef<XMLHttpRequest | null>(null)
  const errorRef = useRef<HTMLParagraphElement>(null)
  const listRequestRef = useRef(0)
  const pollInFlightRef = useRef(false)
  useEffect(() => { if (error) errorRef.current?.focus() }, [error])

  useEffect(() => {
    api<Capabilities>('/api/v1/capabilities').then(setCapabilities).catch(() => undefined)
    const match = window.location.pathname.match(/^\/tasks\/(task_[0-9a-f]{32})$/)
    const tabParam = new URLSearchParams(window.location.search).get('tab')
    if (match) api<Task>(`/api/v1/tasks/${match[1]}`).then((item) => { setTask(item); if (tabParam) setActiveTab(tabParam as never); setTimeout(() => headingRef.current?.focus({ preventScroll: true }), 0) }).catch((err) => setError(taskLoadError(err))).finally(() => setTaskLoading(false))
  }, [])

  useEffect(() => { const pop = () => { const match = window.location.pathname.match(/^\/tasks\/(task_[0-9a-f]{32})$/); if (!match) { setTask(null); setTaskCenterOpen(new URLSearchParams(window.location.search).get('view') === 'tasks'); return } api<Task>(`/api/v1/tasks/${match[1]}`).then(setTask).catch((err) => setError(taskLoadError(err))) }; window.addEventListener('popstate', pop); return () => window.removeEventListener('popstate', pop) }, [])

  useEffect(() => {
    if (window.location.pathname === '/') {
      const url = new URL(filterUrl(filters), window.location.origin)
      if (taskCenterOpen) url.searchParams.set('view', 'tasks')
      window.history.replaceState({}, '', url.pathname + url.search)
    }
    setListLoading(true)
    const generation = ++listRequestRef.current
    const id = window.setTimeout(() => api<{ items: Task[]; next_cursor?: string }>(taskQuery(filters))
      .then((payload) => { if (generation === listRequestRef.current) { setRecent(payload.items); setNextCursor(payload.next_cursor); setStale(false) } })
      .catch((err) => { if (generation === listRequestRef.current) { setError(errorMessage(err)); setStale(true) } }).finally(() => { if (generation === listRequestRef.current) setListLoading(false) }), 200)
    return () => window.clearTimeout(id)
  }, [filters, taskCenterOpen])

  useEffect(() => { if (task) headingRef.current?.focus({ preventScroll: true }) }, [task?.task_id])

  useEffect(() => {
    if (!task || terminal.has(task.status)) return
    let stopped = false; let timer = 0
    const refresh = async () => {
      if (pollInFlightRef.current) return
      pollInFlightRef.current = true
      try { const next = await api<Task>(`/api/v1/tasks/${task.task_id}`); if (!stopped) { setTask(next); setRecent((items) => items.map((item) => item.task_id === next.task_id ? next : item)); setStale(false) } }
      catch (err) { if (!stopped) { setError(errorMessage(err)); setStale(true) } }
      finally { pollInFlightRef.current = false; const age = Date.now() - Date.parse(task.created_at); const delay = globalThis.document.hidden ? 10000 : age > 120000 ? 5000 : 1200; if (!stopped) timer = window.setTimeout(refresh, delay) }
    }
    const visible = () => { if (!globalThis.document.hidden) { window.clearTimeout(timer); refresh() } }
    timer = window.setTimeout(refresh, 500); globalThis.document.addEventListener('visibilitychange', visible)
    return () => { stopped = true; window.clearTimeout(timer); globalThis.document.removeEventListener('visibilitychange', visible) }
  }, [task?.task_id, task?.status])

  useEffect(() => {
    if (!task) { setEvents([]); return }
    let stopped = false; let timer = 0
    const refresh = async () => { try { const payload = await api<{ items: TaskEvent[] }>(`/api/v1/tasks/${task.task_id}/events?limit=500`); if (!stopped) setEvents((old) => payload.items.length >= old.length ? payload.items : old) } catch { /* task polling reports network state */ } finally { if (!stopped && !terminal.has(task.status)) timer = window.setTimeout(refresh, globalThis.document.hidden ? 5000 : 1500) } }
    refresh()
    return () => { stopped = true; window.clearTimeout(timer) }
  }, [task?.task_id, task?.status])

  const showTaskCenter = () => {
    setTask(null); setTaskCenterOpen(true); setActiveTab('overview'); setError('')
    const url = new URL(filterUrl(filters), window.location.origin)
    url.searchParams.set('view', 'tasks')
    window.history.pushState({}, '', url.pathname + url.search)
  }
  const showCreation = () => {
    setTask(null); setTaskCenterOpen(false); setError('')
    window.history.pushState({}, '', '/')
  }
  const openTask = (item: Task) => { setTask(item); setActiveTab('overview'); setError(''); window.history.pushState({}, '', `/tasks/${item.task_id}`); window.setTimeout(() => headingRef.current?.focus({ preventScroll: true }), 0) }
  const retryTask = async () => { if (!task) return; try { const created = await api<SubmittedTask>(`/api/v1/tasks/${task.task_id}/retry`, { method: 'POST' }); const next = await api<Task>(`/api/v1/tasks/${created.task_id}`); setRecent((items) => [next, ...items.filter((item) => item.task_id !== next.task_id)]); openTask(next) } catch (err) { setError(errorMessage(err)) } }
  const cancelTask = async () => { if (!task) return; try { setTask(await api<Task>(`/api/v1/tasks/${task.task_id}/cancel`, { method: 'POST' })) } catch (err) { setError(errorMessage(err)) } }
  const deleteTask = async () => { if (!task) return; if (!window.confirm(`确定删除任务「${taskFilename(task)}」？此操作不可撤销。`)) return; try { await api<void>(`/api/v1/tasks/${task.task_id}`, { method: 'DELETE' }); setTask(null); setTaskCenterOpen(true); setEvents([]); const listUrl = new URL(filterUrl(filters), window.location.origin); listUrl.searchParams.set('view', 'tasks'); window.history.pushState({}, '', listUrl.pathname + listUrl.search); setRecent((items) => items.filter((item) => item.task_id !== task.task_id)) } catch (err) { setError(errorMessage(err)) } }

  const document = useMemo(() => documentOf(task), [task])
  const choose = (candidate?: File) => { if (!candidate) return; const suffix = `.${candidate.name.split('.').pop()?.toLowerCase()}`; const maxBytes = capabilities?.max_upload_bytes_by_suffix?.[suffix] ?? capabilities?.max_upload_bytes; if (capabilities && (!capabilities.allowed_suffixes.includes(suffix) || candidate.size > maxBytes!)) { setError(candidate.size > maxBytes! ? `文件超过 ${fileSize(maxBytes!)} 上限` : `不支持 ${suffix} 文件`); return } setFile(candidate); setMediaOptions(defaultMediaOptions); setError('') }
  const clearFile = () => { setFile(null); if (inputRef.current) inputRef.current.value = '' }
  const submit = async (event: FormEvent) => {
    event.preventDefault(); if (!file) return setError('请先选择一个文件')
    setSubmitting(true); setUploadProgress(0); setError('')
    try {
      const form = new FormData(); form.append('file', file); form.append('parse_mode', parseMode); if (goal.trim()) form.append('goal', goal.trim())
      appendMediaOptions(form, file.name, mediaOptions)
      const created = await upload(form, setUploadProgress, (xhr) => { uploadRef.current = xhr })
      const createdTask = await api<Task>(`/api/v1/tasks/${created.task_id}`)
      openTask(createdTask); setRecent((items) => [createdTask, ...items.filter((item) => item.task_id !== createdTask.task_id)])
    } catch (err) { setError(errorMessage(err)) } finally { setSubmitting(false); setUploadProgress(0); uploadRef.current = null }
  }
  const onDrop = (event: DragEvent<HTMLDivElement>) => { event.preventDefault(); choose(event.dataTransfer.files[0]) }
  const openFilePicker = () => inputRef.current?.click()
  const onDropzoneKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); openFilePicker() }
  }
  const plans = (task?.plan?.steps as Json[] | undefined) || []
  const tables = (document?.tables as Json[] | undefined) || []
  const representations = representationsOf(document)
  const artifacts = useMemo(() => artifactsOf(task), [task])
  const fileId = task?.file_id
  const loadMore = async () => { if (!nextCursor) return; const generation = listRequestRef.current; try { const payload = await api<{ items: Task[]; next_cursor?: string }>(taskQuery(filters, nextCursor)); if (generation === listRequestRef.current) { setRecent((items) => [...items, ...payload.items.filter((item) => !items.some((existing) => existing.task_id === item.task_id))]); setNextCursor(payload.next_cursor) } } catch (err) { if (generation === listRequestRef.current) { setError(errorMessage(err)); setStale(true) } } }

  return <main className={`app-shell product-shell ${task || taskLoading ? 'result-view' : taskCenterOpen ? 'tasks-view' : 'creation-view'}`}>
    <a className="skip-to-workspace" href="#workspace">跳到工作区</a>
    <header className="app-header">
      <a className="brand-lockup" href="/" onClick={(event) => { if (!event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) { event.preventDefault(); showCreation() } }} aria-label="ParseFlow 首页">
        <span className="brand-mark" aria-hidden="true">✦</span>
        <span className="brand-copy"><strong translate="no">ParseFlow</strong><small>文档解析工作台</small></span>
      </a>
      <nav className="header-actions" aria-label="工作台导航">
        <button type="button" aria-current={!task && !taskCenterOpen ? 'page' : undefined} onClick={showCreation}>新建解析</button>
        <button type="button" aria-current={taskCenterOpen || task ? 'page' : undefined} onClick={showTaskCenter}>任务中心</button>
        <span className={`service ${stale ? 'stale' : ''}`} role="status"><i aria-hidden="true" />{stale ? '连接中断' : '服务就绪'}</span>
      </nav>
    </header>
    <div className="page-heading"><h1>{task || taskLoading ? '解析结果' : taskCenterOpen ? '任务中心' : '把文档，变成可用的内容。'}</h1><p>{task || taskLoading ? '查看提取内容，对照原图校对，下载完整结果。' : taskCenterOpen ? '查找已提交的文件，继续查看、校对和下载。' : '从 PDF、Office 和图片中提取文字、表格与图片，集中查看每一份结果。'}</p></div>
    <section id="workspace" tabIndex={-1} className={`workspace-grid service-workspace ${task ? 'task-active' : ''}`}>
      {taskLoading && <section className="content-panel" role="status" aria-live="polite"><h2>正在读取解析结果…</h2><p>正在加载任务信息和已保存的内容。</p></section>}
      {!taskLoading && (!taskCenterOpen || task) && <aside className="upload-panel"><details className="creation-panel" open={!task}><summary>新建解析任务</summary><h2>开始解析</h2><p className="creation-description">选择文件和解析方式，提取可查看、可下载的内容。</p><form onSubmit={submit}>
        <div className={`dropzone ${file ? 'has-file' : ''}`} role="button" tabIndex={0} aria-label="选择要解析的文件" onDrop={onDrop} onDragOver={(event) => event.preventDefault()} onClick={openFilePicker} onKeyDown={onDropzoneKeyDown}>
          <input ref={inputRef} type="file" onChange={(event: ChangeEvent<HTMLInputElement>) => choose(event.target.files?.[0])} hidden />
          <span className="upload-icon" aria-hidden="true">↑</span><strong>{file ? file.name : '拖拽文件到这里'}</strong><small>{file ? `${file.type || '未知类型'} · ${fileSize(file.size)}` : capabilities ? `PDF · Office · 图片 · 文本 · 音视频等 ${capabilities.allowed_suffixes.length} 种格式` : '正在读取服务端上传能力…'}</small>{!file && <em className="dropzone-browse">点击浏览文件 <i>·</i> 最大 {capabilities ? fileSize(capabilities.max_upload_bytes) : '—'}{capabilities?.max_upload_bytes_by_suffix?.['.mp4'] && capabilities.max_upload_bytes_by_suffix['.mp4'] !== capabilities.max_upload_bytes ? `，视频 ${fileSize(capabilities.max_upload_bytes_by_suffix['.mp4'])}` : ''}</em>}
        </div>
        {file && <div className="selected-file"><span><strong>已选择文件</strong><small>{file.name}</small></span><button type="button" onClick={clearFile} aria-label="移除已选择的文件">移除</button></div>}
        <div className="creation-action-row"><ParseModeSelector value={parseMode} onChange={setParseMode} open={parseMenuOpen} setOpen={setParseMenuOpen} enhancedAvailable={capabilities?.parse_modes ? capabilities.parse_modes.includes('enhanced') : true} /><button className="primary" disabled={submitting || !file}>{submitting ? '正在创建任务…' : '开始智能解析'}</button></div>
        <details className="upload-options"><summary>更多设置与支持格式</summary>{file && mediaKind(file.name) && <MediaUploadOptions kind={mediaKind(file.name)!} value={mediaOptions} onChange={setMediaOptions} />}<SupportedFormats /><label>解析目标 <span>可选</span><textarea value={goal} onChange={(event) => setGoal(event.target.value)} placeholder="例如：提取表格并输出 Markdown" rows={3} /></label></details>
        {error && <p className="error" role="alert" tabIndex={-1} ref={errorRef}>{error}</p>}
        {submitting && <div className="upload-progress" role="status" aria-live="polite"><progress max="100" value={uploadProgress} /><span>上传 {uploadProgress}%</span><button type="button" onClick={() => uploadRef.current?.abort()}>取消上传</button></div>}
      </form>
      <div className="hint"><strong>自动规划</strong><p>系统根据文件类型选择已注册的解析能力；复杂 RTF、旧版 Office 等会自动走增强处理路径。</p></div></details></aside>}
      {!taskLoading && !task && !taskCenterOpen && <aside className="processing-guide" aria-labelledby="processing-guide-title"><h2 id="processing-guide-title">解析流程</h2><ol><li><strong>上传与选择</strong><p>根据文件类型选择普通解析或 OCR 增强解析。</p></li><li><strong>提取与保存</strong><p>提取文字、表格和图片，完整结果保存为文件。</p></li><li><strong>校对与下载</strong><p>查看解析内容，在 OCR 校对中对照原图，下载所需产物。</p></li></ol></aside>}
      {(task || taskCenterOpen) && <section className="content-panel">{task ? <TaskView task={task} headingRef={headingRef} events={events} document={document} fileId={fileId} plans={plans} tables={tables} representations={representations} artifacts={artifacts} activeTab={activeTab} setActiveTab={setActiveTab} onCancel={cancelTask} onRetry={retryTask} onDelete={deleteTask} backToList={showTaskCenter} /> : <TaskCenter recent={recent} open={openTask} filters={filters} setFilters={setFilters} nextCursor={nextCursor} loadMore={loadMore} loading={listLoading} loadError={stale ? error : undefined} />}</section>}
    </section>
    <footer className="product-footer"><span translate="no">ParseFlow</span><span>v{appVersion}</span></footer>
  </main>
}

export function ParseModeSelector({ value, onChange, open, setOpen, enhancedAvailable }: { value: ParseMode; onChange: (mode: ParseMode) => void; open: boolean; setOpen: (open: boolean) => void; enhancedAvailable: boolean }) {
  const triggerRef = useRef<HTMLButtonElement>(null)
  const optionRefs = useRef<(HTMLButtonElement | null)[]>([])
  const pendingFocusRef = useRef<number | null>(null)
  const current = parseModeOptions.find((option) => option.value === value) || parseModeOptions[0]
  const close = (restoreFocus = true) => { setOpen(false); if (restoreFocus) triggerRef.current?.focus() }
  const select = (mode: ParseMode) => { onChange(mode); close() }
  // Only enabled options participate in keyboard traversal.
  const focusableOptions = () => (optionRefs.current.filter((node): node is HTMLButtonElement => node !== null && !node.disabled))
  const focusOption = (index: number) => { const options = focusableOptions(); if (!options.length) return; options[(index + options.length) % options.length]?.focus() }
  const currentIndex = () => { const options = focusableOptions(); const found = options.findIndex((node) => node.getAttribute('data-mode') === value); return found < 0 ? 0 : found }
  const openAndFocus = (index: number) => { pendingFocusRef.current = index; setOpen(true) }
  // Focus the requested option once the listbox has actually rendered.
  useEffect(() => { if (open && pendingFocusRef.current !== null) { focusOption(pendingFocusRef.current); pendingFocusRef.current = null } }, [open])
  // Keyboard model for aria-haspopup="listbox": open with ArrowDown/ArrowUp/Enter/Space,
  // move with arrows and Home/End, close with Escape or Tab, and always restore focus
  // to the trigger so keyboard users are not dropped into the document.
  const onTriggerKeyDown = (event: KeyboardEvent<HTMLButtonElement>) => {
    if (event.key === 'Escape' && open) { event.preventDefault(); close(); return }
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp' || event.key === 'Enter' || event.key === ' ') {
      event.preventDefault()
      openAndFocus(currentIndex())
    }
  }
  const onMenuKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key === 'Escape') { event.preventDefault(); close(); return }
    if (event.key === 'Tab') { close(); return }
    const options = focusableOptions()
    const index = options.indexOf(document.activeElement as HTMLButtonElement)
    if (event.key === 'ArrowDown') { event.preventDefault(); focusOption(index + 1) }
    else if (event.key === 'ArrowUp') { event.preventDefault(); focusOption(index - 1) }
    else if (event.key === 'Home') { event.preventDefault(); focusOption(0) }
    else if (event.key === 'End') { event.preventDefault(); focusOption(options.length - 1) }
  }
  return <section className="parse-controls" aria-labelledby="parse-controls-title">
    <div className="parse-controls-heading"><h3 id="parse-controls-title">解析方式</h3><span>可选</span></div>
    <div className="parse-selector">
      <button ref={triggerRef} className="parse-selector-trigger" type="button" aria-haspopup="listbox" aria-expanded={open} aria-controls="parse-mode-menu" onClick={() => (open ? close(false) : setOpen(true))} onKeyDown={onTriggerKeyDown}>
        <span className={`parse-mode-glyph ${value}`} aria-hidden="true">{current.glyph}</span>
        <span><strong>{current.label}</strong><small>{current.hint}</small></span>
        <i aria-hidden="true" />
      </button>
      {open && <div id="parse-mode-menu" className="parse-selector-menu" role="listbox" aria-label="解析模式" onKeyDown={onMenuKeyDown}>
        {parseModeOptions.map((option, index) => { const disabled = option.value === 'enhanced' && !enhancedAvailable; return <button key={option.value} ref={(node) => { optionRefs.current[index] = node }} data-mode={option.value} type="button" role="option" tabIndex={-1} disabled={disabled} aria-selected={value === option.value} onClick={() => select(option.value)}>
          <span className={`parse-mode-glyph ${option.value}`} aria-hidden="true">{option.glyph}</span>
          <span><strong>{option.label}</strong><small>{option.hint}</small></span>
          {value === option.value && <b>✓</b>}
        </button> })}
      </div>}
    </div>
  </section>
}

export function MediaUploadOptions({ kind, value, onChange }: { kind: 'audio' | 'video'; value: MediaOptions; onChange: (value: MediaOptions) => void }) {
  const update = <K extends keyof MediaOptions>(key: K, next: MediaOptions[K]) => onChange({ ...value, [key]: next })
  return <fieldset className="media-upload-options"><legend>{kind === 'video' ? '视频处理设置' : '音频处理设置'}</legend><p id="media-options-description">{kind === 'video' ? '默认提取已有文本字幕，不生成音频文件。' : '默认生成标准音频文件。'}当前不执行语音转写（ASR）、抽帧或画面识别。</p><div className="media-options-grid">
    <label>音轨处理<ServiceSelect label="音轨处理" name="media_audio_mode" value={value.audioMode} onValueChange={(next) => update('audioMode', next as MediaOptions['audioMode'])} descriptionId="media-options-description" options={[{value: 'auto', label: `自动（${kind === 'video' ? '不生成音频' : '生成标准音频'}）`}, {value: 'skip', label: '跳过音轨处理'}, {value: 'normalize', label: '生成标准音频'}]} /></label>
    <label>字幕处理<ServiceSelect label="字幕处理" name="media_subtitle_mode" value={value.subtitleMode} onValueChange={(next) => update('subtitleMode', next as MediaOptions['subtitleMode'])} options={[{value: 'auto', label: '自动提取可用文本字幕'}, {value: 'skip', label: '跳过字幕处理'}, {value: 'extract', label: '提取指定或可用字幕'}]} /></label>
    <label>音轨编号 <span>可选</span><input name="audio_stream_index" type="number" min="0" step="1" inputMode="numeric" autoComplete="off" disabled={value.audioMode === 'skip'} value={value.audioIndex} onChange={(event) => update('audioIndex', event.target.value)} placeholder="例如：0…" /></label>
    <label>字幕轨编号 <span>可选</span><input name="subtitle_stream_index" type="number" min="0" step="1" inputMode="numeric" autoComplete="off" disabled={value.subtitleMode === 'skip'} value={value.subtitleIndex} onChange={(event) => update('subtitleIndex', event.target.value)} placeholder="例如：2…" /></label>
    <label className="media-language-option">字幕语言 <span>可选</span><input name="subtitle_language" maxLength={32} autoComplete="off" spellCheck={false} disabled={value.subtitleMode === 'skip'} value={value.subtitleLanguage} onChange={(event) => update('subtitleLanguage', event.target.value)} placeholder="例如：zh、zho、en…" /></label>
  </div><small>编号使用媒体轨道索引，从 0 开始；留空由系统选择。字幕语言填写轨道语言标记。</small></fieldset>
}

function SupportedFormats() {
  const formats = [
    ['文档', 'PDF · DOC · DOCX · RTF'],
    ['表格', 'XLS · XLSX · XLSM · CSV · TSV'],
    ['演示', 'PPT · PPTX'],
    ['文本与数据', 'TXT · MD · MARKDOWN · HTML · HTM · XML · JSON · YAML · YML · INI · CFG · CONF · LOG · SQL · JS · TS · CSS'],
    ['图片 OCR', 'PNG · JPG · JPEG · WEBP · BMP · TIF · TIFF'],
    ['音频', 'MP3 · WAV · M4A · AAC · FLAC · OGG'],
    ['视频', 'MP4 · MOV · MKV · AVI · WEBM'],
  ]
  return <section className="formats-guide" aria-labelledby="formats-title"><div className="formats-heading"><div><h3 id="formats-title">支持的文件格式</h3></div><span>40+ 种</span></div><div className="format-list">{formats.map(([category, extensions]) => <div className="format-item" key={category}><strong>{category}</strong><span>{extensions}</span></div>)}</div><p className="formats-note">系统会根据文件类型自动选择合适的解析或预处理流程。</p></section>
}
export function TaskCenter({ recent, open, filters, setFilters, nextCursor, loadMore, loading = false, loadError }: { recent: Task[]; open: (task: Task) => void; filters: Filters; setFilters: (filters: Filters) => void; nextCursor?: string; loadMore: () => void; loading?: boolean; loadError?: string }) {
  const update = (key: keyof Filters, value: string) => setFilters({ ...filters, [key]: value })
  const activeFilterCount = Object.values(filters).filter(Boolean).length
  const [advancedOpen, setAdvancedOpen] = useState(false)
  const advancedFilterCount = [filters.fileType, filters.provider, filters.errorCode, filters.createdAfter, filters.createdBefore].filter(Boolean).length
  const filterNames: Record<keyof Filters, string> = {query: "搜索", status: "状态", fileType: "文件类型", provider: "Provider", errorCode: "错误码", createdAfter: "开始日期", createdBefore: "结束日期"}
  return <div className="task-center">
    <div className="task-center-heading"><div><h2>任务记录</h2><p className="section-description">选择一项任务，查看解析结果。</p></div><button className="clear-filters" type="button" disabled={!activeFilterCount} onClick={() => setFilters(emptyFilters)}><span aria-hidden="true">×</span> 清除筛选{activeFilterCount ? ` (${activeFilterCount})` : ""}</button></div>
    <div className="task-filters">
      <label>搜索<input value={filters.query} onChange={(e) => update("query", e.target.value)} placeholder="文件名、任务或业务 ID" /></label>
      <label>状态<ServiceSelect label="状态" value={filters.status} onValueChange={(next) => update("status", next)} options={[{value: "", label: "全部"}, ...Object.entries(statusLabels).map(([value, label]) => ({value, label}))]} /></label>
      <button className="filters-toggle" type="button" aria-expanded={advancedOpen} aria-controls="advanced-filters" onClick={() => setAdvancedOpen((value) => !value)}>{advancedOpen ? "收起高级筛选" : "更多筛选"}{advancedFilterCount ? ` (${advancedFilterCount})` : ""}</button>
      <div id="advanced-filters" className={`filter-advanced ${advancedOpen ? "open" : ""}`}>
        <label>文件类型<input value={filters.fileType} onChange={(e) => update("fileType", e.target.value)} placeholder="pdf" /></label>
        <label>Provider<input value={filters.provider} onChange={(e) => update("provider", e.target.value)} /></label>
        <label>错误码<input value={filters.errorCode} onChange={(e) => update("errorCode", e.target.value)} /></label>
        <label>开始日期<input type="datetime-local" value={filters.createdAfter} onChange={(e) => update("createdAfter", e.target.value)} /></label>
        <label>结束日期<input type="datetime-local" value={filters.createdBefore} onChange={(e) => update("createdBefore", e.target.value)} /></label>
      </div>
    </div>
    {activeFilterCount > 0 && <div className="active-filter-tags" aria-label="当前筛选">{(Object.entries(filters) as [keyof Filters, string][]).filter(([, value]) => value).map(([key, value]) => <button type="button" key={key} onClick={() => update(key, "")} aria-label={`移除${filterNames[key]}筛选`}>{filterNames[key]} {key === "status" ? statusLabels[value as TaskStatus] || value : value}<span aria-hidden="true">×</span></button>)}</div>}
    {loading && recent.length === 0 ? <div className="empty" role="status">正在读取任务记录…</div> : loadError && recent.length === 0 ? <div className="failure" role="alert"><strong>任务记录暂时无法读取</strong><p>{loadError}</p><button type="button" onClick={() => setFilters({...filters})}>重新读取</button></div> : recent.length ? <div className="recent"><div className="task-list-labels" aria-hidden="true"><span>文件</span><span>任务状态</span><span>操作</span></div>{recent.map((item) => <button className="task-row" key={item.task_id} onClick={() => open(item)}>
      <span className="file-symbol" aria-hidden="true">{taskFilename(item).split(".").at(-1)?.slice(0, 4).toUpperCase() || "FILE"}</span>
      <span className="task-row-copy"><strong>{taskFilename(item)}</strong><small><time dateTime={item.created_at}>{formatDate(item.created_at)}</time><span className="task-row-id">{item.task_id.slice(0, 13)}…</span></small></span>
      <span className="task-row-status"><em className={`badge ${item.status}`}>{statusLabels[item.status]}</em></span><span className="task-row-open" aria-hidden="true">查看</span>
    </button>)}{nextCursor && <button className="load-more" onClick={loadMore}>加载更多</button>}</div> : <div className="empty"><div className="empty-icon" aria-hidden="true">⌕</div><h3>没有符合条件的任务</h3><p>调整筛选条件或上传新文件。</p></div>}
  </div>
}

export function TaskView({ task, headingRef, events, document, fileId, plans, tables, representations, artifacts, activeTab, setActiveTab, onCancel, onRetry, onDelete, backToList }: { task: Task; headingRef: { current: HTMLHeadingElement | null }; events: TaskEvent[]; document?: Json; fileId?: string; plans: Json[]; tables: Json[]; representations: Json; artifacts: Artifact[]; activeTab: string; setActiveTab: (tab: never) => void; onCancel: () => void; onRetry: () => void; onDelete: () => void; backToList: () => void }) {
  const [timelineExpanded, setTimelineExpanded] = useState(false)
  const artifactCount = task.result?.result_ref?.artifact_count ?? artifacts.length
  const tabs = [
    ['overview', '概览'],
    ...(mediaOf(document)?.subtitle_available === true ? [['timeline', '字幕时间轴']] : []),
    ...(representations.plain_text ? [['text', '正文']] : []),
    ...(tables.length ? [['tables', `表格 ${tables.length}`]] : []),
    ...(representations.markdown ? [['markdown', 'Markdown']] : []),
    ...(hasOcrOverlay(document, artifacts) ? [['ocr', 'OCR 校对']] : []),
    ...(representations.html ? [['html', 'HTML 预览']] : []),
    ...(document || task.result?.result_ref ? [['json', '结构化 JSON']] : []),
    ...(artifactCount ? [['artifacts', `产物 ${artifactCount}`]] : []),
    ['details', '执行详情'],
  ] as [string, string][]
  const duration = taskDuration(task)
  const durationLabel = terminal.has(task.status) ? '整体执行时间' : '已用时间'
  const onTabKey = (event: KeyboardEvent<HTMLElement>) => { const keys = ['ArrowLeft','ArrowRight','Home','End']; if (!keys.includes(event.key)) return; event.preventDefault(); const current = tabs.findIndex(([key]) => key === activeTab); const next = event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1 : (current + (event.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length; setActiveTab(tabs[next][0] as never); (event.currentTarget.querySelectorAll('button')[next] as HTMLButtonElement)?.focus() }
  const selectTab = (key: string) => { setActiveTab(key as never); const url = new URL(window.location.href); if (key === 'overview') url.searchParams.delete('tab'); else url.searchParams.set('tab', key); window.history.replaceState({}, '', url) }
  const visibleEvents = terminal.has(task.status) && !timelineExpanded && events.length > 3 ? events.slice(-3).reverse() : events
  const primaryAction = hasOcrOverlay(document, artifacts) ? { label: '进入 OCR 校对', action: () => setActiveTab('ocr' as never) } : artifactCount ? { label: `查看产物 ${artifactCount}`, action: () => setActiveTab('artifacts' as never) } : task.status === 'partial' ? { label: '查看可用结果', action: () => setActiveTab('overview' as never) } : terminal.has(task.status) ? { label: '重试任务', action: onRetry } : null
  return <><span className="sr-only" role="status" aria-live="polite">任务状态：{statusLabels[task.status]}</span><div className="task-detail-toolbar"><button className="back-to-list" type="button" onClick={backToList}>← 返回任务列表</button><div className="task-actions">{primaryAction && <button className="task-primary-action" type="button" onClick={primaryAction.action}>{primaryAction.label}</button>}{!terminal.has(task.status) && <button type="button" onClick={onCancel}>取消任务</button>}{terminal.has(task.status) && <button type="button" onClick={onRetry}>重试</button>}{terminal.has(task.status) && <button type="button" onClick={onDelete}>删除</button>}</div></div><div className="task-heading"><div><p className="eyebrow">任务 {task.task_id}</p><h2 ref={headingRef} tabIndex={-1}>{statusLabels[task.status]}</h2><p className="task-file-name">{taskFilename(task)}</p><p className="task-subline">{task.data_id ? `业务标识：${task.data_id} · ` : `创建于 ${formatDate(task.created_at)} · `}<strong>{durationLabel} {duration}</strong></p></div></div>
   <span className="sr-only" role="status" aria-live="polite">{events.length ? `最新事件：${events.at(-1)?.message || events.at(-1)?.type}` : ''}</span><details className="execution-disclosure" open={!terminal.has(task.status)}><summary>执行过程与解析步骤</summary><section className="timeline-wrap"><div className="timeline-heading"><div><strong>执行过程</strong><span>{events.length ? `${events.length} 个事件` : '正在读取事件'}</span></div>{terminal.has(task.status) && events.length > 3 && <button type="button" onClick={() => setTimelineExpanded((expanded) => !expanded)}>{timelineExpanded ? '收起事件' : `展开全部 ${events.length} 个事件`}</button>}</div><div className="timeline" tabIndex={0} role="region" aria-label="任务执行时间线">{visibleEvents.length ? visibleEvents.map((event, index) => <Timeline key={event.sequence} label={`${formatDate(event.at)} · ${event.message || event.type}`} state={index === visibleEvents.length - 1 && !terminal.has(task.status) ? 'current' : 'done'} />) : <Timeline label="正在读取任务时间线" state="current" />}</div></section>
  {plans.length > 0 && <div className="plan-card"><p className="card-label">解析步骤</p>{plans.map((step, index) => <div className="plan-step" key={String(step.step_id)}><b>{index + 1}</b><div><strong>{String(step.skill_name)}</strong><p>{String(step.reason)}</p></div><span className={`badge ${String(step.status)}`}>{stepLabel(String(step.status))}</span></div>)}</div>}
  </details>
   {(['failed','partial','cancelled','interrupted'] as TaskStatus[]).includes(task.status) && <div className="failure" role="status"><strong>{task.status === 'failed' ? '任务未完成' : task.status === 'partial' ? '任务部分完成' : task.status === 'cancelled' ? '任务已取消' : '任务被服务重启中断'}</strong><p>{String(task.error?.message || (task.result?.error as Json | undefined)?.message || (task.status === 'partial' ? '部分内容可用，请查看警告和产物。' : '可以重试任务或查看执行详情。'))}</p></div>}
  <ResultAccess task={task} document={document} />
  <nav className="tabs" role="tablist" aria-label="解析结果视图" onKeyDown={onTabKey}>{tabs.map(([key, label]) => <button key={key} id={`tab-${key}`} role="tab" tabIndex={activeTab === key ? 0 : -1} aria-selected={activeTab === key} aria-controls="result-panel" className={activeTab === key ? 'active' : ''} onClick={() => selectTab(key)}>{label}</button>)}</nav>
  <div id="result-panel" role="tabpanel" tabIndex={0} aria-labelledby={`tab-${activeTab}`}><ResultTab tab={activeTab} task={task} document={document} fileId={fileId} tables={tables} representations={representations} artifacts={artifacts} onShowArtifacts={() => selectTab('artifacts')} /></div>
  </>
}
function Timeline({ label, state }: { label: string; state: string }) { return <div className={`timeline-item ${state}`}><i>{state === 'done' ? '✓' : ''}</i><span>{label}</span></div> }
function CopyButton({ text }: { text: string }) {
 const [copied, setCopied] = useState(false)
 const copy = async () => {
  try {
   await navigator.clipboard.writeText(text)
   setCopied(true)
   window.setTimeout(() => setCopied(false), 1800)
  } catch { window.prompt('请复制以下解析结果：', text) }
 }
 return <div className="result-actions"><button type="button" className="copy-result" onClick={copy}>{copied ? '已复制 ✓' : '复制结果'}</button><span className="sr-only" role="status" aria-live="polite">{copied ? '解析结果已复制到剪贴板' : ''}</span></div>
}
function ArtifactItem({ artifact, taskId, index }: { artifact: Artifact; taskId: string; index: number }) {
 const filename = artifact.filename || `产物 ${index + 1}`
 const downloadUrl = artifact.download_url || `/api/v1/tasks/${encodeURIComponent(taskId)}/artifacts/${encodeURIComponent(artifact.artifact_id)}`
 const image = artifact.content_type?.startsWith('image/')
 return <div className={`artifact ${image ? 'image-artifact' : ''}`}>{image ? <img src={downloadUrl} loading="lazy" alt={`${filename} 预览`} /> : <span aria-hidden="true">⌁</span>}<div><strong>{filename}</strong><small>{artifact.kind === 'export' ? '结果导出' : artifact.kind || '文件产物'}{artifact.size_bytes ? ` · ${fileSize(artifact.size_bytes)}` : ''}</small></div><a href={downloadUrl} download={filename}>下载</a></div>
}
export function ArtifactDirectory({ taskId, initial, total, directoryUrl }: { taskId: string; initial: Artifact[]; total?: number; directoryUrl?: string }) {
  const [items, setItems] = useState(initial)
  const [nextOffset, setNextOffset] = useState<number | null>(directoryUrl && total !== undefined && total > initial.length ? initial.length : null)
  const [requestOffset, setRequestOffset] = useState<number | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => {
    if (requestOffset === null || !directoryUrl) return
    const controller = new AbortController()
    setLoading(true); setError('')
    const separator = directoryUrl.includes('?') ? '&' : '?'
    api<{ artifacts: Artifact[]; next_offset: number | null }>(`${directoryUrl}${separator}offset=${requestOffset}&limit=100`, { signal: controller.signal })
      .then((page) => {
        if (controller.signal.aborted) return
        setItems((current) => { const ids = new Set(current.map((item) => item.artifact_id)); return [...current, ...page.artifacts.filter((item) => { if (ids.has(item.artifact_id)) return false; ids.add(item.artifact_id); return true })] })
        setNextOffset(page.next_offset !== null && page.next_offset > requestOffset ? page.next_offset : null)
      })
      .catch((reason) => { if (!controller.signal.aborted) setError(errorMessage(reason)) })
      .finally(() => { if (!controller.signal.aborted) { setLoading(false); setRequestOffset(null) } })
    return () => controller.abort()
  }, [directoryUrl, requestOffset])
  return <section className="artifact-directory" aria-label="产物目录"><div className="artifacts">{items.length ? items.map((artifact, index) => <ArtifactItem key={artifact.artifact_id} artifact={artifact} taskId={taskId} index={index} />) : nextOffset === null ? <NoContent text="当前结果没有可下载的 artifact。" /> : null}</div>{directoryUrl && total !== undefined && <p className="artifact-directory-status" aria-live="polite">已显示 {new Intl.NumberFormat('zh-CN').format(items.length)} / {new Intl.NumberFormat('zh-CN').format(total)} 个产物{loading ? '，正在加载…' : ''}</p>}{error && <p role="alert">产物读取失败：{error}</p>}{nextOffset !== null && <button className="result-unit-toggle" type="button" disabled={loading} onClick={() => { setLoading(true); setRequestOffset(nextOffset) }}>{loading ? '正在加载产物…' : error ? '重试加载产物' : '加载更多产物'}</button>}</section>
}

function JsonView({ text, label }: { text: string; label: string }) { const [query, setQuery] = useState(''); const shown = query ? text.split('\n').filter((line) => line.toLowerCase().includes(query.toLowerCase())).join('\n') || '没有匹配内容' : text; return <div className="json-view"><div className="result-actions"><label>{label}搜索<input value={query} onChange={(event) => setQuery(event.target.value)} /></label><CopyButton text={text} /></div><details open><summary>{label}</summary><pre className="json">{shown}</pre></details></div> }
function ResultTab({ tab, task, document, fileId: _fileId, tables, representations, artifacts, onShowArtifacts }: { tab: string; task: Task; document?: Json; fileId?: string; tables: Json[]; representations: Json; artifacts: Artifact[]; onShowArtifacts: () => void }) {
  const workbook = (document?.metadata as Json | undefined)?.excel_storage as Json | undefined
  const hasStoredWorkbook = ['workbook.sqlite', 'workbook/manifest.json'].includes(String(workbook?.filename)) || tables.some(storedSpreadsheet)
  const previewTruncated = hasStoredWorkbook && tables.some((table) => table.preview_truncated === true)
  const previewHint = !task.result?.result_ref && !(document?.metadata as Json | undefined)?.result_storage && previewTruncated && <p className="spreadsheet-preview-note" role="note">这里只显示工作簿预览。{artifacts.length ? <button type="button" onClick={onShowArtifacts}>在产物中下载完整工作表</button> : '完整数据请下载工作表文件。'}</p>
 const plainText = String(representations.plain_text || '当前结果没有可用的纯文本表示。')
 const markdown = tab === 'markdown' ? String(representations.markdown || '当前结果没有可用的 Markdown 表示。') : ''
 const details = tab === 'details' ? JSON.stringify({ plan: task.plan, error: task.error, warnings: task.warnings, result: task.result }, null, 2) : ''
 const structured = tab === 'json' ? JSON.stringify(document || task, null, 2) : ''
 if (tab === 'timeline') return <MediaTimeline key={task.task_id} taskId={task.task_id} />
 if (tab === 'overview' && mediaOf(document)) return <MediaSummary media={mediaOf(document)!} />
 if (tab === 'overview') { const quality = task.result?.quality || {}; const provenance = task.result?.provenance || {}; const providers = Array.isArray(provenance.provider_chain) ? provenance.provider_chain.join(' → ') : '未知'; return <div className="overview"><Stat label="文档类型" value={String(document?.document_type || '等待结果')} /><Stat label="输入分类" value={String(quality.input_classification || '未知')} /><Stat label="表格" value={String(quality.tables ?? tables.length)} /><Stat label="图片" value={String(quality.images ?? ((document?.images as Json[] | undefined)?.length || 0))} /><Stat label="Provider 链路" value={providers} /><Stat label="截断" value={quality.truncated ? '是' : '否'} /><section><h3>解析摘要</h3><p>{plainText.slice(0, 600)}</p></section></div> }
 if (tab === 'text') return <>{previewHint}<CopyButton text={plainText} /><pre className="text-preview">{plainText}</pre></>
 if (tab === 'markdown') return <>{previewHint}<CopyButton text={markdown} /><pre className="text-preview markdown">{markdown}</pre></>
 if (tab === 'ocr') return <OcrProofing document={document} taskId={task.task_id} artifacts={artifacts} />
 if (tab === 'html') return representations.html ? <iframe className="html-preview" title="HTML 内容预览" sandbox="" srcDoc={String(representations.html)} /> : <NoContent text="当前结果没有可用的 HTML 表示。" />
 if (tab === 'tables') return <div className="tables">{tables.length ? tables.some(storedSpreadsheet) ? <><SpreadsheetTables key={task.task_id} taskId={task.task_id} tables={tables.filter(storedSpreadsheet)} artifacts={artifacts} onShowArtifacts={onShowArtifacts} />{tables.filter((table) => !storedSpreadsheet(table)).map((table, index) => <Table key={index} table={table} />)}</> : tables.map((table, index) => <Table key={index} table={table} />) : <NoContent text="当前结果没有可预览的表格。" />}</div>
 if (tab === 'artifacts') return <ArtifactDirectory key={task.task_id} taskId={task.task_id} initial={artifacts} total={task.result?.result_ref?.artifact_count} directoryUrl={task.result?.result_ref?.artifacts_url} />
 if (tab === 'details') return <JsonView text={details} label="执行详情" />
 return <>{task.result?.result_ref && <ResultUnits key={task.task_id} manifestUrl={task.result.result_ref.manifest_url} taskId={task.task_id} />}<JsonView text={structured} label={task.result?.result_ref ? '结构化 JSON 预览' : '结构化 JSON'} /></>
}
export function mediaTimestamp(milliseconds: number): string {
  if (!Number.isFinite(milliseconds) || milliseconds < 0) return '—'
  const value = Math.floor(milliseconds)
  const hours = Math.floor(value / 3600000)
  const minutes = Math.floor(value / 60000) % 60
  const seconds = Math.floor(value / 1000) % 60
  return `${String(hours).padStart(2, '0')}:${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}.${String(value % 1000).padStart(3, '0')}`
}
export function MediaSummary({ media }: { media: Json }) {
  const scopes: Record<string, string> = { metadata_only: '仅媒体信息', subtitles: '已有文本字幕', audio_preparation: '音轨预处理', subtitles_and_audio: '已有文本字幕与音轨预处理' }
  const names: Record<string, string> = { probe: '媒体探测', subtitles: '字幕提取', subtitle: '字幕提取', audio: '音轨处理', audio_normalization: '音轨标准化', normalize: '音轨标准化' }
  const states: Record<string, string> = { success: '已完成', succeeded: '已完成', failed: '失败', skipped: '已跳过', partial: '部分完成', unavailable: '不可用', not_requested: '未请求' }
  const reasons: Record<string, string> = { not_requested: '按本次设置跳过', no_text_subtitle: '没有可用的文本字幕', requested_subtitle_unavailable: '指定的字幕轨不可用', bitmap_subtitle_unsupported: '图片字幕暂不支持文本提取', no_audio_stream: '没有可用音轨', media_output_limit: '输出达到资源预算上限', media_processing_timeout: '处理超过时间预算', provider_unavailable: '处理工具不可用', media_subtitle_empty: '字幕轨没有可提取内容', media_subtitle_limit: '字幕达到提取预算上限' }
  const stages = Array.isArray(media.stages) ? media.stages.filter((item): item is Json => Boolean(item) && typeof item === 'object') : []
  const videos = Array.isArray(media.video_streams) ? media.video_streams.filter((item): item is Json => Boolean(item) && typeof item === 'object') : []
  const firstVideo = videos.find((stream) => Number(stream.width) > 0 && Number(stream.height) > 0)
  const audioCount = Array.isArray(media.audio_streams) ? media.audio_streams.length : 0
  const subtitleCount = Array.isArray(media.subtitle_streams) ? media.subtitle_streams.length : 0
  return <section className="media-summary" aria-labelledby="media-summary-title"><h3 id="media-summary-title">{media.media_type === 'audio' ? '音频处理概览' : '视频处理概览'}</h3><p className="media-scope">本次结果范围：<strong>{scopes[String(media.content_scope)] || '媒体预处理信息'}</strong></p><dl className="media-summary-grid"><div><dt>媒体时长</dt><dd>{typeof media.duration_ms === 'number' ? formatDuration(media.duration_ms) : '未知'}</dd></div><div><dt>容器格式</dt><dd>{String(media.format || '未知')}</dd></div>{media.media_type !== 'audio' && <div><dt>画面尺寸</dt><dd>{firstVideo ? `${firstVideo.width} × ${firstVideo.height}` : '未知'}</dd></div>}<div><dt>音轨</dt><dd>{audioCount} 条{typeof media.selected_audio_stream_index === 'number' ? `，选中索引 ${media.selected_audio_stream_index}` : ''}</dd></div><div><dt>字幕轨</dt><dd>{subtitleCount} 条{typeof media.selected_subtitle_stream_index === 'number' ? `，选中索引 ${media.selected_subtitle_stream_index}` : ''}</dd></div><div><dt>已提取字幕</dt><dd>{new Intl.NumberFormat('zh-CN').format(Number(media.subtitle_count ?? media.subtitle_cue_count) || 0)} 条</dd></div></dl>{stages.length > 0 && <section className="media-stages" aria-label="媒体处理阶段"><h4>各阶段结果</h4><ul>{stages.map((stage, index) => <li key={`${stage.name}-${index}`}><strong>{names[String(stage.name)] || String(stage.name)}</strong><span>{states[String(stage.status)] || String(stage.status)}</span>{Boolean(stage.reason) && <p>{reasons[String(stage.reason)] || String(stage.reason)}</p>}</li>)}</ul></section>}<p className="media-capability-note">未执行语音转写（ASR）、抽帧或画面识别。已有字幕不代表完整语音或画面内容。</p></section>
}
export function MediaTimeline({ taskId }: { taskId: string }) {
  const [cursors, setCursors] = useState<MediaCursor[]>([{ after_ms: 0, after_index: -1 }])
  const [index, setIndex] = useState(0)
  const [page, setPage] = useState<MediaTimelinePage | null>(null)
  const [error, setError] = useState('')
  const [retry, setRetry] = useState(0)
  const cursor = cursors[index]
  useEffect(() => {
    const controller = new AbortController()
    setPage(null); setError('')
    const query = new URLSearchParams({ after_ms: String(cursor.after_ms), after_index: String(cursor.after_index), limit: '100' })
    api<MediaTimelinePage>(`/api/v1/tasks/${encodeURIComponent(taskId)}/timeline?${query}`, { signal: controller.signal })
      .then((result) => { if (!controller.signal.aborted) setPage(result) })
      .catch((reason) => { if (!controller.signal.aborted) setError(errorMessage(reason)) })
    return () => controller.abort()
  }, [taskId, cursor.after_ms, cursor.after_index, retry])
  const next = page?.next_cursor
  const advances = next != null && (next.after_ms > cursor.after_ms || (next.after_ms === cursor.after_ms && next.after_index > cursor.after_index))
  const nextPage = () => { if (!next || !advances) return; setCursors((current) => [...current.slice(0, index + 1), next]); setIndex((current) => current + 1) }
  const sources: Record<string, string> = { embedded_subtitle: '内嵌字幕', asr: '语音转写', ocr: '画面文字' }
  return <section className="media-timeline" aria-labelledby="media-timeline-title"><h3 id="media-timeline-title">字幕时间轴</h3><p>按原视频时间展示已提取字幕，保留字幕来源；未执行 ASR 或画面识别。</p><div className="media-timeline-state" aria-live="polite">{error ? <><span role="alert">字幕读取失败：{error}</span><button type="button" onClick={() => setRetry((value) => value + 1)}>重试字幕</button></> : !page ? '正在读取字幕…' : !page.segments.length ? '当前没有可显示的文本字幕。' : `第 ${index + 1} 页，显示 ${page.segments.length} 条字幕`}</div>{page && page.segments.length > 0 && <ol className="media-cues">{page.segments.map((segment, position) => <li key={`${segment.start_ms}-${segment.cue_index}-${position}`}><div className="media-cue-heading"><span className="media-cue-time">{mediaTimestamp(segment.start_ms)}–{mediaTimestamp(segment.end_ms)}</span><span className="media-cue-source">{sources[segment.source] || '字幕'}{typeof segment.stream_index === 'number' ? ` · 轨道 ${segment.stream_index}` : ''}</span></div><p>{segment.text}</p></li>)}</ol>}<nav className="table-pagination" aria-label="字幕时间轴分页"><button type="button" disabled={index === 0 || (!page && !error)} onClick={() => setIndex((value) => value - 1)}>上一页</button><span>第 {index + 1} 页</span><button type="button" disabled={!page || Boolean(error) || !advances} onClick={nextPage}>下一页</button></nav></section>
}

function ResultAccess({ task, document }: { task: Task; document?: Json }) {
  const reference = task.result?.result_ref
  const storage = (document?.metadata as Json | undefined)?.result_storage as Json | undefined
  if (!reference && !storage) return null
  const truncated = reference?.preview_truncated || storage?.preview_truncated === true
  return <aside className="result-storage-note" aria-label="完整解析结果"><p>{truncated ? '当前页面仅显示部分预览，完整解析内容已保存。' : '解析结果已保存，可下载完整内容。'}</p>{reference?.document_url && <a href={reference.document_url} download="document.json">下载完整解析结果</a>}</aside>
}
export function ResultUnits({ manifestUrl, taskId }: { manifestUrl: string; taskId: string }) {
  const [expanded, setExpanded] = useState(false)
  const [manifest, setManifest] = useState<ResultManifest | null>(null)
  const [error, setError] = useState('')
  const [retry, setRetry] = useState(0)
  const [selected, setSelected] = useState('')
  useEffect(() => {
    if (!expanded) return
    const controller = new AbortController()
    setError(''); setManifest(null); setSelected('')
    api<ResultManifest>(manifestUrl, { signal: controller.signal })
      .then((result) => { if (!controller.signal.aborted) { setManifest(result); setSelected(result.units[0]?.unit_id || '') } })
      .catch((reason) => { if (!controller.signal.aborted) setError(errorMessage(reason)) })
    return () => controller.abort()
  }, [expanded, manifestUrl, retry])
  return <section className="result-units"><button type="button" className="result-unit-toggle" aria-expanded={expanded} onClick={() => setExpanded((value) => !value)}>{expanded ? '收起内容单元' : '按内容单元查看'}</button>{expanded && <div className="result-unit-body"><div aria-live="polite">{error ? <><span role="alert">目录读取失败：{error}</span><button type="button" onClick={() => setRetry((value) => value + 1)}>重试目录</button></> : !manifest ? '正在读取内容目录…' : !manifest.units.length ? '当前结果没有可分页的内容单元，可下载完整结果。' : null}</div>{manifest && manifest.units.length > 0 && <><label>内容单元<ServiceSelect label="内容单元" value={selected} onValueChange={setSelected} options={manifest.units.map((unit) => ({value: unit.unit_id, label: `${unit.label || unit.kind}（${new Intl.NumberFormat('zh-CN').format(unit.record_count)} 条）`}))} /></label>{selected && <ResultUnitRecords key={selected} taskId={taskId} unitId={selected} />}</>}</div>}</section>
}
function ResultUnitRecords({ taskId, unitId }: { taskId: string; unitId: string }) {
  const [offsets, setOffsets] = useState([0])
  const [index, setIndex] = useState(0)
  const [page, setPage] = useState<ResultRecords | null>(null)
  const [error, setError] = useState('')
  const [retry, setRetry] = useState(0)
  const offset = offsets[index]
  useEffect(() => {
    const controller = new AbortController()
    setPage(null); setError('')
    api<ResultRecords>(`/api/v1/tasks/${encodeURIComponent(taskId)}/result/units/${encodeURIComponent(unitId)}/records?offset=${offset}&limit=100`, { signal: controller.signal })
      .then((result) => { if (!controller.signal.aborted) setPage(result) })
      .catch((reason) => { if (!controller.signal.aborted) setError(errorMessage(reason)) })
    return () => controller.abort()
  }, [taskId, unitId, offset, retry])
  const next = page?.next_offset
  return <div className="result-unit-records"><div aria-live="polite">{error ? <><span role="alert">内容读取失败：{error}</span><button type="button" onClick={() => setRetry((value) => value + 1)}>重试内容</button></> : !page ? '正在读取内容…' : !page.records.length ? '此单元没有可显示的记录。' : `第 ${index + 1} 页，共显示 ${page.records.length} 条记录`}</div>{page && page.records.length > 0 && <JsonView text={JSON.stringify(page.records, null, 2)} label="当前单元记录" />}<nav className="table-pagination" aria-label="内容单元分页"><button type="button" disabled={index === 0 || (!page && !error)} onClick={() => setIndex((value) => value - 1)}>上一页</button><span>第 {index + 1} 页</span><button type="button" disabled={next == null || next <= offset || Boolean(error)} onClick={() => { if (next == null || next <= offset) return; setOffsets((values) => [...values.slice(0, index + 1), next]); setIndex((value) => value + 1) }}>下一页</button></nav></div>
}
export type OcrPage = { pageNumber: number; blocks: Json[]; width: number; height: number; imageUrl: string }
export function ocrBlocks(value: unknown): Json[] { return Array.isArray(value) ? value.filter((block): block is Json => Boolean(block) && typeof block === 'object' && Array.isArray((block as Json).bbox) && ((block as Json).bbox as unknown[]).length >= 4) : [] }
/**
 * Build proofing pages from an OCR result. Scanned PDFs carry per-page dimensions
 * and a preview artifact; standalone images carry them on the document itself.
 */
function ocrImageKey(block: Json) {
  const metadata = (block.metadata as Json | undefined) || {}
  return `${metadata.relative_path || metadata.filename || ''}:${JSON.stringify(block.bbox)}`
}
function mergeOcrImages(blocks: Json[], document: Json | undefined, pageNumber: number): Json[] {
  const merged = [...blocks]
  const known = new Set(blocks.filter((block) => block.kind === 'image').map(ocrImageKey))
  for (const image of (Array.isArray(document?.images) ? document.images as Json[] : [])) {
    const occurrences = Array.isArray(image.occurrences) ? image.occurrences as Json[] : [image]
    for (const occurrence of occurrences) {
      if (Number(occurrence.page_number || image.page_number || 1) !== pageNumber) continue
      const block = { kind: 'image', bbox: occurrence.bbox || image.bbox, metadata: image }
      if (!ocrBlocks([block]).length || known.has(ocrImageKey(block))) continue
      merged.push(block); known.add(ocrImageKey(block))
    }
  }
  return merged
}
export function ocrCropUrl(block: Json, taskId: string, document?: Json, artifacts: Artifact[] = []): string {
  const metadata = (block.metadata as Json | undefined) || {}
  const relative = metadata.relative_path
  if (typeof relative === 'string' && relative.startsWith('images/') && !relative.includes('\\') && relative.split('/').every((part) => part && part !== '.' && part !== '..') && (document?.metadata as Json | undefined)?.result_storage) {
    return `/api/v1/tasks/${encodeURIComponent(taskId)}/result/files/${relative.split('/').map(encodeURIComponent).join('/')}`
  }
  const artifact = artifacts.find((item) => item.filename === metadata.filename)
  const url = artifact?.download_url
  if (typeof url === 'string' && /^\/api\/v1\/tasks\/[^/]+\/artifacts\/[^/?#]+$/.test(url)) return url
  if (artifact?.artifact_id) return `/api/v1/tasks/${encodeURIComponent(taskId)}/artifacts/${encodeURIComponent(artifact.artifact_id)}`
  return ''
}
export function ocrPages(document?: Json, artifacts: Artifact[] = []): OcrPage[] {
  const source = document?.source_file as Json | undefined
  const sourceFileId = source?.file_id ? String(source.file_id) : ''
  const directUrl = sourceFileId ? `/api/v1/files/${encodeURIComponent(sourceFileId)}/content` : ''
  const metadata = (document?.metadata as Json | undefined) || {}
  const artifactUrl = (filename: unknown) => { const match = artifacts.find((item) => item.filename === String(filename || '')); return match?.download_url ? String(match.download_url) : '' }
  const rawPages = Array.isArray(document?.pages) ? document?.pages as Json[] : []
  const pages = rawPages.map((page, index) => {
    const preview = page.preview as Json | undefined
    return { pageNumber: Number(page.page_number || index + 1), blocks: mergeOcrImages(ocrBlocks(page.blocks), document, Number(page.page_number || index + 1)),
             width: Number(page.width || metadata.width || 0), height: Number(page.height || metadata.height || 0),
             imageUrl: artifactUrl(preview?.filename) || directUrl }
  }).filter((page) => page.blocks.length)
  if (pages.length) return pages
  const fallback = mergeOcrImages(ocrBlocks(document?.blocks), document, 1)
  return fallback.length ? [{ pageNumber: 1, blocks: fallback, width: Number(metadata.width || 0), height: Number(metadata.height || 0), imageUrl: directUrl }] : []
}
function hasOcrOverlay(document?: Json, artifacts: Artifact[] = []) { return ocrPages(document, artifacts).length > 0 }
export function OcrProofing({ document, taskId, artifacts = [] }: { document?: Json; taskId: string; artifacts?: Artifact[] }) {
 const pages = ocrPages(document, artifacts)
 const [pageIndex, setPageIndex] = useState(0)
 const [visible, setVisible] = useState(true); const [selected, setSelected] = useState<number | null>(null)
 useEffect(() => { setPageIndex(0); setSelected(null) }, [document])
 if (!pages.length) return <NoContent text="当前 OCR 结果缺少原图或坐标信息，无法生成校对视图。" />
 const current = Math.min(pageIndex, pages.length - 1)
 const page = pages[current]
 const blocks = page.blocks
 const source = document?.source_file as Json | undefined
 const imageUrl = page.imageUrl
 const width = page.width; const height = page.height
 const sourceLabel = pages.length > 1 ? `第 ${page.pageNumber} 页` : String(source?.filename || '原图')
 const missingPreview = !imageUrl
 const stage = !width || !height
 const rect = (bbox: unknown) => { const values = (bbox as unknown[]).map(Number); const xs = values.filter((_, index) => index % 2 === 0); const ys = values.filter((_, index) => index % 2 === 1); const left = Math.min(...xs); const top = Math.min(...ys); const boxHeight = Math.max(...ys) - top; return { left: `${left / width * 100}%`, top: `${top / height * 100}%`, width: `${(Math.max(...xs) - left) / width * 100}%`, height: `${boxHeight / height * 100}%`, '--ocr-font-ratio': `${Math.max(0.55, Math.min(0.94, boxHeight / 42))}` } as CSSProperties }
 const selectBlock = (index: number) => setSelected(index)
 const changePage = (index: number) => { setPageIndex(index); setSelected(null) }
 return <section className="ocr-proofing"><header><div><h3>版面识别校对</h3><span>{blocks.filter((block) => block.kind !== 'image').length} 个文本块、{blocks.filter((block) => block.kind === 'image').length} 个图片块 · 左右版面共用页面坐标</span></div><button type="button" onClick={() => setVisible((value) => !value)}>{visible ? '隐藏标注' : '显示标注'}</button></header>
  {pages.length > 1 && <nav className="ocr-pager" aria-label="OCR 页面切换">{pages.map((item, index) => <button type="button" key={item.pageNumber} className={index === current ? 'active' : ''} aria-current={index === current ? 'page' : undefined} onClick={() => changePage(index)}>第 {item.pageNumber} 页</button>)}</nav>}
  <div className="ocr-comparison"><section className="ocr-pane"><div className="ocr-pane-heading"><strong>原始图像</strong><span>OCR 框选</span></div><div className="ocr-canvas">{missingPreview ? <NoContent text="该页没有可用的预览图，仅显示识别版面。" /> : stage ? <NoContent text="该页缺少尺寸信息，无法对齐坐标。" /> : <div className="ocr-image-stage" style={{ aspectRatio: `${width} / ${height}` }}><img src={imageUrl} alt={`${sourceLabel} OCR 校对`} />{visible && <div className="ocr-overlay" aria-label="OCR 图文坐标标注">{blocks.map((block, index) => <button type="button" key={index} className={selected === index ? 'selected' : ''} style={rect(block.bbox)} onClick={() => selectBlock(index)} aria-label={`${block.kind === 'image' ? '图片块' : '文本块'} ${index + 1}：${String(block.text || (block.metadata as Json | undefined)?.filename || '')}`}><span>{index + 1}</span></button>)}</div>}</div>}</div></section><section className="ocr-pane"><div className="ocr-pane-heading"><strong>识别版面</strong><span>可视化重建</span></div><div className="ocr-layout-canvas">{stage ? <NoContent text="该页缺少尺寸信息，无法重建版面。" /> : <OcrLayoutCanvas blocks={blocks} width={width} height={height} selected={selected} onSelect={selectBlock} taskId={taskId} document={document} artifacts={artifacts} />}</div></section></div>
  {selected !== null && <aside className="ocr-selection"><span>{blocks[selected]?.kind === 'image' ? '图片块' : '文本块'} {selected + 1}</span><strong>{String(blocks[selected]?.text || (blocks[selected]?.metadata as Json | undefined)?.filename || '')}</strong><small>置信度：{Number((blocks[selected]?.metadata as Json | undefined)?.confidence || 0).toFixed(3)}</small></aside>}</section>
}
function OcrCrop({ url, label, style, selected, onSelect }: { url: string; label: string; style: CSSProperties; selected: boolean; onSelect: () => void }) {
  const [failed, setFailed] = useState(false)
  return <button type="button" className={`ocr-crop ${selected ? 'selected' : ''}`} style={style} onClick={onSelect} aria-label={label}>{url && !failed ? <img src={url} alt={label} onError={() => setFailed(true)} /> : <span role="status">{url ? '图片加载失败' : '图片文件不可用'}</span>}</button>
}
function OcrLayoutCanvas({ blocks, width, height, selected, onSelect, taskId, document, artifacts }: { blocks: Json[]; width: number; height: number; selected: number | null; onSelect: (index: number) => void; taskId: string; document?: Json; artifacts: Artifact[] }) {
 const canvasRef = useRef<HTMLCanvasElement>(null)
 const draw = () => { const canvas = canvasRef.current; if (!canvas) return; const context = canvas.getContext('2d'); if (!context) return; const ratio = window.devicePixelRatio || 1; const displayWidth = canvas.clientWidth; const displayHeight = displayWidth * height / width; canvas.width = Math.round(displayWidth * ratio); canvas.height = Math.round(displayHeight * ratio); context.setTransform(ratio, 0, 0, ratio, 0, 0); context.clearRect(0, 0, displayWidth, displayHeight);  const scale = displayWidth / width; blocks.forEach((block, index) => { const values = (block.bbox as unknown[]).map(Number); const xs = values.filter((_, itemIndex) => itemIndex % 2 === 0); const ys = values.filter((_, itemIndex) => itemIndex % 2 === 1); const x = Math.min(...xs) * scale; const y = Math.min(...ys) * scale; const boxWidth = (Math.max(...xs) - Math.min(...xs)) * scale; const boxHeight = (Math.max(...ys) - Math.min(...ys)) * scale; const text = String(block.text || ''); let fontSize = Math.max(5, boxHeight * .8); context.font = `${fontSize}px Arial, 'Noto Sans SC', sans-serif`; const measured = context.measureText(text).width; if (measured > boxWidth - 4) { fontSize = Math.max(4, fontSize * Math.max(0.1, (boxWidth - 4) / measured)); context.font = `${fontSize}px Arial, 'Noto Sans SC', sans-serif` } context.save(); context.beginPath(); context.rect(x, y, boxWidth, boxHeight); context.clip(); context.fillStyle = '#263d49'; context.textBaseline = 'middle'; if (block.kind !== 'image') context.fillText(text, x + 2, y + boxHeight / 2); context.restore(); context.strokeStyle = index === selected ? '#e68722' : 'rgba(74, 157, 181, .38)'; context.lineWidth = index === selected ? 2 : 1; context.strokeRect(x, y, boxWidth, boxHeight) }) }
 useEffect(() => { draw(); if (typeof ResizeObserver === 'undefined') return; const observer = new ResizeObserver(draw); if (canvasRef.current) observer.observe(canvasRef.current); return () => observer.disconnect() }, [blocks, width, height, selected])
 return <div className="ocr-layout-stage" style={{ aspectRatio: `${width} / ${height}` }}>{blocks.map((block, index) => {
    if (block.kind !== 'image') return null
    const values = (block.bbox as unknown[]).map(Number); const xs = values.filter((_, i) => i % 2 === 0); const ys = values.filter((_, i) => i % 2 === 1)
    const url = ocrCropUrl(block, taskId, document, artifacts)
    return <OcrCrop key={`${index}-${url}`} url={url} label={`图片块 ${index + 1}：${String((block.metadata as Json | undefined)?.filename || '裁剪图')}`} style={{ left: `${Math.min(...xs) / width * 100}%`, top: `${Math.min(...ys) / height * 100}%`, width: `${(Math.max(...xs) - Math.min(...xs)) / width * 100}%`, height: `${(Math.max(...ys) - Math.min(...ys)) / height * 100}%` }} selected={selected === index} onSelect={() => onSelect(index)} />
  })}<canvas ref={canvasRef} onClick={(event) => { const canvas = canvasRef.current; if (!canvas) return; const bounds = canvas.getBoundingClientRect(); const x = (event.clientX - bounds.left) * width / bounds.width; const y = (event.clientY - bounds.top) * height / bounds.height; const index = blocks.findIndex((block) => { const values = (block.bbox as unknown[]).map(Number); const xs = values.filter((_, itemIndex) => itemIndex % 2 === 0); const ys = values.filter((_, itemIndex) => itemIndex % 2 === 1); return x >= Math.min(...xs) && x <= Math.max(...xs) && y >= Math.min(...ys) && y <= Math.max(...ys) }); if (index >= 0) onSelect(index) }} aria-label="OCR 重建版面" /></div>
}
function Stat({ label, value }: { label: string; value: string }) { return <div className="stat"><span>{label}</span><strong>{value}</strong></div> }
function NoContent({ text }: { text: string }) { return <div className="no-content">{text}</div> }
function tableRow(row: unknown): unknown[] {
  if (Array.isArray(row)) return row
  return typeof row === 'string' ? row.split(' | ') : [row]
}
export function SpreadsheetTables({ taskId, tables, artifacts, onShowArtifacts }: { taskId: string; tables: Json[]; artifacts: Artifact[]; onShowArtifacts: () => void }) {
  const [selected, setSelected] = useState(0)
  const sheets = tables.filter((table) => Number.isSafeInteger(table.sheet_id) && (table.sheet_id as number) >= 0)
  if (!sheets.length) return <NoContent text="当前工作簿没有可查看的工作表。" />
  const current = sheets[Math.min(selected, sheets.length - 1)]
  return <section className="spreadsheet-results" aria-label="工作簿工作表">
    {sheets.length > 1 && <nav className="spreadsheet-sheets" aria-label="选择工作表">{sheets.map((sheet, index) => <button key={String(sheet.sheet_id)} type="button" aria-current={index === selected ? 'true' : undefined} className={index === selected ? 'active' : ''} onClick={() => setSelected(index)}>{String(sheet.sheet_name || `工作表 ${index + 1}`)}</button>)}</nav>}
    <SpreadsheetTable key={`${taskId}-${current.sheet_id}`} taskId={taskId} table={current} />
    {artifacts.length > 0 && <p className="spreadsheet-preview-note">需要完整数据？<button type="button" onClick={onShowArtifacts}>下载工作表文件</button></p>}
  </section>
}

/** Stored workbooks fetch only the selected sheet. The ordinary Table keeps its existing behavior. */
export function SpreadsheetTable({ taskId, table }: { taskId: string; table: Json }) {
  const sheetId = Number(table.sheet_id)
  const title = String(table.sheet_name || '工作表')
  const [cursors, setCursors] = useState([0])
  const [pageIndex, setPageIndex] = useState(0)
  const [page, setPage] = useState<SpreadsheetPage | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [retry, setRetry] = useState(0)
  const afterRow = cursors[pageIndex]
  useEffect(() => {
    const controller = new AbortController()
    setLoading(true); setError(''); setPage(null)
    const params = new URLSearchParams({ after_row: String(afterRow), limit: String(spreadsheetPageSize) })
    api<SpreadsheetPage>(`/api/v1/tasks/${encodeURIComponent(taskId)}/sheets/${encodeURIComponent(sheetId)}/rows?${params}`, { signal: controller.signal })
      .then((result) => { if (!controller.signal.aborted) setPage(result) })
      .catch((reason) => { if (!controller.signal.aborted) setError(errorMessage(reason)) })
      .finally(() => { if (!controller.signal.aborted) setLoading(false) })
    return () => controller.abort()
  }, [taskId, sheetId, afterRow, retry])
  const rows = page?.rows || []
  const columns = useMemo(() => spreadsheetColumns(rows), [page])
  const nextCursor = page?.next_after_row
  const next = () => {
    if (loading || nextCursor == null || nextCursor <= afterRow) return
    setCursors((current) => [...current.slice(0, pageIndex + 1), nextCursor])
    setPageIndex((current) => current + 1)
  }
  const count = typeof table.row_count === 'number' ? table.row_count : undefined
  return <section className="table-wrap spreadsheet-table" aria-label={`${title} 数据`}>
    <p className="table-title"><strong>{title}</strong><span>{count === undefined ? '工作表' : `共 ${new Intl.NumberFormat('zh-CN').format(count)} 行`}</span></p>
    <div className="spreadsheet-state" aria-live="polite">{loading ? '正在读取工作表…' : error ? <><span role="alert">读取失败：{error}</span> <button type="button" onClick={() => setRetry((value) => value + 1)}>重试</button></> : rows.length === 0 ? '此工作表没有可显示的内容。' : `第 ${pageIndex + 1} 页 · 工作表第 ${rows[0].row}–${rows[rows.length - 1].row} 行`}</div>
    {!loading && !error && rows.length > 0 && <div className="table-scroll" role="region" aria-label={`${title} 表格内容`} tabIndex={0}><table><caption className="sr-only">{title}，第 {pageIndex + 1} 页，工作表第 {rows[0].row} 至 {rows[rows.length - 1].row} 行</caption><thead><tr><th scope="col" className="table-row-number">行</th>{columns.map((column) => <th key={column.column ?? column.label} scope="col">{column.label}</th>)}</tr></thead><tbody>{rows.map((row) => { const values = new Map(row.cells.map((cell) => [cell.column, cell])); return <tr key={row.row}><th className="table-row-number" scope="row">{row.row}</th>{columns.map((column) => { const cell = column.column === undefined ? undefined : values.get(column.column); const value = cell?.value ?? cell?.formula ?? ''; return <td key={column.column ?? column.label} title={cell?.formula || undefined}>{typeof value === 'object' ? JSON.stringify(value) : String(value)}</td> })}</tr> })}</tbody></table></div>}
    <nav className="table-pagination" aria-label={`${title} 行分页`}><button type="button" disabled={loading || pageIndex === 0} onClick={() => setPageIndex((value) => value - 1)}>上一页</button><span aria-live="polite">第 {pageIndex + 1} 页</span><button type="button" disabled={loading || Boolean(error) || nextCursor == null || nextCursor <= afterRow} onClick={next}>下一页</button></nav>
  </section>
}

export function Table({ table }: { table: Json }) {
  const [page, setPage] = useState(0); const pageSize = 50
  useEffect(() => setPage(0), [table])
  const sourceRows = Array.isArray(table.rows) ? table.rows : []; const rows = sourceRows.map(tableRow)
  const title = String(table.sheet_name || table.name || '解析表格'); const range = table.range ? String(table.range) : ''
  const header = rows[0]; const pages = Math.max(1, Math.ceil(Math.max(0, rows.length - 1) / pageSize)); const currentPage = Math.min(page, pages - 1); const body = rows.slice(1 + currentPage * pageSize, 1 + (currentPage + 1) * pageSize)
  return <section className="table-wrap"><p className="table-title"><strong>{title}</strong><span>{range || `${rows.length} 行`}</span></p><div className="table-scroll"><table><caption className="sr-only">{title}，第 {currentPage + 1} 页，共 {pages} 页</caption>{header && <thead><tr><th className="table-row-number" scope="col">#</th>{header.map((cell, j) => <th key={j} scope="col">{String(cell ?? '')}</th>)}</tr></thead>}<tbody>{body.map((row, i) => <tr key={i}><th className="table-row-number" scope="row">{currentPage * pageSize + i + 1}</th>{row.map((cell, j) => <td key={j}>{String(cell ?? '')}</td>)}</tr>)}</tbody></table></div>{pages > 1 && <nav className="table-pagination" aria-label={`${title} 分页`}><button type="button" disabled={currentPage === 0} onClick={() => setPage((value) => value - 1)}>上一页</button><span>{currentPage + 1} / {pages}</span><button type="button" disabled={currentPage + 1 >= pages} onClick={() => setPage((value) => value + 1)}>下一页</button></nav>}</section>
}

const root = document.getElementById('root')
if (root) createRoot(root).render(<App />)
