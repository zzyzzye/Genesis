import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { useState } from 'react'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { BlogSearch } from '../src/features/blog/BlogSearch'
import { getBlogPosts, type BlogPostPreview } from '../src/lib/api'

vi.mock('../src/lib/api', () => ({ getBlogPosts: vi.fn() }))

const post: BlogPostPreview = { id: 'one', slug: 'engineering', title: '工程实践', excerpt: '从模块到可维护的代码', cover_image_url: null, category: null, is_featured: false, read_time_minutes: 3, published_at: '2026-09-02T00:00:00Z', author: { id: 'author', handle: 'genesis', display_name: 'Genesis', avatar_url: null }, tags: [{ id: 'tag', slug: 'engineering', name: '工程' }] }
const response = { items: [post], total: 1 }

function Location() {
  const location = useLocation()
  return <output aria-label="文章返回地址">{(location.state as { blogReturnTo?: string } | null)?.blogReturnTo}</output>
}

function Harness({ initialQuery = '', onSearch = vi.fn() }: { initialQuery?: string; onSearch?: (query: string) => void }) {
  const [open, setOpen] = useState(false)
  return <MemoryRouter><button onClick={() => setOpen(true)}>打开搜索</button><BlogSearch open={open} initialQuery={initialQuery} onClose={() => setOpen(false)} onSearch={onSearch} /><Location /></MemoryRouter>
}

function launch(props: Parameters<typeof Harness>[0] = {}) {
  render(<Harness {...props} />)
  const trigger = screen.getByRole('button', { name: '打开搜索' })
  trigger.focus()
  fireEvent.click(trigger)
  return { trigger, input: screen.getByRole('textbox', { name: '搜索文章关键词' }) }
}

afterEach(() => vi.resetAllMocks())

describe('文章搜索面板', () => {
  it('打开即可浏览文章，方向键在输入框和真实文章链接间移动', async () => {
    vi.mocked(getBlogPosts).mockResolvedValue(response)
    const { input } = launch()
    const link = await screen.findByRole('link', { name: post.title })
    expect(screen.getByText(post.excerpt)).toBeInTheDocument()
    expect(screen.getByText('3 分钟阅读')).toBeInTheDocument()
    expect(input).toHaveFocus()
    fireEvent.keyDown(input, { key: 'ArrowDown' })
    expect(link).toHaveFocus()
    fireEvent.keyDown(link, { key: 'ArrowUp' })
    expect(input).toHaveFocus()
    fireEvent.click(link)
    expect(screen.getByLabelText('文章返回地址')).toHaveTextContent('/blog#articles')
    await waitFor(() => expect(screen.queryByRole('dialog', { hidden: true })).not.toBeInTheDocument())
  })

  it('新关键词取消旧请求，即使旧响应晚到也不会覆盖新结果', async () => {
    let resolveOld!: (data: typeof response) => void
    let oldSignal: AbortSignal | undefined
    vi.mocked(getBlogPosts).mockImplementation((signal, _limit, filters) => {
      if (filters?.q === '旧') {
        oldSignal = signal
        return new Promise(resolve => { resolveOld = resolve })
      }
      return Promise.resolve({ items: [{ ...post, title: filters?.q === '新' ? '新的文章' : post.title }], total: 1 })
    })
    const { input } = launch()
    await screen.findByRole('link', { name: post.title })
    fireEvent.change(input, { target: { value: '旧' } })
    await waitFor(() => expect(oldSignal).toBeDefined())
    fireEvent.change(input, { target: { value: '新' } })
    expect(oldSignal?.aborted).toBe(true)
    await screen.findByRole('link', { name: '新的文章' })
    await act(async () => { resolveOld(response); await Promise.resolve() })
    expect(screen.queryByRole('link', { name: post.title })).not.toBeInTheDocument()
    expect(screen.getByRole('link', { name: '新的文章' })).toBeInTheDocument()
  })

  it('错误重试保留关键词，无结果后可以清空并恢复文章浏览', async () => {
    vi.mocked(getBlogPosts).mockRejectedValueOnce(new Error('不可用')).mockResolvedValueOnce({ items: [], total: 0 }).mockResolvedValue(response)
    const { input } = launch({ initialQuery: '没有' })
    fireEvent.click(await screen.findByRole('button', { name: '重新搜索' }))
    expect(input).toHaveValue('没有')
    await screen.findByRole('heading', { name: '没有找到匹配的文章' })
    fireEvent.click(screen.getByRole('button', { name: '浏览全部文章' }))
    expect(input).toHaveValue('')
    expect(input).toHaveFocus()
    expect(await screen.findByRole('list', { name: '可浏览的文章' })).toBeInTheDocument()
  })

  it('输入法确认不提交搜索，显式提交会使用整理后的关键词', async () => {
    vi.mocked(getBlogPosts).mockResolvedValue(response)
    const onSearch = vi.fn()
    const { input } = launch({ onSearch })
    await screen.findByRole('link', { name: post.title })
    fireEvent.compositionStart(input)
    fireEvent.change(input, { target: { value: ' 工程 ' } })
    fireEvent.submit(screen.getByRole('search'))
    expect(onSearch).not.toHaveBeenCalled()
    fireEvent.compositionEnd(input)
    fireEvent.submit(screen.getByRole('search'))
    expect(onSearch).toHaveBeenCalledWith('工程')
  })

  it('Escape 保留退场后恢复焦点，关闭时取消未完成请求', async () => {
    let signal: AbortSignal | undefined
    vi.mocked(getBlogPosts).mockImplementation(value => { signal = value; return new Promise(() => {}) })
    const { trigger } = launch()
    await waitFor(() => expect(signal).toBeDefined())
    const dialog = screen.getByRole('dialog', { name: '搜索文章' })
    expect(within(dialog).getByRole('textbox')).toHaveFocus()
    const cancel = new Event('cancel', { cancelable: true })
    fireEvent(dialog, cancel)
    expect(cancel.defaultPrevented).toBe(true)
    expect(signal?.aborted).toBe(true)
    await waitFor(() => expect(dialog).not.toBeInTheDocument())
    await waitFor(() => expect(trigger).toHaveFocus())
  })
})
