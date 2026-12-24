<template>
  <div class="app-shell h-screen flex">
    <a href="#main-content" class="skip-link">{{ t('layout.skipToContent') }}</a>
    <!-- 移动端遮罩层 -->
    <div
      v-if="mobileMenuOpen"
      class="sidebar-backdrop fixed inset-0 z-40 md:hidden"
      @click="closeMobileMenu"
    />
    <!-- 通知弹层点击外部关闭（低于顶栏层级，不遮挡顶栏按钮） -->
    <div
      v-if="notificationMenuOpen"
      class="notif-backdrop"
      @click="closeNotificationMenu"
    />

    <!-- 侧边栏 -->
    <div
      ref="drawerRef"
      id="app-sidebar"
      class="app-sidebar flex flex-col shrink-0 transition-all duration-300"
      :inert="sidebarInert"
      :aria-hidden="sidebarInert ? 'true' : undefined"
      @keydown="handleDrawerKeydown"
      :class="[
        effectiveCollapsed ? 'w-20' : 'w-64',
        'max-md:fixed max-md:inset-y-0 max-md:left-0 max-md:z-50',
        mobileMenuOpen ? 'max-md:translate-x-0' : 'max-md:-translate-x-full',
      ]"
    >
      <!-- 品牌头：DocMind 标识 + 名称；折叠按钮 44px 触控目标，折叠态让位于居中的展开按钮，移动端由关闭按钮承接 -->
      <div
        class="sidebar-header h-16 flex shrink-0 items-center gap-1 px-3 overflow-hidden whitespace-nowrap"
      >
        <div
          v-if="!effectiveCollapsed"
          class="sidebar-brand flex min-w-0 flex-1 items-center gap-2.5 cursor-pointer rounded-[10px] px-1.5 py-1.5"
          role="link"
          tabindex="0"
          @click="router.push({ name: 'Dashboard' })"
          @keydown.enter="router.push({ name: 'Dashboard' })"
        >
          <span class="sidebar-brand-mark">
            <DocMindMark :size="18" />
          </span>
          <span class="sidebar-brand-name">DocMind</span>
        </div>
        <button
          type="button"
          data-testid="sidebar-toggle"
          class="sidebar-toggle hidden h-11 w-11 shrink-0 items-center justify-center border-0 bg-transparent md:flex"
          :class="effectiveCollapsed ? 'mx-auto' : 'ml-auto'"
          :aria-label="effectiveCollapsed ? t('layout.expandSidebar') : t('layout.collapseSidebar')"
          :aria-expanded="!effectiveCollapsed"
          aria-controls="app-sidebar"
          :title="effectiveCollapsed ? t('layout.expandSidebar') : t('layout.collapseSidebar')"
          @click="appStore.toggleSidebar"
        >
          <n-icon size="16">
            <ChevronForwardOutline v-if="effectiveCollapsed" />
            <ChevronBackOutline v-else />
          </n-icon>
        </button>
        <button
          ref="drawerCloseRef"
          type="button"
          data-testid="mobile-drawer-close"
          class="sidebar-toggle ml-auto flex h-11 w-11 shrink-0 items-center justify-center border-0 bg-transparent md:hidden"
          :aria-label="t('layout.closeMenu')"
          @click.stop="closeMobileMenu"
        >
          <n-icon size="18"><CloseOutline /></n-icon>
        </button>
      </div>

      <!-- 导航菜单 -->
      <nav
        ref="navRef"
        class="sidebar-nav min-h-0 flex-1 overflow-y-auto"
        :aria-label="t('layout.mainNavigation')"
        @mouseover="handleNavHover"
        @mouseleave="hideCollapsedTip"
        @focusin="handleNavHover"
        @focusout="hideCollapsedTip"
        @scroll="hideCollapsedTip"
      >
        <n-menu
          :collapsed="effectiveCollapsed"
          :collapsed-width="80"
          :collapsed-icon-size="18"
          :icon-size="18"
          :options="menuOptions"
          :value="activeKey"
          :node-props="menuNodeProps"
          @update:value="handleMenuSelect"
        />
      </nav>

      <!-- 用户信息（点击弹出用户菜单：个人设置 / 系统帮助 / 关于 / 退出登录） -->
      <div class="sidebar-footer shrink-0 px-2.5 pb-3 pt-2">
        <n-dropdown
          trigger="click"
          placement="top-start"
          :options="userMenuOptions"
          @select="handleUserMenuSelect"
        >
          <button
            type="button"
            class="sidebar-user w-full flex items-center gap-2.5 cursor-pointer"
            :class="{ 'is-collapsed': effectiveCollapsed }"
            :title="userInfo?.username"
          >
            <n-avatar
              round
              :size="32"
              :src="userInfo?.avatar_url || userInfo?.avatar || '/avatar.png'"
              class="sidebar-avatar"
            >
              {{ userInfo?.username?.charAt(0).toUpperCase() }}
            </n-avatar>
            <span v-if="!effectiveCollapsed" class="min-w-0 flex-1 text-left">
              <span class="sidebar-user-name block truncate">{{ displayName }}</span>
              <span class="sidebar-user-role block truncate">{{ userSubtitle }}</span>
            </span>
            <n-icon v-if="!effectiveCollapsed" size="16" class="sidebar-user-chevron shrink-0">
              <EllipsisHorizontalOutline />
            </n-icon>
          </button>
        </n-dropdown>
      </div>
    </div>

    <!-- 主内容区 -->
    <div class="app-main flex-1 min-w-0 flex flex-col transition-colors duration-300">
      <!-- 顶部栏 -->
      <header class="app-topbar flex items-center justify-between gap-3 px-4 md:px-6 lg:px-8 sticky top-0 z-20">
        <div class="flex items-center gap-2 md:gap-3 min-w-0">
          <!-- 移动端汉堡菜单 -->
          <n-button
            ref="hamburgerRef"
            data-testid="mobile-menu-toggle"
            text
            size="small"
            class="topbar-icon-btn md:hidden !h-10 !w-10"
            :aria-label="mobileMenuOpen ? t('layout.closeMenu') : t('layout.openMenu')"
            :aria-expanded="mobileMenuOpen"
            @click="toggleMobileMenu"
          >
            <template #icon>
              <n-icon size="20"><MenuOutline /></n-icon>
            </template>
          </n-button>
          <h1 class="app-topbar-title min-w-0 flex-1 truncate">
            {{ currentRouteTitle }}
          </h1>
          <!-- B1：组织切换器（顶栏品牌区）。切换后当前页面按新组织重挂载。
               T7：移动端（<640px）入口移入顶栏用户菜单（右侧用户图标下拉）——
               紧凑顶栏形态会被右侧固定宽度搜索区遮挡并挤压标题；本组件保持
               桌面端形态，移动端由 userMenuOptions 里的组织分组承接。 -->
          <OrgSwitcher class="hidden sm:block" />
        </div>

        <div class="flex items-center gap-0.5 md:gap-1 shrink-0">
          <div class="hidden w-44 shrink-0 sm:block md:w-52 lg:w-64">
            <n-input
              ref="searchInputRef"
              v-model:value="searchValue"
              :placeholder="t('menu.search')"
              class="topbar-search w-full"
              size="small"
              round
              @keyup.enter="handleGlobalSearch"
            >
              <template #prefix>
                <n-icon class="topbar-search-icon"><SearchOutline /></n-icon>
              </template>
              <template #suffix>
                <span class="topbar-kbd">Ctrl K</span>
              </template>
            </n-input>
          </div>

          <n-button
            text
            size="small"
            class="topbar-icon-btn !h-10 !w-10"
            data-testid="topbar-theme"
            :aria-label="t('profile.theme')"
            @click="toggleTheme"
          >
            <n-icon size="18">
              <MoonOutline v-if="!isDark" />
              <SunnyOutline v-else />
            </n-icon>
          </n-button>

          <!-- 语言菜单：Apple 式单选列表（单一高亮行 + 选中勾） -->
          <n-popover
            v-model:show="languageMenuOpen"
            trigger="click"
            placement="bottom-end"
            :show-arrow="false"
            :content-style="{ padding: '0' }"
          >
            <template #trigger>
              <n-button
                text
                size="small"
                class="topbar-icon-btn !h-10 !w-10"
                data-testid="topbar-language"
                :aria-label="t('profile.language')"
              >
                <n-icon size="18"><GlobeOutline /></n-icon>
              </n-button>
            </template>
            <div class="lang-menu" role="menu">
              <button
                v-for="lang in languageOptions"
                :key="lang.value"
                type="button"
                role="menuitemradio"
                :aria-checked="currentLang === lang.value"
                class="lang-option"
                :class="{ 'is-active': currentLang === lang.value }"
                @click="switchLanguage(lang.value)"
              >
                <span class="lang-option-label">{{ lang.label }}</span>
                <n-tooltip
                  v-if="lang.beta"
                  trigger="hover"
                  :delay="200"
                  :content-style="{ maxWidth: '260px', width: 'max-content' }"
                >
                  <template #trigger>
                    <span class="lang-beta">Beta</span>
                  </template>
                  {{ t('profile.languageBeta') }}
                </n-tooltip>
                <n-icon v-if="currentLang === lang.value" size="16" class="lang-check">
                  <CheckmarkOutline />
                </n-icon>
              </button>
            </div>
          </n-popover>

          <!-- 消息通知：定高滚动列表 + 固定头尾；删除为行内弱化操作 -->
          <div class="notif-anchor">
            <n-badge
              :value="unreadCount"
              :max="99"
              :dot="!!notificationStore.lastError"
              :show="!!notificationStore.lastError || unreadCount > 0"
            >
              <n-button
                text
                class="topbar-icon-btn !h-10 !w-10"
                :aria-label="t('menu.notifications')"
                aria-haspopup="dialog"
                :aria-expanded="notificationMenuOpen"
                @click="toggleNotifications"
              >
                <n-icon size="18">
                  <NotificationsOutline />
                </n-icon>
              </n-button>
            </n-badge>
            <Transition name="notif-pop">
              <div
                v-if="notificationMenuOpen"
                class="notif-panel"
                data-testid="notification-panel"
                role="dialog"
                :aria-label="t('menu.notifications')"
              >
                <div class="notif-head">
                  <div class="notif-head-title-wrap">
                    <span class="notif-head-title">{{ t('menu.notifications') }}</span>
                    <span v-if="unreadCount > 0" class="notif-count">{{ unreadCount > 99 ? '99+' : unreadCount }}</span>
                  </div>
                  <button v-if="unreadCount > 0" type="button" class="notif-link" @click="handleMarkAllRead">
                    {{ t('notifications.markAllRead') }}
                  </button>
                </div>
                <!-- 错误态入口（T1 · §7.2③）：拉取失败不再假装"没有通知"，给重试 -->
                <div v-if="notificationStore.lastError" class="notif-error">
                  <span class="text-xs text-red-500">{{ t('notifications.loadFailed') }}</span>
                  <n-button text size="tiny" type="primary" :loading="notificationRetrying" @click="handleNotificationRetry">
                    {{ t('notifications.retry') }}
                  </n-button>
                </div>
                <div class="notif-list" role="list">
                  <div v-if="notificationStore.headerLoading && notifications.length === 0" class="notif-empty">
                    {{ t('common.loading') }}
                  </div>
                  <div v-else-if="notifications.length === 0 && !notificationStore.lastError" class="notif-empty">
                    {{ t('notifications.empty') }}
                  </div>
                  <div
                    v-for="notification in notifications"
                    :key="notification.id"
                    class="notif-row"
                    :class="{ 'is-unread': !notification.is_read }"
                    role="button"
                    tabindex="0"
                    @click="handleNotificationClick(notification)"
                    @keydown.enter.prevent="handleNotificationClick(notification)"
                    @keydown.space.prevent="handleNotificationClick(notification)"
                  >
                    <span class="notif-dot" :class="{ 'is-read': notification.is_read }" aria-hidden="true" />
                    <div class="notif-main">
                      <div class="notif-row-title">{{ notification.title }}</div>
                      <div class="notif-row-desc">{{ notification.content }}</div>
                      <div class="notif-row-time">{{ formatDate(notification.created_at) }}</div>
                    </div>
                    <button
                      type="button"
                      class="notif-delete"
                      @click.stop="handleDeleteNotification(notification.id)"
                    >
                      {{ t('common.delete') }}
                    </button>
                  </div>
                </div>
                <button type="button" class="notif-foot" @click="goAllNotifications">
                  {{ t('notifications.viewAll') }}
                  <n-icon size="13"><ChevronForwardOutline /></n-icon>
                </button>
              </div>
            </Transition>
          </div>

          <!-- 用户菜单 -->
          <n-dropdown
            trigger="click"
            :options="userMenuOptions"
            @select="handleUserMenuSelect"
          >
            <n-button text class="topbar-icon-btn !h-10 !w-10" :aria-label="t('layout.userMenu')">
              <n-icon size="18">
                <PersonCircleOutline />
              </n-icon>
            </n-button>
          </n-dropdown>
        </div>
      </header>

      <!-- 页面内容 -->
      <main id="main-content" tabindex="-1" class="app-content min-w-0 flex-1 overflow-auto transition-colors duration-300">
        <router-view v-slot="{ Component, route }">
          <!-- 不做 out-in 阻塞式离场动画：旧页 200ms 离场会拖慢每次点击；
               新页解析完成即直接挂载。E11-③：key 用 route.name（而非 fullPath）——
               同一路由仅 query 变化不再整页卸载重挂；跨路由仍按 name 切换重挂。
               B1：追加组织上下文版本号——切换组织后当前页面重挂载。 -->
          <div :key="`${String(route.name ?? route.path)}::org-${userStore.organizationVersion}`" class="page-wrapper">
            <Suspense>
              <component :is="Component" />
              <template #fallback>
                <!-- 无居中转圈：用中性骨架占位，避免「一直在转」的体感 -->
                <div class="page-fallback" aria-hidden="true" data-testid="page-loading-skeleton">
                  <div class="page-fallback-heading" />
                  <div class="page-fallback-sub" />
                  <div class="page-fallback-grid">
                    <div v-for="i in 4" :key="i" class="page-fallback-card" />
                  </div>
                </div>
              </template>
            </Suspense>
          </div>
        </router-view>
      </main>

      <!-- 折叠态图标悬浮提示（分组内菜单项在 Naive 折叠态无内建 tooltip，这里自绘） -->
      <Transition name="sidebar-tip">
        <div
          v-if="collapsedTip"
          class="sidebar-tip"
          role="tooltip"
          :style="{ top: `${collapsedTip.top}px`, left: `${collapsedTip.left}px` }"
        >
          {{ collapsedTip.text }}
        </div>
      </Transition>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, h, nextTick, onMounted, onUnmounted, watch, type Component } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { useMediaQuery } from '@vueuse/core'
import { useAppStore } from '@/stores/app'
import { useUserStore } from '@/stores/user'
import { markAsRead, markAllAsRead, deleteNotification, type Notification } from '@/api/notification'
import { notificationSocket, type RealtimeNotificationPayload } from '@/utils/notificationSocket'
import { useNotificationStore } from '@/stores/notification'
import { useApprovalsStore } from '@/stores/approvals'
import { formatDate } from '@/utils/format'
import { notificationTargetLocation } from '@/utils/notificationTarget'
import type { MenuOption, MenuGroupOption, DropdownOption, DropdownGroupOption, DropdownDividerOption } from 'naive-ui'
import {
  NMenu,
  NIcon,
  NInput,
  NButton,
  NBadge,
  NPopover,
  NDropdown,
  NAvatar,
  NTooltip
} from 'naive-ui'
import { useDedupedMessage } from '@/utils/message'
import { SIDEBAR_MENU_GROUPS, USER_MENU_ITEMS, type MenuItemDef } from '@/config/menu'
import { prefetchRoute, prefetchRoutesInBackground } from '@/utils/routePrefetch'
import OrgSwitcher from '@/components/layout/OrgSwitcher.vue'
import DocMindMark from '@/components/brand/DocMindMark.vue'
import { setLanguage } from '@/locales'
import { LANGUAGES, isLanguageCode, type LanguageCode } from '@/utils/languages'
import {
  ChatbubbleEllipsesOutline,
  TimeOutline,
  CalendarOutline,
  BookOutline,
  PeopleOutline,
  PersonOutline,
  LogOutOutline,
  SettingsOutline,
  PulseOutline,
  ServerOutline,
  SearchOutline,
  MoonOutline,
  SunnyOutline,
  NotificationsOutline,
  PersonCircleOutline,
  ChevronBackOutline,
  ChevronForwardOutline,
  TerminalOutline,
  GitNetworkOutline,
  BusinessOutline,
  HomeOutline,
  DocumentTextOutline,
  InformationCircleOutline,
  HelpCircleOutline,
  HardwareChipOutline,
  MenuOutline,
  GlobeOutline,
  CloseOutline,
  CheckmarkDoneOutline,
  CheckmarkOutline,
  EllipsisHorizontalOutline,
} from '@vicons/ionicons5'

const route = useRoute()
const router = useRouter()
const { t, locale } = useI18n()
const appStore = useAppStore()
const userStore = useUserStore()

const searchValue = ref('')
const mobileMenuOpen = ref(false)

// T7：移动端断点与样式口径一致（sm = 640px）。用户菜单的组织切换分组只在
// <640px 注入——桌面端仍由顶栏 OrgSwitcher 承担，避免重复入口。
const isMobileViewport = useMediaQuery('(max-width: 639.98px)')
// 抽屉（max-md）关闭时对辅助技术隐藏并移出焦点顺序；桌面侧栏不受影响。
const isDrawerViewport = useMediaQuery('(max-width: 767.98px)')
const sidebarInert = computed(() => isDrawerViewport.value && !mobileMenuOpen.value)
// 移动抽屉始终按展开态呈现：桌面折叠偏好不应让 <768px 抽屉只剩 80px 图标轨。
const effectiveCollapsed = computed(() => appStore.sidebarCollapsed && !isDrawerViewport.value)
const navRef = ref<HTMLElement | null>(null)
const drawerRef = ref<HTMLElement | null>(null)
const drawerCloseRef = ref<HTMLElement | null>(null)
const hamburgerRef = ref<{ $el?: HTMLElement } | null>(null)
let drawerWasOpen = false

watch(mobileMenuOpen, async (open) => {
  if (!isDrawerViewport.value) return
  if (open) {
    drawerWasOpen = true
    await nextTick()
    drawerCloseRef.value?.focus()
  } else if (drawerWasOpen) {
    drawerWasOpen = false
    await nextTick()
    hamburgerRef.value?.$el?.focus()
  }
})

function closeMobileMenu() {
  if (mobileMenuOpen.value) mobileMenuOpen.value = false
}

function toggleMobileMenu() {
  if (mobileMenuOpen.value) closeMobileMenu()
  else mobileMenuOpen.value = true
}

function drawerFocusables(): HTMLElement[] {
  const root = drawerRef.value
  if (!root) return []
  return Array.from(
    root.querySelectorAll<HTMLElement>('a[href],button:not([disabled]),[tabindex="0"],input,select,textarea'),
  ).filter((el) => el.offsetParent !== null)
}

function handleDrawerKeydown(event: KeyboardEvent) {
  if (!isDrawerViewport.value || !mobileMenuOpen.value) return
  if (event.key === 'Escape') {
    event.preventDefault()
    closeMobileMenu()
    return
  }
  if (event.key !== 'Tab') return
  const items = drawerFocusables()
  if (!items.length) return
  const first = items[0]
  const last = items[items.length - 1]
  if (event.shiftKey && document.activeElement === first) {
    event.preventDefault()
    last.focus()
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault()
    first.focus()
  }
}

function handleNavKeydown(event: KeyboardEvent) {
  const root = drawerRef.value
  if (!root) return
  const items = Array.from(root.querySelectorAll<HTMLElement>('[role="menuitem"]'))
  const index = items.indexOf(document.activeElement as HTMLElement)
  if (index === -1) return
  if (event.key === 'ArrowDown' || event.key === 'ArrowUp' || event.key === 'Home' || event.key === 'End') {
    event.preventDefault()
    const next =
      event.key === 'Home'
        ? 0
        : event.key === 'End'
          ? items.length - 1
          : event.key === 'ArrowDown'
            ? Math.min(index + 1, items.length - 1)
            : Math.max(index - 1, 0)
    items[next]?.focus()
    return
  }
  if (event.key === 'Enter' || event.key === ' ') {
    event.preventDefault()
    const key = (document.activeElement as HTMLElement | null)?.getAttribute('data-menu-key')
    if (key) void handleMenuSelect(key)
  }
}

function handleGlobalKeydown(event: KeyboardEvent) {
  if (event.key !== 'Escape') return
  if (mobileMenuOpen.value) closeMobileMenu()
  if (notificationMenuOpen.value) closeNotificationMenu()
}

// 导航提速：首屏稳定后逐个预取侧栏路由 chunk；悬停/聚焦菜单项时立即预取该项。
// 点击时模块已经就绪，Vite dev 不必再现场编译，生产也不必等网络下载。
let cancelRoutePrefetch: (() => void) | null = null
const handleNavPrefetch = (event: Event) => {
  const target = event.target as Element | null
  const key = target?.closest?.('[data-menu-key]')?.getAttribute('data-menu-key')
  if (key) prefetchRoute(router, key)
}

// 折叠态自定义 tooltip：分组内菜单项在 Naive 折叠模式下不触发内建 tooltip，
// 这里在悬停/聚焦时按侧栏右缘定位一个轻量浮层（仅折叠态生效）。
const collapsedTip = ref<{ text: string; top: number; left: number } | null>(null)
const menuLabelByKey = computed<Record<string, string>>(() => {
  const map: Record<string, string> = {}
  for (const group of SIDEBAR_MENU_GROUPS) {
    for (const item of group.items) map[item.routeName] = t(item.i18nKey)
  }
  return map
})
const hideCollapsedTip = () => {
  if (collapsedTip.value) collapsedTip.value = null
}
const handleNavHover = (event: Event) => {
  handleNavPrefetch(event)
  if (!effectiveCollapsed.value) {
    hideCollapsedTip()
    return
  }
  const target = event.target as Element | null
  const item = target?.closest?.('[data-menu-key]') as HTMLElement | null
  const key = item?.getAttribute('data-menu-key') || ''
  if (!item || !key || !menuLabelByKey.value[key]) {
    hideCollapsedTip()
    return
  }
  const sidebarRect = drawerRef.value?.getBoundingClientRect()
  const rect = item.getBoundingClientRect()
  collapsedTip.value = {
    text: menuLabelByKey.value[key],
    top: Math.round(rect.top + rect.height / 2),
    left: Math.round((sidebarRect?.right ?? rect.right) + 10),
  }
}
watch(effectiveCollapsed, () => hideCollapsedTip())
watch(() => route.fullPath, () => hideCollapsedTip())

onMounted(() => {
  window.addEventListener('keydown', handleGlobalKeydown)
  // 捕获阶段监听：Naive Menu 会在菜单项上停止冒泡，普通 @keydown 收不到。
  navRef.value?.addEventListener('keydown', handleNavKeydown, true)

  const routeNames: string[] = []
  for (const option of menuOptions.value) {
    if ((option as MenuGroupOption).type === 'group') {
      for (const child of (option as MenuGroupOption).children ?? []) {
        routeNames.push(String((child as MenuOption).key))
      }
    } else {
      routeNames.push(String((option as MenuOption).key))
    }
  }
  const currentName = String(route.name ?? '')
  cancelRoutePrefetch = prefetchRoutesInBackground(
    router,
    routeNames.filter((name) => name && name !== currentName),
  )
})
onUnmounted(() => {
  window.removeEventListener('keydown', handleGlobalKeydown)
  navRef.value?.removeEventListener('keydown', handleNavKeydown, true)
  cancelRoutePrefetch?.()
  cancelRoutePrefetch = null
})

// Language options：单一事实源 utils/languages.ts（beta 字段驱动徽标展示）
const languageMenuOpen = ref(false)
const languageOptions = LANGUAGES

const currentLang = computed(() => locale.value)

// 语言包按需加载（E5）：先就绪词条包再切 locale——切换瞬间不裸键；
// 动态 chunk 加载失败时保持当前语言（下次切换重试），不落半截状态。
const switchLanguage = async (lang: LanguageCode) => {
  try {
    await setLanguage(lang)
    userStore.updateSettings({ language: lang })
    languageMenuOpen.value = false
  } catch {
    // 词条包加载失败：保持当前语言；弹层保持打开便于重试，并如实提示。
    message.error(t('profile.languageSwitchFailed'))
  }
}

const userInfo = computed(() => userStore.userInfo)
const isDark = computed(() => appStore.isDark)

// 侧栏底部用户区：昵称 + 当前组织名（无组织时回退为角色标签）
const displayName = computed(() => userInfo.value?.nickname || userInfo.value?.username || '')
const userSubtitle = computed(() => {
  const org = userStore.myOrganizations.find((item) => item.id === userStore.currentOrgId)
  if (org?.name) return org.name
  return userStore.isAdmin ? t('profile.roleAdmin') : t('profile.roleUser')
})

const notificationStore = useNotificationStore()
const approvalsStore = useApprovalsStore()
const notifications = computed(() => notificationStore.headerItems)
const unreadCount = computed(() => notificationStore.unreadCount)

const notificationMenuOpen = ref(false)
const closeNotificationMenu = () => {
  notificationMenuOpen.value = false
}

const navigateByNotification = async (notification: Notification) => {
  // target_route=Knowledge + target_id → 文档深链（/knowledge/:documentId）。
  await router.push(notificationTargetLocation(notification))
}

const handleNotificationClick = async (notification: Notification) => {
  if (!notification.is_read) {
    try {
      await markAsRead(notification.id)
      notificationStore.consumeRead(notification.id)
    } catch {
      // Failed to mark notification as read
    }
  }

  closeNotificationMenu()
  await navigateByNotification(notification as Notification)
}

const handleMarkAllRead = async () => {
  try {
    await markAllAsRead()
    await notificationStore.refresh({ force: true })
  } catch {
    // Failed to mark all as read
  }
}

// T1 · §7.2③：加载失败后的重试入口（失败已不再置空，重试成功即以服务端真值恢复）
const notificationRetrying = ref(false)
const handleNotificationRetry = async () => {
  notificationRetrying.value = true
  try {
    await notificationStore.refresh({ force: true })
  } finally {
    notificationRetrying.value = false
  }
}

const handleNotificationShow = (show: boolean) => {
  notificationMenuOpen.value = show
  if (!show) return
  if (!notificationStore.loadedOnce) void notificationStore.bootstrapBadge()
  if (!notificationStore.headerLoaded) void notificationStore.loadHeaderItems()
}

const toggleNotifications = () => {
  if (notificationMenuOpen.value) {
    closeNotificationMenu()
    return
  }
  handleNotificationShow(true)
}

const goAllNotifications = () => {
  closeNotificationMenu()
  void router.push({ name: 'Notifications' })
}

const handleDeleteNotification = async (notificationId: number) => {
  try {
    await deleteNotification(notificationId)
    notificationStore.headerItems = notificationStore.headerItems.filter((n) => n.id !== notificationId)
    await notificationStore.refresh({ force: true })
  } catch {
    // Failed to delete notification
  }
}

const searchInputRef = ref<HTMLElement | null>(null)

const handleKeydown = (e: KeyboardEvent) => {
  if ((e.ctrlKey || e.metaKey) && e.key === 'k') {
    e.preventDefault()
    searchInputRef.value?.focus()
  }
}

const handleGlobalSearch = () => {
  if (!searchValue.value.trim()) return
  router.push({
    name: 'Search',
    query: { q: searchValue.value }
  })
  searchValue.value = ''
}

const handleRealtimeNotification = async (payload: RealtimeNotificationPayload) => {
  notificationStore.applyRealtime(payload)
}

// 批次五十六：审批角标（60s 轮询 + 窗口重新可见时刷新；store 内 15s 节流单飞）。
let approvalsBadgeTimer: ReturnType<typeof setInterval> | null = null
const refreshApprovalsBadge = (force = false): void => {
  if (!userStore.token) return
  void approvalsStore.refresh(userStore.currentOrgId, { force })
}
const onApprovalsVisibility = (): void => {
  if (document.visibilityState === 'visible') refreshApprovalsBadge()
}
watch(
  () => userStore.currentOrgId,
  (id) => {
    void approvalsStore.refresh(id, { force: true })
  },
)
// 路由切换时顺手刷新角标（store 内 15s 节流，避免导航风暴放大请求）。
watch(
  () => route.fullPath,
  () => refreshApprovalsBadge(),
)

onMounted(async () => {
  if (userStore.token) {
    // T7：组织列表由顶栏切换器与移动端用户菜单共享（store 内并发去重）。
    // 先同步发起，避免被下方 await 拆到两个请求窗口。
    void userStore.fetchMyOrganizations()
    await notificationStore.bootstrapBadge()
    notificationSocket.connect()
    // Load user settings from backend
    userStore.fetchSettings().then((applied) => {
      // 拉取失败或身份已变被丢弃：沿用登录 payload/本地值，不用陈旧快照覆盖。
      if (!applied) return
      // Apply theme from settings（服务端水合：只应用，不回写 /users/me）
      const theme = userStore.settings.theme
      if (theme && ['light', 'dark', 'auto'].includes(theme)) {
        appStore.setTheme(theme as 'light' | 'dark' | 'auto', { persist: false })
      }
      // Apply language from settings（守卫：非法语码不注入 locale；
      // E5：非默认语言包为动态 chunk，异步就绪后再切，失败保持当前语言）
      const lang = userStore.settings.language
      if (isLanguageCode(lang)) {
        void setLanguage(lang).catch(() => {
          // 词条包加载失败：保持当前语言
        })
      }
    })
  }

  notificationSocket.onNotification(handleRealtimeNotification)
  window.addEventListener('keydown', handleKeydown)

  refreshApprovalsBadge()
  approvalsBadgeTimer = setInterval(() => refreshApprovalsBadge(), 60_000)
  document.addEventListener('visibilitychange', onApprovalsVisibility)
})

onUnmounted(() => {
  notificationSocket.offNotification()
  notificationSocket.disconnect()
  window.removeEventListener('keydown', handleKeydown)
  if (approvalsBadgeTimer) {
    clearInterval(approvalsBadgeTimer)
    approvalsBadgeTimer = null
  }
  document.removeEventListener('visibilitychange', onApprovalsVisibility)
})

const currentRouteTitle = computed(() => {
  const metaTitle = route.meta?.title as string
  if (!metaTitle) return t('menu.systemTitle')
  return t(metaTitle)
})
// T9 定位三件套：生效高亮键 = meta.activeMenu ?? route.name。
// 隐藏页（图谱/编辑器/记忆/通知/帮助/关于）显式声明 activeMenu 归属其菜单面，
// 侧栏不再"进去就灭"（修 P1-18 永不高亮）。
const activeKey = computed(() => route.meta.activeMenu ?? (route.name as string))

/** 菜单图标名 → 组件映射（menu.ts 保持纯数据，映射留在布局层） */
const MENU_ICONS: Record<string, Component> = {
  home: HomeOutline,
  chat: ChatbubbleEllipsesOutline,
  'hardware-chip': HardwareChipOutline,
  history: TimeOutline,
  book: BookOutline,
  terminal: TerminalOutline,
  search: SearchOutline,
  chip: HardwareChipOutline,
  'git-network': GitNetworkOutline,
  calendar: CalendarOutline,
  people: PeopleOutline,
  business: BusinessOutline,
  'document-text': DocumentTextOutline,
  pulse: PulseOutline,
  server: ServerOutline,
  person: PersonOutline,
  settings: SettingsOutline,
  help: HelpCircleOutline,
  info: InformationCircleOutline,
  notifications: NotificationsOutline,
  logout: LogOutOutline,
  'checkmark-done': CheckmarkDoneOutline,
}

const renderIcon = (Icon: Component) => () => h(NIcon, null, { default: () => h(Icon) })

/** 审批菜单项在展开态显示 pending 角标（折叠态保留图标本身）。 */
const renderApprovalsLabel = (text: string, count: number) => () =>
  h('span', { class: 'flex min-w-0 items-center justify-between gap-2' }, [
    h('span', { class: 'truncate' }, text),
    h(NBadge, { value: Math.min(count, 99), max: 99, type: 'info' }),
  ])

const toMenuOption = (item: MenuItemDef): MenuOption => {
  const text = t(item.i18nKey)
  const pending = item.routeName === 'Approvals' ? approvalsStore.pendingCount : 0
  return {
    label: pending > 0 ? renderApprovalsLabel(text, pending) : text,
    key: item.routeName,
    icon: renderIcon(MENU_ICONS[item.icon]),
  }
}

/**
 * G2：侧栏分组标题的折叠/截断策略。
 * 折叠态只有 80px 宽，英文长词（Workspace/Knowledge/Intelligence）没有策略
 * 会被硬裁成 Works/Knowl/Intellig；折叠时不再渲染标题文本（整行由
 * menuNodeProps 收起并标记 aria-hidden）。展开态以 truncate 单行省略，
 * title 悬浮呈现完整词条，不挤压图标列。
 */
const renderGroupLabel = (label: string) => () => {
  if (effectiveCollapsed.value) return null
  return h('span', { class: 'block truncate', title: label }, label)
}

const menuNodeProps = (option: MenuOption): Record<string, string> => {
  if ((option as MenuGroupOption).type === 'group') {
    // 分组标题不是可操作项：不进入 Tab 顺序（折叠态额外 aria-hidden）。
    return effectiveCollapsed.value
      ? { class: 'sidebar-group-title--collapsed', 'aria-hidden': 'true' }
      : {}
  }
  // Naive Menu 默认不把菜单项放进 Tab 顺序：全部菜单项 tabindex=0 可 Tab 到达，
  // 当前项标 aria-current；方向键/Enter 由 handleNavKeydown 处理（a11y G1）。
  const key = String((option as MenuOption).key ?? '')
  if (key && key === String(activeKey.value)) {
    return { tabindex: '0', 'aria-current': 'page', 'data-menu-key': key }
  }
  return { tabindex: '0', 'data-menu-key': key }
}

const menuOptions = computed<MenuOption[]>(() => {
  return SIDEBAR_MENU_GROUPS
    .filter((group) => !group.adminOnly || userStore.isAdmin)
    .flatMap((group): MenuOption[] => {
      // W0-1：平台级管理页（监控/审计/MCP）只对 is_superuser 可见；
      // 组织管理页（用户/组织/组织设置）对 isAdmin（平台或 OrgAdmin）可见。
      const items = group.items
        .filter((item) => !item.platformOnly || userStore.isSuperuser)
        .map(toMenuOption)
      return group.groupI18nKey
        ? [{
            type: 'group',
            key: group.groupI18nKey,
            label: renderGroupLabel(t(group.groupI18nKey)),
            children: items,
          }]
        : items
    })
})

// T7：用户菜单可承载组织切换（移动端入口），故选项类型放宽到分组/分割线。
type UserMenuOption = DropdownOption | DropdownGroupOption | DropdownDividerOption

const ORG_SWITCH_PREFIX = 'org-switch:'

/**
 * T7 移动端组织切换入口：<640px 时把组织分组注入既有用户菜单（顶栏右侧
 * 用户图标下拉 + 侧栏用户菜单同源），不占左侧标题宽度。
 * - 与顶栏 OrgSwitcher 共享 userStore.myOrganizations（同一份服务端数据）；
 * - 无可切换目标（单组织且唯一选项即当前组织）时不注入，菜单保持原样；
 * - 超管无主组织（currentOrgId 为 null）时所有选项可选，保留真实切换动作。
 */
const orgMenuOptions = computed<UserMenuOption[]>(() => {
  if (!isMobileViewport.value) return []
  const organizations = userStore.myOrganizations
  if (!organizations.some((org) => org.id !== userStore.currentOrgId)) return []
  return [
    {
      type: 'group',
      key: 'mobile-org-group',
      label: t('org.switchOrganization'),
      children: organizations.map((org) => ({
        label: org.name,
        key: `${ORG_SWITCH_PREFIX}${org.id}`,
        disabled: org.id === userStore.currentOrgId,
        icon: renderIcon(BusinessOutline),
      })),
    },
    { type: 'divider', key: 'mobile-org-divider' },
  ]
})

const userMenuOptions = computed<UserMenuOption[]>(() => [
  ...orgMenuOptions.value,
  ...USER_MENU_ITEMS.map((item) => ({
    label: t(item.i18nKey),
    key: item.actionKey,
    icon: () => h(NIcon, null, { default: () => h(MENU_ICONS[item.icon]) }),
  })),
])

const message = useDedupedMessage()

const handleMenuSelect = async (key: string) => {
  mobileMenuOpen.value = false
  hideCollapsedTip()
  try {
    await router.push({ name: key })
  } catch {
    // 页面加载失败
    message.error(t('errors.pageLoadFailed'))
  }
}

// T7：用户菜单里的组织切换动作（key 形如 `org-switch:<id>`）
const switchOrganizationFromMenu = async (orgId: number) => {
  if (orgId === userStore.currentOrgId) return
  try {
    await userStore.switchOrganization(orgId)
    message.success(t('org.switchSuccess'))
  } catch {
    message.error(t('org.switchFailed'))
  }
}

const handleUserMenuSelect = (key: string) => {
  // T7：移动端组织切换项与既有路由/登出动作共用同一下拉
  if (key.startsWith(ORG_SWITCH_PREFIX)) {
    const orgId = Number(key.slice(ORG_SWITCH_PREFIX.length))
    if (Number.isFinite(orgId)) void switchOrganizationFromMenu(orgId)
    return
  }
// T9：用户下拉项 key 与路由键空间统一（actionKey === routeName），
// 处理逻辑从 menu.ts 单一事实源推导（不再硬编码 switch 分支）。
  const item = USER_MENU_ITEMS.find((i) => i.actionKey === key)
  if (!item) return
  if (item.routeName) {
    router.push({ name: item.routeName })
  } else if (item.actionKey === 'logout') {
    // 导航由本处统一 push；logout 只清态与吊销，避免两处异步跳转互相覆盖
    userStore.logout({ navigate: false })
    router.push({ name: 'Login' })
  }
}

const toggleTheme = () => {
  appStore.toggleTheme()
}
</script>

<style scoped>
/* ===== Apple-like 全局壳层：系统设置式浅灰侧栏 + 纸面主区 + 发丝线 ===== */
.app-shell {
  background: var(--c-bg);
  color: var(--c-text-1);
}

.app-sidebar {
  background: var(--c-sidebar-bg);
  border-right: 1px solid var(--c-sidebar-border);
}

.app-main {
  background: var(--c-bg);
}

.app-content {
  background: var(--c-bg);
}

.sidebar-backdrop {
  background: rgba(0, 0, 0, 0.28);
  backdrop-filter: blur(3px);
  -webkit-backdrop-filter: blur(3px);
}

@media (max-width: 767px) {
  .app-sidebar {
    background: var(--c-surface);
    box-shadow: 0 24px 60px rgba(0, 0, 0, 0.18);
  }
}

/* 品牌头 */
.sidebar-brand {
  transition: opacity var(--dur-1) ease;
}
.sidebar-brand:hover {
  opacity: 0.78;
}
.sidebar-brand-mark {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 30px;
  height: 30px;
  flex-shrink: 0;
  border-radius: 9px;
  background: var(--c-primary);
  color: #ffffff;
  box-shadow: 0 1px 2px rgba(0, 113, 227, 0.28), inset 0 1px 0 rgba(255, 255, 255, 0.18);
}
.sidebar-brand-name {
  font-size: 16px;
  font-weight: 600;
  letter-spacing: -0.02em;
  color: var(--c-text-1);
}
.sidebar-toggle {
  border-radius: 10px;
  color: var(--c-text-4);
  transition:
    background-color var(--dur-1) ease,
    color var(--dur-1) ease,
    transform var(--dur-1) ease;
}
.sidebar-toggle:hover {
  background: var(--c-sidebar-hover);
  color: var(--c-text-1);
}
.sidebar-toggle:active {
  transform: scale(0.94);
}

/* ===== 侧栏菜单：Linear / macOS System Settings 式白胶囊选中 + 统一 18px 线性图标 ===== */
.sidebar-nav {
  padding: 2px 0 10px;
}
#app-sidebar :deep(.n-menu) {
  --n-item-text-color: var(--c-text-2) !important;
  --n-item-text-color-hover: var(--c-text-1) !important;
  --n-item-text-color-active: var(--c-text-1) !important;
  --n-item-text-color-active-hover: var(--c-text-1) !important;
  --n-item-text-color-active-collapsed: var(--c-text-1) !important;
  --n-item-icon-color: var(--c-text-4) !important;
  --n-item-icon-color-hover: var(--c-text-1) !important;
  --n-item-icon-color-active: var(--c-primary) !important;
  --n-item-icon-color-active-hover: var(--c-primary) !important;
  --n-item-icon-color-collapsed: var(--c-text-3) !important;
  --n-item-color-hover: var(--c-sidebar-hover) !important;
  --n-item-color-active: var(--c-sidebar-active) !important;
  --n-item-color-active-hover: var(--c-sidebar-active) !important;
  --n-item-color-active-collapsed: var(--c-sidebar-active) !important;
  --n-arrow-color: var(--c-text-4) !important;
  --n-arrow-color-hover: var(--c-text-1) !important;
  --n-group-text-color: var(--c-text-4) !important;
  --n-border-radius: 10px !important;
  padding: 0 10px;
  background: transparent;
  font-size: 13.5px;
}
#app-sidebar :deep(.n-menu-item) {
  height: 34px;
  margin-top: 0;
  padding: 0;
}
#app-sidebar :deep(.n-menu-item-content) {
  height: 34px;
  line-height: 34px;
  padding-right: 10px;
}
#app-sidebar :deep(.n-menu:not(.n-menu--collapsed) .n-menu-item-content) {
  padding-left: 10px !important;
}
#app-sidebar :deep(.n-menu-item-content::before) {
  left: 0;
  right: 0;
  border-radius: 10px;
  transition:
    background-color var(--dur-1) ease,
    box-shadow var(--dur-2) var(--ease-out);
}
#app-sidebar :deep(.n-menu-item-content__icon) {
  width: 18px !important;
  height: 18px !important;
  margin-right: 10px !important;
  font-size: 18px !important;
}
#app-sidebar :deep(.n-menu-item-content-header) {
  font-size: 13.5px;
  letter-spacing: -0.005em;
  opacity: 1;
}
#app-sidebar :deep(.n-menu-item-content--selected::before) {
  box-shadow: var(--shadow-pill);
}
#app-sidebar :deep(.n-menu-item-content--selected .n-menu-item-content-header) {
  font-weight: 600;
}
#app-sidebar :deep(.n-menu-item-content--selected .n-menu-item-content__icon) {
  color: var(--c-primary);
}

/* 分组小标题：11px 中等字重、宽字距、弱化灰 */
#app-sidebar :deep(.n-menu-item-group) {
  margin-bottom: 2px;
}
#app-sidebar :deep(.n-menu-item-group-title) {
  height: 22px;
  line-height: 22px;
  margin-top: 12px;
  padding: 0 10px 0 12px !important;
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.055em;
  color: var(--c-text-4);
}
#app-sidebar :deep(.n-menu-item-group:first-child .n-menu-item-group-title) {
  margin-top: 4px;
}

/* 审批角标：紧凑圆角 */
#app-sidebar :deep(.n-badge-sup) {
  font-size: 10px;
  font-weight: 600;
  min-width: 18px;
  height: 18px;
  line-height: 18px;
  padding: 0 5px;
}

/* 折叠态：80px 图标轨，图标严格居中；分组标题收起；组间细分隔线 */
#app-sidebar :deep(.n-menu--collapsed) {
  padding: 0 10px;
}
#app-sidebar :deep(.n-menu--collapsed .n-menu-item-content) {
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 0 !important;
}
#app-sidebar :deep(.n-menu--collapsed .n-menu-item-content__icon) {
  margin-right: 0 !important;
}
#app-sidebar :deep(.n-menu--collapsed .n-menu-item-content-header) {
  display: none;
}
#app-sidebar :deep(.n-menu-item-group-title.sidebar-group-title--collapsed) {
  height: 0;
  margin-top: 0;
  padding: 0 !important;
  overflow: hidden;
}
#app-sidebar :deep(.n-menu--collapsed .n-menu-item-group + .n-menu-item-group) {
  margin-top: 6px;
  padding-top: 6px;
  border-top: 1px solid var(--c-hairline);
}

/* 底部用户区 */
.sidebar-footer {
  border-top: 1px solid var(--c-hairline);
}
.sidebar-user {
  border: 0;
  background: transparent;
  padding: 6px 8px;
  border-radius: 12px;
  color: inherit;
  transition: background-color var(--dur-1) ease;
}
.sidebar-user:hover {
  background: var(--c-sidebar-hover);
}
.sidebar-user:focus-visible {
  outline: 2px solid var(--c-primary);
  outline-offset: 1px;
}
.sidebar-user.is-collapsed {
  justify-content: center;
  padding: 6px;
}
#app-sidebar :deep(.sidebar-avatar) {
  background: var(--c-accent-bg) !important;
  color: var(--c-primary) !important;
  font-size: 13px;
  font-weight: 600;
  box-shadow: 0 0 0 1px var(--c-hairline);
}
.sidebar-user-name {
  font-size: 13px;
  font-weight: 600;
  line-height: 1.25;
  color: var(--c-text-1);
}
.sidebar-user-role {
  margin-top: 1px;
  font-size: 11.5px;
  line-height: 1.3;
  color: var(--c-text-4);
}
.sidebar-user-chevron {
  color: var(--c-text-5);
}

/* ===== 顶栏：半透明毛玻璃 + 发丝线 ===== */
.app-topbar {
  height: 60px;
  background: rgba(245, 245, 247, 0.8);
  backdrop-filter: saturate(180%) blur(20px);
  -webkit-backdrop-filter: saturate(180%) blur(20px);
  border-bottom: 1px solid var(--c-hairline);
}
.dark .app-topbar {
  background: rgba(0, 0, 0, 0.72);
}
@media (max-width: 767px) {
  .app-topbar {
    height: 56px;
  }
}
.app-topbar-title {
  font-size: 17px;
  font-weight: 600;
  letter-spacing: -0.015em;
  color: var(--c-text-1);
}

.topbar-icon-btn {
  color: var(--c-text-3) !important;
  border-radius: 10px !important;
  transition:
    background-color var(--dur-1) ease,
    color var(--dur-1) ease;
}
.topbar-icon-btn:hover {
  color: var(--c-text-1) !important;
  background: var(--c-hover) !important;
}
.topbar-icon-btn:active {
  background: rgba(0, 0, 0, 0.08) !important;
}
.dark .topbar-icon-btn:active {
  background: rgba(255, 255, 255, 0.1) !important;
}

/* 顶栏搜索：轻填充、无重边框、焦点白底 + 柔光环 */
.topbar-search.n-input {
  --n-height: 34px;
  --n-color: rgba(0, 0, 0, 0.045);
  --n-color-focus: var(--c-surface);
  --n-border-radius: 999px;
  --n-box-shadow-focus: 0 0 0 3px rgba(0, 113, 227, 0.14);
}
.topbar-search.n-input :deep(.n-input__input-el) {
  font-size: 13px;
}
.topbar-search :deep(.n-input__border),
.topbar-search :deep(.n-input__state-border) {
  border-color: transparent !important;
}
.dark .topbar-search.n-input {
  --n-color: rgba(255, 255, 255, 0.08);
  --n-color-focus: var(--c-surface-2);
}
.topbar-search-icon {
  color: var(--c-text-4);
  font-size: 15px;
}
.topbar-kbd {
  display: inline-flex;
  align-items: center;
  height: 18px;
  padding: 0 5px;
  border-radius: 5px;
  border: 1px solid var(--c-hairline);
  background: var(--c-surface);
  color: var(--c-text-4);
  font-size: 10px;
  font-weight: 500;
  letter-spacing: 0.02em;
  box-shadow: 0 1px 0 rgba(0, 0, 0, 0.03);
  pointer-events: none;
}
.dark .topbar-kbd {
  background: rgba(255, 255, 255, 0.06);
  border-color: rgba(255, 255, 255, 0.09);
}

/* ===== 语言下拉：Apple 式单选菜单 ===== */
.lang-menu {
  min-width: 196px;
  padding: 5px;
  display: flex;
  flex-direction: column;
  gap: 1px;
}
.lang-option {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  min-height: 34px;
  padding: 0 10px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--c-text-1);
  font-size: 13.5px;
  font-weight: 400;
  text-align: left;
  cursor: pointer;
  transition: background-color var(--dur-1) ease;
}
.lang-option:hover {
  background: var(--c-hover);
}
.lang-option.is-active {
  background: var(--c-primary-soft);
  font-weight: 600;
}
.lang-option:focus-visible {
  outline: 2px solid var(--c-primary);
  outline-offset: -2px;
}
.lang-option-label {
  flex: 1 1 auto;
  min-width: 0;
}
.lang-beta {
  flex-shrink: 0;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--c-warning-bg);
  color: var(--c-warning);
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.01em;
}
.lang-check {
  flex-shrink: 0;
  color: var(--c-primary);
}

/* ===== 通知弹层：定高滚动 + 固定头尾 + 紧凑行 ===== */
.notif-anchor {
  position: relative;
  display: inline-flex;
  align-items: center;
}
.notif-backdrop {
  position: fixed;
  inset: 0;
  z-index: 10;
  background: transparent;
}
.notif-panel {
  position: absolute;
  top: calc(100% + 12px);
  right: -6px;
  z-index: 40;
  width: 360px;
  max-width: calc(100vw - 24px);
  display: flex;
  flex-direction: column;
  overflow: hidden;
  border-radius: 14px;
  border: 1px solid var(--c-hairline);
  background: var(--c-surface);
  box-shadow: 0 18px 50px rgba(0, 0, 0, 0.16), 0 2px 8px rgba(0, 0, 0, 0.06);
}
.dark .notif-panel {
  border-color: rgba(255, 255, 255, 0.09);
  box-shadow: 0 18px 50px rgba(0, 0, 0, 0.6), 0 2px 8px rgba(0, 0, 0, 0.4);
}
.notif-pop-enter-active,
.notif-pop-leave-active {
  transition:
    opacity var(--dur-2) var(--ease-out),
    transform var(--dur-2) var(--ease-out);
}
.notif-pop-enter-from,
.notif-pop-leave-to {
  opacity: 0;
  transform: translateY(-4px) scale(0.985);
}
.notif-head {
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 11px 14px;
  border-bottom: 1px solid var(--c-hairline);
  background: var(--c-surface);
}
.notif-head-title-wrap {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}
.notif-head-title {
  font-size: 13.5px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--c-text-1);
}
.notif-count {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 18px;
  height: 18px;
  padding: 0 5px;
  border-radius: 999px;
  background: var(--c-primary-soft);
  color: var(--c-primary);
  font-size: 11px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}
.notif-link {
  border: 0;
  background: transparent;
  padding: 4px 7px;
  margin: -4px -7px -4px 0;
  border-radius: 6px;
  color: var(--c-primary);
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  transition: background-color var(--dur-1) ease;
}
.notif-link:hover {
  background: var(--c-primary-softer);
}
.notif-error {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin: 8px 10px 0;
  padding: 6px 10px;
  border-radius: 8px;
  background: var(--c-danger-bg);
}
.notif-list {
  max-height: min(70vh, 420px);
  overflow-y: auto;
  overscroll-behavior: contain;
  padding: 4px 6px;
}
.notif-row {
  display: flex;
  align-items: flex-start;
  gap: 9px;
  padding: 9px 8px;
  border-radius: 9px;
  cursor: pointer;
  transition: background-color var(--dur-1) ease;
}
.notif-row + .notif-row {
  box-shadow: inset 0 1px 0 var(--c-hairline);
}
.notif-row:hover {
  background: var(--c-hover);
}
.notif-row:focus-visible {
  outline: 2px solid var(--c-primary);
  outline-offset: -2px;
}
.notif-dot {
  flex-shrink: 0;
  width: 7px;
  height: 7px;
  margin-top: 5px;
  border-radius: 999px;
  background: var(--c-primary);
}
.notif-dot.is-read {
  background: transparent;
}
.notif-main {
  flex: 1 1 auto;
  min-width: 0;
}
.notif-row-title {
  font-size: 13px;
  font-weight: 600;
  line-height: 1.35;
  color: var(--c-text-1);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.notif-row-desc {
  margin-top: 2px;
  font-size: 12px;
  line-height: 1.45;
  color: var(--c-text-3);
  display: -webkit-box;
  -webkit-line-clamp: 2;
  line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.notif-row-time {
  margin-top: 4px;
  font-size: 11px;
  color: var(--c-text-4);
  font-variant-numeric: tabular-nums;
}
.notif-delete {
  flex-shrink: 0;
  align-self: center;
  border: 0;
  background: transparent;
  padding: 4px 7px;
  border-radius: 6px;
  font-size: 11.5px;
  font-weight: 500;
  color: var(--c-text-4);
  cursor: pointer;
  opacity: 0;
  transition:
    opacity var(--dur-1) ease,
    background-color var(--dur-1) ease,
    color var(--dur-1) ease;
}
.notif-row:hover .notif-delete,
.notif-row:focus-within .notif-delete,
.notif-delete:focus-visible {
  opacity: 1;
}
.notif-delete:hover {
  background: var(--c-danger-bg);
  color: var(--c-danger);
}
@media (hover: none) {
  .notif-delete {
    opacity: 1;
  }
}
.notif-empty {
  padding: 28px 16px;
  text-align: center;
  font-size: 13px;
  color: var(--c-text-4);
}
.notif-foot {
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  width: 100%;
  padding: 10px 14px;
  border: 0;
  border-top: 1px solid var(--c-hairline);
  background: var(--c-surface-2);
  color: var(--c-primary);
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  transition: background-color var(--dur-1) ease;
}
.notif-foot:hover {
  background: var(--c-primary-softer);
}

/* 移动端：弹层改为顶栏下方的通栏浮层，避免从铃铛向左侧溢出视口 */
@media (max-width: 767px) {
  .notif-anchor {
    position: static;
  }
  .notif-panel {
    position: absolute;
    top: calc(100% + 6px);
    left: 12px;
    right: 12px;
    width: auto;
    max-width: none;
  }
  .notif-list {
    max-height: min(60vh, 420px);
  }
}

/* 折叠态图标悬浮提示 */
.sidebar-tip {
  position: fixed;
  z-index: 60;
  transform: translateY(-50%);
  padding: 5px 10px;
  border-radius: 8px;
  background: rgba(29, 29, 31, 0.94);
  color: #ffffff;
  font-size: 12px;
  font-weight: 500;
  line-height: 1.3;
  white-space: nowrap;
  pointer-events: none;
  box-shadow: 0 6px 18px rgba(0, 0, 0, 0.18);
}
.dark .sidebar-tip {
  background: rgba(245, 245, 247, 0.95);
  color: #1d1d1f;
}
.sidebar-tip-enter-active,
.sidebar-tip-leave-active {
  transition:
    opacity var(--dur-1) ease,
    transform var(--dur-1) ease;
}
.sidebar-tip-enter-from,
.sidebar-tip-leave-to {
  opacity: 0;
  transform: translateY(-50%) translateX(-3px);
}

/* 页面过渡容器 */
.page-wrapper {
  height: 100%;
  min-height: 0;
}

/* Suspense 占位骨架：中性纸面 + 细边框，不做循环动画 */
.page-fallback {
  padding: 24px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.page-fallback-heading {
  width: 180px;
  height: 22px;
  border-radius: 7px;
  background: var(--c-surface-subtle);
}
.page-fallback-sub {
  width: 280px;
  height: 12px;
  border-radius: 6px;
  background: var(--c-surface-subtle);
}
.page-fallback-grid {
  margin-top: 14px;
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 12px;
}
.page-fallback-card {
  height: 96px;
  border-radius: 14px;
  border: 1px solid var(--c-border);
  background: var(--c-surface);
}
</style>
