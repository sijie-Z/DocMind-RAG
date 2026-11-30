import { parseApiDate } from '@/utils/format'

/**
 * 数据源表单/展示的共享常量与纯函数（批次二十二）。
 *
 * 与后端默认值保持一致：CONNECTOR_MAX_URL_LENGTH=2048、
 * CONNECTOR_MIN_INTERVAL_MINUTES=15、CONNECTOR_MAX_INTERVAL_MINUTES=10080。
 * 前端只做提示/早停，最终仍以服务端 422 校验为准。
 */
export const CONNECTOR_MAX_URL_LENGTH = 2048
export const CONNECTOR_MIN_INTERVAL_MINUTES = 15
export const CONNECTOR_MAX_INTERVAL_MINUTES = 10080
/** 与后端 CONNECTOR_SITEMAP_MAX_PAGES / MAX_FILES 默认值一致（提示用）。 */
export const CONNECTOR_SITEMAP_MAX_PAGES = 200
export const CONNECTOR_SITEMAP_MAX_FILES = 5

export type ConnectorSourceType = 'url' | 'sitemap'

/** 表单 textarea → URL 列表（逐行 trim、丢弃空行，保持用户顺序）。 */
export const parseUrlLines = (text: string): string[] =>
  text
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean)

/** 返回第一条超过长度上限的 URL；全部合规返回 null。 */
export const findOverlongUrl = (urls: string[]): string | null =>
  urls.find((url) => url.length > CONNECTOR_MAX_URL_LENGTH) ?? null

/** http/https 纯语法检查（与服务端 scheme 白名单一致；SSRF 仍由服务端兜底）。 */
export const isValidConnectorUrl = (value: string): boolean => {
  const raw = (value || '').trim()
  if (!raw) return false
  try {
    const parsed = new URL(raw)
    return parsed.protocol === 'http:' || parsed.protocol === 'https:'
  } catch {
    return false
  }
}

export type ConnectorFormError = 'required' | 'urlTooLong' | 'sitemapInvalid'

export interface ConnectorFormInput {
  name: string
  knowledgeBaseId: string | null
  sourceType: ConnectorSourceType
  urls: string[]
  sitemapUrl: string
}

/**
 * 创建/编辑表单的本地早停校验；服务端仍是最终裁决。
 * sitemap 模式只校验单个入口 URL；url 模式保持既有「至少一条 + 长度上限」。
 */
export const validateConnectorForm = (input: ConnectorFormInput): ConnectorFormError | null => {
  if (!input.name.trim() || !input.knowledgeBaseId) return 'required'
  if (input.sourceType === 'sitemap') {
    const sitemap = (input.sitemapUrl || '').trim()
    if (!sitemap) return 'required'
    if (sitemap.length > CONNECTOR_MAX_URL_LENGTH) return 'urlTooLong'
    if (!isValidConnectorUrl(sitemap)) return 'sitemapInvalid'
    return null
  }
  if (input.urls.length === 0) return 'required'
  if (findOverlongUrl(input.urls)) return 'urlTooLong'
  return null
}

/**
 * 后端 DATETIME 是 naive UTC（JSON 无时区后缀）；必须按 UTC 解析后再按本地
 * 展示，否则 UTC+8 等时区会整体偏移。解析失败/空值显示占位符。
 */
export const formatConnectorTime = (value: string | null | undefined): string => {
  const date = parseApiDate(value)
  return date ? date.toLocaleString() : '—'
}
