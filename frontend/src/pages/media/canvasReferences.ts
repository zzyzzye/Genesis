import { defaultGenerationSettings, type Asset, type Document, type Node } from './api'

// 只读取直接连入的节点，避免环形连线重复展开或隐式传递无关素材。
export function incomingReferences(document: Pick<Document, 'nodes' | 'edges'>, nodeId: string, assets: Record<string, Asset>) {
  const sourceIds = new Set(document.edges.filter((edge) => edge.target === nodeId && edge.source !== nodeId).map((edge) => edge.source))
  const nodes = new Map(document.nodes.map((node) => [node.id, node]))
  // 按连线建立顺序显示，节点拖动和图层顺序变化不会改变参考顺序。
  return [...sourceIds].flatMap((id) => {
    const node = nodes.get(id)
    return node && node.type !== 'group' ? [{ node, asset: node.asset_id ? assets[node.asset_id] : undefined }] : []
  })
}

export function promptReferenceKind({ node, asset }: ReturnType<typeof incomingReferences>[number]): '图片' | '视频' | '文字' | null {
  if (node.type === 'text') return '文字'
  const kind = asset?.kind ?? (['image', 'image_generation'].includes(node.type) ? 'image' : ['video', 'video_asset'].includes(node.type) ? 'video' : null)
  return kind === 'image' ? '图片' : kind === 'video' ? '视频' : null
}

// 按素材类型识别候选；尚未加载的视频不能误入图片菜单。
export function imageReferences(references: ReturnType<typeof incomingReferences>) {
  return references.filter(reference => promptReferenceKind(reference) === '图片')
}

export function connectReference(document: Document, source: string, target: string): Document {
  const origin = document.nodes.find(node => node.id === source)
  const destination = document.nodes.find(node => node.id === target)
  if (!origin || !destination || source === target || origin.type === 'group' || destination.type === 'group') throw new Error('参考连线的来源或目标已失效，未修改画布。')
  if (document.edges.some(edge => edge.source === source && edge.target === target)) return document
  return syncReferenceModes({
    ...document,
    edges: [...document.edges, { id: crypto.randomUUID(), source, target }],
  })
}

export function syncReferenceModes(document: Document): Document {
  const materials = new Set(document.nodes.filter(node => node.asset_id || ['image', 'image_generation', 'video', 'video_asset', 'audio', 'audio_generation'].includes(node.type)).map(node => node.id))
  const targets = new Set(document.edges.filter(edge => edge.source !== edge.target && materials.has(edge.source)).map(edge => edge.target))
  const nodes = document.nodes.map<Node>(node => {
    if (node.type !== 'video' && node.type !== 'image_generation' && node.type !== 'audio_generation') return node
    const mentioned = new Set([...node.text.matchAll(imageMentionPattern)].map(match => match[1]))
    const used = document.edges.some(edge => edge.target === node.id && document.nodes.some(source => source.id === edge.source && (['image', 'image_generation'].includes(source.type) ? mentioned.has(source.id) : materials.has(source.id))))
    const mode = (node.type === 'audio_generation' ? targets.has(node.id) : used) ? node.generation?.mode === 'first_last' ? 'first_last' : 'reference' : 'text'
    return (node.generation?.mode ?? 'text') === mode ? node : { ...node, generation: { ...defaultGenerationSettings(), ...node.generation, mode } }
  })
  return nodes.some((node, index) => node !== document.nodes[index]) ? { ...document, nodes } : document
}

// 引用绑定节点标识，显示名称和图片序号均可随画布更新，不把序号当作永久身份。
export const imageMentionToken = (nodeId: string) => `@[图片](ref:${nodeId})`
export const imageMentionPattern = /@\[图片\]\(ref:([a-zA-Z0-9_-]+)\)/g
export const textMentionToken = (nodeId: string) => `@[文字](ref:${nodeId})`
export const videoMentionToken = (nodeId: string) => `@[视频](ref:${nodeId})`
export const promptMentionToken = (kind: '图片' | '视频' | '文字', nodeId: string) => `@[${kind}](ref:${nodeId})`
export const promptMentionPattern = /@\[(图片|视频|文字)\]\(ref:([a-zA-Z0-9_-]+)\)/g

export function promptReferences(references: ReturnType<typeof incomingReferences>, includeVideo = false) {
  return references.filter(reference => {
    const kind = promptReferenceKind(reference)
    return kind === '文字' || kind === '图片' || includeVideo && kind === '视频'
  })
}

export function imageReferenceNumbers(references: ReturnType<typeof incomingReferences>) {
  const images: string[] = []
  return new Map(imageReferences(references).map(({ node, asset }) => {
    const identity = asset?.id ?? node.asset_id ?? node.id
    if (!images.includes(identity)) images.push(identity)
    return [node.id, images.indexOf(identity) + 1]
  }))
}

export function displayPrompt(text: string, references: ReturnType<typeof incomingReferences>) {
  const names = new Map(promptReferences(references, true).map(reference => [`${promptReferenceKind(reference)}:${reference.node.id}`, reference.node.name || reference.asset?.name || '未命名参考']))
  return text.replace(promptMentionPattern, (_token, kind: string, id: string) => {
    return names.get(`${kind}:${id}`) ?? `已断开${kind}`
  })
}
