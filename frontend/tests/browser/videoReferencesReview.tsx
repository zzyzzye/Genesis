/** 在现有 Compose 服务验收真实画布，所有 API 使用合成数据。 */
import { createRoot } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import './mediaCanvasNamesReview.css'
import { defaultGenerationSettings, emptyDocument, type Asset, type Document, type Node } from '../../src/pages/media/api'

if (!import.meta.env.DEV || !['localhost', '127.0.0.1'].includes(location.hostname)) throw new Error('仅用于本地浏览器验收')
const { ProjectCanvas } = await import('../../src/pages/media/ProjectCanvas')
const state = new URLSearchParams(location.search).get('state')
const clip: Asset = { id:'review-video', name:'雨夜街道运镜参考.mp4', kind:'video', mime_type:'video/mp4', size:128, in_library:false }
const source: Node = { id:'11111111-1111-4111-8111-111111111111', type:'video_asset', name:clip.name, asset_id:state === 'pending' ? null : clip.id, text:'', x:-500, y:80, width:360, height:240 }
const text: Node = { ...source, id:'33333333-3333-4333-8333-333333333333', type:'text', asset_id:null, name:'人物设定', text:'黑色外套，雨夜街灯。', y:400 }
const target: Node = { ...source, id:'22222222-2222-4222-8222-222222222222', type:state === 'image' ? 'image_generation' : 'video', name:'生视频节点', asset_id:null, x:24, y:90, width:600, height:378, generation:{ ...defaultGenerationSettings(), model:'synthetic' } }
let document: Document = { ...emptyDocument(), nodes:[source, text, target], edges:state === 'empty' ? [] : [source, text].map(node => ({ id:crypto.randomUUID(), source:node.id, target:target.id })), viewport:{x:0,y:0,zoom:innerWidth < 700 ? .58 : 1} }
const diagnosticState = state?.startsWith('diagnostic')
if (diagnosticState) document = { ...emptyDocument(), nodes:[{ ...target, x:-700 }, { ...source, id:'review-result',name:'视频结果',asset_id:null,x:24,y:90,width:540,height:340,video_result:{task_id:'review-task',index:0,status:'failed',error:'视频服务拒绝创建（400），请检查模型参数或账户额度'} }],edges:[{id:'result-edge',source:target.id,target:'review-result'}] }
let version = 0
const draftKey = 'genesis-media-draft:video-reference-review:video-reference-review'
localStorage.removeItem(draftKey)
const originalFetch = window.fetch.bind(window)
const json = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status, headers:{'Content-Type':'application/json'} })
window.fetch = async (input, init) => {
  const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.href : input.url, location.origin)
  if (!url.pathname.startsWith('/api/')) return originalFetch(input, init)
  const path = url.pathname
  if (!path.startsWith('/api/v1/media/')) return json({detail:'验收页面不访问真实 API'}, 503)
  if (path.endsWith('/canvas')) {
    if (init?.method === 'PUT') { document = (JSON.parse(typeof init.body === 'string' ? init.body : '{}') as {document:Document}).document; version++ }
    return json({document,version})
  }
  if (path.endsWith('/playback')) return json({detail:'合成视频只验收引用，不读取真实文件'}, 503)
  if (path.endsWith('/assets')) return json({items:state === 'pending' ? [] : [clip],total:state === 'pending' ? 0 : 1})
  if (path.endsWith('-models')) return json({configured:true,references_ready:true,models:[{id:'synthetic',description:'合成模型'}]})
  if (diagnosticState && path.endsWith('/refresh')) {
    await new Promise(resolve => setTimeout(resolve, 800))
    return json({id:'review-task',node_id:target.id,status:'failed',progress:0,asset_id:null,error:state === 'diagnostic' ? '视频数量超过上限：本次请求 1 个，当前模型不支持视频' : '视频服务拒绝创建（400），请检查模型参数或账户额度',diagnostic:state === 'diagnostic-empty' ? '暂未查到匹配的上游日志，可能尚未同步；这不代表生成成功或未扣费。' : state === 'diagnostic-error' ? '上游日志暂不可用，已保留任务状态，请稍后刷新。' : '已匹配上游错误日志。'})
  }
  if (path.includes('-generations')) return init?.method === 'POST' ? json({detail:'验收不调用生成接口'}, 422) : json([])
  if (path.endsWith('/projects/video-reference-review')) return json({id:'video-reference-review',name:'视频引用验收'})
  return json({detail:'验收页面不访问真实 API'}, 503)
}
window.addEventListener('pagehide', () => localStorage.removeItem(draftKey))
createRoot(window.document.getElementById('root')!).render(<MemoryRouter><ProjectCanvas projectId="video-reference-review" userId="video-reference-review" /></MemoryRouter>)
