import { useEffect, useId, useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from 'react'
import { createPortal } from 'react-dom'
import { AnimatePresence, useIsPresent } from 'motion/react'
import { cancelLinkEdit$, closeImageDialog$, imageDialogState$, linkDialogState$, removeLink$, saveImage$, switchFromPreviewToLinkEdit$, updateLink$, useCellValue, usePublisher, type PreviewLinkDialog } from '@mdxeditor/editor'
import { DialogSurface, Surface } from '../components/SurfaceMotion'
import { useModalDialog } from './useModalDialog'
import './EditorContentDialogs.css'

type Field = { name: string; label: string; value: string; required?: boolean }

/** 只替换插件提供的弹窗扩展点，选区、节点更新和撤销仍由编辑器管理。 */
function NativeContentSurface({ id, first, onClose, children }: { id: string; first: RefObject<HTMLInputElement | null>; onClose: () => void; children: ReactNode }) {
  const dialog = useModalDialog(first)
  return <DialogSurface ref={dialog} className="editor-content-dialog" aria-labelledby={id} onCancel={event => { event.preventDefault(); onClose() }}>{children}</DialogSurface>
}

function LinkEditSurface({ id, rectangle, onClose, children }: { id: string; rectangle: PreviewLinkDialog['rectangle']; onClose: () => void; children: ReactNode }) {
  const panel = useRef<HTMLDivElement>(null)
  const present = useIsPresent()
  useLayoutEffect(() => { panel.current?.querySelector('input')?.focus({ preventScroll: true }) }, [])
  useLayoutEffect(() => {
    const element = panel.current!
    const rect = element.getBoundingClientRect()
    element.style.left = `${Math.max(12, Math.min(rectangle.left, innerWidth - rect.width - 12))}px`
    element.style.top = `${Math.max(12, Math.min(rectangle.top + rectangle.height + 8, innerHeight - rect.height - 12))}px`
  }, [rectangle])
  useEffect(() => {
    if (!present) return
    function dismiss(event: PointerEvent) { if (event.target instanceof Node && !panel.current?.contains(event.target)) onClose() }
    document.addEventListener('pointerdown', dismiss)
    return () => document.removeEventListener('pointerdown', dismiss)
  }, [onClose, present])
  return createPortal(<Surface ref={panel} className="editor-content-dialog editor-link-edit" role="dialog" aria-labelledby={id} onKeyDown={event => { if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); onClose() } }}>{children}</Surface>, document.body)
}

function ContentDialog({ title, fields, rectangle, onSave, onClose }: { title: string; fields: Field[]; rectangle?: PreviewLinkDialog['rectangle']; onSave: (values: Record<string, string>) => void; onClose: () => void }) {
  const first = useRef<HTMLInputElement>(null)
  const form = useRef<HTMLFormElement>(null)
  const id = useId()
  const [values, setValues] = useState(() => Object.fromEntries(fields.map(field => [field.name, field.value])))
  const [error, setError] = useState('')
  const content = <>
    <h2 id={id}>{title}</h2>
    <form ref={form} noValidate onKeyDown={event => { if (event.key === 'Enter' && (event.nativeEvent.isComposing || event.keyCode === 229)) event.preventDefault() }} onSubmit={event => {
      event.preventDefault(); event.stopPropagation()
      const missing = fields.findIndex(field => field.required && !values[field.name]?.trim())
      if (missing !== -1) { setError(`请填写${fields[missing]!.label}。`); form.current?.querySelectorAll('input')[missing]?.focus(); return }
      onSave(values)
    }}>
      {fields.map((field, index) => <label key={field.name}>{field.label}<input ref={index === 0 ? first : undefined} value={values[field.name]} required={field.required} aria-invalid={Boolean(error) && Boolean(field.required) && !values[field.name]?.trim()} aria-describedby={error ? `${id}-error` : undefined} onChange={event => { setError(''); setValues(current => ({ ...current, [field.name]: event.target.value })) }} /></label>)}
      {error && <p id={`${id}-error`} role="alert">{error}</p>}
      <footer><button type="button" onClick={onClose}>取消</button><button type="submit">保存</button></footer>
    </form>
  </>
  return rectangle ? <LinkEditSurface id={id} rectangle={rectangle} onClose={onClose}>{content}</LinkEditSurface>
    : <NativeContentSurface id={id} first={first} onClose={onClose}>{content}</NativeContentSurface>
}

export function EditorImageDialog() {
  const state = useCellValue(imageDialogState$)
  const save = usePublisher(saveImage$)
  const close = usePublisher(closeImageDialog$)
  const initial = state.type === 'editing' ? state.initialValues : {}
  return <AnimatePresence>{state.type !== 'inactive' && <ContentDialog key={state.type === 'editing' ? state.nodeKey : 'new'} title={state.type === 'editing' ? '编辑图片' : '插入图片'} fields={[
    { name: 'src', label: '图片链接', value: initial.src ?? '', required: true },
    { name: 'altText', label: '替代文本', value: initial.altText ?? '' },
    { name: 'title', label: '标题（选填）', value: initial.title ?? '' },
  ]} onSave={values => save({ ...initial, ...values })} onClose={close} />}</AnimatePresence>
}

function LinkPreview({ state, onEdit, onRemove, onClose }: { state: PreviewLinkDialog; onEdit: () => void; onRemove: () => void; onClose: () => void }) {
  const panel = useRef<HTMLDivElement>(null)
  const present = useIsPresent()
  const [notice, setNotice] = useState('')
  useEffect(() => {
    if (!present) return
    function dismiss(event: PointerEvent) { if (event.target instanceof Node && !panel.current?.contains(event.target)) onClose() }
    function escape(event: KeyboardEvent) { if (event.key === 'Escape' && !panel.current?.inert) { event.stopPropagation(); onClose() } }
    function scroll(event: Event) { if (event.target instanceof Node && !panel.current?.contains(event.target)) onClose() }
    document.addEventListener('pointerdown', dismiss)
    document.addEventListener('keydown', escape)
    document.addEventListener('scroll', scroll, true)
    window.addEventListener('resize', onClose)
    return () => { document.removeEventListener('pointerdown', dismiss); document.removeEventListener('keydown', escape); document.removeEventListener('scroll', scroll, true); window.removeEventListener('resize', onClose) }
  }, [onClose, present])
  useLayoutEffect(() => {
    const element = panel.current!
    const rect = element.getBoundingClientRect()
    // 框架提供选区位置；移动端预览限制在视口内。
    element.style.left = `${Math.max(12, Math.min(state.rectangle.left, window.innerWidth - rect.width - 12))}px`
    element.style.top = `${Math.max(12, Math.min(state.rectangle.top + state.rectangle.height + 8, window.innerHeight - rect.height - 12))}px`
  }, [state.rectangle])
  return createPortal(<Surface ref={panel} className="editor-link-preview" role="group" aria-label="链接预览">
    {state.href ? <a href={state.href} target="_blank" rel="noopener noreferrer">{state.url}</a> : <span>{state.url}</span>}
    <button type="button" onPointerDown={event => event.preventDefault()} onClick={onEdit}>编辑</button><button type="button" onPointerDown={event => event.preventDefault()} onClick={() => {
      if (!navigator.clipboard) { setNotice('复制失败，请选择链接手动复制。'); return }
      void navigator.clipboard.writeText(state.url).then(() => setNotice('已复制链接'), () => setNotice('复制失败，请选择链接手动复制。'))
    }}>复制</button><button type="button" onPointerDown={event => event.preventDefault()} onClick={onRemove}>移除链接</button>
    {notice && <span role="status">{notice}</span>}
  </Surface>, document.body)
}

export function EditorLinkDialog() {
  const state = useCellValue(linkDialogState$)
  const save = usePublisher(updateLink$)
  const close = usePublisher(cancelLinkEdit$)
  const edit = usePublisher(switchFromPreviewToLinkEdit$)
  const remove = usePublisher(removeLink$)
  const setState = usePublisher(linkDialogState$)
  return <AnimatePresence>
    {state.type === 'edit' && <ContentDialog key={`edit-${state.linkNodeKey}`} title="编辑链接" rectangle={state.rectangle} fields={[
      { name: 'url', label: '链接地址', value: state.url, required: true },
      ...(state.withAnchorText ? [{ name: 'text', label: '显示文字', value: state.text }] : []),
      { name: 'title', label: '标题（选填）', value: state.title },
    ]} onSave={values => save({ url: values.url, text: values.text, title: values.title })} onClose={close} />}
    {state.type === 'preview' && <LinkPreview key="preview" state={state} onEdit={edit} onRemove={remove} onClose={() => setState({ type: 'inactive' })} />}
  </AnimatePresence>
}
