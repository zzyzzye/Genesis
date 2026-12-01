import './BlogSearch.css'

import { useEffect, useRef, useState, type KeyboardEvent } from 'react'
import { AnimatePresence, motion, useIsPresent } from 'motion/react'
import { LoaderCircle, Search, X } from 'lucide-react'
import { Link } from 'react-router-dom'
import { getBlogPosts, type BlogPostPreview } from '../../lib/api'
import { motionTiming, useLiveReducedMotion } from '../../lib/motion'
import { useModalDialog } from '../../studio/useModalDialog'

type SearchState = { query: string; status: 'loading' | 'ready' | 'error'; items: BlogPostPreview[]; total: number }
type SearchProps = { initialQuery: string; onClose: () => void; onSearch: (query: string) => void }

function SearchDialog({ initialQuery, onClose, onSearch }: SearchProps) {
  const input = useRef<HTMLInputElement>(null)
  const results = useRef<HTMLDivElement>(null)
  const content = useRef<HTMLDivElement>(null)
  const dialog = useModalDialog(input)
  const present = useIsPresent()
  const reducedMotion = useLiveReducedMotion()
  const [query, setQuery] = useState(initialQuery)
  const [composing, setComposing] = useState(false)
  const [retry, setRetry] = useState(0)
  const [resultHeight, setResultHeight] = useState(240)
  const [state, setState] = useState<SearchState>({ query: '', status: 'loading', items: [], total: 0 })
  const keyword = query.trim()
  const current: SearchState = state.query === keyword ? state : { query: keyword, status: 'loading', items: [], total: 0 }
  const loading = current.status === 'loading' || composing
  const hasResults = !loading && current.status === 'ready' && current.items.length > 0
  const resultLabel = keyword ? `找到 ${current.total} 篇文章` : '浏览文章'

  useEffect(() => {
    if (composing || !present) return
    const controller = new AbortController()
    const timer = window.setTimeout(() => {
      if (results.current) results.current.scrollTop = 0
      setState({ query: keyword, status: 'loading', items: [], total: 0 })
      void getBlogPosts(controller.signal, keyword ? 8 : 6, { q: keyword }).then(data => {
        if (!controller.signal.aborted) setState({ query: keyword, status: 'ready', items: data.items, total: data.total })
      }).catch(() => {
        if (!controller.signal.aborted) setState({ query: keyword, status: 'error', items: [], total: 0 })
      })
    }, keyword ? 300 : 0)
    return () => { clearTimeout(timer); controller.abort() }
  }, [keyword, composing, retry, present])

  useEffect(() => {
    const element = content.current
    if (!element || loading) return
    // 只动画容器高度，避免缩放文字；请求期间保留当前高度，结果到达后再收拢。
    const measure = () => setResultHeight(Math.min(element.getBoundingClientRect().height, 396, window.innerHeight * 0.5))
    const observer = new ResizeObserver(measure)
    observer.observe(element)
    window.addEventListener('resize', measure)
    return () => { observer.disconnect(); window.removeEventListener('resize', measure) }
  }, [loading])

  function clear() {
    setQuery('')
    input.current?.focus()
  }

  function moveThroughResults(event: KeyboardEvent<HTMLFormElement>) {
    if (composing || event.nativeEvent.isComposing || event.altKey || event.ctrlKey || event.metaKey || !hasResults) return
    if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return
    const links = [...(results.current?.querySelectorAll<HTMLAnchorElement>('a') ?? [])]
    const index = links.indexOf(document.activeElement as HTMLAnchorElement)
    if (document.activeElement !== input.current && index < 0) return
    event.preventDefault()
    const next = event.key === 'ArrowDown' ? index + 1 : index < 0 ? links.length - 1 : index - 1
    const target = links[next]
    if (!target) input.current?.focus()
    else { target.focus({ preventScroll: true }); target.scrollIntoView({ block: 'nearest' }) }
  }

  return <motion.dialog className="blog-search-dialog" ref={dialog} aria-labelledby="blog-search-title"
    inert={!present} aria-hidden={!present || undefined} data-exiting={!present || undefined}
    initial={reducedMotion ? false : { opacity: 0, y: -16 }} animate={{ opacity: 1, y: 0 }}
    exit={{ opacity: 0, y: reducedMotion ? 0 : -8 }}
    transition={{ duration: reducedMotion ? 0 : present ? motionTiming.page : motionTiming.quick, ease: motionTiming.ease }}
    onCancel={event => { event.preventDefault(); onClose() }} onClick={event => { if (event.target === event.currentTarget) onClose() }}>
    <div className="blog-search-heading"><h2 id="blog-search-title">搜索文章</h2><button type="button" aria-label="关闭文章搜索" title="关闭搜索（Esc）" onClick={onClose}><X size={18} /></button></div>
    <form role="search" aria-label="搜索公开文章" noValidate onKeyDown={moveThroughResults} onSubmit={event => { event.preventDefault(); if (!composing && keyword) onSearch(keyword) }}>
      <div className="blog-search-input"><Search size={22} aria-hidden="true" /><input ref={input} aria-label="搜索文章关键词" placeholder="想读些什么？" autoComplete="off" spellCheck={false} enterKeyHint="search" value={query} maxLength={200} onChange={event => setQuery(event.target.value)} onKeyDown={event => { if (event.key === 'Enter' && (composing || event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229)) event.preventDefault() }} onCompositionStart={() => setComposing(true)} onCompositionEnd={event => { setQuery(event.currentTarget.value); setComposing(false) }} />{query && <button type="button" aria-label="清空文章搜索" onClick={clear}><X size={16} /></button>}</div>
      <div className="blog-search-summary" role="status" aria-live="polite">{composing ? '输入完成后开始搜索' : loading ? keyword ? '正在搜索…' : '正在加载文章…' : current.status === 'error' ? '暂时无法读取文章' : resultLabel}<span>{!keyword && !loading && current.status === 'ready' ? '也可以搜索标题或摘要' : ''}</span></div>
      <motion.div className="blog-search-results" ref={results} aria-busy={loading} initial={false} animate={{ height: resultHeight }} transition={{ duration: reducedMotion ? 0 : motionTiming.quick, ease: motionTiming.ease }}>
        <div className="blog-search-content" ref={content}>
        <motion.div key={loading ? 'loading' : `${keyword}:${current.status}`} initial={reducedMotion ? false : { opacity: 0, y: 4 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: reducedMotion ? 0 : motionTiming.quick }}>
          {loading ? <div className="blog-search-feedback blog-search-feedback--loading" style={{ height: resultHeight }}><LoaderCircle className="blog-search-spinner" size={22} aria-hidden="true" /><p>{composing ? '继续输入，确认后为你查找。' : '正在查找文章…'}</p></div>
            : current.status === 'error' ? <div className="blog-search-feedback"><h3>文章暂时未能加载</h3><p>关键词已保留，可以重新试一次。</p><button type="button" onClick={() => setRetry(value => value + 1)}>重新搜索</button></div>
              : !hasResults ? <div className="blog-search-feedback"><Search size={26} aria-hidden="true" /><h3>{keyword ? '没有找到匹配的文章' : '还没有发布的文章'}</h3><p>{keyword ? '试试更短的关键词，或浏览其他文章。' : '之后再来看看新的记录。'}</p>{keyword && <button type="button" onClick={clear}>浏览全部文章</button>}</div>
                : <ul aria-label={keyword ? '文章搜索结果' : '可浏览的文章'}>{current.items.map(post => <li key={post.id}><Link className="blog-search-result" aria-label={post.title} to={`/articles/${encodeURIComponent(post.slug)}`} state={{ blogReturnTo: `/blog${keyword ? `?${new URLSearchParams({ q: keyword })}` : ''}#articles` }} onClick={onClose}>
                  <span className="blog-search-result-title">{post.title}</span>
                  {post.excerpt && <span className="blog-search-result-excerpt">{post.excerpt}</span>}
                  <span className="blog-search-result-meta"><span>{post.tags.slice(0, 2).map(tag => tag.name).join(' · ') || '文章'}</span><span>{post.read_time_minutes} 分钟阅读</span></span>
                </Link></li>)}</ul>}
        </motion.div>
        </div>
      </motion.div>
      <footer className="blog-search-footer"><span className="blog-search-keyboard-hint">{hasResults ? <><kbd>↑</kbd><kbd>↓</kbd> 选择 <kbd>Enter</kbd> 确认</> : '搜索标题与摘要'}</span><span className="blog-search-touch-hint">{hasResults ? '点击文章开始阅读' : '搜索标题与摘要'}</span>{keyword && hasResults ? <button className="blog-search-all" type="submit">查看全部结果</button> : <span className="blog-search-escape-hint"><kbd>Esc</kbd> 关闭</span>}</footer>
    </form>
  </motion.dialog>
}

/** 两个搜索入口共用进退场生命周期，退出结束后再归还模态焦点。 */
export function BlogSearch({ open, ...props }: SearchProps & { open: boolean }) {
  return <AnimatePresence>{open && <SearchDialog {...props} />}</AnimatePresence>
}
