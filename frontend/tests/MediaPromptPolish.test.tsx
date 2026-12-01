import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import { EditorView } from '@codemirror/view'
import { MediaPage } from '../src/pages/media/MediaPage'
import { MediaAssistant, type MediaPromptRequest } from '../src/pages/media/MediaAssistant'
import { defaultGenerationSettings, emptyDocument, type Document, type Node } from '../src/pages/media/api'
import * as media from '../src/pages/media/api'
import * as ai from '../src/lib/api'
import { accountAuthTokenKey } from '../src/lib/auth'

const source: Node = { id:'11111111-1111-4111-8111-111111111111', type:'text', name:'人物设定', text:'黑色外套', asset_id:null, x:0, y:0, width:300, height:180 }
const target: Node = { ...source, id:'22222222-2222-4222-8222-222222222222', type:'video', name:'雨夜镜头', text:`雨夜行走 @[文字](ref:${source.id})`, x:500, width:600, height:378, generation:{...defaultGenerationSettings(),model:'synthetic'}, duration_seconds:5 }
const request: MediaPromptRequest = { id:'polish-one', projectId:'project', node:target }
const props = { userId:'user', attachmentsAllowed:true, page:'canvas' as const, projectId:'project', selectedNode:null }
afterEach(() => { cleanup(); localStorage.clear(); sessionStorage.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals() })

function mockChat() {
  localStorage.setItem(accountAuthTokenKey,'synthetic-session')
  vi.spyOn(ai,'getProviderModels').mockResolvedValue({provider:'openai',models:[]})
  vi.spyOn(ai,'createAiConversation').mockResolvedValue({id:'conversation',title:'新对话',title_source:'manual',created_at:'',updated_at:''})
  vi.spyOn(ai,'createAiChatRun').mockResolvedValue({id:'run',status:'pending'})
  vi.spyOn(ai,'streamAiChatRun').mockImplementation(() => new Promise(() => {}))
}

it.each(['video','image_generation'] as const)('%s 润色先保存、固定目标与引用，回执同步后可撤销且不提交生成', async type => {
  mockChat()
  vi.stubGlobal('DOMMatrixReadOnly',class {m22=1})
  vi.spyOn(ai,'getCurrentUser').mockResolvedValue({id:'user',handle:'synthetic',display_name:'测试',role:'owner',bio:'',avatar_url:null})
  let document: Document = { ...emptyDocument(), nodes:[source,{...target,type,text:''}], edges:[{id:'edge',source:source.id,target:target.id}] }
  let version = 0
  const api = vi.spyOn(media,'api').mockImplementation((path,method,body) => {
    if (path.endsWith('/canvas')) {
      if (method === 'PUT') { document=(body as {document:Document}).document; version++ }
      return Promise.resolve({version,document})
    }
    return Promise.resolve(path.includes('/assets') ? {items:[],total:0} : path.endsWith('-models') ? {configured:true,references_ready:true,models:[{id:'synthetic'}]} : path.includes('-generations') ? [] : {id:'project',name:'润色测试'})
  })
  let handlers!: Parameters<typeof ai.streamAiChatRun>[2]
  vi.mocked(ai.streamAiChatRun).mockImplementation((_token,_run,callbacks) => { handlers=callbacks; return new Promise(() => {}) })
  render(<MemoryRouter initialEntries={['/media/projects/project/canvas']}><Routes><Route path="/media/projects/:projectId/canvas" element={<MediaPage/>}/></Routes></MemoryRouter>)
  fireEvent.click(await screen.findByTestId(`rf__node-${target.id}`))
  expect(screen.getByRole('button',{name:'AI 润色'})).toBeDisabled()
  const input = screen.getByRole('textbox',{name:type === 'video' ? '镜头描述' : '图片提示词'})
  const editor = EditorView.findFromDOM(input)!
  act(() => editor.dispatch({changes:{from:0,insert:target.text}}))
  if (type === 'image_generation') {
    fireEvent.click(screen.getByRole('button',{name:'镜头搭档'}))
    fireEvent.change(screen.getByLabelText('Agent 执行方式'),{target:{value:'automatic'}})
  }
  fireEvent.click(screen.getByRole('button',{name:'AI 润色'}))
  await waitFor(() => expect(handlers).toBeDefined())
  const saveIndex = api.mock.calls.findIndex(([,method]) => method === 'PUT')
  expect(api.mock.invocationCallOrder[saveIndex]).toBeLessThan(vi.mocked(ai.createAiChatRun).mock.invocationCallOrder[0]!)
  expect(vi.mocked(ai.createAiChatRun).mock.calls[0]?.[0]).toBe('synthetic-session')
  expect(vi.mocked(ai.createAiChatRun).mock.calls[0]?.[1]).toMatchObject({surface:'media',execution_mode:type === 'video' ? 'approval_required' : 'automatic',context:{selected_node:{id:target.id,text:target.text,type},page:{project_id:'project'}}})
  fireEvent.click(screen.getByRole('button',{name:'AI 润色'}))
  expect(await screen.findByText('镜头搭档正在处理请求，请完成或停止后再次点击润色。')).toBeInTheDocument()
  expect(ai.createAiChatRun).toHaveBeenCalledTimes(1)
  const before = structuredClone(document)
  const polished = `雨夜街灯下缓步行走，保持自然侧光。@[文字](ref:${source.id})`
  document = {...document,nodes:document.nodes.map(node => node.id === target.id ? {...node,text:polished} : node)}
  version++
  await act(async () => { handlers.onToolCalls?.([{id:'edit',name:'edit_media_canvas',label:'修改画布',status:'succeeded',started_at:'',duration_ms:1,input_summary:'',result_summary:'已保存',parameter_names:[],proposal_id:null,resource:{module:'media',kind:'canvas_edit',id:'receipt',scope_id:'project',parent_id:target.id}}]); await Promise.resolve() })
  await waitFor(() => expect(editor.state.doc.toString()).toBe(polished))
  fireEvent.click(screen.getByRole('button',{name:'撤销'}))
  await waitFor(() => expect(editor.state.doc.toString()).toBe(target.text))
  expect(document.nodes[0]).toEqual(before.nodes[0])
  expect(document.edges).toEqual(before.edges)
  expect(api.mock.calls.some(([path,method]) => path.includes('-generations') && method === 'POST')).toBe(false)
})

it('保存失败保留润色请求，切换讨论节点后重试仍使用原目标且不重复发送',async () => {
  mockChat()
  const save=vi.fn().mockRejectedValueOnce(new Error('画布保存失败')).mockResolvedValue(undefined)
  const canvasActions={save,getDocument:emptyDocument,attachImageTask:vi.fn()}
  const view=render(<MediaAssistant {...props} canvasActions={canvasActions} promptRequest={request}/>)
  await screen.findByText('画布保存失败')
  expect(ai.createAiChatRun).not.toHaveBeenCalled()
  view.rerender(<MediaAssistant {...props} selectedNode={{id:'other',type:'video',name:'其他节点',text:'其他内容',assetId:null}} canvasActions={canvasActions} promptRequest={{...request}}/>)
  expect(save).toHaveBeenCalledTimes(1)
  fireEvent.click(screen.getByRole('button',{name:'发送给镜头搭档'}))
  await waitFor(() => expect(ai.createAiChatRun).toHaveBeenCalledTimes(1))
  expect(vi.mocked(ai.createAiChatRun).mock.calls[0]?.[1].context).toMatchObject({selected_node:{id:target.id}})
})

it('助手已有草稿时不覆盖或发送，未处理请求不会因重渲染重复执行',async () => {
  mockChat()
  const save=vi.fn().mockResolvedValue(undefined)
  const canvasActions={save,getDocument:emptyDocument,attachImageTask:vi.fn()}
  const view=render(<MediaAssistant {...props} canvasActions={canvasActions}/>)
  fireEvent.click(screen.getByRole('button',{name:'镜头搭档'}))
  fireEvent.change(screen.getByRole('textbox',{name:'向镜头搭档提问'}),{target:{value:'还没写完的问题'}})
  view.rerender(<MediaAssistant {...props} canvasActions={canvasActions} promptRequest={request}/>)
  await screen.findByText('助手中有未发送的内容，请先发送或清空，再点击润色。')
  expect(screen.getByRole('textbox',{name:'向镜头搭档提问'})).toHaveValue('还没写完的问题')
  expect(save).not.toHaveBeenCalled()
  expect(ai.createAiChatRun).not.toHaveBeenCalled()
})

it('只读画布拒绝润色写入',async () => {
  mockChat()
  const save=vi.fn()
  render(<MediaAssistant {...props} canvasActions={{readOnly:true,save,getDocument:emptyDocument,attachImageTask:vi.fn()}} promptRequest={request}/>)
  await screen.findByText('只读画布不能润色并修改提示词。')
  expect(save).not.toHaveBeenCalled()
  expect(ai.createAiChatRun).not.toHaveBeenCalled()
})

it('上一请求结果未知时，同名节点也不能复用另一节点的润色请求',async () => {
  mockChat()
  vi.mocked(ai.createAiChatRun).mockRejectedValue(new Error('请求结果暂未确认'))
  const canvasActions={save:vi.fn().mockResolvedValue(undefined),getDocument:emptyDocument,attachImageTask:vi.fn()}
  const view=render(<MediaAssistant {...props} canvasActions={canvasActions} promptRequest={request}/>)
  await screen.findByText('请求结果暂未确认')
  fireEvent.change(screen.getByRole('textbox',{name:'向镜头搭档提问'}),{target:{value:''}})
  view.rerender(<MediaAssistant {...props} canvasActions={canvasActions} promptRequest={{...request,id:'polish-two',node:{...target,id:'other-node'}}}/>)
  await screen.findByText('上次提交结果尚未确认，请先重新打开助手核对会话，再发起不同请求。')
  expect(ai.createAiChatRun).toHaveBeenCalledTimes(1)
})

it('先恢复历史会话，发现运行中任务时不插入新的润色请求',async () => {
  mockChat()
  sessionStorage.setItem('genesis-media-ai-conversation:user',JSON.stringify({isOpen:false,conversationId:'saved'}))
  const history=vi.spyOn(ai,'getAiConversation').mockResolvedValue({id:'saved',title:'历史',title_source:'manual',created_at:'',updated_at:'',messages:[{role:'assistant',content:'正在处理',run_id:'active',status:'running',error:null}]})
  const save=vi.fn()
  render(<MediaAssistant {...props} canvasActions={{save,getDocument:emptyDocument,attachImageTask:vi.fn()}} promptRequest={request}/>)
  await screen.findByText('镜头搭档正在处理请求，请完成或停止后再次点击润色。')
  expect(history).toHaveBeenCalledTimes(1)
  expect(save).not.toHaveBeenCalled()
  expect(ai.createAiChatRun).not.toHaveBeenCalled()
})
