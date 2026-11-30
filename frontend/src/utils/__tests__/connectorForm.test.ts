import { describe, it, expect } from 'vitest'
import {
  CONNECTOR_MAX_INTERVAL_MINUTES,
  CONNECTOR_MAX_URL_LENGTH,
  CONNECTOR_MIN_INTERVAL_MINUTES,
  findOverlongUrl,
  formatConnectorTime,
  parseUrlLines
} from '@/utils/connectorForm'

describe('连接器表单常量（与后端默认值一致）', () => {
  it('URL 长度 / 间隔上下限', () => {
    expect(CONNECTOR_MAX_URL_LENGTH).toBe(2048)
    expect(CONNECTOR_MIN_INTERVAL_MINUTES).toBe(15)
    expect(CONNECTOR_MAX_INTERVAL_MINUTES).toBe(10080)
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
