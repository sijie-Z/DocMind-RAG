/**
 * 批次五十六：/approvals 的**成员可见性**守护。
 *
 * 统一审批收件箱不是管理员专属页面：普通成员必须能访问并只看自己的审批。
 * 若把路由改成 requiresAdmin（或把菜单项挪进 adminOnly 分组），本用例 RED。
 */
import { describe, it, expect } from 'vitest'
import { routes } from '@/router'
import { SIDEBAR_MENU_GROUPS } from '@/config/menu'
import zh from '@/locales/zh'

interface RouteLike {
  name?: unknown
  path?: string
  meta?: Record<string, unknown>
  children?: RouteLike[]
}

const flattened: RouteLike[] = (routes as unknown as RouteLike[]).flatMap(function walk(
  route: RouteLike,
): RouteLike[] {
  return [route, ...(route.children ? route.children.flatMap(walk) : [])]
})

describe('approvals route permissions', () => {
  it('exposes /approvals to every authenticated member (no admin gate)', () => {
    const route = flattened.find((item) => item.name === 'Approvals')
    expect(route, 'Approvals route missing').toBeTruthy()
    expect(route?.path).toBe('approvals')
    expect(route?.meta?.title).toBe('menu.approvals')
    expect(route?.meta?.requiresAdmin).toBeFalsy()
    expect(route?.meta?.requiresPlatformAdmin).toBeFalsy()
  })

  it('keeps the approvals menu item in a non-admin group', () => {
    const groups = SIDEBAR_MENU_GROUPS.filter((group) =>
      group.items.some((item) => item.routeName === 'Approvals'),
    )
    expect(groups).toHaveLength(1)
    expect(groups[0].adminOnly).toBeFalsy()
    expect(groups[0].items.find((item) => item.routeName === 'Approvals')?.i18nKey).toBe(
      'menu.approvals',
    )
    expect(zh.menu.approvals).toBeTruthy()
  })
})
