import request from '@/utils/request'
import type { AxiosResponse } from 'axios'
import type { AnchorBBox } from '@/types/chat'

export type { AnchorBBox }

export interface DocumentPageImage {
  document_id: string
  page_number: number
  page_count: number
  width: number
  height: number
  content_type: 'image/png'
  image_base64: string
}

const SILENT_HEADERS = { headers: { 'X-Silent-Error': '1' } } as const

/**
 * Fetch a single rendered PDF page PNG (base64) for citation bbox preview.
 * Kept in a dedicated API module so existing chat tests mocking @/api/knowledge stay intact.
 */
export const getDocumentPageImage = async (
  documentId: string,
  page: number,
  options?: { silent?: boolean }
): Promise<AxiosResponse<{ success?: boolean; data: DocumentPageImage }>> => {
  return request.get(`/documents/${encodeURIComponent(documentId)}/page-image`, {
    params: { page },
    ...(options?.silent ? SILENT_HEADERS : {}),
  })
}
