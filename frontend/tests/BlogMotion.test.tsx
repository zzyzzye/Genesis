import { useState } from 'react'
import { AnimatePresence } from 'motion/react'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { expect, it, vi } from 'vitest'
import { BlogWorkflowDialog } from '../src/studio/BlogWorkflowDialog'
import { ArticleToc } from '../src/features/blog/ArticleToc'
import { StudioActionMenu } from '../src/studio/StudioActionMenu'

it('确认弹窗关闭时先停用交互，退场结束后再恢复入口焦点', async () => {
  const confirm = vi.fn()
  function Workspace() {
    const [open, setOpen] = useState(false)
    return <><button onClick={() => setOpen(true)}>打开确认</button><AnimatePresence>{open && <BlogWorkflowDialog title="确认操作" description="验证关闭生命周期" confirmLabel="确认" onConfirm={confirm} onCancel={() => setOpen(false)} />}</AnimatePresence></>
  }
  render(<Workspace />)
  const trigger = screen.getByRole('button', { name: '打开确认' })
  trigger.focus()
  fireEvent.click(trigger)
  const dialog = screen.getByRole('dialog')
  expect(screen.getByRole('button', { name: '取消' })).toHaveFocus()
  fireEvent(dialog, new Event('cancel', { cancelable: true }))
  expect(dialog).toHaveAttribute('inert')
  expect(dialog).toHaveAttribute('open')
  expect(dialog).toHaveAttribute('aria-hidden', 'true')
  expect(confirm).not.toHaveBeenCalled()
  await waitFor(() => expect(dialog).not.toBeInTheDocument())
  await waitFor(() => expect(trigger).toHaveFocus())
})

it('目录子章节收起时仍可过渡，但立刻退出键盘与辅助技术导航', () => {
  render(<MemoryRouter><ArticleToc progressive items={[{ id: 'chapter', text: '章节', level: 2, line: 1 }, { id: 'child', text: '小节', level: 3, line: 2 }]} /></MemoryRouter>)
  const toggle = screen.getByRole('button', { name: '展开“章节”子目录' })
  const children = document.getElementById(toggle.getAttribute('aria-controls')!)!
  expect(children).toHaveAttribute('inert')
  fireEvent.click(toggle)
  expect(children).not.toHaveAttribute('inert')
  expect(screen.getByRole('link', { name: '小节' })).toBeInTheDocument()
  fireEvent.click(toggle)
  expect(children).toHaveAttribute('inert')
  expect(children).toHaveAttribute('aria-hidden', 'true')
  expect(children).not.toHaveAttribute('hidden')
})

it('附件行菜单 Escape 退场时恢复触发器焦点且不执行操作', async () => {
  const action = vi.fn()
  render(<StudioActionMenu label="更多操作">{close => <button role="menuitem" onClick={() => { action(); close() }}>删除</button>}</StudioActionMenu>)
  const trigger = screen.getByRole('button', { name: '更多操作' })
  fireEvent.click(trigger)
  const menu = screen.getByRole('menu')
  fireEvent.keyDown(screen.getByRole('menuitem'), { key: 'Escape' })
  expect(menu).toHaveAttribute('inert')
  expect(trigger).toHaveFocus()
  expect(action).not.toHaveBeenCalled()
  await waitFor(() => expect(menu).not.toBeInTheDocument())
})
