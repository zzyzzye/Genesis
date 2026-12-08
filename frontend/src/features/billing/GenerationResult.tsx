import { useEffect, useState } from 'react'
import { getAiChatRun } from '../../lib/api'
import { AssetPreview } from '../../pages/media/AssetPreview'
import type { Asset } from '../../pages/media/api'
import { useModalDialog } from '../../studio/useModalDialog'

export type GenerationResult = { status: string; assets?: Asset[]; excerpt?: string; run_id?: string }

const labels: Record<string, string> = {
  pending:'等待生成', queued:'排队中', running:'生成中', processing:'生成中',
  submitting:'提交中', downloading:'正在保存', failed:'生成失败', download_failed:'保存失败',
  acknowledged:'已确认', unknown:'状态待确认', completed:'暂无可查看结果',
}

export function ResultCell({ result, open }: { result?: GenerationResult | null; open: () => void }) {
  const asset = result?.assets?.[0]
  if (result?.status === 'completed' && (asset || (result.run_id && result.excerpt))) {
    return <button className="billing-result-trigger" type="button" onClick={open}>
      {asset?.kind === 'image' && <AssetPreview asset={asset} thumbnail passive />}
      <span>{asset ? asset.kind === 'video' ? '播放视频' : `查看图片（${result.assets?.length}）` : result.excerpt}</span>
    </button>
  }
  return <span>{result ? labels[result.status] ?? '状态待确认' : '暂无可查看结果'}</span>
}

export function ResultDialog({ result, token, close }: { result: GenerationResult; token: string; close: () => void }) {
  const dialog = useModalDialog()
  const [reply, setReply] = useState('')
  const [error, setError] = useState(false)
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    if (!result.run_id) return
    let active = true
    void getAiChatRun(token, result.run_id).then(run => {
      if (active) setReply(run.content || '暂无回复正文')
    }).catch(() => { if (active) setError(true) })
    return () => { active = false }
  }, [result.run_id, token, attempt])
  return <dialog ref={dialog} className="billing-dialog billing-dialog--account billing-result-dialog" aria-label="生成结果" onCancel={close}>
    <header><h2>生成结果</h2><button type="button" onClick={close}>关闭</button></header>
    {result.assets?.map(asset => <AssetPreview key={asset.id} asset={asset} controls />)}
    {result.run_id && (error ? <p>回复读取失败。<button onClick={() => { setError(false); setAttempt(n => n + 1) }}>重试</button></p> : <p>{reply || '正在读取完整回复…'}</p>)}
  </dialog>
}
