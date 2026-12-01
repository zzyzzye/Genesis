/** 真实画布、助手与 AG-UI 链路验收，所有接口仅使用合成数据。 */
import { createRoot } from 'react-dom/client'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import './mediaCanvasNamesReview.css'
import { MediaPage } from '../../src/pages/media/MediaPage'
import { defaultGenerationSettings, emptyDocument, type Document, type Node } from '../../src/pages/media/api'
import type { AiChatRequest } from '../../src/lib/api'

if (!import.meta.env.DEV || !['localhost','127.0.0.1'].includes(location.hostname)) throw new Error('仅用于本地验收')
// 验收浏览器使用独立会话并预置合成登录；此页面不读写真实登录信息。
const state = new URLSearchParams(location.search).get('state')
const source: Node = { id:'11111111-1111-4111-8111-111111111111',type:'text',name:'人物设定',text:'黑色外套',asset_id:null,x:-500,y:100,width:300,height:180 }
const target: Node = { ...source,id:'22222222-2222-4222-8222-222222222222',type:'video',name:'雨夜街道',text:state === 'empty' ? '' : `雨夜街道，向前走 @[文字](ref:${source.id})`,x:24,y:90,width:600,height:378,duration_seconds:5,generation:{...defaultGenerationSettings(),model:'synthetic'} }
let document: Document = {...emptyDocument(),nodes:[source,target],edges:[{id:'reference',source:source.id,target:target.id}]}
let version=0
let run=0
let automatic=false
const json=(value:unknown,status=200)=>new Response(JSON.stringify(value),{status,headers:{'Content-Type':'application/json'}})
const originalFetch=window.fetch.bind(window)
const polish=()=>{ document={...document,nodes:document.nodes.map(node=>node.id===target.id ? {...node,text:`雨夜街灯下，@[文字](ref:${source.id}) 沿湿润街道缓步前行。镜头平稳跟随，保留路面的柔和反光与自然侧光。`} : node)}; version++ }
window.fetch=async(input,init)=>{
  const url=new URL(typeof input==='string' ? input : input instanceof URL ? input.href : input.url,location.origin)
  if (!url.pathname.startsWith('/api/')) return originalFetch(input,init)
  const path=url.pathname
  if (path.endsWith('/auth/me')) return json({id:'polish-review-user',handle:'synthetic',display_name:'验收',role:'owner',bio:'',avatar_url:null})
  if (path.includes('/llm/providers/')) return json({provider:'openai',models:[{id:'synthetic-agent',name:'验收模型'}]})
  if (path.endsWith('/canvas')) {
    if (init?.method==='PUT') {
      if (state==='save-error') return json({detail:'合成保存失败，请重试'},503)
      document=(JSON.parse(typeof init.body==='string' ? init.body : '{}') as {document:Document}).document; version++
    }
    return json({version,document})
  }
  if (path.endsWith('/assets')) return json({items:[],total:0})
  if (path.endsWith('-models')) return json({configured:true,references_ready:true,models:[{id:'synthetic'}]})
  if (path.includes('-generations')) return init?.method==='POST' ? json({detail:'验收不允许生成'},422) : json([])
  if (path.endsWith('/projects/polish-review')) return json({id:'polish-review',name:'提示词润色验收'})
  if (path.endsWith('/ai/chat/conversations')) return json({id:'polish-conversation',title:'提示词润色',title_source:'manual',created_at:'',updated_at:''})
  if (path.endsWith('/ai/chat/runs')) {
    if (state==='error') return json({detail:'合成模型暂不可用，请重试'},503)
    const request=JSON.parse(typeof init?.body==='string' ? init.body : '{}') as AiChatRequest
    automatic=request.execution_mode==='automatic'
    return json({id:`polish-run-${++run}`,status:'pending'})
  }
  const resource={module:'media',kind:'canvas_edit',id:`polish-receipt-${run}`,scope_id:'polish-review',parent_id:target.id}
  if (path.endsWith('/ai/actions/confirm')) { polish(); return json({action:'edit_media_canvas',resource}) }
  if (path.endsWith('/stream')) {
    const runId=`polish-run-${run}`
    if (automatic) polish()
    const proposal={module:'media',type:'pending_action',proposal_id:`polish-${run}`,action:'edit_media_canvas',payload:{project_id:'polish-review'},summary:'润色「雨夜街道」的提示词，保留文字引用和全部参数',requires_confirmation:true,expires_at:'2099-01-01T00:00:00Z',proposal_token:'synthetic',executed:automatic,execution_result:automatic ? {resource} : null}
    const events=[
      {type:'RUN_STARTED',threadId:'polish-conversation',runId},
      {type:'MESSAGES_SNAPSHOT',messages:[{id:`${runId}:assistant`,role:'assistant',content:automatic ? '已润色当前提示词，可用画布撤销恢复。' : '已准备润色建议，确认后只更新当前节点提示词。'}]},
      {type:'STATE_SNAPSHOT',snapshot:{genesis:{sequence:1,metrics:null,billing:null,proposals:[proposal]}}},
      {type:'RUN_FINISHED',threadId:'polish-conversation',runId},
    ]
    return new Response(events.map(event=>`data: ${JSON.stringify(event)}\n\n`).join(''),{headers:{'Content-Type':'text/event-stream'}})
  }
  return json({detail:'验收页面不访问真实 API'},503)
}
createRoot(window.document.getElementById('root')!).render(<MemoryRouter initialEntries={['/media/projects/polish-review/canvas']}><Routes><Route path="/media/projects/:projectId/canvas" element={<MediaPage/>}/></Routes></MemoryRouter>)
