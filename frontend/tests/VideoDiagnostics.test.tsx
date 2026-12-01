import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import * as media from '../src/pages/media/api'
import { ProjectCanvas } from '../src/pages/media/ProjectCanvas'

afterEach(() => { cleanup(); localStorage.clear(); vi.restoreAllMocks() })

it('刷新视频错误使用诊断接口，核对期间禁用，保留具体原因与结果提示', async () => {
  const source: media.Node = { id:'source', type:'video', asset_id:null, text:'雨夜', x:-500,y:0,width:360,height:240 }
  const result: media.Node = { ...source, id:'result',type:'video_asset',name:'视频结果',x:10, video_result:{task_id:'task',index:0,status:'failed',error:'创建失败'} }
  let document = { ...media.emptyDocument(), nodes:[source,result],edges:[{id:'edge',source:source.id,target:result.id}] }
  let finish!: (value: unknown) => void
  const api = vi.spyOn(media, 'api').mockImplementation((path, method, body) => {
    if (path.endsWith('/refresh')) return new Promise(resolve => { finish = resolve })
    if (path.endsWith('/canvas')) {
      if (method === 'PUT') document = (body as {document:typeof document}).document
      return Promise.resolve({document,version:0})
    }
    if (path.includes('/assets')) return Promise.resolve({items:[],total:0})
    if (path.includes('generations')) return Promise.resolve([])
    return Promise.resolve({id:'diagnostic',name:'诊断验收'})
  })
  render(<MemoryRouter><ProjectCanvas projectId="diagnostic" userId="diagnostic" /></MemoryRouter>)
  fireEvent.click(await screen.findByRole('button', {name:'刷新结果'}))
  expect(screen.getByRole('button', {name:'正在核对…'})).toBeDisabled()
  await act(async () => {
    finish({id:'task',node_id:'source',status:'failed',progress:0,asset_id:null,error:'当前模型不支持视频',diagnostic:'已匹配上游错误日志。'})
    await Promise.resolve()
  })
  expect(await screen.findByText('当前模型不支持视频')).toBeInTheDocument()
  expect(screen.getByText('已匹配上游错误日志。')).toBeInTheDocument()
  expect(api.mock.calls.filter(call => call[1] === 'POST')).toEqual([['/projects/diagnostic/video-generations/task/refresh','POST']])
  fireEvent.click(screen.getByRole('button', {name:'刷新结果'}))
  await act(async () => {
    finish({id:'task',node_id:'source',status:'failed',progress:0,asset_id:null,error:'当前模型不支持视频',diagnostic:'上游日志暂不可用，已保留任务状态，请稍后刷新。'})
    await Promise.resolve()
  })
  expect(screen.getByText('当前模型不支持视频')).toBeInTheDocument()
  expect(screen.getByText('上游日志暂不可用，已保留任务状态，请稍后刷新。')).toBeInTheDocument()
})
