/**
 * 将 Markdown/富文本内容压成列表预览用的一行纯文本。
 *
 * 会话列表/首页「最近会话」只需要可读摘要；直接渲染 `## 标题 | 表格 | **加粗**`
 * 等 Markdown 源文会让用户看到 `##` 之类的符号（看起来像乱码）。这里只做展示
 * 层清洗，不改动消息正文与 Markdown 渲染组件。
 */
export function toPlainPreview(input: unknown, maxLen = 120): string {
  let text = String(input ?? '')
  // 围栏代码块与行内代码：保留内容，去掉代码标记
  text = text.replace(/```[\s\S]*?```/g, (block) => block.replace(/```[a-zA-Z0-9_-]*\n?/g, ' '))
  text = text.replace(/`([^`]+)`/g, '$1')
  // 图片 / 链接 / 自动链接
  text = text.replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1')
  text = text.replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
  // 标题、引用、列表、分割线、强调
  text = text.replace(/^\s{0,3}#{1,6}\s*/gm, '')
  text = text.replace(/^\s{0,3}>\s?/gm, '')
  text = text.replace(/^\s{0,3}(?:[-*+]|\d+[.)])\s+/gm, '')
  text = text.replace(/^\s*([-*_]\s*){3,}$/gm, ' ')
  text = text.replace(/\*\*([^*]+)\*\*/g, '$1')
  text = text.replace(/__([^_]+)__/g, '$1')
  text = text.replace(/(^|[^*])\*([^*\n]+)\*/g, '$1$2')
  // 截断/跨行导致的未闭合标记与残留反引号
  text = text.replace(/\*\*|__|~~/g, '')
  text = text.replace(/`/g, '')
  // 表格：分隔行去掉，单元格用 · 连接
  text = text.replace(/^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$/gm, ' ')
  text = text.replace(/\s*\|\s*/g, ' · ')
  // 残留 HTML 标签与多余空白
  text = text.replace(/<[^>]+>/g, ' ')
  text = text.replace(/\s+/g, ' ').trim()
  if (text.length > maxLen) {
    text = `${text.slice(0, maxLen).trimEnd()}…`
  }
  return text
}
