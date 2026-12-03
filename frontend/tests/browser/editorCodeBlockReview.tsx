/** 使用真实文章编辑器与合成代码，验收时不访问或保存真实文章。 */
import { useState } from 'react'
import { createRoot } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import '../../styles/base.css'
import '../../styles/shared.css'
import '../../src/studio/styles/shell.css'
import { MarkdownEditor } from '../../src/studio/MarkdownEditor'
import { createEmptyEditor } from '../../src/studio/blogEditor'

if (!import.meta.env.DEV || !['localhost', '127.0.0.1'].includes(location.hostname)) throw new Error('仅用于本地浏览器验收')
const code = 'import asyncio\n\nasync def hello(name: str) -> str:\n    await asyncio.sleep(1)    # 模拟 I/O 等待\n    return f"你好，{name}"\n\nasync def main():\n    result = await hello("世界")\n    print(result)\n\nasyncio.run(main())'
const noop = () => {}

export function Review() {
  const [editor, setEditor] = useState(() => ({ ...createEmptyEditor(), title: '代码块分区与复制', contentMarkdown: `\`\`\`python\n${code}\n\`\`\`\n\n空代码块：\n\n\`\`\`text\n\n\`\`\`` }))
  return <MemoryRouter><div className="studio-app-shell" style={{ display: 'block', height: 'auto', overflow: 'visible' }}>
    <MarkdownEditor editor={editor} onChange={setEditor} categories={[]} tags={[]} feedback={null} isSaving={false} onBack={noop} onDelete={noop} onPreview={noop} onSave={noop} saveState="浏览器验收，不保存" recovery={null} onRestoreDraft={noop} onDiscardDraft={noop} onCompareVersion={noop} hasVersionConflict={false} />
  </div></MemoryRouter>
}

createRoot(document.getElementById('root')!).render(<Review />)
