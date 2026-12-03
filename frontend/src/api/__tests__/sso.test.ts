/**
 * 企业 SSO 前端 API 契约（批次十九）。
 *
 * 钉住 URL/方法/静默错误头，防止页面与后端管理面契约漂移。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'

vi.mock('@/utils/request', () => ({
  default: {
    get: vi.fn().mockResolvedValue({ data: {} }),
    post: vi.fn().mockResolvedValue({ data: {} }),
    put: vi.fn().mockResolvedValue({ data: {} }),
    delete: vi.fn().mockResolvedValue({ data: {} }),
  },
}))

import request from '@/utils/request'
import {
  deleteOrganizationSso,
  getOrganizationSso,
  updateOrganizationSso,
} from '../sso'
import { exchangeSsoCode } from '../auth'

const mockedGet = vi.mocked(request.get)
const mockedPut = vi.mocked(request.put)
const mockedDelete = vi.mocked(request.delete)

describe('organization sso api', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('GET 组织 SSO 配置（静默错误，由面板内联呈现）', async () => {
    await getOrganizationSso(7)
    expect(mockedGet).toHaveBeenCalledWith('/organizations/7/sso', {
      headers: { 'X-Silent-Error': '1' },
    })
  })

  it('PUT 写配置：secret 可选（None = 保留旧值）', async () => {
    const payload = {
      issuer: 'https://idp.example.com',
      client_id: 'client',
      client_secret: 'secret',
      enabled: true,
      domains: ['example.com'],
    }
    await updateOrganizationSso(7, payload)
    expect(mockedPut).toHaveBeenCalledWith('/organizations/7/sso', payload, {
      headers: { 'X-Silent-Error': '1' },
    })
  })

  it('DELETE 删除配置', async () => {
    await deleteOrganizationSso(7)
    expect(mockedDelete).toHaveBeenCalledWith('/organizations/7/sso', {
      headers: { 'X-Silent-Error': '1' },
    })
  })

  it('POST exchange：code 只在请求体，POST、静默、带绑定 cookie', async () => {
    const mockedPost = vi.mocked(request.post)
    await exchangeSsoCode('one-time-code')
    expect(mockedPost).toHaveBeenCalledWith(
      '/auth/sso/exchange',
      { code: 'one-time-code' },
      {
        headers: { 'X-Silent-Error': '1' },
        _skipAuthRefresh: true,
        withCredentials: true,
      }
    )
    const call = mockedPost.mock.calls[0]
    expect(JSON.stringify(call[0])).not.toContain('one-time-code')
  })
})
