import { useCallback, useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { CodeMirrorEditor, type CodeBlockEditorProps } from '@mdxeditor/editor'
import { Check, Copy, AlertCircle } from 'lucide-react'

/** 复用原生代码编辑器，只向其工具栏补充复制操作。 */
export function EditorCodeBlock(props: CodeBlockEditorProps) {
  const [toolbar, setToolbar] = useState<Element | null>(null)
  const [status, setStatus] = useState<'idle' | 'pending' | 'success' | 'error'>('idle')
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  const mounted = useRef(false)
  const attach = useCallback((element: HTMLDivElement | null) => {
    // MDXEditor 未提供工具栏插槽，复用其首个子节点中的原生工具栏。
    setToolbar(element?.firstElementChild?.firstElementChild ?? null)
  }, [])
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false; clearTimeout(timer.current) }
  }, [])

  const copy = async () => {
    clearTimeout(timer.current)
    setStatus('pending')
    try {
      await navigator.clipboard.writeText(props.code)
      if (mounted.current) setStatus('success')
    } catch {
      if (mounted.current) setStatus('error')
    }
    if (mounted.current) timer.current = setTimeout(() => setStatus('idle'), 2500)
  }
  const label = status === 'success' ? '已复制' : status === 'error' ? '复制失败' : '复制'
  const hint = status === 'error' ? '复制失败，请重试或选中代码手动复制。' : status === 'success' ? '已复制代码' : '复制代码'
  const Icon = status === 'success' ? Check : status === 'error' ? AlertCircle : Copy

  return <div className="genesis-code-block" ref={attach}>
    <CodeMirrorEditor {...props} />
    {toolbar && createPortal(<>
      <button type="button" className="genesis-code-copy" aria-label="复制代码" title={hint} disabled={status === 'pending'} onClick={() => { void copy() }}>
        <Icon aria-hidden="true" size={14} /><span>{label}</span>
      </button>
      <span className="genesis-code-copy-status" role="status">{status === 'error' || status === 'success' ? hint : ''}</span>
    </>, toolbar)}
  </div>
}
