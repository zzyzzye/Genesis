import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { App } from '../src/App'
import { blogDraftKey, createEmptyEditor } from '../src/studio/blogEditor'

const author = { id: 'writing-author', handle: 'writer', display_name: '写作者', avatar_url: null, role: 'owner', bio: '' }
const savedPost = {
  id: 'writing-post', title: '已发布文章', slug: 'writing-post', excerpt: '摘要', content_markdown: '# 文章正文',
  status: 'published', is_featured: false, read_time_minutes: 1, category_id: null, category: null,
  cover_image_url: null, tags: [], author, published_at: '2026-10-01T00:00:00Z',
  created_at: '2026-10-01T00:00:00Z', updated_at: '2026-10-01T00:00:00Z',
}

function requestUrl(input: RequestInfo | URL) { return typeof input === 'string' ? input : input instanceof URL ? input.href : input.url }

function setup(path: string, postList: unknown[] = [], expiredTags = false) {
  vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
  localStorage.setItem('genesis-studio-token', 'writing-test-token')
  window.history.pushState({}, '', path)
  let storedPosts = postList
  let publicPost = savedPost
  const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation((input, init) => {
    const url = requestUrl(input)
    if (expiredTags && url.endsWith('/admin/blog/tags')) return Promise.resolve(new Response('{"detail":"登录已过期"}', { status: 401 }))
    let data: unknown = []
    if (url.endsWith('/auth/me')) data = author
    if (url.endsWith('/admin/blog/posts')) data = storedPosts
    if (url.endsWith(`/blog/posts/${encodeURIComponent(publicPost.slug)}`)) data = publicPost
    if (url.includes('/comments?')) data = { items: [], total: 0 }
    if (url.endsWith('/guide')) data = { status: 'unavailable' }
    if (url.includes('/blog/links?')) data = { items: [], total: 0 }
    if (url.includes('/admin/blog/links?')) data = { items: [], total: 0 }
    if (url.includes('/admin/blog/attachments?')) data = { items: [], total: 0, breadcrumbs: [], max_upload_bytes: 200 * 1024 * 1024 }
    if (init?.method === 'PUT' || init?.method === 'POST') {
      const payload = JSON.parse(typeof init.body === 'string' ? init.body : '{}') as Record<string, unknown>
      data = { ...savedPost, ...payload, updated_at: '2026-10-08T00:00:00Z' }
      publicPost = data as typeof savedPost
      storedPosts = [publicPost]
    }
    return Promise.resolve(new Response(JSON.stringify(data), { status: 200, headers: { 'Content-Type': 'application/json' } }))
  })
  return { view: render(<App />), fetchMock }
}

describe('可靠博客写作流程', () => {
  afterEach(() => { window.history.pushState({}, '', '/'); localStorage.clear(); sessionStorage.clear(); vi.restoreAllMocks() })

  it('图片弹窗校验空链接，取消后保留正文并完成退场', async () => {
    setup('/blog/studio/posts/writing-post/edit', [savedPost])
    fireEvent.click(await screen.findByRole('button', { name: '插入图片' }))
    const dialog = await screen.findByRole('dialog', { name: '插入图片' })
    fireEvent.click(within(dialog).getByRole('button', { name: '保存' }))
    expect(within(dialog).getByRole('alert')).toHaveTextContent('请填写图片链接')
    expect(within(dialog).getByRole('textbox', { name: '图片链接' })).toHaveFocus()
    fireEvent.change(within(dialog).getByRole('textbox', { name: '图片链接' }), { target: { value: 'https://example.com/test.png' } })
    fireEvent.click(within(dialog).getByRole('button', { name: '取消' }))
    expect(dialog).toHaveAttribute('inert')
    await waitFor(() => expect(dialog).not.toBeInTheDocument())
    expect(screen.getByRole('textbox', { name: '文章标题' })).toHaveValue(savedPost.title)
  })

  it('附件读取 401 自动显示登录页与原因，开发环境也不会悄悄跳过提示', async () => {
    const { fetchMock } = setup('/blog/studio/attachments')
    await screen.findByText('这个文件夹还是空的')
    fetchMock.mockResolvedValue(new Response('{"detail":"登录已过期"}', { status: 401 }))
    fireEvent.click(screen.getByRole('button', { name: '刷新列表' }))
    expect(await screen.findByRole('dialog', { name: '登录已失效' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '立即登录' }))
    expect(await screen.findByRole('heading', { name: '登录你的账户' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '上传文件' })).not.toBeInTheDocument()
    expect(localStorage.getItem('genesis-studio-token')).toBeNull()
    expect(fetchMock.mock.calls.some(([input]) => (typeof input === 'string' ? input : input instanceof URL ? input.href : input.url).includes('/auth/dev-login'))).toBe(false)
    await waitFor(() => expect(window.location.pathname).toBe('/account'))
    expect(new URLSearchParams(window.location.search).get('returnTo')).toBe('/blog/studio/attachments')
  })

  it('初始化的可选标签接口失效时，其他接口成功也不会把登录页覆盖回工作台', async () => {
    setup('/blog/studio/posts', [], true)
    expect(await screen.findByRole('dialog', { name: '登录已失效' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '立即登录' }))
    expect(await screen.findByRole('heading', { name: '登录你的账户' })).toBeInTheDocument()
    expect(screen.queryByRole('heading', { name: '文章管理' })).not.toBeInTheDocument()
  })

  it('空白文章打开附件选择也拦截导航，沿用唯一弹窗并可继续选择', async () => {
    setup('/blog/studio/posts/new/edit')
    fireEvent.click(await screen.findByRole('button', { name: '插入附件' }))
    await screen.findByText('这个文件夹还没有附件')
    fireEvent.click(screen.getByRole('button', { name: /返回文章列表/ }))
    expect(await screen.findByRole('dialog', { name: '离开附件选择？' })).toBeInTheDocument()
    expect(screen.getAllByRole('dialog')).toHaveLength(1)
    fireEvent.click(screen.getByRole('button', { name: '继续选择' }))
    expect(screen.getByRole('dialog', { name: '插入附件' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /返回文章列表/ }))
    fireEvent.click(screen.getByRole('button', { name: '确认离开' }))
    await screen.findByRole('heading', { name: '文章管理' })
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  })

  it('附件表单复用唯一导航拦截，继续编辑保留名称，放弃后只显示目标页', async () => {
    setup('/blog/studio/attachments')
    await screen.findByText('这个文件夹还是空的')
    fireEvent.click(screen.getByRole('button', { name: '新建文件夹' }))
    fireEvent.change(screen.getByLabelText('名称'), { target: { value: '未保存文件夹' } })
    fireEvent.click(screen.getByRole('button', { name: '文章' }))
    expect(await screen.findByRole('dialog', { name: '放弃未保存的修改？' })).toBeInTheDocument()
    expect(screen.getAllByRole('dialog')).toHaveLength(1)
    fireEvent.click(screen.getByRole('button', { name: '继续编辑' }))
    expect(screen.getByLabelText('名称')).toHaveValue('未保存文件夹')
    fireEvent.click(screen.getByRole('button', { name: '文章' }))
    fireEvent.click(screen.getByRole('button', { name: '放弃修改' }))
    expect(await screen.findByRole('heading', { name: '文章管理' })).toBeInTheDocument()
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  })

  it('附件表单未保存时，切换目录查询也先确认', async () => {
    setup('/blog/studio/attachments?folder=target-folder')
    await screen.findByText('这个文件夹还是空的')
    fireEvent.click(screen.getByRole('button', { name: '新建文件夹' }))
    fireEvent.change(screen.getByLabelText('名称'), { target: { value: '保留目标位置' } })
    fireEvent.click(screen.getByRole('button', { name: '全部附件' }))
    expect(await screen.findByRole('dialog', { name: '放弃未保存的修改？' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '继续编辑' }))
    expect(screen.getByLabelText('名称')).toHaveValue('保留目标位置')
  })

  it('链接未保存时拦截工作台导航，继续编辑保留内容，放弃后只显示目标页', async () => {
    setup('/blog/studio/links')
    fireEvent.click(await screen.findByRole('button', { name: '新增链接' }))
    fireEvent.change(screen.getByLabelText('名称'), { target: { value: '待保存链接' } })
    fireEvent.click(screen.getByRole('button', { name: '文章' }))
    expect(await screen.findByRole('dialog', { name: '放弃未保存的链接？' })).toBeInTheDocument()
    expect(screen.getAllByRole('dialog')).toHaveLength(1)
    fireEvent.click(screen.getByRole('button', { name: '继续编辑' }))
    expect(screen.getByLabelText('名称')).toHaveValue('待保存链接')
    fireEvent.click(screen.getByRole('button', { name: '文章' }))
    fireEvent.click(screen.getByRole('button', { name: '放弃修改' }))
    expect(await screen.findByRole('heading', { name: '文章管理' })).toBeInTheDocument()
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  })

  it('未保存的新文章可预览、返回编辑，并在离开时确认', async () => {
    setup('/blog/studio/posts/new/edit')
    const title = await screen.findByRole('textbox', { name: '文章标题' })
    fireEvent.change(title, { target: { value: '预览验收' } })
    fireEvent.click(screen.getByRole('button', { name: '预览' }))
    expect(title.closest('.studio-workspace')).toHaveAttribute('inert')
    expect(await screen.findByRole('heading', { name: '预览验收' })).toBeInTheDocument()
    expect(window.location.pathname).toBe('/blog/studio/posts/new')
    fireEvent.click(screen.getByRole('button', { name: '编辑文章' }))
    expect(screen.getByRole('heading', { name: '预览验收' }).closest('.studio-workspace')).toHaveAttribute('inert')
    expect(await screen.findByRole('textbox', { name: '文章标题' })).toHaveValue('预览验收')
    fireEvent.click(screen.getByRole('button', { name: '← 返回文章列表' }))
    const dialog = await screen.findByRole('dialog', { name: '还有未保存的内容' })
    fireEvent.click(within(dialog).getByRole('button', { name: '取消' }))
    expect(screen.getByRole('textbox', { name: '文章标题' })).toHaveValue('预览验收')
  })

  it('恢复由作者决定，恢复前不会用旧内容覆盖当前页面', async () => {
    const editor = { ...createEmptyEditor(), title: '刷新前的草稿', contentMarkdown: '# 待恢复正文' }
    sessionStorage.setItem(blogDraftKey(author.id, null), JSON.stringify({ editor, savedAt: Date.now() }))
    setup('/blog/studio/posts/new/edit')
    expect(await screen.findByRole('button', { name: '恢复内容' })).toBeInTheDocument()
    expect(screen.getByRole('textbox', { name: '文章标题' })).toHaveValue('')
    fireEvent.click(screen.getByRole('button', { name: '恢复内容' }))
    expect(screen.getByRole('textbox', { name: '文章标题' })).toHaveValue('刷新前的草稿')
    expect(await screen.findByRole('heading', { name: '待恢复正文' })).toBeInTheDocument()
  })

  it('空白草稿可保存，空白内容不能进入发布确认', async () => {
    const { fetchMock } = setup('/blog/studio/posts/new/edit')
    await screen.findByRole('textbox', { name: '文章标题' })
    fireEvent.click(screen.getByRole('button', { name: '发布' }))
    expect(screen.getByText('发布前请填写标题和正文。')).toBeInTheDocument()
    expect(screen.queryByRole('dialog', { name: '发布前检查' })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '保存草稿' }))
    expect(await screen.findByText('草稿已保存到站点。')).toBeInTheDocument()
    expect(window.location.pathname).toBe('/blog/studio/posts/writing-post/edit')
    const call = fetchMock.mock.calls.find(([, init]) => init?.method === 'POST')
    expect(JSON.parse(typeof call?.[1]?.body === 'string' ? call[1].body : '{}')).toMatchObject({ status: 'draft', title: '未命名文章', content_markdown: '' })
  })

  it('更新发布先审阅，保留发布状态并携带版本，只提交一次', async () => {
    const { fetchMock } = setup('/blog/studio/posts/writing-post/edit', [savedPost])
    fireEvent.change(await screen.findByRole('textbox', { name: '文章标题' }), { target: { value: '修改后的文章' } })
    expect(screen.queryByRole('button', { name: '保存草稿' })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '更新发布' }))
    const dialog = await screen.findByRole('dialog', { name: '更新已发布文章' })
    expect(dialog).toHaveTextContent('修改后的文章')
    const confirm = within(dialog).getByRole('button', { name: '确认更新发布' })
    fireEvent.click(confirm)
    fireEvent.click(confirm)
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(await screen.findByText('文章已更新')).toBeInTheDocument()
    expect(window.location.pathname).toBe('/articles/writing-post')
    expect(await screen.findByRole('heading', { name: '修改后的文章', level: 1 })).toBeInTheDocument()
    expect(screen.getByRole('link', { name: '继续编辑' })).toHaveAttribute('href', '/blog/studio/posts/writing-post/edit')
    const writes = fetchMock.mock.calls.filter(([, init]) => init?.method === 'PUT')
    expect(writes).toHaveLength(1)
    const body = writes[0]?.[1]?.body
    expect(JSON.parse(typeof body === 'string' ? body : '{}')).toMatchObject({ status: 'published', expected_updated_at: savedPost.updated_at })
    expect(sessionStorage.getItem(blogDraftKey(author.id, savedPost.id))).toBeNull()
  })

  it('新文章发布后直接展示公开文章与成功回执，继续编辑没有恢复或离开弹窗', async () => {
    const draft = { ...createEmptyEditor(), title: '第一次发布', slug: 'first-publication', contentMarkdown: '# 新文章正文' }
    sessionStorage.setItem(blogDraftKey(author.id, null), JSON.stringify({ editor: draft, savedAt: Date.now() }))
    const { fetchMock } = setup('/blog/studio/posts/new/edit')
    fireEvent.click(await screen.findByRole('button', { name: '恢复内容' }))
    fireEvent.click(screen.getByRole('button', { name: '发布' }))
    const dialog = await screen.findByRole('dialog', { name: '发布前检查' })
    fireEvent.click(within(dialog).getByRole('button', { name: '确认发布' }))
    const receipt = await screen.findByText('文章已发布')
    expect(receipt.closest('[role="status"]')).toHaveFocus()
    expect(await screen.findByRole('heading', { name: '第一次发布', level: 1 })).toBeInTheDocument()
    expect(window.location.pathname).toBe('/articles/first-publication')
    expect(sessionStorage.getItem(blogDraftKey(author.id, null))).toBeNull()
    expect(fetchMock.mock.calls.filter(([input, init]) => requestUrl(input).endsWith('/admin/blog/posts') && init?.method === 'POST')).toHaveLength(1)
    fireEvent.click(screen.getByRole('link', { name: '继续编辑' }))
    expect(await screen.findByRole('textbox', { name: '文章标题' })).toHaveValue('第一次发布')
    expect(screen.queryByRole('button', { name: '恢复内容' })).not.toBeInTheDocument()
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it('发布失败保留当前修改与暂存，重试成功后才离开编辑器', async () => {
    const { fetchMock } = setup('/blog/studio/posts/writing-post/edit', [savedPost])
    fireEvent.change(await screen.findByRole('textbox', { name: '文章标题' }), { target: { value: '失败后保留的修改' } })
    fireEvent.click(screen.getByRole('button', { name: '更新发布' }))
    const dialog = await screen.findByRole('dialog', { name: '更新已发布文章' })
    fetchMock.mockResolvedValueOnce(new Response('{"detail":"服务暂时不可用"}', { status: 503 }))
    fireEvent.click(within(dialog).getByRole('button', { name: '确认更新发布' }))
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('服务暂时不可用')
    expect(window.location.pathname).toBe('/blog/studio/posts/writing-post/edit')
    expect(sessionStorage.getItem(blogDraftKey(author.id, savedPost.id))).toContain('失败后保留的修改')
    fireEvent.click(within(dialog).getByRole('button', { name: '取消' }))
    expect(screen.getByRole('textbox', { name: '文章标题' })).toHaveValue('失败后保留的修改')
    fireEvent.click(screen.getByRole('button', { name: '更新发布' }))
    fireEvent.click(within(await screen.findByRole('dialog', { name: '更新已发布文章' })).getByRole('button', { name: '确认更新发布' }))
    expect(await screen.findByText('文章已更新')).toBeInTheDocument()
    expect(window.location.pathname).toBe('/articles/writing-post')
  })

  it('发布成功而公开页读取失败时保留成功回执，重试不重复发布', async () => {
    const { fetchMock } = setup('/blog/studio/posts/writing-post/edit', [savedPost])
    await screen.findByRole('textbox', { name: '文章标题' })
    const original = fetchMock.getMockImplementation()!
    fetchMock.mockImplementation((input, init) => requestUrl(input).endsWith('/blog/posts/writing-post') && !requestUrl(input).includes('/admin/')
      ? Promise.resolve(new Response('{"detail":"读取暂时不可用"}', { status: 503 })) : original(input, init))
    fireEvent.click(screen.getByRole('button', { name: '更新发布' }))
    fireEvent.click(within(await screen.findByRole('dialog', { name: '更新已发布文章' })).getByRole('button', { name: '确认更新发布' }))
    expect(await screen.findByText('文章已更新')).toBeInTheDocument()
    expect(await screen.findByRole('alert')).toHaveTextContent('发布已成功，公开页面暂时未能加载')
    fireEvent.click(screen.getByRole('button', { name: '重新加载文章' }))
    await screen.findByRole('alert')
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'PUT')).toHaveLength(1)
    expect(screen.getByRole('link', { name: '继续编辑' })).toBeInTheDocument()
  })

  it('保存冲突保留输入，核对最新版本后可继续编辑并保存', async () => {
    const { fetchMock } = setup('/blog/studio/posts/writing-post/edit', [savedPost])
    fireEvent.change(await screen.findByRole('textbox', { name: '文章标题' }), { target: { value: '本地修改' } })
    let writeCount = 0
    const latest = { ...savedPost, title: '站点上的新标题', content_markdown: '站点的新正文', updated_at: '2026-10-08T00:00:00Z' }
    let published = latest
    fetchMock.mockImplementation((input, init) => {
      const url = requestUrl(input)
      if (init?.method === 'PUT') {
        writeCount += 1
        if (writeCount === 1) return Promise.resolve(new Response(JSON.stringify({ detail: '文章版本冲突' }), { status: 409 }))
        const payload = JSON.parse(typeof init.body === 'string' ? init.body : '{}') as Record<string, unknown>
        published = { ...latest, ...payload }
        return Promise.resolve(new Response(JSON.stringify(published), { status: 200 }))
      }
      if (url.endsWith('/blog/posts/writing-post')) return Promise.resolve(new Response(JSON.stringify(published), { status: 200 }))
      if (url.includes('/comments?')) return Promise.resolve(new Response('{"items":[],"total":0}', { status: 200 }))
      if (url.includes('/blog/links?')) return Promise.resolve(new Response('{"items":[],"total":0}', { status: 200 }))
      if (url.endsWith('/admin/blog/posts/writing-post')) return Promise.resolve(new Response(JSON.stringify(latest), { status: 200 }))
      return Promise.resolve(new Response(JSON.stringify(url.endsWith('/auth/me') ? author : []), { status: 200 }))
    })
    fireEvent.click(screen.getByRole('button', { name: '更新发布' }))
    const dialog = await screen.findByRole('dialog', { name: '更新已发布文章' })
    fireEvent.click(within(dialog).getByRole('button', { name: '确认更新发布' }))
    expect(await screen.findByText(/请求失败：HTTP 409/)).toHaveTextContent('文章版本冲突')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(screen.getByRole('textbox', { name: '文章标题' })).toHaveValue('本地修改')
    expect(sessionStorage.getItem(blogDraftKey(author.id, savedPost.id))).toContain('本地修改')
    fireEvent.click(screen.getByRole('button', { name: '核对站点版本' }))
    const comparison = await screen.findByRole('dialog', { name: '核对文章版本' })
    expect(comparison).toHaveTextContent('站点的新正文')
    fireEvent.click(within(comparison).getByRole('button', { name: '保留当前内容继续编辑' }))
    expect(screen.getByRole('textbox', { name: '文章标题' })).toHaveValue('本地修改')
    fireEvent.click(screen.getByRole('button', { name: '更新发布' }))
    fireEvent.click(within(await screen.findByRole('dialog', { name: '更新已发布文章' })).getByRole('button', { name: '确认更新发布' }))
    expect(await screen.findByText('文章已更新')).toBeInTheDocument()
    expect(window.location.pathname).toBe('/articles/writing-post')
    const lastWrite = fetchMock.mock.calls.filter(([, init]) => init?.method === 'PUT').at(-1)?.[1]?.body
    expect(JSON.parse(typeof lastWrite === 'string' ? lastWrite : '{}')).toMatchObject({ title: '本地修改', expected_updated_at: latest.updated_at })
  })
})
