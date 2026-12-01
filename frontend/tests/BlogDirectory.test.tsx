import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { BlogDirectory } from '../src/features/blog/BlogDirectory'
import { getPublicBlogLinks, getBlogPosts, getPublicBlogTags, type BlogPostPreview } from '../src/lib/api'

vi.mock('../src/lib/api', () => ({ getBlogPosts: vi.fn(), getPublicBlogTags: vi.fn(), getPublicBlogLinks: vi.fn() }))

const post: BlogPostPreview = { id: 'one', slug: 'engineering', title: '工程实践', excerpt: '模块与写作', cover_image_url: null, category: null, is_featured: true, read_time_minutes: 3, published_at: '2026-09-02T00:00:00Z', author: { id: 'author', handle: 'genesis', display_name: 'Genesis', avatar_url: null }, tags: [{ id: 'tag', slug: 'engineering', name: '工程' }] }

function Location() { const location = useLocation(); return <output aria-label="当前路径">{location.pathname}{location.search}</output> }
function open(path = '/blog') { return render(<MemoryRouter initialEntries={[path]}><BlogDirectory /><Location /></MemoryRouter>) }

describe('公开博客目录', () => {
  beforeEach(() => {
    vi.mocked(getBlogPosts).mockResolvedValue({ items: [post], total: 1 })
    vi.mocked(getPublicBlogTags).mockResolvedValue([{ id: 'tag', slug: 'engineering', name: '工程', post_count: 14 }])
    vi.mocked(getPublicBlogLinks).mockResolvedValue({ items: [], total: 0 })
  })
  afterEach(() => { vi.resetAllMocks(); vi.unstubAllGlobals() })

  it('使用全站标签计数与 URL 筛选，收起侧栏仍保留导航名称', async () => {
    open()
    expect(await screen.findByRole('link', { name: '阅读 工程实践' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '筛选标签 工程' })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '展开标签列表' }))
    expect(screen.getByRole('button', { name: '筛选标签 工程' })).toHaveTextContent('14')
    fireEvent.click(screen.getByRole('button', { name: '收起标签列表' }))
    expect(screen.queryByRole('button', { name: '筛选标签 工程' })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '收起博客侧栏' }))
    expect(screen.getByRole('link', { name: '我的账户' })).toHaveAttribute('href', '/account')
    expect(screen.getByRole('link', { name: '前往工具箱' })).toHaveAttribute('href', '/toolbox')
    expect(screen.getByRole('link', { name: '前往媒体' })).toHaveAttribute('href', '/media')
    expect(screen.queryByRole('link', { name: '页面' })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '工程' }))
    await waitFor(() => expect(getBlogPosts).toHaveBeenLastCalledWith(expect.any(AbortSignal), undefined, { q: '', tag: 'engineering', offset: undefined }))
    expect(screen.getByLabelText('当前路径')).toHaveTextContent('/blog?tag=engineering')
  })

  it('搜索直达阅读区，清除条件仍留在阅读区，首页入口返回封面', async () => {
    const scrollTargets: Element[] = []
    const scroll = vi.spyOn(Element.prototype, 'scrollIntoView').mockImplementation(function (this: Element) { scrollTargets.push(this) })
    try {
      open('/blog?q=工程')
      expect(await screen.findByRole('link', { name: '阅读 工程实践' })).toBeInTheDocument()
      const hero = screen.getByRole('region', { name: 'Genesis Journal 首屏' })
      const heroText = hero.querySelector('blockquote')?.textContent
      const heroImage = hero.querySelector('img')?.getAttribute('src')
      expect(scrollTargets.at(-1)).toHaveClass('portal-reading-layout')
      fireEvent.click(screen.getByRole('button', { name: '清除筛选' }))
      await waitFor(() => expect(getBlogPosts).toHaveBeenLastCalledWith(expect.any(AbortSignal), undefined, { q: '', tag: '', offset: undefined }))
      expect(scrollTargets.at(-1)).toHaveClass('portal-reading-layout')
      fireEvent.click(screen.getByRole('link', { name: '博客首页' }))
      expect(scrollTargets.at(-1)).toHaveAttribute('id', 'top')
      expect(hero.querySelector('blockquote')?.textContent).toBe(heroText)
      expect(hero.querySelector('img')?.getAttribute('src')).toBe(heroImage)
    } finally { scroll.mockRestore() }
  })

  it('收起后仍可从标签图标展开，隐藏列表不可交互且恢复时保留筛选', async () => {
    open('/blog?tag=engineering')
    await screen.findByRole('link', { name: '阅读 工程实践' })
    fireEvent.click(screen.getByRole('button', { name: '收起博客侧栏' }))
    fireEvent.click(screen.getByRole('button', { name: '展开标签列表' }))
    expect(screen.getByRole('button', { name: '收起博客侧栏' })).toHaveAttribute('aria-expanded', 'true')
    expect(screen.getByRole('button', { name: '筛选标签 工程' })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByRole('link', { name: '博客首页' })).not.toHaveAttribute('aria-current')
    fireEvent.click(screen.getByRole('button', { name: '收起博客侧栏' }))
    const toggle = screen.getByRole('button', { name: '展开标签列表' })
    expect(document.getElementById(toggle.getAttribute('aria-controls')!)).toHaveAttribute('inert')
    expect(screen.queryByRole('button', { name: '筛选标签 工程' })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '展开博客侧栏' }))
    expect(screen.getByRole('button', { name: '筛选标签 工程' })).toHaveAttribute('aria-pressed', 'true')
  })

  it('标签失败可原位重试，空标签显示说明并保留首页入口', async () => {
    vi.mocked(getPublicBlogTags).mockRejectedValueOnce(new Error('暂时不可用')).mockResolvedValueOnce([])
    open()
    await screen.findByRole('link', { name: '阅读 工程实践' })
    fireEvent.click(screen.getByRole('button', { name: '展开标签列表' }))
    fireEvent.click(await screen.findByRole('button', { name: '标签加载失败，点击重试' }))
    expect(await screen.findByText('暂无标签，可浏览全部文章。')).toBeVisible()
    expect(screen.getByRole('link', { name: '博客首页' })).toHaveAttribute('href', '/blog#top')
  })

  it('分页查询带偏移量，越界时返回最后一页', async () => {
    vi.mocked(getBlogPosts).mockResolvedValue({ items: [post], total: 25 })
    open('/blog?q=工程&tag=engineering&page=99')
    expect(await screen.findByText('第 3 / 3 页')).toBeInTheDocument()
    expect(getBlogPosts).toHaveBeenLastCalledWith(expect.any(AbortSignal), undefined, { q: '工程', tag: 'engineering', offset: 24 })
    fireEvent.click(screen.getByRole('button', { name: '上一页' }))
    expect(await screen.findByText('第 2 / 3 页')).toBeInTheDocument()
  })

  it('普通入口定位首屏，显式文章锚点进入正文，离开时恢复浏览器滚动管理', () => {
    const targets: Element[] = []
    const scroll = vi.spyOn(Element.prototype, 'scrollIntoView').mockImplementation(function (this: Element) { targets.push(this) })
    const restoration = window.history.scrollRestoration
    try {
      const first = open('/blog')
      expect(targets.at(-1)).toHaveAttribute('id', 'top')
      expect(window.history.scrollRestoration).toBe('manual')
      fireEvent(window, new Event('pagehide'))
      expect(window.history.scrollRestoration).toBe(restoration)
      fireEvent(window, new Event('pageshow'))
      expect(window.history.scrollRestoration).toBe('manual')
      first.unmount()
      expect(window.history.scrollRestoration).toBe(restoration)
      const anchored = open('/blog#articles')
      expect(targets.at(-1)).toHaveClass('portal-reading-layout')
      anchored.unmount()
      expect(window.history.scrollRestoration).toBe(restoration)
    } finally { scroll.mockRestore() }
  })

  it('失败可重试，空搜索结果可恢复全部文章', async () => {
    vi.mocked(getBlogPosts).mockRejectedValueOnce(new Error('暂时不可用')).mockResolvedValueOnce({ items: [], total: 0 })
    open('/blog?q=没有')
    expect(await screen.findByRole('alert')).toHaveTextContent('文章暂时未能加载')
    fireEvent.click(screen.getByRole('button', { name: '重新加载' }))
    expect(await screen.findByText('没有匹配的文章')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '查看全部文章' }))
    expect(await screen.findByRole('link', { name: '阅读 工程实践' })).toBeInTheDocument()
    expect(screen.getByLabelText('当前路径')).toHaveTextContent('/blog')
  })

  it('搜索支持输入法组合、查询、清空和焦点恢复', async () => {
    open()
    await screen.findByRole('link', { name: '阅读 工程实践' })
    const trigger = screen.getByRole('button', { name: '搜索文章' })
    trigger.focus(); fireEvent.click(trigger)
    const dialog = screen.getByRole('dialog', { name: '搜索文章' })
    const input = within(dialog).getByRole('textbox', { name: '搜索文章关键词' })
    expect(input).toHaveFocus()
    await within(dialog).findByRole('list', { name: '可浏览的文章' })
    const requests = vi.mocked(getBlogPosts).mock.calls.length
    fireEvent.compositionStart(input)
    fireEvent.change(input, { target: { value: '工程' } })
    await new Promise(resolve => setTimeout(resolve, 350))
    expect(getBlogPosts).toHaveBeenCalledTimes(requests)
    fireEvent.compositionEnd(input)
    expect(await within(dialog).findByRole('link', { name: '工程实践' })).toBeInTheDocument()
    expect(getBlogPosts).toHaveBeenLastCalledWith(expect.any(AbortSignal), 8, { q: '工程' })
    fireEvent.click(within(dialog).getByRole('button', { name: '清空文章搜索' }))
    expect(input).toHaveValue(''); expect(input).toHaveFocus()
    expect(await within(dialog).findByRole('list', { name: '可浏览的文章' })).toBeInTheDocument()
    fireEvent.click(within(dialog).getByRole('button', { name: '关闭文章搜索' }))
    await waitFor(() => expect(trigger).toHaveFocus())
  })

  it('手机导航使用模态菜单，选中标签后关闭并保留筛选', async () => {
    vi.stubGlobal('matchMedia', vi.fn().mockReturnValue({ matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() }))
    open()
    await screen.findByRole('button', { name: '工程' })
    const trigger = screen.getByRole('button', { name: '打开博客导航' })
    trigger.focus()
    fireEvent.click(trigger)
    const dialog = screen.getByRole('dialog', { name: '博客导航菜单' })
    fireEvent.click(within(dialog).getByRole('button', { name: '展开标签列表' }))
    fireEvent.click(within(dialog).getByRole('button', { name: '筛选标签 工程' }))
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(screen.getByLabelText('当前路径')).toHaveTextContent('tag=engineering')
    await waitFor(() => expect(dialog).not.toBeInTheDocument())
    await waitFor(() => expect(trigger).toHaveFocus())
  })
})
