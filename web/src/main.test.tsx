import { createRef, useState } from 'react'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { App, MediaUploadOptions, MediaSummary, MediaTimeline, appendMediaOptions, mediaTimestamp, OcrProofing, ParseModeSelector, SpreadsheetTables, ResultUnits, ArtifactDirectory, Table, TaskCenter, TaskView, ocrPages, ocrCropUrl } from './main'
import type { ParseMode } from './main'

describe('processing service layout', () => {
  it('shows the creation flow and enables parsing after a file is selected', async () => {
    window.history.replaceState({}, '', '/')
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({items: [], allowed_suffixes: ['.png'], max_upload_bytes: 104857600, task_filters: []}), {headers: {'Content-Type': 'application/json'}})))
    const {container} = render(<App />)
    expect(screen.getByRole('button', {name: /开始智能解析/})).toBeDisabled()
    expect(screen.getByRole('heading', {name: '解析流程'})).toBeInTheDocument()
    expect(container.querySelector('.creation-panel')).toHaveAttribute('open')
    fireEvent.change(container.querySelector('input[type=file]')!, {target: {files: [new File(['image'], 'sample.png', {type: 'image/png'})]}})
    expect(screen.getByRole('button', {name: /开始智能解析/})).toBeEnabled()
    expect(container.querySelector('.dropzone')).toHaveClass('has-file')
  })
})

const task = { task_id: `task_${'1'.repeat(32)}`, file_id: `file_${'2'.repeat(32)}`, status: 'interrupted', created_at: new Date().toISOString(), result: { status: 'failed', artifacts: [], steps: [], warnings: [], metrics: {} } }

describe('TaskView accessibility', () => {
  it('supports End key tab navigation and explicit interrupted status', () => {
    const setActiveTab = vi.fn()
    render(<TaskView task={task as any} headingRef={createRef()} events={[]} plans={[]} tables={[]} representations={{}} artifacts={[]} activeTab="overview" setActiveTab={setActiveTab} onCancel={vi.fn()} onRetry={vi.fn()} onDelete={vi.fn()} backToList={vi.fn()} />)
    fireEvent.keyDown(screen.getByRole('tablist'), { key: 'End' })
    expect(setActiveTab).toHaveBeenCalledWith('details')
    expect(screen.getByRole('tab', { name: '执行详情' })).toHaveFocus()
    expect(screen.getByText('任务被服务重启中断')).toBeInTheDocument()
  })
  it('lazy-loads image artifact previews', () => {
    const artifact = { artifact_id: `artifact_${'3'.repeat(32)}`, filename: 'page.png', content_type: 'image/png', download_url: '/image.png' }
    render(<TaskView task={task as any} headingRef={createRef()} events={[]} plans={[]} tables={[]} representations={{}} artifacts={[artifact]} activeTab="artifacts" setActiveTab={vi.fn()} onCancel={vi.fn()} onRetry={vi.fn()} onDelete={vi.fn()} backToList={vi.fn()} />)
    expect(screen.getByRole('img', { name: 'page.png 预览' })).toHaveAttribute('loading', 'lazy')
    expect(screen.getByRole('link', { name: '下载' })).toHaveAttribute('href', '/image.png')
  })
  it('shows only available result views and expands completed task events on demand', () => {
    const completed = { ...task, status: 'succeeded', result: { ...task.result, status: 'succeeded', artifacts: [{ artifact_id: 'artifact', filename: 'document.md' }] } }
    const events = [
      { sequence: 1, type: 'created', at: new Date().toISOString(), details: {} },
      { sequence: 2, type: 'planned', at: new Date().toISOString(), details: {} },
      { sequence: 3, type: 'running', at: new Date().toISOString(), details: {} },
      { sequence: 4, type: 'finished', at: new Date().toISOString(), details: {} },
    ]
    render(<TaskView task={completed as any} headingRef={createRef()} events={events} plans={[]} tables={[]} representations={{}} artifacts={completed.result.artifacts} activeTab="overview" setActiveTab={vi.fn()} onCancel={vi.fn()} onRetry={vi.fn()} onDelete={vi.fn()} backToList={vi.fn()} />)
    expect(screen.queryByRole('tab', { name: 'HTML 预览' })).not.toBeInTheDocument()
    const execution = screen.getByText('执行过程与解析步骤').closest('details')!
    expect(execution).not.toHaveAttribute('open')
    fireEvent.click(screen.getByText('执行过程与解析步骤'))
    expect(execution).toHaveAttribute('open')
    expect(screen.getByRole('button', { name: '展开全部 4 个事件' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '展开全部 4 个事件' }))
    expect(screen.getByRole('button', { name: '收起事件' })).toBeInTheDocument()
  })
})

async function chooseOption(label: string, option: string) {
  fireEvent.pointerDown(screen.getByRole('combobox', { name: label }), { button: 0, ctrlKey: false, pointerType: 'mouse' })
  fireEvent.click(await screen.findByRole('option', { name: option }))
}

describe('TaskCenter', () => {
  it('updates filters and exposes cursor pagination', async () => {
    const setFilters = vi.fn(); const loadMore = vi.fn(); const filters = { status: '', fileType: '', provider: '', errorCode: '', query: '', createdAfter: '', createdBefore: '' }
    render(<TaskCenter recent={[task as any]} open={vi.fn()} filters={filters} setFilters={setFilters} nextCursor="next" loadMore={loadMore} />)
    await chooseOption('状态', '服务中断')
    expect(setFilters).toHaveBeenCalledWith({ ...filters, status: 'interrupted' })
    fireEvent.click(screen.getByRole('button', { name: '加载更多' })); expect(loadMore).toHaveBeenCalled()
  })
})

describe('OCR proofing', () => {
  it('anchors coordinate overlays to the source image stage', () => {
    const document = { document_type: 'image', source_file: { file_id: `file_${'4'.repeat(32)}`, filename: 'label.png' }, metadata: { width: 1000, height: 500 }, blocks: [{ text: 'BODUO', bbox: [100, 50, 500, 150], metadata: { confidence: .99 } }] }
    render(<OcrProofing document={document as any} taskId={`task_${'5'.repeat(32)}`} />)
    const stage = screen.getByRole('img', { name: 'label.png OCR 校对' }).parentElement
    expect(stage).toHaveClass('ocr-image-stage')
    expect(stage).toHaveStyle({ aspectRatio: '1000 / 500' })
    expect(screen.getByRole('button', { name: '文本块 1：BODUO' })).toHaveStyle({ left: '10%', top: '10%', width: '40%', height: '20%' })
  })

  it('renders scanned PDF results that carry page-level dimensions', () => {
    // Scanned PDFs are document_type='pdf' and keep width/height on each page,
    // not on document.metadata; proofing must still work.
    const document = { document_type: 'pdf', source_file: { file_id: `file_${'6'.repeat(32)}`, filename: 'scan.pdf' },
      pages: [{ page_number: 1, width: 200, height: 100, preview: { filename: 'ocr-page-0001.png' }, blocks: [{ text: '第一页', bbox: [0, 0, 100, 20] }] }] }
    render(<OcrProofing document={document as any} taskId={`task_${'7'.repeat(32)}`} />)
    const stage = screen.getByRole('img', { name: 'scan.pdf OCR 校对' }).parentElement
    expect(stage).toHaveStyle({ aspectRatio: '200 / 100' })
    expect(screen.getByRole('button', { name: '文本块 1：第一页' })).toHaveStyle({ left: '0%', top: '0%', width: '50%', height: '20%' })
  })

  it('switches pages and resets the selected block', () => {
    const document = { document_type: 'pdf', source_file: { file_id: `file_${'8'.repeat(32)}`, filename: 'scan.pdf' },
      pages: [
        { page_number: 1, width: 200, height: 100, preview: { filename: 'ocr-page-0001.png' }, blocks: [{ text: '第一页', bbox: [0, 0, 100, 20], metadata: { confidence: .9 } }] },
        { page_number: 2, width: 200, height: 100, preview: { filename: 'ocr-page-0002.png' }, blocks: [{ text: '第二页', bbox: [0, 0, 100, 20], metadata: { confidence: .8 } }] },
      ] }
    render(<OcrProofing document={document as any} taskId={`task_${'9'.repeat(32)}`} />)
    fireEvent.click(screen.getByRole('button', { name: '文本块 1：第一页' }))
    expect(screen.getByText('文本块 1')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '第 2 页' }))
    expect(screen.getByRole('button', { name: '文本块 1：第二页' })).toBeInTheDocument()
    // Selecting a new page clears the previous selection panel.
    expect(screen.queryByText('置信度：0.900')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '第 2 页' })).toHaveAttribute('aria-current', 'page')
  })

  it('prefers the published preview artifact over the source file', () => {
    const document = { document_type: 'pdf', source_file: { file_id: `file_${'a'.repeat(32)}`, filename: 'scan.pdf' },
      pages: [{ page_number: 1, width: 200, height: 100, preview: { filename: 'ocr-page-0001.png' }, blocks: [{ text: '第一页', bbox: [0, 0, 100, 20] }] }] }
    const artifacts = [{ artifact_id: `artifact_${'b'.repeat(32)}`, filename: 'ocr-page-0001.png', content_type: 'image/png', download_url: '/preview.png' }]
    render(<OcrProofing document={document as any} taskId={`task_${'c'.repeat(32)}`} artifacts={artifacts as any} />)
    expect(screen.getByRole('img', { name: 'scan.pdf OCR 校对' })).toHaveAttribute('src', '/preview.png')
  })

  it('explains when a page has no usable preview instead of rendering a blank pane', () => {
    const document = { document_type: 'pdf', source_file: { filename: 'scan.pdf' },
      pages: [{ page_number: 1, width: 200, height: 100, blocks: [{ text: '第一页', bbox: [0, 0, 100, 20] }] }] }
    render(<OcrProofing document={document as any} taskId={`task_${'d'.repeat(32)}`} />)
    expect(screen.getByText('该页没有可用的预览图，仅显示识别版面。')).toBeInTheDocument()
  })
})

describe('ocrPages', () => {
  const block = { text: 'x', bbox: [0, 0, 10, 10] }

  it('ignores blocks without usable bounding boxes', () => {
    const document = { document_type: 'image', metadata: { width: 10, height: 10 },
      pages: [{ page_number: 1, blocks: [block, { text: 'no bbox' }, { text: 'short', bbox: [1, 2] }] }] }
    const pages = ocrPages(document as any)
    expect(pages).toHaveLength(1)
    expect(pages[0].blocks).toEqual([block])
  })

  it('drops pages that carry no OCR coordinates', () => {
    const document = { document_type: 'pdf', metadata: { width: 5, height: 5 },
      pages: [{ page_number: 1, blocks: [] }, { page_number: 2, blocks: [block] }] }
    const pages = ocrPages(document as any)
    expect(pages.map((page) => page.pageNumber)).toEqual([2])
  })

  it('falls back to document-level blocks when no page carries coordinates', () => {
    const document = { document_type: 'image', metadata: { width: 10, height: 20 }, blocks: [block] }
    const pages = ocrPages(document as any)
    expect(pages).toHaveLength(1)
    expect(pages[0]).toMatchObject({ pageNumber: 1, width: 10, height: 20 })
  })

  it('returns nothing when the result has no OCR coordinates at all', () => {
    expect(ocrPages({ document_type: 'pdf', pages: [{ page_number: 1, blocks: [{ text: 'plain' }] }] } as any)).toEqual([])
    expect(ocrPages(undefined)).toEqual([])
  })
})

describe('Parse mode selector', () => {
  function Harness({ enhancedAvailable = true }: { enhancedAvailable?: boolean }) {
    const [mode, setMode] = useState<ParseMode>('auto')
    const [open, setOpen] = useState(false)
    return <ParseModeSelector value={mode} onChange={setMode} open={open} setOpen={setOpen} enhancedAvailable={enhancedAvailable} />
  }

  it('opens with the keyboard and moves focus with arrows, Home and End', () => {
    render(<Harness />)
    const trigger = screen.getByRole('button', { name: /智能默认/ })
    expect(trigger).toHaveAttribute('aria-expanded', 'false')
    fireEvent.keyDown(trigger, { key: 'ArrowDown' })
    const options = screen.getAllByRole('option')
    expect(options).toHaveLength(3)
    expect(options[0]).toHaveFocus()
    fireEvent.keyDown(screen.getByRole('listbox'), { key: 'ArrowDown' })
    expect(options[1]).toHaveFocus()
    fireEvent.keyDown(screen.getByRole('listbox'), { key: 'End' })
    expect(options[2]).toHaveFocus()
    fireEvent.keyDown(screen.getByRole('listbox'), { key: 'Home' })
    expect(options[0]).toHaveFocus()
  })

  it('closes on Escape and returns focus to the trigger', () => {
    render(<Harness />)
    const trigger = screen.getByRole('button', { name: /智能默认/ })
    fireEvent.keyDown(trigger, { key: 'Enter' })
    expect(screen.getByRole('listbox')).toBeInTheDocument()
    fireEvent.keyDown(screen.getByRole('listbox'), { key: 'Escape' })
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument()
    expect(trigger).toHaveFocus()
  })

  it('selects an option and marks unavailable modes as disabled', () => {
    render(<Harness enhancedAvailable={false} />)
    fireEvent.click(screen.getByRole('button', { name: /智能默认/ }))
    expect(screen.getByRole('option', { name: /增强解析/ })).toBeDisabled()
    fireEvent.click(screen.getByRole('option', { name: /标准解析/ }))
    expect(screen.getByRole('button', { name: /标准解析/ })).toHaveAttribute('aria-expanded', 'false')
  })
})

afterEach(() => vi.unstubAllGlobals())

describe('Stored workbook pagination', () => {
  const sheets = Array.from({ length: 30 }, (_, index) => ({ sheet_id: index, data_ref: 'workbook.sqlite', sheet_name: `工作表 ${index + 1}`, row_count: 12, semantic_cell_count: 40, preview_truncated: true }))
  const response = (body: unknown) => ({ ok: true, json: async () => body }) as Response

  it('fetches only the selected sheet, preserves row numbers and sparse column gaps, and honors short pages', async () => {
    const fetcher = vi.fn(async (url: string) => response(url.includes('after_row=10')
      ? { sheet_id: 1, sheet_name: '工作表 1', rows: [{ row: 25, cells: [{ coordinate: 'C25', row: 25, column: 3, value: 'second' }] }], next_after_row: null }
      : { sheet_id: 1, sheet_name: '工作表 1', rows: [{ row: 7, cells: [{ coordinate: 'A7', row: 7, column: 1, value: 0 }, { coordinate: 'C7', row: 7, column: 3, value: 'first' }] }, { row: 10, cells: [{ coordinate: 'C10', row: 10, column: 3, value: 'last' }] }], next_after_row: 10 }))
    vi.stubGlobal('fetch', fetcher)
    render(<SpreadsheetTables taskId={task.task_id} tables={sheets} artifacts={[]} onShowArtifacts={vi.fn()} />)
    expect(fetcher).toHaveBeenCalledTimes(1)
    expect(fetcher.mock.calls[0][0]).toContain('/sheets/0/rows?after_row=0&limit=100')
    expect(await screen.findByRole('table', { name: /工作表 1，第 1 页/ })).toBeInTheDocument()
    expect(screen.getByRole('columnheader', { name: 'B' })).toBeInTheDocument()
    expect(screen.getByRole('rowheader', { name: '7' })).toBeInTheDocument()
    expect(screen.getByRole('rowheader', { name: '10' })).toBeInTheDocument()
    const first = screen.getByRole('rowheader', { name: '7' }).parentElement!
    expect(first.querySelectorAll('td')).toHaveLength(3)
    expect(first.querySelectorAll('td')[0]).toHaveTextContent('0')
    expect(first.querySelectorAll('td')[1]).toBeEmptyDOMElement()
    fireEvent.click(screen.getByRole('button', { name: '下一页' }))
    await screen.findByText('second')
    expect(fetcher.mock.calls[1][0]).toContain('after_row=10')
    expect(screen.getByRole('button', { name: '下一页' })).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: '上一页' }))
    await screen.findByText('first')
    expect(fetcher.mock.calls[2][0]).toContain('after_row=0')
  })

  it('aborts stale sheet requests and renders only the selected sheet', async () => {
    let resolveFirst!: (value: Response) => void
    const first = new Promise<Response>((resolve) => { resolveFirst = resolve })
    const fetcher = vi.fn((url: string) => url.includes('/sheets/0/') ? first : Promise.resolve(response({ sheet_id: 2, sheet_name: '工作表 2', rows: [{ row: 3, cells: [{ coordinate: 'B3', row: 3, column: 2, value: 'selected' }] }], next_after_row: null })))
    vi.stubGlobal('fetch', fetcher)
    render(<SpreadsheetTables taskId={task.task_id} tables={sheets} artifacts={[]} onShowArtifacts={vi.fn()} />)
    const signal = (fetcher.mock.calls[0] as unknown as [string, RequestInit])[1].signal
    fireEvent.click(screen.getByRole('button', { name: '工作表 2' }))
    expect(signal?.aborted).toBe(true)
    resolveFirst(response({ sheet_id: 1, sheet_name: '工作表 1', rows: [{ row: 1, cells: [{ coordinate: 'A1', row: 1, column: 1, value: 'stale' }] }], next_after_row: null }))
    expect(await screen.findByText('selected')).toBeInTheDocument()
    expect(screen.queryByText('stale')).not.toBeInTheDocument()
    expect(fetcher).toHaveBeenCalledTimes(2)
  })

  it('offers retry on failure and explains empty sheets', async () => {
    const fetcher = vi.fn().mockRejectedValueOnce(new Error('连接中断')).mockResolvedValueOnce(response({ sheet_id: 1, sheet_name: '工作表 1', rows: [], next_after_row: null }))
    vi.stubGlobal('fetch', fetcher)
    render(<SpreadsheetTables taskId={task.task_id} tables={[sheets[0]]} artifacts={[]} onShowArtifacts={vi.fn()} />)
    expect(await screen.findByRole('alert')).toHaveTextContent('连接中断')
    fireEvent.click(screen.getByRole('button', { name: '重试' }))
    expect(await screen.findByText('此工作表没有可显示的内容。')).toBeInTheDocument()
    expect(fetcher).toHaveBeenCalledTimes(2)
  })

  it('keeps distant column gaps explicit without expanding an Excel-wide grid', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => response({ sheet_id: 0, sheet_name: '工作表 1', rows: [{ row: 9999, cells: [{ coordinate: 'XFD9999', row: 9999, column: 16384, value: 'far right' }] }], next_after_row: null })))
    render(<SpreadsheetTables taskId={task.task_id} tables={[sheets[0]]} artifacts={[]} onShowArtifacts={vi.fn()} />)
    await screen.findByText('far right')
    expect(screen.getByRole('columnheader', { name: 'A–XFC（空列）' })).toBeInTheDocument()
    expect(screen.getByRole('columnheader', { name: 'XFD' })).toBeInTheDocument()
    expect(screen.getAllByRole('cell')).toHaveLength(2)
  })

  it('does not stringify result details on overview and labels truncated text previews', () => {
    const document = { metadata: { excel_storage: { filename: 'workbook.sqlite', schema_version: 1 } }, tables: sheets, document_type: 'xlsx' }
    const spy = vi.spyOn(JSON, 'stringify')
    const props = { task: task as any, headingRef: createRef<HTMLHeadingElement>(), events: [], document, plans: [], tables: sheets, representations: { plain_text: '预览内容' }, artifacts: [{ artifact_id: 'csv', filename: 'sheet-001.csv' }], setActiveTab: vi.fn(), onCancel: vi.fn(), onRetry: vi.fn(), onDelete: vi.fn(), backToList: vi.fn() }
    const view = render(<TaskView {...props} activeTab="overview" />)
    expect(spy.mock.calls.some(([value]) => value === document)).toBe(false)
    view.rerender(<TaskView {...props} activeTab="text" />)
    expect(screen.getByText(/这里只显示工作簿预览/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '在产物中下载完整工作表' }))
    expect(props.setActiveTab).toHaveBeenCalledWith('artifacts')
    spy.mockRestore()
  })
})

describe('Table', () => {
  it('paginates rows with an accessible caption', () => {
    const rows = [['name'], ...Array.from({ length: 101 }, (_, index) => [`row-${index + 1}`])]
    render(<Table table={{ name: 'Large', rows }} />)
    expect(screen.getByRole('table', { name: /第 1 页，共 3 页/ })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '下一页' }))
    expect(screen.getByText('row-51')).toBeInTheDocument()
  })
})


describe('Uniform file-backed results', () => {
  const reference = { schema_version: 1, storage_key: 'result/manifest.json', manifest_url: '/api/v1/tasks/test/result', document_url: '/api/v1/tasks/test/result/document', preview_truncated: true }
  const response = (body: unknown) => ({ ok: true, json: async () => body }) as Response
  const props = (document: any, result_ref: any = reference) => ({ task: { ...task, status: 'succeeded', result: { ...task.result, status: 'succeeded', document, result_ref } } as any, headingRef: createRef<HTMLHeadingElement>(), events: [], document, plans: [], tables: document.tables || [], representations: { plain_text: '预览内容' }, artifacts: [], setActiveTab: vi.fn(), onCancel: vi.fn(), onRetry: vi.fn(), onDelete: vi.fn(), backToList: vi.fn() })

  it.each(['pdf', 'docx', 'pptx', 'image', 'txt', 'audio'])('labels %s preview and exposes direct download without fetching full results', (document_type) => {
    const fetcher = vi.fn()
    vi.stubGlobal('fetch', fetcher)
    render(<TaskView {...props({ document_type, metadata: { result_storage: { schema_version: 1, filename: 'result/manifest.json', preview_truncated: true } } })} activeTab="overview" />)
    expect(screen.getByText('当前页面仅显示部分预览，完整解析内容已保存。')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: '下载完整解析结果' })).toHaveAttribute('href', reference.document_url)
    expect(fetcher).not.toHaveBeenCalled()
  })

  it('keeps legacy embedded documents free of new requests and hints', () => {
    const fetcher = vi.fn(); vi.stubGlobal('fetch', fetcher)
    render(<TaskView {...props({ document_type: 'pdf' }, null)} activeTab="overview" />)
    expect(screen.queryByRole('link', { name: '下载完整解析结果' })).not.toBeInTheDocument()
    expect(fetcher).not.toHaveBeenCalled()
  })

  it('shows metadata-only preview hint without exposing storage paths', () => {
    render(<TaskView {...props({ document_type: 'pdf', metadata: { result_storage: { preview_truncated: true } } }, null)} activeTab="text" />)
    expect(screen.getByText('当前页面仅显示部分预览，完整解析内容已保存。')).toBeInTheDocument()
    expect(screen.queryByText('result/manifest.json')).not.toBeInTheDocument()
  })

  it('mounts optional units from the task JSON tab without eager requests', () => {
    const fetcher = vi.fn(); vi.stubGlobal('fetch', fetcher)
    render(<TaskView {...props({ document_type: 'pdf' })} activeTab="json" />)
    expect(screen.getByRole('button', { name: '按内容单元查看' })).toBeInTheDocument()
    expect(screen.getByText('结构化 JSON 预览', { selector: 'summary' })).toBeInTheDocument()
    expect(fetcher).not.toHaveBeenCalled()
  })

  it('opens units only on demand and follows returned record offsets', async () => {
    const fetcher = vi.fn(async (url: string) => response(url === reference.manifest_url
      ? { schema_version: 1, document_type: 'pdf', units: [{ unit_id: 'page-1', kind: 'page', label: '第 1 页', record_count: 200 }, { unit_id: 'page-2', kind: 'page', label: '第 2 页', record_count: 1 }] }
      : url.includes('offset=7') ? { unit_id: 'page-1', records: [{ text: 'second-page' }], next_offset: null }
      : { unit_id: 'page-1', records: [{ text: 'first-page' }], next_offset: 7 }))
    vi.stubGlobal('fetch', fetcher)
    render(<ResultUnits manifestUrl={reference.manifest_url} taskId={task.task_id} />)
    expect(fetcher).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: '按内容单元查看' }))
    await screen.findByText(/first-page/)
    expect(fetcher).toHaveBeenCalledTimes(2)
    expect(fetcher.mock.calls[1][0]).toContain('/page-1/records?offset=0&limit=100')
    fireEvent.click(screen.getByRole('button', { name: '下一页' }))
    await screen.findByText(/second-page/)
    expect(fetcher.mock.calls[2][0]).toContain('offset=7')
    fireEvent.click(screen.getByRole('button', { name: '上一页' }))
    await screen.findByText(/first-page/)
    await chooseOption('内容单元', '第 2 页（1 条）')
    await waitFor(() => expect(fetcher.mock.calls[4][0]).toContain('/page-2/records?offset=0'))
  })

  it('retries manifest errors and reports empty units', async () => {
    const fetcher = vi.fn().mockRejectedValueOnce(new Error('断开连接')).mockResolvedValueOnce(response({ schema_version: 1, units: [] }))
    vi.stubGlobal('fetch', fetcher)
    render(<ResultUnits manifestUrl={reference.manifest_url} taskId={task.task_id} />)
    fireEvent.click(screen.getByRole('button', { name: '按内容单元查看' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('断开连接')
    fireEvent.click(screen.getByRole('button', { name: '重试目录' }))
    await screen.findByText('当前结果没有可分页的内容单元，可下载完整结果。')
  })

  it('aborts record reads when changing units', async () => {
    let resolveFirst!: (response: Response) => void
    const pending = new Promise<Response>((resolve) => { resolveFirst = resolve })
    const fetcher = vi.fn((url: string) => url === reference.manifest_url ? Promise.resolve(response({ units: [{ unit_id: 'one', label: '单元一', record_count: 1 }, { unit_id: 'two', label: '单元二', record_count: 1 }] })) : url.includes('/one/') ? pending : Promise.resolve(response({ records: [{ text: 'current' }], next_offset: null })))
    vi.stubGlobal('fetch', fetcher)
    render(<ResultUnits manifestUrl={reference.manifest_url} taskId={task.task_id} />)
    fireEvent.click(screen.getByRole('button', { name: '按内容单元查看' }))
    await screen.findByLabelText('内容单元')
    const signal = (fetcher.mock.calls[1] as unknown as [string, RequestInit])[1].signal
    await chooseOption('内容单元', '单元二（1 条）')
    expect(signal?.aborted).toBe(true)
    resolveFirst(response({ records: [{ text: 'stale' }], next_offset: null }))
    await screen.findByText(/current/)
    expect(screen.queryByText(/stale/)).not.toBeInTheDocument()
  })

  it('routes file-backed Excel through existing sheet pagination', async () => {
    const fetcher = vi.fn(async (_url: string) => response({ rows: [{ row: 1048576, cells: [{ coordinate: 'XFD1048576', row: 1048576, column: 16384, value: 'new-workbook' }] }], next_after_row: null }))
    vi.stubGlobal('fetch', fetcher)
    const document = { document_type: 'xlsx', metadata: { excel_storage: { filename: 'workbook/manifest.json' } }, tables: [{ sheet_id: 0, sheet_name: '明细', data_ref: 'workbook/manifest.json' }] }
    render(<TaskView {...props(document)} activeTab="tables" />)
    await screen.findByText('new-workbook')
    expect(fetcher.mock.calls[0][0]).toContain('/sheets/0/rows')
  })
})


describe('Complete artifact directory', () => {
  const initial = [{ artifact_id: 'first', filename: 'first.txt' }]
  const response = (body: unknown) => ({ ok: true, json: async () => body }) as Response
  it('continues from the preview without fetching it again and honors server offsets', async () => {
    const fetcher = vi.fn().mockResolvedValueOnce(response({ artifacts: [{ artifact_id: 'second', filename: 'second.txt' }], next_offset: 7 })).mockResolvedValueOnce(response({ artifacts: [{ artifact_id: 'third', filename: 'third.txt' }], next_offset: null }))
    vi.stubGlobal('fetch', fetcher)
    render(<ArtifactDirectory taskId={task.task_id} initial={initial} total={3} directoryUrl="/directory" />)
    expect(fetcher).not.toHaveBeenCalled()
    expect(screen.getAllByRole('link', { name: '下载' })).toHaveLength(1)
    fireEvent.click(screen.getByRole('button', { name: '加载更多产物' }))
    await screen.findByText('second.txt')
    expect(fetcher.mock.calls[0][0]).toBe('/directory?offset=1&limit=100')
    fireEvent.click(screen.getByRole('button', { name: '加载更多产物' }))
    await screen.findByText('third.txt')
    expect(fetcher.mock.calls[1][0]).toBe('/directory?offset=7&limit=100')
    expect(screen.queryByRole('button', { name: '加载更多产物' })).not.toBeInTheDocument()
    expect(screen.getAllByRole('link', { name: '下载' })).toHaveLength(3)
  })
  it('retries failed reads and aborts requests when unmounted', async () => {
    let complete!: (response: Response) => void
    const pending = new Promise<Response>((resolve) => { complete = resolve })
    const fetcher = vi.fn().mockRejectedValueOnce(new Error('连接中断')).mockReturnValueOnce(pending)
    vi.stubGlobal('fetch', fetcher)
    const view = render(<ArtifactDirectory taskId={task.task_id} initial={initial} total={101} directoryUrl="/directory" />)
    fireEvent.click(screen.getByRole('button', { name: '加载更多产物' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('连接中断')
    fireEvent.click(screen.getByRole('button', { name: '重试加载产物' }))
    const signal = fetcher.mock.calls[1][1].signal
    view.unmount()
    expect(signal.aborted).toBe(true)
    complete(response({ artifacts: [], next_offset: null }))
  })
  it('keeps old artifacts static and can start from an empty bounded preview', async () => {
    const fetcher = vi.fn(async () => response({ artifacts: initial, next_offset: null }))
    vi.stubGlobal('fetch', fetcher)
    const view = render(<ArtifactDirectory taskId={task.task_id} initial={initial} />)
    expect(screen.queryByRole('button', { name: '加载更多产物' })).not.toBeInTheDocument()
    expect(fetcher).not.toHaveBeenCalled()
    view.unmount()
    render(<ArtifactDirectory taskId={task.task_id} initial={[]} total={1} directoryUrl="/directory" />)
    fireEvent.click(screen.getByRole('button', { name: '加载更多产物' }))
    await screen.findByText('first.txt')
    expect((fetcher.mock.calls[0] as unknown as [string])[0]).toBe('/directory?offset=0&limit=100')
  })
})


describe('media upload controls', () => {
  const defaults = { audioMode: 'auto' as const, subtitleMode: 'auto' as const, audioIndex: '', subtitleIndex: '', subtitleLanguage: '' }
  it('serializes media defaults and valid zero-based track selections only for media', () => {
    const form = new FormData()
    appendMediaOptions(form, 'clip.MP4', { ...defaults, audioIndex: '0', subtitleIndex: '2', subtitleLanguage: ' zho ' })
    expect(Object.fromEntries(form)).toEqual({ media_audio_mode: 'auto', media_subtitle_mode: 'auto', audio_stream_index: '0', subtitle_stream_index: '2', subtitle_language: 'zho' })
    const pdf = new FormData()
    appendMediaOptions(pdf, 'report.pdf', { ...defaults, audioIndex: '3' })
    expect([...pdf]).toHaveLength(0)
  })
  it('validates track indexes and language without leaking disabled preferences', () => {
    for (const audioIndex of ['-1', '1.5', 'NaN', '9007199254740992']) expect(() => appendMediaOptions(new FormData(), 'a.wav', { ...defaults, audioIndex })).toThrow('非负整数')
    expect(() => appendMediaOptions(new FormData(), 'a.wav', { ...defaults, subtitleLanguage: 'x'.repeat(33) })).toThrow('32')
    const form = new FormData()
    appendMediaOptions(form, 'a.wav', { ...defaults, audioMode: 'skip', subtitleMode: 'skip', audioIndex: '2', subtitleIndex: '3', subtitleLanguage: 'zho' })
    expect(Object.fromEntries(form)).toEqual({ media_audio_mode: 'skip', media_subtitle_mode: 'skip' })
  })
  it.each(['clip.mp4', 'recording.wav', 'report.pdf'])('submits only applicable multipart controls for %s', async (filename) => {
    const sent: FormData[] = []
    const originalPath = window.location.pathname + window.location.search
    class UploadRequest {
      responseType = ''; response = { task_id: task.task_id }; status = 202; upload = {}; onload: (() => void) | null = null
      open() {} getResponseHeader() { return null }
      send(form: FormData) { sent.push(form); queueMicrotask(() => this.onload?.()) }
    }
    vi.stubGlobal('XMLHttpRequest', UploadRequest)
    vi.stubGlobal('fetch', vi.fn(async (url: unknown) => new Response(JSON.stringify(String(url).includes('/capabilities') ? { allowed_suffixes: ['.mp4', '.wav', '.pdf'], max_upload_bytes: 999999, task_filters: [] } : String(url).includes('/events') ? { items: [] } : String(url).includes(`/tasks/${task.task_id}`) ? task : { items: [] }), { headers: { 'Content-Type': 'application/json' } })))
    const { container } = render(<App />)
    fireEvent.change(container.querySelector('input[type=file]')!, { target: { files: [new File(['sample'], filename)] } })
    fireEvent.submit(container.querySelector('form')!)
    await waitFor(() => expect(sent).toHaveLength(1))
    expect(sent[0].get('parse_mode')).toBe('auto')
    expect(sent[0].get('media_audio_mode')).toBe(filename.endsWith('.pdf') ? null : 'auto')
    expect(sent[0].get('media_subtitle_mode')).toBe(filename.endsWith('.pdf') ? null : 'auto')
    await waitFor(() => expect(screen.queryByText('正在创建任务…')).not.toBeInTheDocument())
    window.history.replaceState({}, '', originalPath)
  })
  it('uses labeled controls and explains video/audio defaults truthfully', async () => {
    function Controls() { const [value, onChange] = useState(defaults); return <MediaUploadOptions kind="video" value={value} onChange={onChange as any} /> }
    render(<Controls />)
    expect(screen.getByText(/默认提取已有文本字幕，不生成音频文件/)).toBeInTheDocument()
    expect(screen.getByText(/不执行语音转写/)).toBeInTheDocument()
    await chooseOption('音轨处理', '跳过音轨处理')
    expect(screen.getByLabelText(/音轨编号/)).toBeDisabled()
    await chooseOption('字幕处理', '跳过字幕处理')
    expect(screen.getByLabelText(/字幕轨编号/)).toBeDisabled()
    expect(screen.getByLabelText(/字幕语言/)).toHaveAttribute('maxlength', '32')
  })
  it('mounts media settings in App only after choosing media and hides them for PDF', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ items: [], allowed_suffixes: ['.mp4', '.pdf'], max_upload_bytes: 999999, task_filters: [] }), { headers: { 'Content-Type': 'application/json' } })))
    const { container } = render(<App />)
    const input = container.querySelector('input[type=file]')!
    expect(screen.queryByText('视频处理设置')).not.toBeInTheDocument()
    fireEvent.change(input, { target: { files: [new File(['video'], 'clip.mp4', { type: 'video/mp4' })] } })
    expect(await screen.findByText('视频处理设置')).toBeInTheDocument()
    fireEvent.change(input, { target: { files: [new File(['pdf'], 'report.pdf', { type: 'application/pdf' })] } })
    expect(screen.queryByText('视频处理设置')).not.toBeInTheDocument()
  })
})

const mediaDocument = { document_type: 'video', metadata: { media: { media_type: 'video', duration_ms: 62500, format: 'matroska', video_streams: [{ width: 1920, height: 1080 }], audio_streams: [], subtitle_streams: [{ index: 2 }], selected_subtitle_stream_index: 2, stages: [{ name: 'probe', status: 'success' }, { name: 'audio', status: 'skipped', reason: 'not_requested' }], subtitle_available: true, transcript_available: false, asr_status: 'not_requested', subtitle_cue_count: 3, content_scope: 'subtitles', timeline_source: 'embedded_subtitle' } } }
function MediaTask({ tab = 'overview' }: { tab?: string }) { return <TaskView task={{ ...task, status: 'succeeded', result: { ...task.result, status: 'succeeded', document: mediaDocument } } as any} document={mediaDocument} headingRef={createRef()} events={[]} plans={[]} tables={[]} representations={{}} artifacts={[]} activeTab={tab} setActiveTab={vi.fn()} onCancel={vi.fn()} onRetry={vi.fn()} onDelete={vi.fn()} backToList={vi.fn()} /> }
describe('media result scope', () => {
  it('renders dimensions, original duration, stage outcomes and no-ASR warning without fetching timeline', () => {
    const fetch = vi.fn(); vi.stubGlobal('fetch', fetch)
    render(<MediaTask />)
    expect(screen.getByRole('heading', { name: '视频处理概览' })).toBeInTheDocument()
    expect(screen.getByText('1920 × 1080')).toBeInTheDocument()
    expect(screen.getByText('1 分 2 秒')).toBeInTheDocument()
    expect(screen.getByText('已有文本字幕')).toBeInTheDocument()
    expect(screen.getByText('按本次设置跳过')).toBeInTheDocument()
    expect(screen.getByText(/未执行语音转写/)).toBeInTheDocument()
    expect(screen.getByRole('tab', { name: '字幕时间轴' })).toBeInTheDocument()
    expect(fetch).not.toHaveBeenCalled()
  })
  it('labels metadata-only audio without claiming speech content or frames', () => {
    render(<MediaSummary media={{ ...mediaDocument.metadata.media, media_type: 'audio', subtitle_available: false, content_scope: 'metadata_only' }} />)
    expect(screen.getByText('仅媒体信息')).toBeInTheDocument()
    expect(screen.queryByText('画面尺寸')).not.toBeInTheDocument()
    expect(screen.getByRole('heading', { name: '音频处理概览' })).toBeInTheDocument()
  })
  it('retains old payload-only media artifact views without fabricating a timeline', () => {
    render(<TaskView task={{ ...task, status: 'succeeded', result: { ...task.result, status: 'succeeded', document: null } } as any} headingRef={createRef()} events={[]} plans={[]} tables={[]} representations={{}} artifacts={[{ artifact_id: 'old', filename: 'old.normalized.wav' }]} activeTab="artifacts" setActiveTab={vi.fn()} onCancel={vi.fn()} onRetry={vi.fn()} onDelete={vi.fn()} backToList={vi.fn()} />)
    expect(screen.getByText('old.normalized.wav')).toBeInTheDocument()
    expect(screen.queryByRole('tab', { name: '字幕时间轴' })).not.toBeInTheDocument()
  })
})

describe('media subtitle timeline', () => {
  it('formats long original timestamps and rejects invalid values', () => {
    expect(mediaTimestamp(3661234)).toBe('01:01:01.234')
    expect(mediaTimestamp(-1)).toBe('—')
  })
  it('uses the composite server cursor for equal-time subtitles and supports back navigation', async () => {
    const fetch = vi.fn(async (url: unknown) => new Response(JSON.stringify(String(url).includes('after_index=7') ? { segments: [{ start_ms: 0, end_ms: 1200, text: '同时间第二条', source: 'embedded_subtitle', stream_index: 2, cue_index: 8 }], next_cursor: null } : { segments: [{ start_ms: 0, end_ms: 1000, text: '第一条', source: 'embedded_subtitle', stream_index: 2, cue_index: 7 }], next_cursor: { after_ms: 0, after_index: 7 } }), { headers: { 'Content-Type': 'application/json' } }))
    vi.stubGlobal('fetch', fetch)
    render(<MediaTask tab="timeline" />)
    expect(await screen.findByText('第一条')).toBeInTheDocument()
    expect(fetch.mock.calls[0][0]).toContain('after_ms=0&after_index=-1&limit=100')
    expect(screen.getByText('00:00:00.000–00:00:01.000')).toBeInTheDocument()
    expect(screen.getByText('内嵌字幕 · 轨道 2')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '下一页' }))
    expect(await screen.findByText('同时间第二条')).toBeInTheDocument()
    expect(fetch.mock.calls[1][0]).toContain('after_ms=0&after_index=7')
    expect(screen.getByRole('button', { name: '下一页' })).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: '上一页' }))
    expect(await screen.findByText('第一条')).toBeInTheDocument()
    expect(fetch).toHaveBeenCalledTimes(3)
  })
  it('shows retry and empty states without fetching a full document', async () => {
    const fetch = vi.fn().mockResolvedValueOnce(new Response(JSON.stringify({ detail: { message: '暂时不可用' } }), { status: 503 })).mockResolvedValueOnce(new Response(JSON.stringify({ segments: [], next_cursor: null })))
    vi.stubGlobal('fetch', fetch)
    render(<MediaTimeline taskId="task-media" />)
    expect(await screen.findByRole('alert')).toHaveTextContent('暂时不可用')
    fireEvent.click(screen.getByRole('button', { name: '重试字幕' }))
    expect(await screen.findByText('当前没有可显示的文本字幕。')).toBeInTheDocument()
    expect(fetch).toHaveBeenCalledTimes(2)
    expect(fetch.mock.calls.every(([url]) => String(url).includes('/timeline?'))).toBe(true)
  })
  it('aborts stale requests and ignores results after switching task', async () => {
    const pending: { url: string; signal: AbortSignal; resolve: (response: Response) => void }[] = []
    vi.stubGlobal('fetch', vi.fn((url: string, init: RequestInit) => new Promise<Response>((resolve) => pending.push({ url, signal: init.signal as AbortSignal, resolve }))))
    const { rerender } = render(<MediaTimeline taskId="task-old" />)
    await waitFor(() => expect(pending).toHaveLength(1))
    rerender(<MediaTimeline taskId="task-new" />)
    await waitFor(() => expect(pending).toHaveLength(2))
    expect(pending[0].signal.aborted).toBe(true)
    pending[1].resolve(new Response(JSON.stringify({ segments: [{ start_ms: 1, end_ms: 2, text: '新任务字幕', source: 'embedded_subtitle', cue_index: 0 }], next_cursor: null })))
    expect(await screen.findByText('新任务字幕')).toBeInTheDocument()
    pending[0].resolve(new Response(JSON.stringify({ segments: [{ start_ms: 1, end_ms: 2, text: '旧任务字幕', source: 'embedded_subtitle', cue_index: 0 }], next_cursor: null })))
    await new Promise((resolve) => setTimeout(resolve, 0))
    expect(screen.queryByText('旧任务字幕')).not.toBeInTheDocument()
  })
})


describe('OCR image region reconstruction', () => {
  const image = { filename: 'crop.png', relative_path: 'images/crop.png', page_number: 1, bbox: [10, 20, 50, 40], confidence: .9 }
  const text = { kind: 'text', text: '文字', bbox: [0, 0, 20, 10], metadata: { confidence: .99 } }
  const block = { kind: 'image', bbox: image.bbox, metadata: image }
  const doc = { document_type: 'image', source_file: { file_id: 'file_1' }, metadata: { result_storage: { schema_version: 1 } }, pages: [{ page_number: 1, width: 100, height: 200, blocks: [text, block] }], images: [image] }
  it('renders actual crop at page bbox and separates counts', () => {
    render(<OcrProofing document={doc} taskId="task_1" />)
    const crop = screen.getByRole('img', { name: '图片块 2：crop.png' })
    expect(crop).toHaveAttribute('src', '/api/v1/tasks/task_1/result/files/images/crop.png')
    expect(crop.parentElement).toHaveStyle({ left: '10%', top: '10%', width: '40%', height: '10%' })
    expect(screen.getByText(/1 个文本块、1 个图片块/)).toBeInTheDocument()
    fireEvent.click(screen.getAllByRole('button', { name: '图片块 2：crop.png' })[1])
    expect(screen.getByText('图片块 2')).toBeInTheDocument()
  })
  it('merges omitted page images and deduplicates existing blocks', () => {
    expect(ocrPages(doc)[0].blocks).toHaveLength(2)
    expect(ocrPages({ ...doc, pages: [{ page_number: 1, width: 100, height: 200, blocks: [text] }] })[0].blocks).toHaveLength(2)
  })
  it('resolves legacy crop and refuses unsafe URLs', () => {
    expect(ocrCropUrl(block, 'task_1', {}, [{ filename: 'crop.png', artifact_id: 'artifact_1', download_url: '/api/v1/tasks/task_1/artifacts/artifact_1' }])).toBe('/api/v1/tasks/task_1/artifacts/artifact_1')
    expect(ocrCropUrl({ ...block, metadata: { relative_path: 'images/../../secret' } }, 'task_1', doc)).toBe('')
  })
  it('shows load error and resets when resource changes', () => {
    const view = render(<OcrProofing document={doc} taskId="task_1" />)
    fireEvent.error(screen.getByRole('img', { name: '图片块 2：crop.png' }))
    expect(screen.getByText('图片加载失败')).toBeVisible()
    view.rerender(<OcrProofing document={doc} taskId="task_2" />)
    expect(screen.getByRole('img', { name: '图片块 2：crop.png' })).toHaveAttribute('src', '/api/v1/tasks/task_2/result/files/images/crop.png')
    expect(screen.queryByText('图片加载失败')).not.toBeInTheDocument()
  })
  it('shows unavailable message when crop reference is missing', () => {
    render(<OcrProofing document={{ ...doc, metadata: {} }} taskId="task_1" />)
    expect(screen.getByText('图片文件不可用')).toBeVisible()
  })
})
