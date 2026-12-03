/** 使用合成文章与内存接口，删除验收不接触真实数据。 */
import { useState } from 'react'
import { createRoot } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import '../../styles/base.css'
import '../../styles/shared.css'
import '../../src/studio/styles/shell.css'
import { PostsIndex } from '../../src/studio/PostsIndex'
import type { ArticleBatchWrite, BlogPostAdmin } from '../../src/lib/api'

if (!import.meta.env.DEV || !['localhost', '127.0.0.1'].includes(location.hostname)) throw new Error('仅用于本地浏览器验收')
const params = new URLSearchParams(location.search)
let active: BlogPostAdmin[] = params.get('state') === 'empty' ? [] : [
  'Python 异步编程入门：从同步思维到 async/await',
  '把日常想法写成文章',
  '一次小旅行的记录',
].map((title, index) => ({
  id: `review-${index}`, slug: `review-${index}`, title, excerpt: '用于检查文章列表、单篇删除和批量确认的合成内容。', content_markdown: '本地验收正文',
  cover_image_url: null, category_id: null, category: null, tags: [], status: index ? 'published' : 'draft', is_featured: false, read_time_minutes: 1,
  created_at: '2026-12-03T08:00:00Z', updated_at: '2026-12-03T08:00:00Z', published_at: null,
  author: { id: 'review-author', handle: 'review', display_name: '验收作者', avatar_url: null },
}))
let trashed: BlogPostAdmin[] = []
let failNext = params.get('state') === 'error'
const originalFetch = window.fetch.bind(window)
const json = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } })
window.fetch = async (input, init) => {
  const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.href : input.url, location.origin)
  if (!url.pathname.startsWith('/api/')) return originalFetch(input, init)
  if (url.pathname.endsWith('/posts/bulk') && init?.method === 'POST') {
    if (failNext) { failNext = false; return json({ detail: '模拟请求失败，请重试。' }, 503) }
    const request = JSON.parse(typeof init.body === 'string' ? init.body : '{}') as ArticleBatchWrite
    const ids = request.items.map(item => item.id)
    if (request.action !== 'trash') return json({ detail: '此页仅验收移入回收站。' }, 400)
    trashed = [...trashed, ...active.filter(post => ids.includes(post.id)).map(post => ({ ...post, deleted_at: '2026-12-03T09:00:00Z' }))]
    active = active.filter(post => !ids.includes(post.id))
    return json({ operation_id: request.operation_id, affected_ids: ids, skipped: [] })
  }
  if (url.pathname.endsWith('/posts') && url.searchParams.get('trashed') === 'true') return json(trashed)
  return json({ detail: '验收页面不访问真实 API。' }, 404)
}

export function Review() {
  const [posts, setPosts] = useState(active)
  return <MemoryRouter><div className="studio-app-shell" style={{ display: 'block', height: 'auto', minHeight: '100vh' }}>
    <PostsIndex token="local-review" posts={posts} onRefresh={() => { setPosts([...active]); return Promise.resolve() }} onRestored={() => {}} onPendingChange={() => {}} onCreatePost={() => {}} onOpenPost={() => {}} />
  </div></MemoryRouter>
}

createRoot(document.getElementById('root')!).render(<Review />)
