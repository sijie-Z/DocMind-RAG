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
/**
 * 与后端 CONNECTOR_SITEMAP_MAX_DECOMPRESSED_BYTES 默认值一致（提示用，单位 MB）。
 * 仅 `.xml.gz`/gzip sitemap 解压后的字节上限；wire 上限另见后端
 * CONNECTOR_SITEMAP_MAX_BYTES。
 */
export const CONNECTOR_SITEMAP_MAX_DECOMPRESSED_MB = 20
/** 批次二十八：与后端 GitHub 校验上限一致（提示/早停用）。 */
export const CONNECTOR_GITHUB_REPO_MAX_LENGTH = 200
export const CONNECTOR_GITHUB_BRANCH_MAX_LENGTH = 100
export const CONNECTOR_GITHUB_MAX_PATHS = 50
export const CONNECTOR_GITHUB_PATH_MAX_LENGTH = 200
/** 批次二十九：与后端 Notion 校验上限一致（提示/早停用）。 */
export const CONNECTOR_NOTION_MAX_PAGES = 100
export const CONNECTOR_NOTION_MAX_PAGE_IDS = 20
export const CONNECTOR_NOTION_TOKEN_MAX_LENGTH = 500
/** 批次三十：与后端 S3 校验上限一致（提示/早停用）。 */
export const CONNECTOR_S3_ENDPOINT_MAX_LENGTH = 500
export const CONNECTOR_S3_BUCKET_MIN_LENGTH = 3
export const CONNECTOR_S3_BUCKET_MAX_LENGTH = 63
export const CONNECTOR_S3_PREFIX_MAX_LENGTH = 500
export const CONNECTOR_S3_REGION_MAX_LENGTH = 64
export const CONNECTOR_S3_CREDENTIAL_MAX_LENGTH = 500
/**
 * 批次三十四：与后端 CONNECTOR_S3_MAX_BINARY_BYTES 默认值一致（提示用，单位 MB）。
 * 前端提示通过 i18n 插值引用，避免配置调整后文案漂移。
 */
export const CONNECTOR_S3_MAX_BINARY_MB = 20

export type ConnectorSourceType = 'url' | 'sitemap' | 'github' | 'notion' | 's3'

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

export type ConnectorFormError =
  | 'required'
  | 'urlTooLong'
  | 'sitemapInvalid'
  | 'githubRepoInvalid'
  | 'githubBranchInvalid'
  | 'githubPathsInvalid'
  | 'githubTokenTooLong'
  | 'notionPageIdsInvalid'
  | 'notionTokenRequired'
  | 'notionTokenTooLong'
  | 's3EndpointInvalid'
  | 's3BucketInvalid'
  | 's3PrefixInvalid'
  | 's3RegionInvalid'
  | 's3CredentialsRequired'
  | 's3CredentialTooLong'

export interface ConnectorFormInput {
  name: string
  knowledgeBaseId: string | null
  sourceType: ConnectorSourceType
  urls: string[]
  sitemapUrl: string
  githubRepo?: string
  githubBranch?: string
  githubPaths?: string[]
  githubToken?: string
  notionPageIds?: string[]
  notionToken?: string
  /** 创建（或已清除令牌的编辑）时 token 必填；编辑留空表示保留。 */
  notionTokenRequired?: boolean
  s3Endpoint?: string
  s3Bucket?: string
  s3Prefix?: string
  s3Region?: string
  s3AccessKey?: string
  s3SecretKey?: string
  /** 创建（或已清除凭据的编辑）时必须同时填写 access/secret key。 */
  s3CredentialsRequired?: boolean
}

/** GitHub `owner/name` 线性校验（无回溯；仅 ASCII 字母/数字/-_./ 一段分隔）。 */
export const isValidGithubRepo = (value: string): boolean => {
  const repo = (value || '').trim()
  if (!repo || repo.length > CONNECTOR_GITHUB_REPO_MAX_LENGTH) return false
  const parts = repo.split('/')
  if (parts.length !== 2) return false
  const [owner, name] = parts
  if (!owner || !name) return false
  if (owner.length > 39 || name.length > 100) return false
  if (owner.startsWith('-')) return false
  for (const segment of parts) {
    if (segment === '.' || segment === '..') return false
    for (const char of segment) {
      if (!/[A-Za-z0-9._-]/.test(char)) return false
    }
  }
  return true
}

/** 路径前缀线性检查：拒绝绝对路径、`..`、反斜杠；空行由调用方过滤。 */
export const isValidGithubPathPrefix = (value: string): boolean => {
  const raw = (value || '').trim()
  if (!raw) return false
  if (raw.length > CONNECTOR_GITHUB_PATH_MAX_LENGTH) return false
  if (raw.startsWith('/') || raw.startsWith('\\') || raw.includes('\\')) return false
  const segments = raw.split('/')
  return !segments.some((segment) => segment === '..')
}

/** Notion 页面 ID 线性校验：32 位十六进制，或连字符位于 8/13/18/23 的 UUID。 */
export const isValidNotionPageId = (value: string): boolean => {
  const raw = (value || '').trim()
  if (!raw) return false
  let hex = raw
  if (raw.length === 36) {
    for (const position of [8, 13, 18, 23]) {
      if (raw[position] !== '-') return false
    }
    hex = raw.slice(0, 8) + raw.slice(9, 13) + raw.slice(14, 18) + raw.slice(19, 23) + raw.slice(24)
  } else if (raw.length !== 32) {
    return false
  }
  for (const char of hex) {
    if (!/[0-9a-fA-F]/.test(char)) return false
  }
  return true
}

/**
 * S3 endpoint 本地早停：http/https、无 userinfo/query/fragment、无非根路径。
 * 私网/元数据地址仍由服务端 SSRF 校验兜底（前端无法可靠做 DNS 判定）。
 */
export const isValidS3Endpoint = (value: string): boolean => {
  const raw = (value || '').trim()
  if (!raw || raw.length > CONNECTOR_S3_ENDPOINT_MAX_LENGTH) return false
  try {
    const parsed = new URL(raw)
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return false
    if (parsed.username || parsed.password) return false
    if (parsed.search || parsed.hash) return false
    if (parsed.pathname !== '/' && parsed.pathname !== '') return false
    return Boolean(parsed.hostname)
  } catch {
    return false
  }
}

/** S3 bucket 线性校验：3–63 位小写字母/数字/-/.，逐 label、保留前缀、非 IPv4 形式。 */
export const isValidS3Bucket = (value: string): boolean => {
  const bucket = (value || '').trim()
  if (bucket.length < CONNECTOR_S3_BUCKET_MIN_LENGTH) return false
  if (bucket.length > CONNECTOR_S3_BUCKET_MAX_LENGTH) return false
  if (!/^[a-z0-9.-]+$/.test(bucket)) return false
  if (!/^[a-z0-9]/.test(bucket) || !/[a-z0-9]$/.test(bucket)) return false
  if (
    bucket.startsWith('xn--') ||
    bucket.startsWith('sthree-') ||
    bucket.startsWith('amzn-s3-demo-')
  ) {
    return false
  }
  const labels = bucket.split('.')
  for (const label of labels) {
    if (label.length < 1 || label.length > CONNECTOR_S3_BUCKET_MAX_LENGTH) return false
    if (label.startsWith('-') || label.endsWith('-')) return false
    if (!/^[a-z0-9-]+$/.test(label)) return false
  }
  if (
    labels.length === 4 &&
    labels.every((part) => /^\d{1,3}$/.test(part) && Number(part) <= 255)
  ) {
    return false
  }
  return true
}

/** S3 前缀：≤500、不能以 / 开头（空=整个 bucket）。 */
export const isValidS3Prefix = (value: string): boolean => {
  const prefix = (value || '').trim()
  if (!prefix) return true
  return prefix.length <= CONNECTOR_S3_PREFIX_MAX_LENGTH && !prefix.startsWith('/')
}


/**
 * 创建/编辑表单的本地早停校验；服务端仍是最终裁决。
 * sitemap 模式只校验单个入口 URL；github 模式校验 repo/branch/paths/token 形状；
 * notion 模式校验页面 ID/token；s3 模式校验 endpoint/bucket/prefix/region/凭据；
 * url 模式保持既有「至少一条 + 长度上限」。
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
  if (input.sourceType === 'github') {
    if (!isValidGithubRepo(input.githubRepo || '')) return 'githubRepoInvalid'
    const branch = (input.githubBranch || '').trim() || 'main'
    if (branch.length > CONNECTOR_GITHUB_BRANCH_MAX_LENGTH) return 'githubBranchInvalid'
    const paths = (input.githubPaths || []).filter((path) => path.trim())
    if (paths.length > CONNECTOR_GITHUB_MAX_PATHS) return 'githubPathsInvalid'
    if (paths.some((path) => !isValidGithubPathPrefix(path))) return 'githubPathsInvalid'
    if ((input.githubToken || '').length > 500) return 'githubTokenTooLong'
    return null
  }
  if (input.sourceType === 'notion') {
    const pageIds = (input.notionPageIds || []).filter((pageId) => pageId.trim())
    if (pageIds.length === 0 || pageIds.length > CONNECTOR_NOTION_MAX_PAGE_IDS) {
      return 'notionPageIdsInvalid'
    }
    if (pageIds.some((pageId) => !isValidNotionPageId(pageId))) return 'notionPageIdsInvalid'
    if (input.notionTokenRequired && !(input.notionToken || '').trim()) {
      return 'notionTokenRequired'
    }
    if ((input.notionToken || '').length > CONNECTOR_NOTION_TOKEN_MAX_LENGTH) {
      return 'notionTokenTooLong'
    }
    return null
  }
  if (input.sourceType === 's3') {
    if (!isValidS3Endpoint(input.s3Endpoint || '')) return 's3EndpointInvalid'
    if (!isValidS3Bucket(input.s3Bucket || '')) return 's3BucketInvalid'
    if (!isValidS3Prefix(input.s3Prefix || '')) return 's3PrefixInvalid'
    if ((input.s3Region || '').length > CONNECTOR_S3_REGION_MAX_LENGTH) return 's3RegionInvalid'
    const accessKey = (input.s3AccessKey || '').trim()
    // secret key 保留逐字符原值（只 trim 用于“是否填写”的判断，绝不提交 trim 后的值）。
    const secretKey = input.s3SecretKey || ''
    if (input.s3CredentialsRequired && (!accessKey || !secretKey.trim())) {
      return 's3CredentialsRequired'
    }
    // 轮换凭据必须成对提供，避免提交「只换 access key」的半套凭据。
    if (Boolean(accessKey) !== Boolean(secretKey.trim())) return 's3CredentialsRequired'
    if (
      accessKey.length > CONNECTOR_S3_CREDENTIAL_MAX_LENGTH ||
      secretKey.length > CONNECTOR_S3_CREDENTIAL_MAX_LENGTH
    ) {
      return 's3CredentialTooLong'
    }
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
