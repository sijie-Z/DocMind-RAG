import { createRouter, createWebHistory } from 'vue-router'
import type { RouteRecordRaw } from 'vue-router'
import type { AxiosError } from 'axios'
import { useUserStore } from '@/stores/user'
import { getToken, isTokenExpired, removeToken } from '@/utils/auth'
import { silentRefreshAccessToken } from '@/utils/request'
import { startRouteProgress, finishRouteProgress } from '@/utils/routeProgress'
import { applyRoutePageTitle } from './pageTitle'
import {
  isBlockedPublicKbEntryTarget,
  isPublicKbEntryDocument,
  PUBLIC_KB_ENTRY_META_NAME,
} from './publicKbEntry'

/** 路由 meta 扩展（T9 定位三件套）：生效侧栏高亮键 */
declare module 'vue-router' {
  interface RouteMeta {
    /**
     * 生效高亮键（naive-ui 菜单 key = menu.ts 的 routeName 空间）：
     * 隐藏页显式声明其菜单面归属（如 KnowledgeGraph → 'Knowledge'）；
     * 缺省回退 route.name（菜单页自身即键）。契约由 namingConsistency 定位层守护。
     */
    activeMenu?: string
  }
}

/** 路由 meta 扩展（T9 定位三件套）：生效侧栏高亮键 */
declare module 'vue-router' {
  interface RouteMeta {
    /**
     * 生效高亮键（naive-ui 菜单 key = menu.ts 的 routeName 空间）：
     * 隐藏页显式声明其菜单面归属（如 KnowledgeGraph → 'Knowledge'）；
     * 缺省回退 route.name（菜单页自身即键）。契约由 namingConsistency 定位层守护。
     */
    activeMenu?: string
  }
}

let sessionValidated = false
let lastValidatedAt = 0
// 批次十八：若本 SPA 文档是从可被任意来源 iframe 的公开知识库入口加载的，
// 客户端路由不得再进入管理/登录界面（CSP 不会随 router.push 重新协商）。
// 入口证据：nginx 注入 meta 标记优先；无标记时退回 nginx 口径的路径规范化
// （避免 `//public/kb/x`、`/%70ublic/kb/x` 等写法绕过）。
const startedOnPublicKbEntry =
  typeof window !== 'undefined' &&
  isPublicKbEntryDocument(
    typeof document !== 'undefined' &&
      document.querySelector(
        `meta[name="${PUBLIC_KB_ENTRY_META_NAME}"][content="1"]`,
      ) !== null,
    window.location.pathname,
  )
// admin 路由重新校验角色的时间间隔（毫秒）：超过则重新调用 getUserInfo 刷新角色
const ADMIN_REVALIDATE_INTERVAL = 5 * 60 * 1000

export const routes: RouteRecordRaw[] = [
  {
    path: '/firsthome', // 添加 firsthome 路由
    name: 'FirstHome',
    component: () => import('@/views/firsthome/index.vue'),
    meta: {
      title: 'router.welcome',
      requiresAuth: false
    }
  },
  {
    path: '/login',
    name: 'Login',
    component: () => import('@/views/login/index.vue'),
    meta: {
      title: 'router.login',
      requiresAuth: false
    }
  },
  {
    path: '/register',
    name: 'Register',
    component: () => import('@/views/login/index.vue'),
    meta: {
      title: 'router.register',
      requiresAuth: false
    }
  },
  // 批次六十八：自助密码重置（匿名可达；重置链接只消费一次性 token）。
  {
    path: '/forgot-password',
    name: 'ForgotPassword',
    component: () => import('@/views/login/ForgotPassword.vue'),
    meta: {
      title: 'router.forgotPassword',
      requiresAuth: false
    }
  },
  {
    path: '/reset-password',
    name: 'ResetPassword',
    component: () => import('@/views/login/ResetPassword.vue'),
    meta: {
      title: 'router.resetPassword',
      requiresAuth: false
    }
  },
  // 组织邀请接受页：需登录（守卫带 redirect 回本页）。
  {
    path: '/accept-invitation',
    name: 'AcceptInvitation',
    component: () => import('@/views/login/AcceptInvitation.vue'),
    meta: {
      title: 'router.acceptInvitation',
      requiresAuth: true
    }
  },
  // 批次七十八：组织强制 MFA 的强制绑定页（受限会话专用；独立于 Layout）。
  {
    path: '/mfa-setup',
    name: 'MfaSetup',
    component: () => import('@/views/mfa-setup/index.vue'),
    meta: {
      title: 'router.mfaSetup',
      requiresAuth: true
    }
  },
  // 企业 SSO 回调：匿名可达（此时尚未登录），由页面用一次性 code 换 token。
  {
    path: '/auth/sso/callback',
    name: 'SsoCallback',
    component: () => import('@/views/login/SsoCallback.vue'),
    meta: {
      title: 'router.ssoCallback',
      requiresAuth: false
    }
  },
  // 法务占位页：登录页 /privacy、/terms 链接的真实落点（匿名可访问）。
  // 正式法务文本上线后，只需替换 views/legal/index.vue 的内容，路由保持稳定。
  {
    path: '/privacy',
    name: 'Privacy',
    component: () => import('@/views/legal/index.vue'),
    meta: {
      title: 'legal.privacy.title',
      requiresAuth: false
    }
  },
  {
    path: '/terms',
    name: 'Terms',
    component: () => import('@/views/legal/index.vue'),
    meta: {
      title: 'legal.terms.title',
      requiresAuth: false
    }
  },
  {
    path: '/',
    // 首屏瘦身（E5）：Layout 改路由级懒加载——未登录首屏（/firsthome、/login）
    // 不再为后台框架付费；登录后首次进入时拉取。守卫与进度条不受影响：
    // 组件在导航确认（afterEach 触发）前解析，进度条覆盖其加载窗口。
    component: () => import('@/layouts/index.vue'),
    redirect: '/firsthome',
    meta: {
      requiresAuth: true
    },
    children: [
      {
        path: 'dashboard',
        name: 'Dashboard',
        component: () => import('@/views/dashboard/index.vue'),
        meta: {
          // T5 命名归一：本页四处（菜单/顶栏 meta.title/h1）统一引用 menu.home，
          // 与侧边栏一致（值以菜单语义为准）；menu.dashboard 死键已随 T9 删除。
          title: 'menu.home',
          icon: 'home'
        }
      },
      {
        path: 'chat',
        name: 'Chat',
        component: () => import('@/views/chat/index.vue'),
        meta: {
          title: 'menu.chat',
          icon: 'chat'
        }
      },
      {
        path: 'conversations',
        name: 'Conversations',
        component: () => import('@/views/conversations/index.vue'),
        meta: {
          title: 'menu.conversations',
          // B2（D3）：入口并入对话页（菜单项移除）；保留路由供旧链接/深链。
          activeMenu: 'Chat',
          icon: 'history'
        }
      },
      {
        path: 'knowledge',
        name: 'Knowledge',
        component: () => import('@/views/knowledge/index.vue'),
        meta: {
          title: 'menu.knowledge',
          icon: 'book'
        }
      },
      {
        path: 'knowledge/graph',
        name: 'KnowledgeGraph',
        component: () => import('@/views/knowledge/graph.vue'),
        meta: {
          title: 'router.knowledgeGraph',
          // T9：图谱 = 知识库子页，侧栏高亮「知识库」（修 P1-18 永不高亮）
          activeMenu: 'Knowledge',
          icon: 'git-network'
        }
      },
      {
        path: 'knowledge/eval-runs',
        name: 'KnowledgeEvalRuns',
        component: () => import('@/views/knowledge/evalRunHistory.vue'),
        meta: {
          title: 'router.knowledgeEvalRuns',
          activeMenu: 'Knowledge',
          icon: 'bar-chart'
        }
      },
      {
        path: 'knowledge/sources',
        name: 'KnowledgeSources',
        component: () => import('@/views/knowledge/connector.vue'),
        meta: {
          title: 'router.knowledgeSources',
          activeMenu: 'Knowledge',
          icon: 'database'
        }
      },
      {
        path: 'knowledge/bases',
        name: 'KnowledgeBases',
        component: () => import('@/views/knowledge/bases.vue'),
        meta: {
          title: 'router.knowledgeBases',
          activeMenu: 'Knowledge',
          icon: 'database'
        }
      },
      {
        path: 'knowledge/:documentId',
        name: 'KnowledgeDocument',
        component: () => import('@/views/knowledge/detail.vue'),
        meta: {
          title: 'router.knowledgeDocument',
          activeMenu: 'Knowledge',
          icon: 'book'
        }
      },
      {
        path: 'prompts',
        name: 'Prompts',
        component: () => import('@/views/prompts/index.vue'),
        meta: {
          title: 'menu.prompts',
          icon: 'terminal'
        }
      },
      {
        // 批次六十三：Prompt Playground（实验列表 / 对比 / 评分 / 提升）。
        // 同一视图承载列表与详情，实验 id 为可选参数。
        path: 'prompt-playground/:id?',
        name: 'PromptPlayground',
        component: () => import('@/views/promptPlayground/index.vue'),
        meta: {
          title: 'menu.promptPlayground',
          icon: 'chip',
          activeMenu: 'PromptPlayground'
        }
      },
      {
        path: 'search',
        name: 'Search',
        component: () => import('@/views/search.vue'),
        meta: {
          title: 'menu.search',
          icon: 'search'
        }
      },
      {
        path: 'reviews',
        name: 'Reviews',
        component: () => import('@/views/reviews/index.vue'),
        meta: {
          title: 'menu.reviews',
          icon: 'document-text'
        }
      },
      {
        // 批次五：组织级核验模板/playbook 库（版本历史 + 只读 diff）。
        // 从核验列表页进入，菜单面无独立项 → activeMenu 归属 Reviews。
        path: 'reviews/templates',
        name: 'ReviewTemplates',
        component: () => import('@/views/reviews/templateLibrary.vue'),
        meta: {
          title: 'router.reviewTemplates',
          activeMenu: 'Reviews',
          icon: 'document-text'
        }
      },
      {
        path: 'reviews/templates/:id',
        name: 'ReviewTemplateDetail',
        component: () => import('@/views/reviews/templateVersionDetail.vue'),
        meta: {
          title: 'router.reviewTemplates',
          activeMenu: 'Reviews',
          icon: 'document-text'
        }
      },
      {
        // 批次七十三：通用评测平台（数据集 / 标注队列 / 在线采样 / A-B 实验）。
        // 菜单面无独立项 → 生效高亮归属「合同核验」。
        path: 'evaluation',
        name: 'EvaluationPlatform',
        component: () => import('@/views/eval/evaluationPlatform.vue'),
        meta: {
          title: 'router.evaluationPlatform',
          activeMenu: 'Reviews',
          icon: 'bar-chart'
        }
      },
      {
        // Rubric 评测：评分表库（列表 → 详情/版本 → 运行）。菜单面无独立项，
        // 生效高亮归属「合同核验」下的评测场景由 rubrics 页内入口承载。
        path: 'eval/rubrics',
        name: 'EvalRubrics',
        component: () => import('@/views/eval/rubricLibrary.vue'),
        meta: {
          title: 'router.evalRubrics',
          activeMenu: 'Reviews',
          icon: 'bar-chart'
        }
      },
      {
        path: 'eval/rubrics/:id',
        name: 'EvalRubricDetail',
        component: () => import('@/views/eval/rubricDetail.vue'),
        meta: {
          title: 'router.evalRubrics',
          activeMenu: 'Reviews',
          icon: 'bar-chart'
        }
      },
      {
        path: 'eval/runs/:id',
        name: 'EvalRubricRunDetail',
        component: () => import('@/views/eval/rubricRunDetail.vue'),
        meta: {
          title: 'router.evalRubricRun',
          activeMenu: 'Reviews',
          icon: 'bar-chart'
        }
      },
      {
        // 答案质量评测：固定三维连续分评委的运行历史（列表 → 详情）。
        // 与 rubric 评测/检索评测刻意分离，菜单面无独立项 → 高亮归属合同核验。
        path: 'eval/answer-quality/runs',
        name: 'AnswerQualityRuns',
        component: () => import('@/views/eval/answerQualityRuns.vue'),
        meta: {
          title: 'router.answerQualityRuns',
          activeMenu: 'Reviews',
          icon: 'bar-chart'
        }
      },
      {
        path: 'eval/answer-quality/runs/:id',
        name: 'AnswerQualityRunDetail',
        component: () => import('@/views/eval/answerQualityRunDetail.vue'),
        meta: {
          title: 'router.answerQualityRun',
          activeMenu: 'Reviews',
          icon: 'bar-chart'
        }
      },
      {
        path: 'reviews/:id',
        name: 'ReviewDetail',
        component: () => import('@/views/reviews/detail.vue'),
        meta: {
          title: 'menu.reviews',
          // 详情页侧栏高亮「合同核验」一级项
          activeMenu: 'Reviews',
          icon: 'document-text'
        }
      },
      {
        path: 'organizations',
        name: 'Organizations',
        component: () => import('@/views/organizations/index.vue'),
        meta: {
          title: 'menu.organizations',
          icon: 'organization',
          requiresAdmin: true
        }
      },
      {
        // B4（D5）：管理端「组织设置」——生效值 / 来源 / 是否需重启 + 审计。
        path: 'organization-settings',
        name: 'OrganizationSettings',
        component: () => import('@/views/organizations/settings.vue'),
        meta: {
          title: 'menu.organizationSettings',
          icon: 'organization',
          requiresAdmin: true
        }
      },
      {
        // 批次十：评审门控的组织技能库（列表/版本/结构化 diff/审核/启用回滚归档）。
        // 从组织设置与「保存为技能」入口进入；菜单面无独立项 → 高亮归属组织设置。
        path: 'organization-skills',
        name: 'OrganizationSkills',
        component: () => import('@/views/organizations/skills.vue'),
        meta: {
          title: 'router.orgSkills',
          activeMenu: 'OrganizationSettings',
          icon: 'organization'
        }
      },
      {
        path: 'users',
        name: 'Users',
        component: () => import('@/views/users/index.vue'),
        meta: {
          title: 'menu.users',
          icon: 'users',
          requiresAdmin: true
        }
      },
      {
        path: 'audit-logs',
        name: 'AuditLogs',
        component: () => import('@/views/admin/audit/index.vue'),
        meta: {
          title: 'menu.auditLogs',
          icon: 'document-text',
          requiresAdmin: true,
          requiresPlatformAdmin: true
        }
      },
      {
        path: 'profile',
        name: 'Profile',
        component: () => import('@/views/profile/index.vue'),
        meta: {
          title: 'menu.personalSettings',
          icon: 'user'
        }
      },
      {
        path: 'workflow',
        name: 'Workflow',
        component: () => import('@/views/workflow/index.vue'),
        meta: {
          title: 'menu.workflow',
          icon: 'git-network'
        }
      },
      {
        path: 'workflow/editor',
        name: 'WorkflowEditor',
        component: () => import('@/views/workflow/editor.vue'),
        meta: {
          title: 'router.workflowEditor',
          // T9：编辑器 = Agent 工作流子页，侧栏高亮「Agent 工作流」
          activeMenu: 'Workflow',
          icon: 'git-network'
        }
      },
      {
        path: 'workflow/memory',
        name: 'AgentMemory',
        component: () => import('@/views/workflow/memory.vue'),
        meta: {
          title: 'router.agentMemory',
          // T9：记忆 = Agent 工作流子页（入口在工作流页），侧栏高亮「Agent 工作流」
          activeMenu: 'Workflow',
          icon: 'database'
        }
      },
      {
        path: 'agent',
        name: 'Agent',
        component: () => import('@/views/agent/index.vue'),
        meta: {
          title: 'menu.agent',
          // B2（D3）：入口并入对话页的模式开关（菜单项移除）；保留路由供
          // 任务通知/回放等深链（layouts/notifications 的无 target_route 兜底）。
          activeMenu: 'Chat',
          icon: 'hardware-chip'
        }
      },
      {
        // 批次五十：组织级 Agent Run Trace 与成本控制台（组织管理员可见）。
        path: 'agent/runs',
        name: 'AgentRuns',
        component: () => import('@/views/agent/runs/index.vue'),
        meta: {
          title: 'menu.agentRuns',
          icon: 'pulse',
          requiresAdmin: true
        }
      },
      {
        // 批次五十六：统一审批收件箱（所有组织成员可见；普通成员只看本人）。
        path: 'approvals',
        name: 'Approvals',
        component: () => import('@/views/approvals/index.vue'),
        meta: {
          title: 'menu.approvals',
          icon: 'checkmark-done'
        }
      },
      {
        path: 'scheduled-tasks',
        name: 'ScheduledTasks',
        component: () => import('@/views/scheduled-tasks/index.vue'),
        meta: {
          title: 'menu.scheduledTasks',
          icon: 'calendar'
        }
      },
      {
        path: 'system-help',
        name: 'SystemHelp',
        component: () => import('@/views/systemHelp/index.vue'),
        meta: {
          title: 'menu.systemHelp',
          // T9：菜单面 = 头像下拉项（无侧栏项），高亮键即用户下拉 key 空间
          activeMenu: 'SystemHelp',
          icon: 'help'
        }
      },
      {
        path: 'system-about',
        name: 'SystemAbout',
        component: () => import('@/views/systemAbout/index.vue'),
        meta: {
          title: 'menu.systemAbout',
          // T9：菜单面 = 头像下拉项（无侧栏项）
          activeMenu: 'SystemAbout',
          icon: 'information'
        }
      },
      {
        path: 'notifications',
        name: 'Notifications',
        component: () => import('@/views/notifications/index.vue'),
        meta: {
          title: 'menu.notifications',
          // T9：菜单面 = 铃铛弹层 + 头像下拉项（本轮新增下拉镜像项）
          activeMenu: 'Notifications',
          icon: 'notifications'
        }
      },
      {
        path: 'monitoring',
        name: 'Monitoring',
        component: () => import('@/views/monitoring/index.vue'),
        meta: {
          title: 'menu.monitoring',
          icon: 'activity',
          requiresAdmin: true,
          requiresPlatformAdmin: true
        }
      },
      {
        path: 'mcp-servers',
        name: 'McpServers',
        component: () => import('@/views/mcp-servers/index.vue'),
        meta: {
          title: 'menu.mcpServers',
          icon: 'server',
          // F2：组织管理员也可进入（后端按组织作用域裁剪）；不再是平台专属。
          requiresAdmin: true
        }
      }
    ]
  },
  // 历史写法兼容（常见 camelCase / 短别名误写）：放 catch-all 之前，
  // 重定向进真路由而非 404；保留查询串与哈希
  {
    path: '/systemHelp',
    redirect: (to) => ({ path: '/system-help', query: to.query, hash: to.hash })
  },
  {
    path: '/systemAbout',
    redirect: (to) => ({ path: '/system-about', query: to.query, hash: to.hash })
  },
  {
    path: '/help',
    redirect: (to) => ({ path: '/system-help', query: to.query, hash: to.hash })
  },
  {
    path: '/about',
    redirect: (to) => ({ path: '/system-about', query: to.query, hash: to.hash })
  },
  {
    // 服务端不可用（5xx/网络）且无本地缓存的兜底页：保留登录态、可重试
    path: '/service-unavailable',
    name: 'ServiceUnavailable',
    component: () => import('@/views/error/service-unavailable.vue'),
    meta: {
      title: 'router.serviceUnavailable',
      requiresAuth: false
    }
  },
  {
    // 公开知识库只读检索（批次十三）：token 即能力凭证；无登录、无生成、无上传。
    path: '/public/kb/:token',
    name: 'PublicKb',
    component: () => import('@/views/public/kb.vue'),
    meta: {
      title: 'publicKb.public.title',
      requiresAuth: false
    }
  },
  {
    // 工件只读分享（批次九）：公开页，token 即能力凭证；必须先于 /share/:token。
    path: '/share/artifact/:token',
    name: 'SharedArtifact',
    component: () => import('@/views/share/artifact.vue'),
    meta: {
      title: 'artifacts.public.title',
      requiresAuth: false
    }
  },
  {
    // Read-only conversation snapshot: public, must precede the catch-all.
    path: '/share/:token',
    name: 'SharedConversation',
    component: () => import('@/views/share/readonly.vue'),
    meta: {
      title: 'chat.share.title',
      requiresAuth: false
    }
  },
  {
    // 404 fallback for unknown paths; must remain last.
    path: '/:pathMatch(.*)*',
    name: 'NotFound',
    component: () => import('@/views/error/404.vue'),
    meta: {
      title: 'router.notFound',
      requiresAuth: false
    }
  }
]

const router = createRouter({
  history: createWebHistory(),
  routes
})

router.beforeEach(async (to, from, next) => {
  startRouteProgress()
  const userStore = useUserStore()
  let token = getToken()
  const requiresAuth = to.matched.some((record) => record.meta.requiresAuth)
  const requiresAdmin = to.matched.some((record) => record.meta.requiresAdmin)
  // W0-1：平台级页面（监控/审计/MCP）只对显式 is_superuser 开放；
  // 组织管理员（is_org_admin）只能进入组织管理页。
  const requiresPlatformAdmin = to.matched.some((record) => record.meta.requiresPlatformAdmin)

  // 批次十八：公开知识库文档（nginx 允许跨源嵌入）内禁止客户端跳转到
  // 管理/登录界面，否则这些界面会在不重新协商 CSP 的同一文档里被框住。
  if (
    startedOnPublicKbEntry &&
    isBlockedPublicKbEntryTarget(to.name, {
      requiresAuth,
      requiresAdmin,
      requiresPlatformAdmin,
    })
  ) {
    next(false)
    return
  }

  // token 本地判定过期 → 先尝试用 refresh_token 静默续期（与 401 拦截器共享单飞队列），
  // 续期成功继续原导航（刷新页面不再丢登录态）；续期失败才清号。
  // 注意：续期过程中不得删除 refresh_token。
  if (token && isTokenExpired()) {
    try {
      const newToken = await silentRefreshAccessToken()
      token = newToken
      userStore.token = newToken
      sessionValidated = false
      lastValidatedAt = 0
    } catch {
      removeToken()
      // 导航由下方 next() 统一完成（带 redirect）；不经过 logout 的异步跳转，避免覆盖 redirect
      userStore.logout({ navigate: false })
      token = undefined
      sessionValidated = false
      lastValidatedAt = 0
    }
  }

  // 已登录用户访问登录/注册页时，重定向到首页
  if (token && (to.name === 'Login' || to.name === 'Register')) {
    next({ name: 'Dashboard' })
    return
  }

  if (requiresAuth) {
    if (!token) {
      next({ name: 'Login', query: { redirect: to.fullPath } })
    } else {
      // 首次进入需鉴权页面时，验证 token 是否仍然有效
      // admin 路由：若上次校验已超过 5 分钟，重新拉取用户信息刷新角色
      const adminSessionStale = (requiresAdmin || requiresPlatformAdmin) && sessionValidated && Date.now() - lastValidatedAt > ADMIN_REVALIDATE_INTERVAL
      if (!sessionValidated || !userStore.userInfo?.id || adminSessionStale) {
        if (userStore.userInfo?.id) {
          // 首屏优先：本地已有缓存的用户信息时先放行渲染（Layout 尽早挂载），
          // /users/me 校验转入后台——axios 重试策略照旧，但不阻塞首屏。
          // 后台 401 由拦截器清号并跳登录；5xx/网络只置“服务不可用”，不再踢登录。
          sessionValidated = true
          lastValidatedAt = Date.now()
          void userStore.getUserInfo().then(
            () => {
              sessionValidated = true
              lastValidatedAt = Date.now()
            },
            () => { /* 失败分级已在 store/拦截器内收口（401 清号，5xx 保留会话） */ },
          )
        } else {
          try {
            await userStore.getUserInfo()
            sessionValidated = true
            lastValidatedAt = Date.now()
          } catch (error) {
            // 仅 401（或拦截器标记的续期失败）视为会话失效；
            // 5xx/网络错误保留会话，落到“服务暂时不可用”页（非白屏）。
            const status = (error as AxiosError)?.response?.status
            const sessionExpired =
              status === 401 || (error as { authSessionExpired?: boolean })?.authSessionExpired === true
            sessionValidated = false
            lastValidatedAt = 0
            if (sessionExpired) {
              removeToken()
              userStore.logout({ navigate: false })
              next({ name: 'Login', query: { redirect: to.fullPath } })
            } else {
              next({ name: 'ServiceUnavailable', query: { redirect: to.fullPath } })
            }
            return
          }
        }
      }
      if (!userStore.userInfo?.id) {
        removeToken()
        userStore.logout({ navigate: false })
        sessionValidated = false
        lastValidatedAt = 0
        next({ name: 'Login', query: { redirect: to.fullPath } })
        return
      }
      // 批次七十八：组织强制 MFA 的受限会话只能进入强制绑定页。
      if (to.name !== 'MfaSetup' && userStore.userInfo?.mfa_enrollment_required) {
        next({ name: 'MfaSetup' })
        return
      }
      if (to.name === 'MfaSetup' && !userStore.userInfo?.mfa_enrollment_required) {
        next({ name: 'Dashboard' })
        return
      }
      if (requiresPlatformAdmin && !userStore.isSuperuser) {
        next({ name: 'Dashboard' })
      } else if (requiresAdmin && !userStore.isAdmin) {
        next({ name: 'Dashboard' })
      } else {
        next()
      }
    }
  } else {
    next()
  }
})

// 全局顶部进度条收尾：导航完成/失败/中断都要复位，避免长驻。
// 标题只在导航真正落地时更新；被取消的导航不得覆盖当前页。
router.afterEach((to, from, failure) => {
  finishRouteProgress()
  applyRoutePageTitle(to, from, failure)
})
router.onError(() => {
  finishRouteProgress()
})

export default router
