import type { AxiosResponse } from 'axios'
import request from '@/utils/request'
import { getToken } from '@/utils/auth'
import type { ApiResponse } from '@/types/common'
import type { WorkspaceFileItem, WorkspaceFileListResponse, WorkspaceUsageSnapshot } from '@/types/workspace'

const SILENT = { headers: { 'X-Silent-Error': '1' } } as const

function base(sessionId: string): string {
  return `/workspaces/${encodeURIComponent(sessionId)}`
}

/** 会话工作区 API 客户端（批次五十八）。信封同 artifactsApi：消费方用 apiUnwrap。 */
export const workspacesApi = {
  list(
    sessionId: string,
    params?: { prefix?: string; limit?: number; offset?: number },
  ): Promise<AxiosResponse<ApiResponse<WorkspaceFileListResponse>>> {
    return request.get(`${base(sessionId)}/files`, { params, ...SILENT })
  },

  usage(sessionId: string): Promise<AxiosResponse<ApiResponse<WorkspaceUsageSnapshot>>> {
    return request.get(`${base(sessionId)}/usage`, SILENT)
  },

  write(
    sessionId: string,
    payload: { path: string; content: string; mime_type?: string },
  ): Promise<AxiosResponse<ApiResponse<WorkspaceFileItem>>> {
    return request.post(`${base(sessionId)}/files`, payload, SILENT)
  },

  upload(
    sessionId: string,
    file: File,
    path?: string,
  ): Promise<AxiosResponse<ApiResponse<WorkspaceFileItem>>> {
    const form = new FormData()
    form.append('file', file)
    if (path) form.append('path', path)
    return request.post(`${base(sessionId)}/files/upload`, form, SILENT)
  },

  rename(
    sessionId: string,
    path: string,
    newPath: string,
  ): Promise<AxiosResponse<ApiResponse<WorkspaceFileItem>>> {
    return request.patch(`${base(sessionId)}/files`, { path, new_path: newPath }, SILENT)
  },

  remove(sessionId: string, path: string): Promise<AxiosResponse<ApiResponse<unknown>>> {
    return request.delete(`${base(sessionId)}/files`, { params: { path }, ...SILENT })
  },

  /**
   * 认证代理下载/预览：返回原生 Response（401/404 由调用方按状态处理），
   * 不暴露 MinIO 对象名或签名 URL。
   */
  async fetchContent(sessionId: string, path: string): Promise<Response> {
    const token = getToken()
    const baseUrl = import.meta.env.VITE_API_BASE_URL || '/api/v1'
    const query = new URLSearchParams({ path })
    return fetch(`${baseUrl}/workspaces/${encodeURIComponent(sessionId)}/files/content?${query}`, {
      method: 'GET',
      headers: {
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
        'X-Silent-Error': '1',
      },
    })
  },
}
