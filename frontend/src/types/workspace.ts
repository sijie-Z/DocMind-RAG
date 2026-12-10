/** 会话工作区（批次五十八）：虚拟相对路径文件 + 两级用量。 */
export interface WorkspaceFileItem {
  id: string
  path: string
  size: number
  sha256: string
  mime_type: string
  status: 'active' | 'deleted'
  content_url?: string
  created_at?: string | null
  updated_at?: string | null
  expires_at?: string | null
}

export interface WorkspaceUsageBucket {
  bytes: number
  files: number
  max_bytes: number | null
  max_files: number | null
}

export interface WorkspaceUsageSnapshot {
  organization: WorkspaceUsageBucket
  session: WorkspaceUsageBucket | null
  max_file_bytes: number
}

export interface WorkspaceFileListResponse {
  items: WorkspaceFileItem[]
  total: number
  usage: WorkspaceUsageSnapshot
}
