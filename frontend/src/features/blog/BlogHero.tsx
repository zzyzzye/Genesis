import './BlogHero.css'

import { useEffect, useRef, useState } from 'react'
import { ArrowDown } from 'lucide-react'
import { Link, useLocation } from 'react-router-dom'
import { GenesisLogo } from '../../components/GenesisLogo'
import { useLiveReducedMotion } from '../../lib/motion'
import { pickJournalScene, readPreviousJournalSelection, rememberJournalSelection } from './journalQuotes'

export function BlogHero() {
  const location = useLocation()
  const hero = useRef<HTMLElement>(null)
  const reducedMotion = useLiveReducedMotion()
  const [{ image, quote }] = useState(() => pickJournalScene(readPreviousJournalSelection()))
  const [imageSrc, setImageSrc] = useState<string | null>(image.src)

  useEffect(() => {
    rememberJournalSelection({ imageId: image.id, quoteId: quote.id })
  }, [image.id, quote.id])

  useEffect(() => {
    const element = hero.current
    if (!element || reducedMotion || typeof element.animate !== 'function') return
    const characters = [...element.querySelectorAll<HTMLElement>('.blog-hero-quote-char')]
    const enterStep = 140
    const exitStep = 90
    const lead = 400
    const hold = 2600
    const duration = lead + characters.length * (enterStep + exitStep) + hold + 650
    // 一次建立原生时间线：每次完整显示一个字，再按全文逆序逐字隐藏。
    const animations = characters.map((character, index) => character.animate([
      { opacity: 0, offset: 0, easing: 'steps(1, end)' },
      { opacity: 1, offset: (lead + (index + 1) * enterStep) / duration, easing: 'steps(1, end)' },
      { opacity: 0, offset: (lead + characters.length * enterStep + hold + (characters.length - index) * exitStep) / duration },
      { opacity: 0, offset: 1 },
    ], { duration, iterations: Infinity }))
    let visible = true
    const update = () => {
      const paused = !visible || document.hidden
      element.dataset.motionPaused = String(paused)
      for (const animation of animations) { if (paused) animation.pause(); else animation.play() }
    }
    // 离开首屏或切到后台时暂停，不为每一帧更新 React 状态。
    const observer = typeof IntersectionObserver === 'undefined' ? null : new IntersectionObserver(([entry]) => {
      visible = (entry?.intersectionRatio ?? 0) >= 0.01
      update()
    }, { threshold: 0.01 })
    observer?.observe(element)
    document.addEventListener('visibilitychange', update)
    update()
    return () => {
      observer?.disconnect()
      document.removeEventListener('visibilitychange', update)
      animations.forEach(animation => animation.cancel())
      delete element.dataset.motionPaused
    }
  }, [quote.text, reducedMotion])

  return <section ref={hero} className="blog-hero" aria-label="Genesis Journal 首屏">
    {imageSrc && <img key={imageSrc} className="blog-hero-image" src={imageSrc} alt="" style={{ objectPosition: image.position }} fetchPriority="high" onError={() => setImageSrc(imageSrc === '/images/blog/forest.jpg' ? null : '/images/blog/forest.jpg')} />}
    <div className="blog-hero-shade" aria-hidden="true" />
    <div className="blog-hero-brand"><GenesisLogo inverse label="Genesis Journal" /></div>
    <figure className="blog-hero-quote"><blockquote cite={quote.source} aria-label={quote.text}>{quote.text.split('，').map((line, index, lines) => <span className="blog-hero-quote-line" key={line} aria-hidden="true"><span className="blog-hero-quote-text">{Array.from(`${line}${index < lines.length - 1 ? '，' : ''}`).map((character, characterIndex) => <span className="blog-hero-quote-char" key={characterIndex}>{character}</span>)}</span></span>)}</blockquote><figcaption>{quote.source ? <a href={quote.source} target="_blank" rel="noopener noreferrer" title="查看原文出处（新窗口）">{quote.author}<span aria-hidden="true"> · </span>《{quote.work}》</a> : <span>Genesis<span aria-hidden="true"> · </span>原创短句</span>}</figcaption></figure>
    <Link className="blog-hero-read" to={{ search: location.search, hash: '#articles' }} state={{ smoothBlogScroll: true }}><span className="blog-hero-read-label">向下阅读</span><span className="blog-hero-read-arrow" aria-hidden="true"><ArrowDown size={19} /></span></Link>
  </section>
}
