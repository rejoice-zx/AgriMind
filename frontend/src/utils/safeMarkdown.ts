import MarkdownIt from 'markdown-it'

// User/model HTML stays inert. Uploaded images use AuthenticatedImage separately;
// Markdown must not trigger unauthenticated or third-party image requests.
const markdown = new MarkdownIt({ html: false, breaks: true, linkify: false })
markdown.disable('image')
const defaultValidateLink = markdown.validateLink.bind(markdown)
markdown.validateLink = href => defaultValidateLink(href)
  && !/^[\s]*\/\//.test(href)
  && (!/^[a-z][a-z\d+.-]*:/i.test(href) || /^(https?:|mailto:)/i.test(href))

const defaultLinkOpen = markdown.renderer.rules.link_open
markdown.renderer.rules.link_open = (tokens, index, options, env, renderer) => {
  tokens[index]!.attrSet('target', '_blank')
  tokens[index]!.attrSet('rel', 'noopener noreferrer nofollow')
  return defaultLinkOpen
    ? defaultLinkOpen(tokens, index, options, env, renderer)
    : renderer.renderToken(tokens, index, options)
}

function readable(value: unknown): string {
  if (typeof value !== 'object' || value === null) return String(value)
  const { reasons } = value as { reasons?: unknown }
  if (Array.isArray(reasons) && reasons.length) return reasons.map(String).join('；')
  return '这条依据以旧格式保存，无法直接显示。'
}

export function renderSafeMarkdown(content: unknown): string {
  if (content == null || content === '') return ''
  // 旧会话里存过结构化依据；markdown-it 遇到非字符串会抛错并让整页停止更新。
  return markdown.render(typeof content === 'string' ? content : readable(content))
}
