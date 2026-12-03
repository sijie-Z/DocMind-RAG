import { describe, it, expect } from 'vitest'
import {
  CONNECTOR_GITHUB_MAX_PATHS,
  CONNECTOR_MAX_INTERVAL_MINUTES,
  CONNECTOR_MAX_URL_LENGTH,
  CONNECTOR_MIN_INTERVAL_MINUTES,
  CONNECTOR_NOTION_MAX_PAGE_IDS,
  CONNECTOR_SITEMAP_MAX_DECOMPRESSED_MB,
  CONNECTOR_SITEMAP_MAX_FILES,
  CONNECTOR_SITEMAP_MAX_PAGES,
  findOverlongUrl,
  formatConnectorTime,
  isValidConnectorUrl,
  isValidGithubPathPrefix,
  isValidGithubRepo,
  isValidNotionPageId,
  isValidS3Bucket,
  isValidS3Endpoint,
  isValidS3Prefix,
  parseUrlLines,
  validateConnectorForm
} from '@/utils/connectorForm'

describe('连接器表单常量（与后端默认值一致）', () => {
  it('URL 长度 / 间隔上下限', () => {
    expect(CONNECTOR_MAX_URL_LENGTH).toBe(2048)
    expect(CONNECTOR_MIN_INTERVAL_MINUTES).toBe(15)
    expect(CONNECTOR_MAX_INTERVAL_MINUTES).toBe(10080)
  })

  it('sitemap 页面/文件上限与后端默认值一致', () => {
    expect(CONNECTOR_SITEMAP_MAX_PAGES).toBe(200)
    expect(CONNECTOR_SITEMAP_MAX_FILES).toBe(5)
    expect(CONNECTOR_SITEMAP_MAX_DECOMPRESSED_MB).toBe(20)
  })
})

describe('parseUrlLines', () => {
  it('逐行 trim、丢弃空行、兼容 CRLF', () => {
    expect(parseUrlLines('  https://a.example.com/ \r\n\r\nhttps://b.example.com/\n')).toEqual([
      'https://a.example.com/',
      'https://b.example.com/'
    ])
  })

  it('空文本返回空数组', () => {
    expect(parseUrlLines('')).toEqual([])
    expect(parseUrlLines(' \n \r\n')).toEqual([])
  })
})

describe('findOverlongUrl', () => {
  it('恰好 2048 合法，2049 返回该条 URL', () => {
    const atLimit = `https://example.com/${'a'.repeat(CONNECTOR_MAX_URL_LENGTH - 20)}`
    expect(atLimit.length).toBe(CONNECTOR_MAX_URL_LENGTH)
    expect(findOverlongUrl([atLimit])).toBeNull()
    const over = `${atLimit}a`
    expect(findOverlongUrl(['https://ok.example.com/', over])).toBe(over)
  })
})

describe('isValidConnectorUrl', () => {
  it('只接受 http/https 绝对 URL', () => {
    expect(isValidConnectorUrl('https://example.com/sitemap.xml')).toBe(true)
    expect(isValidConnectorUrl('http://example.com/')).toBe(true)
    expect(isValidConnectorUrl('ftp://example.com/')).toBe(false)
    expect(isValidConnectorUrl('javascript:alert(1)')).toBe(false)
    expect(isValidConnectorUrl('not-a-url')).toBe(false)
    expect(isValidConnectorUrl('')).toBe(false)
  })
})

describe('validateConnectorForm', () => {
  const base = { name: 'Site', knowledgeBaseId: 'kb-1', urls: [], sitemapUrl: '' }

  it('sitemap 模式要求入口必填且合法', () => {
    expect(validateConnectorForm({ ...base, sourceType: 'sitemap' })).toBe('required')
    expect(
      validateConnectorForm({
        ...base,
        sourceType: 'sitemap',
        sitemapUrl: '   '
      })
    ).toBe('required')
    expect(
      validateConnectorForm({
        ...base,
        sourceType: 'sitemap',
        sitemapUrl: 'ftp://example.com/sitemap.xml'
      })
    ).toBe('sitemapInvalid')
    expect(
      validateConnectorForm({
        ...base,
        sourceType: 'sitemap',
        sitemapUrl: 'https://example.com/sitemap.xml'
      })
    ).toBeNull()
  })

  it('sitemap 入口同样受 2048 长度上限约束', () => {
    const over = `https://example.com/${'a'.repeat(CONNECTOR_MAX_URL_LENGTH)}`
    expect(
      validateConnectorForm({
        ...base,
        sourceType: 'sitemap',
        sitemapUrl: over
      })
    ).toBe('urlTooLong')
  })

  it('url 模式忽略 sitemap 输入，要求至少一条 URL', () => {
    expect(validateConnectorForm({ ...base, sourceType: 'url' })).toBe('required')
    expect(
      validateConnectorForm({
        ...base,
        sourceType: 'url',
        sitemapUrl: 'https://example.com/sitemap.xml',
        urls: ['https://example.com/page']
      })
    ).toBeNull()
  })

  it('名称/知识库缺失一律 required（两种类型）', () => {
    for (const sourceType of ['url', 'sitemap'] as const) {
      expect(
        validateConnectorForm({
          ...base,
          name: ' ',
          sourceType,
          sitemapUrl: 'https://example.com/sitemap.xml',
          urls: ['https://example.com/page']
        })
      ).toBe('required')
      expect(
        validateConnectorForm({
          ...base,
          knowledgeBaseId: null,
          sourceType,
          sitemapUrl: 'https://example.com/sitemap.xml',
          urls: ['https://example.com/page']
        })
      ).toBe('required')
    }
  })
})

describe('GitHub 仓库/路径校验（批次二十八）', () => {
  it('owner/name 线性校验', () => {
    expect(isValidGithubRepo('acme/docs')).toBe(true)
    expect(isValidGithubRepo('acme/.github')).toBe(true)
    expect(isValidGithubRepo(' acme/docs ')).toBe(true)
    expect(isValidGithubRepo('acme')).toBe(false)
    expect(isValidGithubRepo('acme/docs/extra')).toBe(false)
    expect(isValidGithubRepo('/docs')).toBe(false)
    expect(isValidGithubRepo('acme/../docs')).toBe(false)
    expect(isValidGithubRepo('acme/do cs')).toBe(false)
    expect(isValidGithubRepo('acme/do\\cs')).toBe(false)
    expect(isValidGithubRepo(`${'x'.repeat(40)}/docs`)).toBe(false)
  })

  it('路径前缀拒绝绝对路径与 ..，限制单条长度', () => {
    expect(isValidGithubPathPrefix('docs')).toBe(true)
    expect(isValidGithubPathPrefix('docs/guides')).toBe(true)
    expect(isValidGithubPathPrefix('/etc')).toBe(false)
    expect(isValidGithubPathPrefix('../secret')).toBe(false)
    expect(isValidGithubPathPrefix('docs/../secret')).toBe(false)
    expect(isValidGithubPathPrefix('docs\\guide')).toBe(false)
    expect(isValidGithubPathPrefix('a'.repeat(201))).toBe(false)
  })

  it('validateConnectorForm：github 模式校验 repo/branch/paths/token', () => {
    const base = { name: 'GH', knowledgeBaseId: 'kb-1', urls: [], sitemapUrl: '' }
    expect(validateConnectorForm({ ...base, sourceType: 'github' })).toBe('githubRepoInvalid')
    expect(
      validateConnectorForm({ ...base, sourceType: 'github', githubRepo: 'acme/docs' })
    ).toBeNull()
    expect(
      validateConnectorForm({
        ...base,
        sourceType: 'github',
        githubRepo: 'acme/docs',
        githubBranch: 'a'.repeat(101)
      })
    ).toBe('githubBranchInvalid')
    expect(
      validateConnectorForm({
        ...base,
        sourceType: 'github',
        githubRepo: 'acme/docs',
        githubPaths: ['../secret']
      })
    ).toBe('githubPathsInvalid')
    expect(
      validateConnectorForm({
        ...base,
        sourceType: 'github',
        githubRepo: 'acme/docs',
        githubPaths: Array.from({ length: CONNECTOR_GITHUB_MAX_PATHS + 1 }, (_, i) => `p${i}`)
      })
    ).toBe('githubPathsInvalid')
    expect(
      validateConnectorForm({
        ...base,
        sourceType: 'github',
        githubRepo: 'acme/docs',
        githubToken: 'x'.repeat(501)
      })
    ).toBe('githubTokenTooLong')
  })
})

describe('Notion 页面 ID / token 校验（批次二十九）', () => {
  const root = '0123456789abcdef0123456789abcdef'
  const dashed = '01234567-89ab-cdef-0123-456789abcdef'

  it('接受 32 位十六进制与标准 UUID，拒绝其它形态', () => {
    expect(isValidNotionPageId(root)).toBe(true)
    expect(isValidNotionPageId(root.toUpperCase())).toBe(true)
    expect(isValidNotionPageId(dashed)).toBe(true)
    expect(isValidNotionPageId(` ${dashed} `)).toBe(true)
    expect(isValidNotionPageId('')).toBe(false)
    expect(isValidNotionPageId('not-a-page-id')).toBe(false)
    expect(isValidNotionPageId(root.slice(0, 31))).toBe(false)
    expect(isValidNotionPageId('g'.repeat(32))).toBe(false)
    expect(isValidNotionPageId('aaaaaaa-aaaaa-aaaa-aaaa-aaaaaaaaaaaa')).toBe(false)
  })

  it('validateConnectorForm：notion 模式校验页面数与 token 必填', () => {
    const base = { name: 'Notion', knowledgeBaseId: 'kb-1', urls: [], sitemapUrl: '' }
    expect(validateConnectorForm({ ...base, sourceType: 'notion' })).toBe('notionPageIdsInvalid')
    expect(
      validateConnectorForm({
        ...base,
        sourceType: 'notion',
        notionPageIds: [root],
        notionTokenRequired: true
      })
    ).toBe('notionTokenRequired')
    expect(
      validateConnectorForm({
        ...base,
        sourceType: 'notion',
        notionPageIds: [root],
        notionTokenRequired: true,
        notionToken: 'ntn_abc'
      })
    ).toBeNull()
    expect(
      validateConnectorForm({
        ...base,
        sourceType: 'notion',
        notionPageIds: ['bad-id'],
        notionTokenRequired: true,
        notionToken: 'ntn_abc'
      })
    ).toBe('notionPageIdsInvalid')
    expect(
      validateConnectorForm({
        ...base,
        sourceType: 'notion',
        notionPageIds: Array.from({ length: CONNECTOR_NOTION_MAX_PAGE_IDS + 1 }, (_, i) =>
          i.toString(16).padStart(32, '0')
        ),
        notionTokenRequired: true,
        notionToken: 'ntn_abc'
      })
    ).toBe('notionPageIdsInvalid')
    expect(
      validateConnectorForm({
        ...base,
        sourceType: 'notion',
        notionPageIds: [root],
        notionTokenRequired: true,
        notionToken: 'x'.repeat(501)
      })
    ).toBe('notionTokenTooLong')
  })

  it('编辑留空（token 已存在）不要求 token', () => {
    const base = { name: 'Notion', knowledgeBaseId: 'kb-1', urls: [], sitemapUrl: '' }
    expect(
      validateConnectorForm({
        ...base,
        sourceType: 'notion',
        notionPageIds: [dashed],
        notionTokenRequired: false
      })
    ).toBeNull()
  })
})

describe('S3 endpoint / bucket / 前缀校验（批次三十）', () => {
  it('endpoint 仅接受无 userinfo/query/fragment/路径的 http(s)', () => {
    expect(isValidS3Endpoint('https://minio.example.com')).toBe(true)
    expect(isValidS3Endpoint('http://minio.example.com:9000')).toBe(true)
    expect(isValidS3Endpoint('https://8.8.8.8:9000/')).toBe(true)
    expect(isValidS3Endpoint('')).toBe(false)
    expect(isValidS3Endpoint('ftp://minio.example.com')).toBe(false)
    expect(isValidS3Endpoint('https://user:pass@minio.example.com')).toBe(false)
    expect(isValidS3Endpoint('https://minio.example.com?x=1')).toBe(false)
    expect(isValidS3Endpoint('https://minio.example.com#frag')).toBe(false)
    expect(isValidS3Endpoint('https://minio.example.com/api')).toBe(false)
    expect(isValidS3Endpoint(`https://${'a'.repeat(500)}.com`)).toBe(false)
  })

  it('bucket 为 3–63 位小写 DNS 风格、逐 label、拒绝保留前缀且非 IPv4 形式', () => {
    expect(isValidS3Bucket('docs-bucket')).toBe(true)
    expect(isValidS3Bucket('my.docs.bucket')).toBe(true)
    expect(isValidS3Bucket('a-b.c-d')).toBe(true)
    expect(isValidS3Bucket('a'.repeat(63))).toBe(true)
    expect(isValidS3Bucket('ab')).toBe(false)
    expect(isValidS3Bucket('Docs-bucket')).toBe(false)
    expect(isValidS3Bucket('-docs')).toBe(false)
    expect(isValidS3Bucket('docs-')).toBe(false)
    expect(isValidS3Bucket('docs..bucket')).toBe(false)
    expect(isValidS3Bucket('docs.-bucket')).toBe(false)
    expect(isValidS3Bucket('docs.bucket-')).toBe(false)
    expect(isValidS3Bucket('xn--docs')).toBe(false)
    expect(isValidS3Bucket('sthree-docs')).toBe(false)
    expect(isValidS3Bucket('amzn-s3-demo-bucket')).toBe(false)
    expect(isValidS3Bucket('192.168.1.1')).toBe(false)
    expect(isValidS3Bucket('a'.repeat(64))).toBe(false)
  })

  it('前缀不能以 / 开头且不超过 500 字符', () => {
    expect(isValidS3Prefix('')).toBe(true)
    expect(isValidS3Prefix('docs/')).toBe(true)
    expect(isValidS3Prefix('a'.repeat(500))).toBe(true)
    expect(isValidS3Prefix('/docs')).toBe(false)
    expect(isValidS3Prefix('a'.repeat(501))).toBe(false)
  })

  it('validateConnectorForm：s3 模式校验字段与凭据成对', () => {
    const base = {
      name: 'S3',
      knowledgeBaseId: 'kb-1',
      urls: [],
      sitemapUrl: '',
      sourceType: 's3' as const,
      s3Endpoint: 'https://minio.example.com:9000',
      s3Bucket: 'docs-bucket',
      s3Prefix: 'docs/',
      s3Region: 'us-east-1'
    }
    expect(
      validateConnectorForm({
        ...base,
        s3AccessKey: 'AK',
        s3SecretKey: 'SK',
        s3CredentialsRequired: true
      })
    ).toBeNull()
    expect(
      validateConnectorForm({ ...base, s3AccessKey: 'AK', s3SecretKey: 'SK' })
    ).toBeNull()
    // secret key 不 trim：前后空格是凭据的一部分，只用于“是否填写”的判断。
    expect(
      validateConnectorForm({
        ...base,
        s3AccessKey: 'AK',
        s3SecretKey: '  SK  ',
        s3CredentialsRequired: true
      })
    ).toBeNull()
    expect(
      validateConnectorForm({
        ...base,
        s3Endpoint: 'ftp://minio.example.com',
        s3AccessKey: 'AK',
        s3SecretKey: 'SK'
      })
    ).toBe('s3EndpointInvalid')
    expect(
      validateConnectorForm({
        ...base,
        s3Bucket: 'Bad_Bucket',
        s3AccessKey: 'AK',
        s3SecretKey: 'SK'
      })
    ).toBe('s3BucketInvalid')
    expect(
      validateConnectorForm({
        ...base,
        s3Prefix: '/docs',
        s3AccessKey: 'AK',
        s3SecretKey: 'SK'
      })
    ).toBe('s3PrefixInvalid')
    expect(
      validateConnectorForm({
        ...base,
        s3Region: 'r'.repeat(65),
        s3AccessKey: 'AK',
        s3SecretKey: 'SK'
      })
    ).toBe('s3RegionInvalid')
    expect(
      validateConnectorForm({ ...base, s3CredentialsRequired: true })
    ).toBe('s3CredentialsRequired')
    expect(
      validateConnectorForm({
        ...base,
        s3AccessKey: 'AK',
        s3SecretKey: '',
        s3CredentialsRequired: true
      })
    ).toBe('s3CredentialsRequired')
    expect(
      validateConnectorForm({
        ...base,
        s3AccessKey: 'AK',
        s3SecretKey: 'x'.repeat(501),
        s3CredentialsRequired: true
      })
    ).toBe('s3CredentialTooLong')
    // 编辑时凭据已存在：留空保持，不要求重新填写。
    expect(
      validateConnectorForm({ ...base, s3CredentialsRequired: false })
    ).toBeNull()
  })
})

describe('formatConnectorTime（naive UTC → 本地）', () => {
  it('无时区 ISO 按 UTC 解析后再本地化展示', () => {
    const expected = new Date('2026-11-08T19:15:33Z').toLocaleString()
    expect(formatConnectorTime('2026-11-08T19:15:33')).toBe(expected)
  })

  it('带 Z 的时间与无时区同一时刻输出一致', () => {
    expect(formatConnectorTime('2026-11-08T19:15:33')).toBe(
      formatConnectorTime('2026-11-08T19:15:33Z')
    )
  })

  it('空值/非法值显示占位符', () => {
    expect(formatConnectorTime(null)).toBe('—')
    expect(formatConnectorTime('')).toBe('—')
    expect(formatConnectorTime('not-a-date')).toBe('—')
  })
})
