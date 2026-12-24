<template>
  <div class="login-page min-h-screen flex flex-col md:flex-row overflow-hidden">
    <!-- 左侧：品牌区（浅灰纸面、纯排版、单一动作蓝点缀；无深色块/光斑） -->
    <aside class="login-brand-panel hidden md:flex md:w-[46%] flex-col justify-between relative overflow-hidden login-animate-in">
      <div class="login-brand-inner relative z-10 flex h-full flex-col justify-between">
        <div class="flex items-center gap-2.5">
          <div class="login-brand-mark">
            <DocMindMark :size="19" />
          </div>
          <span class="login-brand-name">DocMind</span>
        </div>

        <div class="max-w-[540px]">
          <h1 class="login-headline login-stagger" style="--stagger: 80ms">
            {{ t('login.brandHeadline') }}
          </h1>
          <p class="login-subtitle login-stagger" style="--stagger: 160ms">
            {{ t('login.brandSubtitle') }}
          </p>

          <ul class="login-features login-stagger" style="--stagger: 240ms">
            <li
              v-for="feature in brandFeatures"
              :key="feature"
              class="login-feature"
            >
              <span class="login-feature-check" aria-hidden="true">
                <svg viewBox="0 0 16 16" fill="none" class="h-3.5 w-3.5">
                  <path d="m3.5 8.5 3 3 6-7" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" />
                </svg>
              </span>
              <span>{{ feature }}</span>
            </li>
          </ul>
        </div>

        <div class="login-brand-foot" aria-hidden="true">
          <span class="login-brand-rule"></span>
        </div>
      </div>
    </aside>

    <!-- 右侧：表单（纯白纸面 + 极轻发丝线，无卡片重阴影） -->
    <main class="login-form-panel flex-1 flex items-center justify-center p-6 md:p-10">
      <div class="login-card w-full max-w-[420px] login-card-animate">
        <div class="md:hidden text-center mb-8">
          <div class="login-mobile-mark">
            <DocMindMark :size="26" />
          </div>
          <div class="text-xl font-semibold tracking-tight text-[#1d1d1f] dark:text-white">DocMind</div>
          <p class="mt-1 text-xs text-[#6e6e73] dark:text-slate-400">{{ t('login.brandHeadline') }}</p>
        </div>

        <div class="login-heading-block">
          <h2 class="login-heading">
            {{ isRegister ? t('login.createAccount') : t('login.welcomeBack') }}
          </h2>
          <p class="login-desc">
            {{ isRegister ? t('login.registerDesc') : t('login.loginDesc') }}
          </p>
        </div>

        <div class="space-y-4">
          <n-form
            ref="formRef"
            :model="form"
            :rules="rules"
            size="large"
            data-testid="login-form"
            @submit.prevent="handleSubmit"
            label-placement="top"
          >
            <n-form-item path="username" :label="t('login.username')">
              <n-input
                v-model:value="form.username"
                :placeholder="t('login.usernamePlaceholder')"
                clearable
                data-testid="login-username"
                class="login-input"
              >
                <template #prefix>
                  <n-icon class="login-input-icon"><UserOutline /></n-icon>
                </template>
              </n-input>
            </n-form-item>

            <n-form-item v-if="isRegister" path="email" :label="t('login.email')">
              <n-input
                v-model:value="form.email"
                :placeholder="t('login.emailPlaceholder')"
                clearable
                class="login-input"
              >
                <template #prefix>
                  <n-icon class="login-input-icon"><MailOutline /></n-icon>
                </template>
              </n-input>
            </n-form-item>

            <n-form-item path="password" :label="t('login.password')">
              <n-input
                v-model:value="form.password"
                type="password"
                :placeholder="t('login.passwordPlaceholder')"
                show-password-on="click"
                clearable
                data-testid="login-password"
                class="login-input"
              >
                <template #prefix>
                  <n-icon class="login-input-icon"><LockClosedOutline /></n-icon>
                </template>
              </n-input>
            </n-form-item>

            <!-- 批次六十八：MFA 第二步验证（密码正确后由后端挑战触发）。 -->
            <n-form-item
              v-if="!isRegister && mfaRequired"
              path="mfaCode"
              :label="useMfaRecovery ? t('login.recoveryCode') : t('login.mfaCode')"
            >
              <n-input
                v-model:value="mfaCode"
                :placeholder="useMfaRecovery ? t('login.recoveryCodePlaceholder') : t('login.mfaCodePlaceholder')"
                clearable
                data-testid="login-mfa-code"
                class="login-input"
                @keyup.enter="handleSubmit"
              >
                <template #prefix>
                  <n-icon class="login-input-icon"><KeyOutline /></n-icon>
                </template>
              </n-input>
            </n-form-item>
            <div
              v-if="!isRegister && mfaRequired"
              class="flex items-center justify-between text-xs text-slate-500 dark:text-slate-400"
            >
              <span>{{ t('login.mfaRequiredHint') }}</span>
              <button
                type="button"
                class="login-mfa-toggle"
                data-testid="login-mfa-toggle-recovery"
                @click="toggleMfaRecovery"
              >
                {{ useMfaRecovery ? t('login.useTotp') : t('login.useRecoveryCode') }}
              </button>
            </div>

            <div v-if="!isRegister" class="flex justify-end -mt-2">
              <router-link
                to="/forgot-password"
                class="login-forgot"
                data-testid="login-forgot-password"
              >
                {{ t('login.forgotPassword') }}
              </router-link>
            </div>

            <div class="pt-2">
              <n-button
                type="primary"
                size="large"
                :loading="loading"
                :disabled="loading"
                block
                attr-type="submit"
                data-testid="login-submit"
                class="login-cta press"
              >
                {{ isRegister ? t('login.register') : t('login.login') }}
              </n-button>
            </div>
          </n-form>

          <!-- 企业 SSO：输入组织 ID（或从 ?sso=<org> 链接进入）跳转后端 OIDC start。 -->
          <div
            v-if="!isRegister"
            class="login-sso"
          >
            <div class="login-sso-head">
              <n-icon class="text-[#0071e3] dark:text-blue-400"><BusinessOutline /></n-icon>
              <span>{{ t('sso.loginTitle') }}</span>
            </div>
            <div class="flex flex-col gap-2 sm:flex-row">
              <n-input
                v-model:value="ssoOrgId"
                :placeholder="t('sso.orgPlaceholder')"
                clearable
                data-testid="sso-org-input"
                class="login-input login-input--sm"
                @keyup.enter="startSso"
              />
              <n-button
                secondary
                class="login-sso-btn"
                :disabled="!ssoOrgId.trim()"
                data-testid="sso-start"
                @click="startSso"
              >
                {{ t('sso.loginButton') }}
              </n-button>
            </div>
            <p class="login-sso-hint">{{ t('sso.loginHint') }}</p>
            <p
              v-if="ssoError"
              class="text-xs font-medium text-red-600 dark:text-red-400"
              data-testid="sso-login-error"
            >
              {{ ssoError }}
            </p>
          </div>

          <div class="login-switch">
            {{ isRegister ? t('login.hasAccount') : t('login.noAccount') }}
            <button
              type="button"
              data-testid="login-toggle-mode"
              class="login-switch-btn"
              @click.prevent="toggleMode"
            >
              {{ isRegister ? t('login.goToLogin') : t('login.goToRegister') }}
            </button>
          </div>

          <div v-if="!isRegister && demoMode === 'true'" class="login-demo">
            <div class="login-demo-card">
              <p class="login-demo-title">
                {{ t('login.demoAccountsTitle') }}
              </p>
              <p class="login-demo-hint">{{ demoAccounts.length ? t('login.demoAccountsHint') : t('login.demoDesc') }}</p>
              <div v-if="demoAccounts.length" class="login-demo-list">
                <button
                  v-for="account in demoAccounts"
                  :key="account.username"
                  type="button"
                  class="login-demo-row"
                  :disabled="loading"
                  :data-testid="`demo-login-${account.username}`"
                  @click="quickLogin(account)"
                >
                  <span class="login-demo-main">
                    <span class="login-demo-name-line">
                      <span class="login-demo-name">{{ account.label }}</span>
                      <span class="login-demo-tag">{{ t('login.demoTag') }}</span>
                    </span>
                    <span class="login-demo-desc">{{ account.description || account.username }}</span>
                  </span>
                  <span class="login-demo-cta">
                    {{ t('login.quickLogin') }} <span aria-hidden="true">→</span>
                  </span>
                </button>
              </div>
            </div>
          </div>
        </div>

        <!-- 页脚法务链接：DOM 顺序放在表单之后（Tab 先到主任务），移动端也可见 -->
        <div class="login-legal">
          &copy; DocMind ·
          <a :href="PRIVACY_URL" class="login-legal-link">{{ t('login.privacy') }}</a>
          ·
          <a :href="TERMS_URL" class="login-legal-link">{{ t('login.terms') }}</a>
        </div>
      </div>
    </main>
  </div>
</template>

<script setup lang="ts">
import { ref, reactive, computed, watch, nextTick, onMounted } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { useDedupedMessage } from '@/utils/message'
import { useI18n } from 'vue-i18n'
import { useUserStore } from '@/stores/user'
import { resolvePostAuthTarget } from '@/utils/postAuthRedirect'
import { parseDemoAccounts, type DemoAccount } from '@/utils/demoAccounts'
import DocMindMark from '@/components/brand/DocMindMark.vue'
import {
  PersonOutline as UserOutline,
  LockClosedOutline,
  MailOutline,
  BusinessOutline,
  KeyOutline
} from '@vicons/ionicons5'
import { NButton, NForm, NFormItem, NIcon, NInput, type FormRules } from 'naive-ui'

const router = useRouter()
const route = useRoute()
const message = useDedupedMessage()
const userStore = useUserStore()
const { t } = useI18n()
const demoMode = import.meta.env.VITE_DEMO_MODE
const demoAccounts = parseDemoAccounts(import.meta.env.VITE_DEMO_ACCOUNTS)
const brandFeatures = computed(() => [
  t('login.brandFeatureTrace'),
  t('login.brandFeatureEvidence'),
  t('login.brandFeatureDeterministic')
])

// T13：法务页面真链接 —— 占位路由；正式法务页上线后仅需在此替换为实际站内路径或外链常量
const PRIVACY_URL = '/privacy'
const TERMS_URL = '/terms'

const formRef = ref()
const loading = ref(false)
const isRegister = ref(route.name === 'Register')
const ssoOrgId = ref('')
// 批次六十八：MFA 两步验证状态（密码通过后后端返回 MFA_REQUIRED）。
const mfaRequired = ref(false)
const mfaCode = ref('')
const useMfaRecovery = ref(false)

const form = reactive({
  username: '',
  password: '',
  email: ''
})

const toggleMfaRecovery = () => {
  useMfaRecovery.value = !useMfaRecovery.value
  mfaCode.value = ''
}

// 切换账号/密码后重新走完整认证：旧的 MFA 挑战不再适用。
watch(
  () => form.username,
  () => {
    mfaRequired.value = false
    mfaCode.value = ''
    useMfaRecovery.value = false
  }
)

// 注册后后端未直接发放 token 的兜底：带着 username + registered=1 回登录页时，
// 预填用户名并给出「注册成功」提示。/register → /login 复用同一组件实例，
// 故首挂载（onMounted）与后续路由切换（watch）两个时机都要处理。
// F 波修复：提示弹毕即从 URL 剥离 registered（router.replace，不新增历史条目），
// 否则用户每次刷新都会重复弹「注册成功」（跨会话实机两跑一致）。
const applyLoginQueryHints = () => {
  if (route.name !== 'Login') return
  const { username, registered } = route.query
  if (typeof username === 'string' && username) {
    form.username = username
  }
  if (registered === '1') {
    message.success(t('login.registerSuccess'))
    const query = { ...route.query }
    delete query.registered
    router.replace({ path: '/login', query })
  }
}
onMounted(applyLoginQueryHints)

// 企业 SSO 深链：/login?sso=<orgId> 预填组织 ID（仍需用户点按钮，绝不自动跳转）。
// 后端 start 失败会 302 回 ?sso_error=<code>，这里映射为四语文案，避免 JSON 错误页。
const ssoError = ref('')
const ssoErrorKey = (code: string): string => {
  if (code === 'sso_disabled') return 'sso.errors.disabled'
  if (code === 'sso_rate_limited') return 'sso.errors.rateLimited'
  if (code === 'sso_invalid_request') return 'sso.errors.invalidRequest'
  if (code === 'sso_not_configured') return 'sso.errors.notConfigured'
  if (code.startsWith('issuer_') || code === 'sso_misconfigured') return 'sso.errors.config'
  return 'sso.errors.failed'
}
onMounted(() => {
  const sso = route.query.sso
  if (typeof sso === 'string' && sso.trim()) {
    ssoOrgId.value = sso.trim()
  }
  const error = route.query.sso_error
  if (typeof error === 'string' && error) {
    ssoError.value = t(ssoErrorKey(error))
  }
})

// 跳转后端 BFF start：state/nonce/PKCE 全部由服务端生成；前端只传组织与
// 已按站内规则净化过的 return_to（服务端会再校验一次）。
const startSso = () => {
  const org = ssoOrgId.value.trim()
  if (!org) {
    message.warning(t('sso.orgRequired'))
    return
  }
  const apiBase = (import.meta.env.VITE_API_BASE_URL || '/api/v1').replace(/\/+$/, '')
  const params = new URLSearchParams({
    org,
    return_to: resolvePostAuthTarget(route.query.redirect)
  })
  window.location.assign(`${apiBase}/auth/sso/start?${params.toString()}`)
}

watch(() => route.name, (newName) => {
  isRegister.value = newName === 'Register'
  if (newName === 'Login') applyLoginQueryHints()
})
const rules = computed<FormRules>(() => ({
  username: [
    { required: true, message: t('login.usernamePlaceholder'), trigger: 'input' },
    // 长度规则只属于注册：登录是"验证已有凭据"，不能用注册策略把老用户挡在门外。
    ...(isRegister.value
      ? [{ min: 3, message: t('validation.usernameLength'), trigger: 'blur' }]
      : [])
  ],
  password: [
    { required: true, message: t('login.passwordPlaceholder'), trigger: 'input' },
    ...(isRegister.value
      ? [{ min: 8, message: t('validation.passwordLength'), trigger: 'blur' }]
      : [])
  ],
  email: isRegister.value ? [
    { required: true, message: t('login.emailPlaceholder'), trigger: 'input' },
    { type: 'email', message: t('validation.emailInvalid'), trigger: 'blur' }
  ] : []
}))

const toggleMode = () => {
  router.push(isRegister.value ? '/login' : '/register')
  setTimeout(() => formRef.value?.restoreValidation(), 0)
}

const handleSubmit = async () => {
  try {
    await formRef.value?.validate()
    loading.value = true
    if (isRegister.value) {
      const res = await userStore.register({
        username: form.username,
        password: form.password,
        email: form.email
      })
      if (res.success) {
        if (res.tokenIssued) {
          // 后端已直接发放 token：视为注册即登录，按认证后落点规则跳转
          // （合法站内 redirect 优先，默认 /dashboard —— 此前硬跳 '/' 被丢回营销页）
          message.success(t('login.registerSuccess'))
          await nextTick()
          router.replace(resolvePostAuthTarget(route.query.redirect))
        } else {
          // 后端未直接发放 token：回登录页，预填用户名并提示
          await nextTick()
          router.replace({ path: '/login', query: { username: form.username, registered: '1' } })
        }
      } else {
        message.error(res.message || t('login.registerFailed'))
      }
    } else {
      if (mfaRequired.value && !mfaCode.value.trim()) {
        message.warning(t('login.mfaCodeRequired'))
        return
      }
      const result = await userStore.login({
        username: form.username,
        password: form.password,
        ...(mfaRequired.value
          ? useMfaRecovery.value
            ? { recovery_code: mfaCode.value.trim() }
            : { totp_code: mfaCode.value.trim() }
          : {})
      })
      if (result.success) {
        mfaRequired.value = false
        mfaCode.value = ''
        message.success(t('login.loginSuccess'))
        await nextTick()
        // 批次七十八：组织强制 MFA 且尚未绑定 → 强制绑定引导页（受限会话）。
        if (result.mfaEnrollmentRequired) {
          router.replace({ name: 'MfaSetup' })
          return
        }
        // 认证后落点统一走共享函数：合法站内 redirect（如守卫传入的 ?redirect=/chat）
        // 优先，其余（含 //evil.com、/\evil.com、/%09 等恶意变体）一律回落 /dashboard
        router.replace(resolvePostAuthTarget(route.query.redirect))
      } else if (result.mfaRequired) {
        mfaRequired.value = true
        message.info(t('login.mfaRequiredHint'))
      } else {
        // 失败后清空密码：错误密码不应该继续留在输入框里
        form.password = ''
        mfaRequired.value = false
        mfaCode.value = ''
        message.error(result.message || t('login.loginFailed'))
      }
    }
  } catch {
    // 操作失败
  } finally {
    loading.value = false
  }
}

// 演示账号一键登录：填入配置的凭据并复用正式登录流程（含校验、错误提示与
// 登录后落点规则），不绕过任何认证逻辑。
const quickLogin = async (account: DemoAccount) => {
  if (loading.value || isRegister.value) return
  form.username = account.username
  form.password = account.password
  await handleSubmit()
}
</script>

<style scoped>
/* Apple-like 登录页：浅灰纸面 + 纯白表单面 + 发丝线分隔，单一动作蓝 #0071e3。 */
.login-page {
  background: var(--c-bg);
  color: var(--c-text-1);
}

.login-brand-panel {
  background: #f5f5f7;
  border-right: 1px solid var(--c-hairline);
}
.login-brand-panel::before {
  content: '';
  position: absolute;
  inset: 0;
  background: radial-gradient(70% 55% at 18% 0%, rgba(255, 255, 255, 0.95) 0%, rgba(255, 255, 255, 0) 72%);
  pointer-events: none;
}
.dark .login-brand-panel {
  background: #0b0b0c;
  border-right-color: rgba(255, 255, 255, 0.08);
}
.dark .login-brand-panel::before {
  background: none;
}
.login-brand-inner {
  width: 100%;
  padding: 48px 52px;
}
@media (min-width: 1280px) {
  .login-brand-inner {
    padding: 56px 72px;
  }
}

.login-brand-mark {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 30px;
  height: 30px;
  flex-shrink: 0;
  border-radius: 9px;
  background: #0071e3;
  color: #ffffff;
  box-shadow: 0 1px 2px rgba(0, 113, 227, 0.28), inset 0 1px 0 rgba(255, 255, 255, 0.18);
}
.login-brand-name {
  font-size: 16px;
  font-weight: 600;
  letter-spacing: -0.02em;
  color: var(--c-text-1);
}

.login-headline {
  margin: 0;
  font-size: clamp(32px, 3.1vw, 44px);
  line-height: 1.1;
  letter-spacing: -0.035em;
  text-wrap: balance;
  font-weight: 600;
  color: var(--c-text-1);
}

.login-subtitle {
  margin-top: 18px;
  max-width: 440px;
  font-size: 17px;
  line-height: 1.65;
  color: var(--c-text-3);
  text-wrap: pretty;
}

.login-features {
  list-style: none;
  margin: 40px 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.login-feature {
  display: flex;
  align-items: center;
  gap: 12px;
  font-size: 15px;
  color: var(--c-text-2);
}
.login-feature-check {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 22px;
  flex-shrink: 0;
  border-radius: 999px;
  background: var(--c-surface);
  color: #0071e3;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.04), 0 0 0 1px var(--c-hairline);
}
.dark .login-feature-check {
  color: #64b5ff;
}

.login-brand-foot {
  display: flex;
  align-items: center;
}
.login-brand-rule {
  display: block;
  width: 36px;
  height: 1px;
  background: var(--c-border-strong);
}

.login-form-panel {
  background: var(--c-surface);
}
.dark .login-form-panel {
  background: #000000;
}

.login-mobile-mark {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 48px;
  height: 48px;
  margin: 0 auto 16px;
  border-radius: 13px;
  background: #0071e3;
  color: #ffffff;
  box-shadow: 0 1px 2px rgba(0, 113, 227, 0.28), inset 0 1px 0 rgba(255, 255, 255, 0.18);
}

.login-heading-block {
  margin-bottom: 22px;
}
.login-heading {
  margin: 0 0 8px;
  font-size: 30px;
  line-height: 1.15;
  font-weight: 600;
  letter-spacing: -0.025em;
  color: var(--c-text-1);
}
.login-desc {
  margin: 0;
  font-size: 15px;
  line-height: 1.55;
  color: var(--c-text-3);
}

.login-input {
  /* Naive 在根节点内联写入 --n-height:40px（size=large），需 !important 覆盖。 */
  --n-height: 44px !important;
  --n-border-radius: 12px;
  --n-border: 1px solid rgba(60, 60, 67, 0.16);
  --n-border-hover: 1px solid rgba(60, 60, 67, 0.3);
  --n-border-focus: 1px solid #0071e3;
  --n-box-shadow-focus: 0 0 0 3px rgba(0, 113, 227, 0.14);
}
.login-input--sm {
  --n-height: 40px !important;
}
.login-input :deep(.n-input__input-el) {
  font-size: 14.5px;
}
.login-input :deep(.n-input__border),
.login-input :deep(.n-input__state-border) {
  border-radius: 12px;
}
.login-input-icon {
  color: var(--c-text-4);
  font-size: 16px;
}

.login-page :deep(.n-form-item) {
  margin-bottom: 10px;
}
.login-page :deep(.n-form-item-label) {
  padding-bottom: 6px;
  font-size: 13px;
  font-weight: 500;
  color: var(--c-text-2);
}

.login-forgot {
  font-size: 13px;
  font-weight: 500;
  color: var(--c-primary);
  text-decoration: none;
  border-radius: 6px;
  transition: color 0.15s ease;
}
.login-forgot:hover {
  color: var(--c-primary-strong);
  text-decoration: underline;
  text-underline-offset: 2px;
}

.login-mfa-toggle {
  border: 0;
  background: transparent;
  padding: 2px 4px;
  font-size: 12px;
  font-weight: 600;
  color: var(--c-text-2);
  cursor: pointer;
  border-radius: 4px;
}
.login-mfa-toggle:hover {
  color: var(--c-primary);
}

/* 主 CTA：平涂动作蓝，去掉渐变与重投影 */
.login-cta {
  height: 48px !important;
  border-radius: 12px !important;
  background: #0071e3;
  color: #ffffff;
  font-size: 15px;
  font-weight: 600;
  box-shadow: 0 1px 2px rgba(0, 113, 227, 0.28), inset 0 1px 0 rgba(255, 255, 255, 0.14);
  transition:
    background-color var(--dur-2) var(--ease-out),
    transform var(--dur-1) var(--ease-out),
    box-shadow var(--dur-2) var(--ease-out);
}
.login-cta:hover {
  background: #0077ed;
  box-shadow: 0 2px 8px rgba(0, 113, 227, 0.26), inset 0 1px 0 rgba(255, 255, 255, 0.14);
}
.login-cta:active {
  background: #0066cc;
  transform: scale(0.995);
}

.login-sso {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 14px;
  border-radius: 14px;
  border: 1px solid var(--c-hairline);
  background: var(--c-surface-2);
}
.login-sso-head {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13.5px;
  font-weight: 600;
  color: var(--c-text-1);
}
.login-sso-hint {
  font-size: 12px;
  line-height: 1.5;
  color: var(--c-text-4);
}
.login-sso-btn {
  border-radius: 10px;
  flex-shrink: 0;
}

.login-switch {
  text-align: center;
  font-size: 13.5px;
  color: var(--c-text-3);
}
.login-switch-btn {
  display: inline-flex;
  align-items: center;
  min-height: 44px;
  margin-left: 4px;
  padding: 0 4px;
  border: 0;
  background: transparent;
  color: var(--c-text-1);
  font-size: 13.5px;
  font-weight: 600;
  border-radius: 6px;
  cursor: pointer;
  transition: color 0.15s ease;
}
.login-switch-btn:hover {
  color: var(--c-primary);
}

.login-demo {
  padding-top: 16px;
  border-top: 1px solid var(--c-hairline);
}
.login-demo-card {
  padding: 14px;
  border-radius: 16px;
  border: 1px solid var(--c-hairline);
  background: var(--c-surface-2);
}
.login-demo-title {
  margin-bottom: 4px;
  font-size: 13px;
  font-weight: 600;
  color: var(--c-text-1);
}
.login-demo-hint {
  font-size: 12px;
  line-height: 1.5;
  color: var(--c-text-4);
}
.login-demo-list {
  margin-top: 12px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.login-demo-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  width: 100%;
  padding: 10px 12px;
  border-radius: 12px;
  border: 1px solid var(--c-border);
  background: var(--c-surface);
  text-align: left;
  cursor: pointer;
  transition:
    border-color 0.15s ease,
    box-shadow 0.2s ease,
    transform 0.12s ease;
}
.login-demo-row:hover {
  border-color: rgba(0, 113, 227, 0.35);
  box-shadow: 0 6px 18px -10px rgba(0, 0, 0, 0.2);
}
.login-demo-row:active {
  transform: scale(0.995);
}
.login-demo-row:disabled {
  cursor: not-allowed;
  opacity: 0.6;
}
.login-demo-main {
  min-width: 0;
  display: flex;
  flex-direction: column;
}
.login-demo-name-line {
  display: flex;
  align-items: center;
  gap: 8px;
}
.login-demo-name {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--c-text-1);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.login-demo-tag {
  flex-shrink: 0;
  padding: 1px 7px;
  border-radius: 999px;
  background: var(--c-warning-bg);
  color: var(--c-warning);
  font-size: 10px;
  font-weight: 600;
}
.login-demo-desc {
  margin-top: 2px;
  font-size: 12px;
  color: var(--c-text-4);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.login-demo-cta {
  flex-shrink: 0;
  font-size: 13px;
  font-weight: 500;
  color: var(--c-primary);
  white-space: nowrap;
}

.login-legal {
  margin-top: 20px;
  text-align: center;
  font-size: 12px;
  color: var(--c-text-4);
}
.login-legal-link {
  color: inherit;
  text-decoration: none;
  border-radius: 4px;
  transition: color 0.15s ease;
}
.login-legal-link:hover {
  color: var(--c-text-1);
  text-decoration: underline;
  text-underline-offset: 2px;
}

.login-stagger {
  animation: login-fade-in 0.6s var(--ease-out) both;
  animation-delay: var(--stagger, 0ms);
}
@media (prefers-reduced-motion: reduce) {
  .login-stagger {
    animation: none;
  }
}
</style>
