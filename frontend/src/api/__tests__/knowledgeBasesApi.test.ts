/**
 * GET /api/v1/knowledge-bases/ 客户端契约（竞品批次六 feature A）。
 *
 * 钉住三件事：trailing slash（避免 307 丢 Header）、apiUnwrap 双层信封、
 * silent 选项透传 X-Silent-Error。客户端不传 organization_id——组织由服务端推导。
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'

const { getMock, postMock, putMock, deleteMock } = vi.hoisted(() => ({
  getMock: vi.fn(),
  postMock: vi.fn(),
  putMock: vi.fn(),
  deleteMock: vi.fn(),
}))

vi.mock('@/utils/request', () => ({
  default: { get: getMock, post: postMock, put: putMock, delete: deleteMock },
}))

import {
  createKnowledgeBase,
  deleteKnowledgeBase,
  listKnowledgeBases,
  updateKnowledgeBase,
} from '../knowledgeBases'

const body = {
  success: true,
  data: {
    data: [
      { id: 'kb-1', organization_id: 3, name: '合同库', description: null, created_at: '2026-01-01T00:00:00Z' },
    ],
    total: 1,
    page: 1,
    page_size: 100,
  },
}

beforeEach(() => {
  getMock.mockReset()
  postMock.mockReset()
  putMock.mockReset()
  deleteMock.mockReset()
  getMock.mockResolvedValue({ data: body, status: 200, statusText: 'OK', headers: {}, config: {} })
})

describe('knowledgeBases API', () => {
  it('请求 /knowledge-bases/（trailing slash）且不带组织 id', async () => {
    const result = await listKnowledgeBases({ search: ' 合同 ', page: 2, pageSize: 25 })
    expect(getMock).toHaveBeenCalledTimes(1)
    const [url, config] = getMock.mock.calls[0]
    expect(url).toBe('/knowledge-bases/')
    expect(config.params).toEqual({ page: 2, page_size: 25, search: '合同' })
    expect(config.params.organization_id).toBeUndefined()
    expect(result).toEqual(body.data)
  })

  it('apiUnwrap 双层信封 → 分页体（data/total/page/page_size 保留）', async () => {
    const result = await listKnowledgeBases()
    expect(result.total).toBe(1)
    expect(result.data[0].name).toBe('合同库')
    expect(result.page).toBe(1)
    expect(result.page_size).toBe(100)
    expect(getMock.mock.calls[0][1].params).toEqual({ page: 1, page_size: 100 })
  })

  it('真实单层信封 {success, data:[...], total} 也归一到分页体', async () => {
    getMock.mockResolvedValueOnce({
      data: { success: true, data: body.data.data, total: 7, page: 3, page_size: 10 },
      status: 200, statusText: 'OK', headers: {}, config: {},
    })
    const result = await listKnowledgeBases()
    expect(result.data).toEqual(body.data.data)
    expect(result.total).toBe(7)
    expect(result.page).toBe(3)
    expect(result.page_size).toBe(10)
  })

  it('silent 选项透传 X-Silent-Error，默认不发', async () => {
    await listKnowledgeBases({ silent: true })
    expect(getMock.mock.calls[0][1].headers).toEqual({ 'X-Silent-Error': '1' })
    await listKnowledgeBases()
    expect(getMock.mock.calls[1][1].headers).toBeUndefined()
  })

  it('创建知识库透传切块配置（批次八十四）且解包响应', async () => {
    const created = {
      id: 'kb-2',
      organization_id: 3,
      name: '制度库',
      description: null,
      chunk_strategy: 'parent_child',
      chunk_size: 600,
      chunk_overlap: 50,
      parent_chunk_size: 2400,
      created_at: '2026-01-01T00:00:00Z',
    }
    postMock.mockResolvedValueOnce({ data: created, status: 200, statusText: 'OK', headers: {}, config: {} })
    const payload = {
      name: '制度库',
      description: null,
      chunk_strategy: 'parent_child' as const,
      chunk_size: 600,
      chunk_overlap: 50,
      parent_chunk_size: 2400,
    }
    const result = await createKnowledgeBase(payload)
    expect(postMock).toHaveBeenCalledWith('/knowledge-bases/', payload)
    expect(result).toEqual(created)
  })

  it('编辑知识库走 PUT /knowledge-bases/{id} 且只发送提供的字段', async () => {
    putMock.mockResolvedValueOnce({
      data: { id: 'kb-1', organization_id: 3, name: '合同库', chunk_strategy: 'qa', chunk_size: 800, chunk_overlap: 40, parent_chunk_size: 2400, created_at: '2026-01-01T00:00:00Z' },
      status: 200, statusText: 'OK', headers: {}, config: {},
    })
    const result = await updateKnowledgeBase('kb-1', { chunk_strategy: 'qa', chunk_size: 800, chunk_overlap: 40 })
    expect(putMock).toHaveBeenCalledWith('/knowledge-bases/kb-1', {
      chunk_strategy: 'qa',
      chunk_size: 800,
      chunk_overlap: 40,
    })
    expect(result.chunk_strategy).toBe('qa')
  })

  it('删除知识库走 DELETE /knowledge-bases/{id} 并对 id 编码', async () => {
    deleteMock.mockResolvedValueOnce({ data: { success: true }, status: 200, statusText: 'OK', headers: {}, config: {} })
    await deleteKnowledgeBase('kb/1')
    expect(deleteMock).toHaveBeenCalledWith('/knowledge-bases/kb%2F1')
  })
})
