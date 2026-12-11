export interface User {
  id: number
  username: string
  email: string
  fullName?: string
  full_name?: string // Backend field
  nickname?: string // Frontend display name
  phone?: string
  isActive: boolean
  isAdmin: boolean
  role?: string // 'admin' | 'user'
  organization_id?: number
  createdAt: string
  updatedAt: string
  organizations: Organization[]
}

export interface UserInfo {
  id: number
  username: string
  email: string
  fullName?: string
  full_name?: string // Backend field
  nickname?: string
  phone?: string
  isAdmin: boolean
  role?: string
  is_superuser?: boolean // Backend field：true 即平台管理员（users.role 只是展示标签）
  is_org_admin?: boolean // Backend field：当前组织的 OrgAdmin 角色（per-org）
  permissions?: string[] // Backend field：RBAC 权限名集（缺失 = 旧后端，前端保持可见）
  organization_id?: number
  createdAt: string
  organizations: Organization[]
  avatar?: string
  avatar_url?: string // Backend field
  bio?: string
  preferences?: string | Record<string, unknown> // JSON string or object
}

export interface LoginForm {
  username: string
  password: string
  /** 批次六十八：已启用两步验证时必填（TOTP 或恢复码二选一）。 */
  totp_code?: string
  recovery_code?: string
}

export interface RegisterForm {
  username: string
  email: string
  password: string
  fullName?: string
}

export interface Organization {
  id: number
  name: string
  description?: string
  isDefault: boolean
  createdAt: string
  createdBy: number
}
