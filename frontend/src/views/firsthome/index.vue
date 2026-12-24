<template>
  <div ref="landingRef" class="landing">
    <!-- 顶栏：纸面底色 + 细边框，单一动作蓝只用于主操作 -->
    <nav class="nav">
      <div class="nav-inner">
        <div class="nav-brand">
          <span class="brand-icon"><DocMindMark :size="17" /></span>
          <span class="brand-text">DocMind</span>
        </div>
        <div class="nav-anchors">
          <a href="#capabilities" class="nav-anchor">{{ t('firsthome.nav.features') }}</a>
          <a href="#workflow" class="nav-anchor">{{ t('firsthome.nav.workflow') }}</a>
          <a href="#evidence-chain" class="nav-anchor">{{ t('firsthome.nav.trust') }}</a>
        </div>
        <div class="nav-links">
          <button type="button" class="btn-ghost" @click="goToLogin">
            {{ t('firsthome.nav.login') }}
          </button>
          <button type="button" class="btn-primary-sm" @click="handlePrimaryCta">
            {{ ctaLabel(t('firsthome.nav.trial')) }}
          </button>
        </div>
      </div>
    </nav>

    <main id="main-content">
    <!-- Hero：价值主张 + 产品示意（纯 HTML/CSS，标注为界面示意） -->
    <header class="hero">
      <div class="hero-inner">
        <div class="hero-copy">
          <p class="hero-badge">
            <span class="hero-badge-dot" aria-hidden="true"></span>
            {{ t('firsthome.hero.badge') }}
          </p>
          <h1 class="hero-title">
            {{ t('firsthome.hero.titleLine1') }}
            <span class="hero-title-accent">{{ t('firsthome.hero.titleAccent') }}</span>
          </h1>
          <p class="hero-desc">{{ t('firsthome.hero.desc') }}</p>
          <div class="hero-actions">
            <button type="button" class="btn-primary" @click="handlePrimaryCta">
              {{ ctaLabel(t('firsthome.hero.ctaPrimary')) }}
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 12h14" /><path d="M13 6l6 6-6 6" /></svg>
            </button>
            <button type="button" class="btn-outline" @click="goToLogin">
              {{ t('firsthome.hero.ctaLogin') }}
            </button>
          </div>
          <ul class="hero-meta">
            <li v-for="item in heroMeta" :key="item">
              <span class="hero-meta-check" aria-hidden="true">
                <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6L9 17l-5-5" /></svg>
              </span>
              {{ item }}
            </li>
          </ul>
        </div>

        <div class="hero-mock" role="img" :aria-label="t('firsthome.mock.label')">
          <div class="mock-caption" aria-hidden="true">{{ t('firsthome.mock.label') }}</div>
          <div class="mock-panel" aria-hidden="true">
            <div class="mock-head">
              <span class="mock-head-left">
                <span class="mock-dots"><i></i><i></i><i></i></span>
                <span class="mock-case">{{ t('firsthome.mock.caseTitle') }}</span>
              </span>
              <span class="mock-badges">
                <span class="mock-ready">{{ t('firsthome.mock.reportReady') }}</span>
                <span class="mock-diff">{{ t('firsthome.mock.diffBadge') }}</span>
              </span>
            </div>

            <div class="mock-review">
              <div class="mock-review-title">{{ t('firsthome.mock.reviewTitle') }}</div>
              <div class="mock-compare">
                <div class="mock-value">
                  <span class="mock-label">{{ t('firsthome.mock.policyLabel') }}</span>
                  <span class="mock-text">{{ t('firsthome.mock.policyValue') }}</span>
                </div>
                <svg class="mock-arrow" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12h14" /><path d="M13 6l6 6-6 6" /></svg>
                <div class="mock-value mock-value-changed">
                  <span class="mock-label">{{ t('firsthome.mock.contractLabel') }}</span>
                  <span class="mock-text">{{ t('firsthome.mock.contractValue') }}</span>
                </div>
              </div>
            </div>

            <div class="mock-evidence">
              <div class="mock-evidence-head">
                <span class="mock-evidence-label">{{ t('firsthome.mock.evidenceLabel') }}</span>
                <span class="mock-intact">
                  <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6L9 17l-5-5" /></svg>
                  {{ t('firsthome.mock.evidenceIntact') }}
                </span>
              </div>
              <blockquote class="mock-quote">{{ t('firsthome.mock.evidenceQuote') }}</blockquote>
              <div class="mock-meta">{{ t('firsthome.mock.evidenceMeta') }}</div>
            </div>

            <div class="mock-qa">
              <div class="mock-question">{{ t('firsthome.mock.qaQuestion') }}</div>
              <p class="mock-answer">{{ t('firsthome.mock.qaAnswer') }}</p>
              <div class="mock-sources">
                <span>{{ t('firsthome.mock.qaSource1') }}</span>
                <span>{{ t('firsthome.mock.qaSource2') }}</span>
              </div>
            </div>

            <div class="mock-foot">
              <span class="mock-foot-stat"><strong>4</strong>{{ t('firsthome.mock.footChecks') }}</span>
              <span class="mock-foot-stat"><strong>4</strong>{{ t('firsthome.mock.footDiffs') }}</span>
              <span class="mock-foot-stat"><strong>4</strong>{{ t('firsthome.mock.footDecided') }}</span>
            </div>
          </div>
        </div>
      </div>
    </header>

    <!-- 产品事实：不用无法核验的百分比 -->
    <section class="facts" :aria-label="t('firsthome.facts.evidence.title')">
      <ul class="facts-inner">
        <li v-for="(fact, i) in facts" :key="fact.title" class="fact reveal" :style="{ '--reveal-delay': `${i * 70}ms` }">
          <span class="fact-icon" aria-hidden="true">
            <component :is="fact.icon" />
          </span>
          <span class="fact-text">
            <span class="fact-title">{{ fact.title }}</span>
            <span class="fact-desc">{{ fact.desc }}</span>
          </span>
        </li>
      </ul>
    </section>

    <!-- 三步 -->
    <section id="workflow" class="section">
      <div class="section-header reveal">
        <p class="section-eyebrow">01 · {{ t('firsthome.nav.workflow') }}</p>
        <h2 class="section-title">{{ t('firsthome.steps.title') }}</h2>
        <p class="section-desc">{{ t('firsthome.steps.desc') }}</p>
      </div>
      <ol class="steps-grid">
        <li v-for="(step, i) in steps" :key="step.title" class="step-card card-hover reveal" :style="{ '--reveal-delay': `${i * 90}ms` }">
          <span class="step-number" aria-hidden="true">{{ String(i + 1).padStart(2, '0') }}</span>
          <span class="step-icon" aria-hidden="true"><component :is="step.icon" /></span>
          <h3 class="step-title">{{ step.title }}</h3>
          <p class="step-desc">{{ step.desc }}</p>
        </li>
      </ol>
    </section>

    <!-- 能力 -->
    <section id="capabilities" class="section section-alt">
      <div class="section-header reveal">
        <p class="section-eyebrow">02 · {{ t('firsthome.nav.features') }}</p>
        <h2 class="section-title">{{ t('firsthome.features.title') }}</h2>
        <p class="section-desc">{{ t('firsthome.features.desc') }}</p>
      </div>
      <ul class="features-grid">
        <li v-for="(feature, i) in features" :key="feature.title" class="feature-card card-hover reveal" :style="{ '--reveal-delay': `${i * 70}ms` }">
          <span class="feature-icon" aria-hidden="true"><component :is="feature.icon" /></span>
          <h3 class="feature-title">{{ feature.title }}</h3>
          <p class="feature-desc">{{ feature.desc }}</p>
        </li>
      </ul>
    </section>

    <!-- 证据链：从引用到快照哈希 -->
    <section id="evidence-chain" class="section chain-section">
      <div class="section-header reveal">
        <p class="section-eyebrow">03 · {{ t('firsthome.nav.trust') }}</p>
        <h2 class="section-title">{{ t('firsthome.chain.title') }}</h2>
        <p class="section-desc">{{ t('firsthome.chain.desc') }}</p>
      </div>
      <ol class="chain-grid">
        <li v-for="(item, i) in chain" :key="item.token" class="chain-card reveal" :style="{ '--reveal-delay': `${i * 70}ms` }">
          <div class="chain-top">
            <span class="chain-token">{{ item.token }}</span>
            <span class="chain-index" aria-hidden="true">{{ String(i + 1).padStart(2, '0') }}</span>
          </div>
          <h3 class="chain-title">{{ item.title }}</h3>
          <p class="chain-desc">{{ item.desc }}</p>
        </li>
      </ol>
    </section>

    <!-- CTA：纸面卡片 + 单一动作蓝 -->
    <section class="cta">
      <div class="cta-inner reveal">
        <div class="cta-copy">
          <h2 class="cta-title">{{ t('firsthome.cta.title') }}</h2>
          <p class="cta-desc">{{ t('firsthome.cta.desc') }}</p>
        </div>
        <button type="button" class="btn-cta" @click="handlePrimaryCta">
          {{ ctaLabel(t('firsthome.cta.button')) }}
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 12h14" /><path d="M13 6l6 6-6 6" /></svg>
        </button>
      </div>
    </section>
    </main>

    <footer class="footer">
      <div class="footer-inner">
        <span class="footer-brand">
          <DocMindMark :size="18" />
          <span>DocMind</span>
        </span>
        <span class="footer-links">
          <a href="/privacy" class="footer-link">{{ t('legal.privacy.title') }}</a>
          <a href="/terms" class="footer-link">{{ t('legal.terms.title') }}</a>
        </span>
        <span class="footer-copy">{{ t('firsthome.footer.copy', { year: currentYear }) }}</span>
      </div>
    </footer>
  </div>
</template>

<script setup lang="ts">
import { computed, h, ref } from 'vue'
import { useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { useUserStore } from '@/stores/user'
import { useReveal } from '@/composables/useReveal'
import DocMindMark from '@/components/brand/DocMindMark.vue'

const router = useRouter()
const userStore = useUserStore()
const { t } = useI18n()
const landingRef = ref<HTMLElement | null>(null)
useReveal(landingRef)

// ISS-1：登录态感知——已登录访客的主 CTA 变为「进入工作台」直通 /dashboard。
const isLoggedIn = computed(() => userStore.isLoggedIn)
const ctaLabel = (guestLabel: string) => (isLoggedIn.value ? t('firsthome.enterWorkspace') : guestLabel)
const handlePrimaryCta = () => router.push(isLoggedIn.value ? '/dashboard' : '/register')
const goToLogin = () => router.push('/login')
const currentYear = new Date().getFullYear()

// 线性图标（无 emoji）：统一 24 视框、1.6 描边、currentColor
const icon = (paths: string[]) =>
  ({
    render: () =>
      h(
        'svg',
        {
          width: 20,
          height: 20,
          viewBox: '0 0 24 24',
          fill: 'none',
          stroke: 'currentColor',
          'stroke-width': '1.6',
          'stroke-linecap': 'round',
          'stroke-linejoin': 'round',
          'aria-hidden': 'true',
        },
        paths.map((d) => h('path', { d })),
      ),
  })

const EvidenceIcon = icon([
  'M14 2H6a2 2 0 00-2 2v16a2 2 0 002 2h12a2 2 0 002-2V8z',
  'M14 2v6h6',
  'M9 15l2 2 4-4',
])
const LinkIcon = icon(['M10 13a5 5 0 007.1 0l2-2a5 5 0 00-7.1-7.1l-1.1 1.1', 'M14 11a5 5 0 00-7.1 0l-2 2A5 5 0 0012 20.1l1.1-1.1'])
const HashIcon = icon(['M4 9h16', 'M4 15h16', 'M10 3L8 21', 'M16 3l-2 18'])
const GlobeIcon = icon(['M12 2a10 10 0 100 20 10 10 0 000-20z', 'M2 12h20', 'M12 2a15.3 15.3 0 014 10 15.3 15.3 0 01-4 10 15.3 15.3 0 01-4-10 15.3 15.3 0 014-10z'])
const UploadIcon = icon(['M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4', 'M17 8l-5-5-5 5', 'M12 3v12'])
const AlignIcon = icon(['M8 6h13', 'M3 6h.01', 'M8 12h13', 'M3 12h.01', 'M8 18h13', 'M3 18h.01'])
const ReportIcon = icon(['M14 2H6a2 2 0 00-2 2v16a2 2 0 002 2h12a2 2 0 002-2V8z', 'M14 2v6h6', 'M8 13h8', 'M8 17h5'])
const QuoteIcon = icon(['M21 15a2 2 0 01-2 2H7l-4 4V5a2 2 0 012-2h14a2 2 0 012 2z', 'M8 9h8', 'M8 13h5'])
const CompareIcon = icon(['M8 3H5a2 2 0 00-2 2v14a2 2 0 002 2h3', 'M16 3h3a2 2 0 012 2v14a2 2 0 01-2 2h-3', 'M12 8v8', 'M9 11l3-3 3 3'])
const ShieldCheckIcon = icon(['M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z', 'M9 12l2 2 4-4'])

const facts = computed(() => [
  { icon: EvidenceIcon, title: t('firsthome.facts.evidence.title'), desc: t('firsthome.facts.evidence.desc') },
  { icon: LinkIcon, title: t('firsthome.facts.traceable.title'), desc: t('firsthome.facts.traceable.desc') },
  { icon: HashIcon, title: t('firsthome.facts.hash.title'), desc: t('firsthome.facts.hash.desc') },
  { icon: GlobeIcon, title: t('firsthome.facts.languages.title'), desc: t('firsthome.facts.languages.desc') },
])

const steps = computed(() => [
  { icon: UploadIcon, title: t('firsthome.steps.upload.title'), desc: t('firsthome.steps.upload.desc') },
  { icon: AlignIcon, title: t('firsthome.steps.align.title'), desc: t('firsthome.steps.align.desc') },
  { icon: ReportIcon, title: t('firsthome.steps.decide.title'), desc: t('firsthome.steps.decide.desc') },
])

const features = computed(() => [
  { icon: QuoteIcon, title: t('firsthome.features.qa.title'), desc: t('firsthome.features.qa.desc') },
  { icon: CompareIcon, title: t('firsthome.features.review.title'), desc: t('firsthome.features.review.desc') },
  { icon: ShieldCheckIcon, title: t('firsthome.features.audit.title'), desc: t('firsthome.features.audit.desc') },
  { icon: GlobeIcon, title: t('firsthome.features.deploy.title'), desc: t('firsthome.features.deploy.desc') },
])

const heroMeta = computed(() => [
  t('firsthome.hero.meta.private'),
  t('firsthome.hero.meta.cited'),
  t('firsthome.hero.meta.audit'),
])

const chain = computed(() => [
  { token: '[1]', title: t('firsthome.chain.citation.title'), desc: t('firsthome.chain.citation.desc') },
  { token: 'JSON', title: t('firsthome.chain.snapshot.title'), desc: t('firsthome.chain.snapshot.desc') },
  { token: 'URL', title: t('firsthome.chain.link.title'), desc: t('firsthome.chain.link.desc') },
  { token: 'SHA-256', title: t('firsthome.chain.hash.title'), desc: t('firsthome.chain.hash.desc') },
])
</script>

<style scoped>
/* ===== 纸 + 墨：单一动作蓝 #0071e3，结构由边框与灰度建立 ===== */
.landing {
  --c-bg: #f5f5f7;
  --c-surface: #ffffff;
  --c-surface-subtle: #f5f5f7;
  --c-surface-2: #f8f8fa;
  --c-border: rgba(0, 0, 0, 0.07);
  --c-border-strong: rgba(0, 0, 0, 0.14);
  --c-hairline: rgba(0, 0, 0, 0.06);
  --c-text: #1d1d1f;
  --c-text-secondary: #424245;
  --c-text-muted: #6e6e73;
  --c-accent: #0071e3;
  --c-accent-strong: #0066cc;
  --c-success: #1a7f37;
  --c-success-bg: #effaf2;
  --c-warning: #9a6700;
  --c-warning-bg: #fff8e5;
  --c-ink: #1d1d1f;
  --c-on-ink: #fbfbfd;

  font-family: -apple-system, BlinkMacSystemFont, 'SF Pro Text', 'SF Pro Display', 'Inter', 'Helvetica Neue', 'PingFang SC', 'Hiragino Sans GB', 'Noto Sans SC', 'Microsoft YaHei', sans-serif;
  color: var(--c-text);
  background: var(--c-bg);
  -webkit-font-smoothing: antialiased;
  overflow-x: clip;
}

button {
  font: inherit;
}

button:focus-visible,
a:focus-visible {
  outline: 2px solid var(--c-accent);
  outline-offset: 2px;
}

/* ===== 顶栏：半透明毛玻璃 ===== */
.nav {
  position: sticky;
  top: 0;
  z-index: 50;
  background: rgba(245, 245, 247, 0.8);
  backdrop-filter: saturate(180%) blur(20px);
  -webkit-backdrop-filter: saturate(180%) blur(20px);
  border-bottom: 1px solid var(--c-hairline);
}

.dark .nav {
  background: rgba(11, 18, 32, 0.82);
}
.nav-inner {
  max-width: 1080px;
  margin: 0 auto;
  padding: 0 28px;
  min-height: 60px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}
.nav-brand {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}
.brand-icon {
  width: 30px;
  height: 30px;
  flex-shrink: 0;
  border-radius: 9px;
  background: var(--c-accent);
  color: #fff;
  display: flex;
  align-items: center;
  justify-content: center;
  box-shadow: 0 1px 2px rgba(0, 113, 227, 0.24), inset 0 1px 0 rgba(255, 255, 255, 0.16);
}
.brand-text {
  font-size: 16.5px;
  font-weight: 600;
  letter-spacing: -0.02em;
  color: var(--c-text);
}
.nav-links {
  display: flex;
  align-items: center;
  gap: 6px;
}
.nav-anchors {
  display: flex;
  align-items: center;
  gap: 2px;
  margin-left: auto;
  margin-right: 14px;
}
.nav-anchor {
  display: inline-flex;
  align-items: center;
  min-height: 44px;
  padding: 0 13px;
  border-radius: 999px;
  font-size: 13px;
  font-weight: 500;
  color: var(--c-text-secondary);
  text-decoration: none;
  transition: background-color 0.15s, color 0.15s;
}
.nav-anchor:hover {
  background: rgba(0, 0, 0, 0.045);
  color: var(--c-text);
}
.nav-anchor:focus-visible {
  outline: 2px solid var(--c-accent);
  outline-offset: 2px;
}
.btn-ghost {
  min-height: 38px;
  padding: 0 16px;
  border: none;
  background: none;
  color: var(--c-text-secondary);
  font-size: 13.5px;
  font-weight: 500;
  border-radius: 999px;
  cursor: pointer;
  transition: background-color 0.15s, color 0.15s;
}
.btn-ghost:hover {
  background: rgba(0, 0, 0, 0.045);
  color: var(--c-text);
}
.btn-ghost:active {
  background: rgba(0, 0, 0, 0.08);
}
.btn-ghost:disabled {
  color: var(--c-text-muted);
  cursor: not-allowed;
}
.btn-primary-sm {
  min-height: 38px;
  padding: 0 18px;
  border: none;
  background: var(--c-accent);
  color: #fff;
  font-size: 13.5px;
  font-weight: 500;
  border-radius: 999px;
  cursor: pointer;
  box-shadow: 0 1px 2px rgba(0, 113, 227, 0.24), inset 0 1px 0 rgba(255, 255, 255, 0.14);
  transition: background-color 0.15s, box-shadow 0.15s, transform 0.12s;
}
.btn-primary-sm:hover {
  background: var(--c-accent-strong);
}
.btn-primary-sm:active {
  background: var(--c-accent-strong);
  transform: scale(0.98);
}
.btn-primary-sm:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

/* ===== Hero ===== */
.hero {
  position: relative;
  padding: 88px 28px 96px;
  border-bottom: 1px solid var(--c-hairline);
  background: var(--c-bg);
  scroll-margin-top: 80px;
}

/* 点阵纸纹：首屏的「证据纸」底，向四周淡出 */
.hero::before {
  content: '';
  position: absolute;
  inset: 0;
  background-image: radial-gradient(rgba(0, 0, 0, 0.055) 1px, transparent 1px);
  background-size: 26px 26px;
  mask-image: radial-gradient(ellipse 62% 58% at 50% 32%, black 0%, transparent 78%);
  -webkit-mask-image: radial-gradient(ellipse 62% 58% at 50% 32%, black 0%, transparent 78%);
  pointer-events: none;
}

.hero-inner {
  position: relative;
  max-width: 1080px;
  margin: 0 auto;
  display: grid;
  grid-template-columns: minmax(0, 1.02fr) minmax(0, 0.98fr);
  gap: 64px;
  align-items: center;
}
.hero-copy {
  min-width: 0;
}
.hero-badge {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  margin: 0 0 22px;
  padding: 6px 12px 6px 10px;
  border-radius: 999px;
  background: rgba(0, 113, 227, 0.08);
  font-size: 12.5px;
  font-weight: 600;
  letter-spacing: 0.01em;
  color: var(--c-accent-strong);
}
.hero-badge-dot {
  width: 6px;
  height: 6px;
  border-radius: 999px;
  background: var(--c-accent);
}
.hero-title {
  margin: 0 0 22px;
  font-size: clamp(2.5rem, 5vw, 3.9rem);
  line-height: 1.07;
  letter-spacing: -0.035em;
  font-weight: 600;
  color: var(--c-text);
  text-wrap: balance;
}
.hero-title-accent {
  display: block;
  color: var(--c-accent);
}
.hero-desc {
  margin: 0 0 34px;
  max-width: 33em;
  font-size: 17px;
  line-height: 1.65;
  color: var(--c-text-secondary);
  text-wrap: pretty;
}
.hero-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
}
.hero-meta {
  list-style: none;
  margin: 26px 0 0;
  padding: 0;
  display: flex;
  flex-wrap: wrap;
  gap: 10px 20px;
}
.hero-meta li {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  font-size: 13px;
  color: var(--c-text-secondary);
}
.hero-meta-check {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 18px;
  height: 18px;
  border-radius: 999px;
  background: var(--c-success-bg);
  color: var(--c-success);
  flex-shrink: 0;
}
.btn-primary {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  min-height: 48px;
  padding: 0 26px;
  border: none;
  background: var(--c-accent);
  color: #fff;
  font-size: 15px;
  font-weight: 500;
  border-radius: 999px;
  cursor: pointer;
  box-shadow: 0 1px 2px rgba(0, 113, 227, 0.28), inset 0 1px 0 rgba(255, 255, 255, 0.14);
  transition: background-color 0.15s, box-shadow 0.2s, transform 0.12s;
}
.btn-primary:hover {
  background: var(--c-accent-strong);
  box-shadow: 0 4px 14px -4px rgba(0, 113, 227, 0.4), inset 0 1px 0 rgba(255, 255, 255, 0.14);
}
.btn-primary:active {
  background: var(--c-accent-strong);
  transform: scale(0.985);
}
.btn-primary:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}
.btn-outline {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-height: 48px;
  padding: 0 26px;
  border: 1px solid var(--c-border-strong);
  background: var(--c-surface);
  color: var(--c-text);
  font-size: 15px;
  font-weight: 500;
  border-radius: 999px;
  cursor: pointer;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.04);
  transition: background-color 0.15s, border-color 0.15s, box-shadow 0.2s;
}
.btn-outline:hover {
  background: var(--c-surface);
  border-color: rgba(0, 0, 0, 0.26);
  box-shadow: 0 4px 12px -6px rgba(0, 0, 0, 0.16);
}
.btn-outline:active {
  background: var(--c-surface-subtle);
}
.btn-outline:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

/* ===== 产品示意（纯 HTML/CSS） ===== */
.hero-mock {
  min-width: 0;
}
.mock-caption {
  margin: 0 0 10px;
  font-size: 12px;
  color: var(--c-text-muted);
  text-align: right;
}
.mock-panel {
  border: 1px solid var(--c-border);
  border-radius: 20px;
  background: var(--c-surface);
  box-shadow: 0 30px 70px -34px rgba(0, 0, 0, 0.28), 0 4px 14px rgba(0, 0, 0, 0.05);
  overflow: hidden;
  transition:
    transform var(--dur-3) var(--ease-out),
    box-shadow var(--dur-3) var(--ease-out);
}

.hero-mock:hover .mock-panel {
  transform: translateY(-4px);
  box-shadow: 0 36px 80px -34px rgba(0, 0, 0, 0.3), 0 8px 18px rgba(0, 0, 0, 0.06);
}
.mock-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 16px;
  border-bottom: 1px solid var(--c-hairline);
  background: var(--c-surface-2);
}
.mock-head-left {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}
.mock-dots {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  flex-shrink: 0;
}
.mock-dots i {
  display: block;
  width: 8px;
  height: 8px;
  border-radius: 999px;
  background: #d6d6dc;
}
.mock-case {
  font-size: 13px;
  font-weight: 600;
  color: var(--c-text);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.mock-badges {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}
.mock-ready {
  padding: 3px 9px;
  border: 1px solid rgba(26, 127, 55, 0.22);
  border-radius: 999px;
  background: var(--c-success-bg);
  color: var(--c-success);
  font-size: 11px;
  font-weight: 600;
  white-space: nowrap;
}
.mock-diff {
  flex-shrink: 0;
  padding: 3px 9px;
  border: 1px solid rgba(154, 103, 0, 0.24);
  border-radius: 999px;
  background: var(--c-warning-bg);
  color: var(--c-warning);
  font-size: 11px;
  font-weight: 600;
  white-space: nowrap;
}
.mock-review {
  padding: 16px;
  border-bottom: 1px solid var(--c-hairline);
}
.mock-review-title {
  margin-bottom: 12px;
  font-size: 13px;
  font-weight: 600;
  color: var(--c-text);
}
.mock-compare {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr);
  align-items: center;
  gap: 12px;
}
.mock-value {
  min-width: 0;
  padding: 10px 12px;
  border: 1px solid var(--c-hairline);
  border-radius: 10px;
  background: var(--c-surface-subtle);
}
.mock-value-changed {
  border-color: rgba(154, 103, 0, 0.3);
  background: var(--c-warning-bg);
}
.mock-label {
  display: block;
  margin-bottom: 4px;
  font-size: 11px;
  color: var(--c-text-muted);
}
.mock-text {
  display: block;
  font-size: 13px;
  line-height: 1.45;
  color: var(--c-text);
  overflow-wrap: anywhere;
}
.mock-arrow {
  flex-shrink: 0;
  color: var(--c-text-muted);
}
.mock-evidence {
  padding: 16px;
  border-bottom: 1px solid var(--c-hairline);
}
.mock-evidence-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 8px;
}
.mock-evidence-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--c-text-secondary);
}
.mock-intact {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
  padding: 3px 9px;
  border: 1px solid rgba(26, 127, 55, 0.22);
  border-radius: 999px;
  background: var(--c-success-bg);
  color: var(--c-success);
  font-size: 11px;
  font-weight: 600;
  white-space: nowrap;
}
.mock-quote {
  margin: 0 0 8px;
  padding: 0 0 0 10px;
  border-left: 2px solid var(--c-accent);
  font-size: 13px;
  line-height: 1.6;
  color: var(--c-text-secondary);
}
.mock-meta {
  font-size: 11px;
  color: var(--c-text-muted);
}
.mock-qa {
  padding: 16px;
}
.mock-question {
  margin-bottom: 8px;
  font-size: 13px;
  font-weight: 600;
  color: var(--c-text);
}
.mock-answer {
  margin: 0 0 8px;
  font-size: 13px;
  line-height: 1.6;
  color: var(--c-text-secondary);
}
.mock-sources {
  display: flex;
  flex-direction: column;
  gap: 3px;
  font-size: 11px;
  color: var(--c-accent);
}
.mock-foot {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  border-top: 1px solid var(--c-hairline);
  background: var(--c-surface-2);
}
.mock-foot-stat {
  display: flex;
  align-items: baseline;
  justify-content: center;
  gap: 4px;
  padding: 10px 8px;
  font-size: 11.5px;
  color: var(--c-text-muted);
  white-space: nowrap;
}
.mock-foot-stat + .mock-foot-stat {
  border-left: 1px solid var(--c-hairline);
}
.mock-foot-stat strong {
  font-size: 13px;
  font-weight: 600;
  color: var(--c-text);
  font-variant-numeric: tabular-nums;
}

/* ===== 产品事实 ===== */
.facts {
  border-bottom: 1px solid var(--c-hairline);
  background: var(--c-surface);
}
.facts-inner {
  max-width: 1080px;
  margin: 0 auto;
  padding: 28px;
  list-style: none;
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 28px;
}
.fact {
  display: flex;
  align-items: flex-start;
  gap: 12px;
  min-width: 0;
}
.fact-icon {
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 36px;
  height: 36px;
  border-radius: 10px;
  background: #eef6ff;
  color: var(--c-accent);
}
.fact-text {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
}
.fact-title {
  font-size: 14px;
  font-weight: 600;
  color: var(--c-text);
}
.fact-desc {
  font-size: 12.5px;
  line-height: 1.55;
  color: var(--c-text-muted);
}

/* ===== 区块 ===== */
.section {
  padding: 88px 28px;
  max-width: 1080px;
  margin: 0 auto;
  scroll-margin-top: 76px;
}
.section-eyebrow {
  margin: 0 0 10px;
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--c-accent);
}
.section-alt {
  max-width: none;
  background: var(--c-surface);
  border-top: 1px solid var(--c-hairline);
  border-bottom: 1px solid var(--c-hairline);
}
.section-alt .section-header,
.section-alt .features-grid {
  max-width: 1080px;
  margin-left: auto;
  margin-right: auto;
}
.section-header {
  margin-bottom: 44px;
  max-width: 640px;
}
.section-title {
  margin: 0 0 10px;
  font-size: clamp(1.75rem, 3vw, 2.25rem);
  line-height: 1.2;
  letter-spacing: -0.028em;
  font-weight: 600;
  color: var(--c-text);
  text-wrap: balance;
}
.section-desc {
  margin: 0;
  font-size: 16px;
  line-height: 1.6;
  color: var(--c-text-muted);
  text-wrap: pretty;
}

/* ===== 三步 ===== */
.steps-grid {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 18px;
  position: relative;
}
.step-card {
  position: relative;
  padding: 26px;
  border: 1px solid var(--c-border);
  border-radius: 18px;
  background: var(--c-surface);
  box-shadow: var(--shadow-1);
}
.step-card.card-hover {
  transition:
    box-shadow var(--dur-2) var(--ease-out),
    border-color var(--dur-2) var(--ease-out),
    transform var(--dur-2) var(--ease-out);
}
.step-card.card-hover:hover {
  transform: translateY(-3px);
}
.step-number {
  position: absolute;
  top: 24px;
  right: 24px;
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 0.04em;
  color: var(--c-text-muted);
  font-variant-numeric: tabular-nums;
}
.step-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 42px;
  height: 42px;
  margin-bottom: 18px;
  border-radius: 12px;
  background: #eef6ff;
  color: var(--c-accent);
  transition:
    background var(--dur-2) var(--ease-out),
    color var(--dur-2) var(--ease-out),
    transform var(--dur-2) var(--ease-spring);
}

.step-card:hover .step-icon {
  background: var(--c-accent);
  color: #ffffff;
  transform: scale(1.06);
}
.step-title {
  margin: 0 0 8px;
  font-size: 16.5px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--c-text);
}
.step-desc {
  margin: 0;
  font-size: 14px;
  line-height: 1.65;
  color: var(--c-text-secondary);
}

/* ===== 能力 ===== */
.features-grid {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 18px;
}
.feature-card {
  padding: 26px;
  border: 1px solid var(--c-border);
  border-radius: 18px;
  background: var(--c-bg);
  transition:
    box-shadow var(--dur-2) var(--ease-out),
    border-color var(--dur-2) var(--ease-out),
    transform var(--dur-2) var(--ease-out);
}
.feature-card.card-hover:hover {
  transform: translateY(-3px);
}
.feature-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 42px;
  height: 42px;
  margin-bottom: 18px;
  border-radius: 12px;
  background: #eef6ff;
  border: 1px solid transparent;
  color: var(--c-accent);
}
.feature-title {
  margin: 0 0 8px;
  font-size: 15.5px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--c-text);
}
.feature-desc {
  margin: 0;
  font-size: 13.5px;
  line-height: 1.65;
  color: var(--c-text-secondary);
}

/* ===== 证据链 ===== */
.chain-section {
  border-top: 1px solid var(--c-hairline);
}
.chain-grid {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 18px;
}
.chain-card {
  padding: 22px;
  border: 1px solid var(--c-border);
  border-radius: 18px;
  background: var(--c-surface);
  box-shadow: var(--shadow-1);
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.chain-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.chain-token {
  display: inline-flex;
  align-items: center;
  min-height: 24px;
  padding: 0 8px;
  border: 1px solid var(--c-hairline);
  border-radius: 6px;
  background: var(--c-surface-subtle);
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11.5px;
  font-weight: 600;
  color: var(--c-accent);
}
.chain-index {
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  color: var(--c-text-muted);
}
.chain-title {
  margin: 0;
  font-size: 15.5px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--c-text);
}
.chain-desc {
  margin: 0;
  font-size: 13.5px;
  line-height: 1.65;
  color: var(--c-text-secondary);
}

/* ===== CTA：纸面浮卡 ===== */
.cta {
  position: relative;
  background: var(--c-bg);
  border-top: 1px solid var(--c-hairline);
  padding: 76px 28px;
  overflow: hidden;
}

.cta-inner {
  position: relative;
  max-width: 1080px;
  margin: 0 auto;
  padding: 44px 52px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 32px;
  border-radius: 24px;
  border: 1px solid var(--c-border);
  background: var(--c-surface);
  box-shadow: var(--shadow-2);
}
.cta-copy {
  min-width: 0;
}
.cta-title {
  margin: 0 0 8px;
  font-size: clamp(1.6rem, 2.8vw, 2rem);
  line-height: 1.2;
  letter-spacing: -0.025em;
  font-weight: 600;
  color: var(--c-text);
  text-wrap: balance;
}
.cta-desc {
  margin: 0;
  font-size: 15px;
  line-height: 1.6;
  color: var(--c-text-muted);
}
.btn-cta {
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  min-height: 48px;
  padding: 0 26px;
  border: none;
  border-radius: 999px;
  background: var(--c-accent);
  color: #fff;
  font-size: 15px;
  font-weight: 500;
  cursor: pointer;
  box-shadow: 0 1px 2px rgba(0, 113, 227, 0.28), inset 0 1px 0 rgba(255, 255, 255, 0.14);
  transition: background-color 0.15s, box-shadow 0.2s, transform 0.12s;
}
.btn-cta:hover {
  background: #0066cc;
  box-shadow: 0 4px 14px -4px rgba(0, 113, 227, 0.4), inset 0 1px 0 rgba(255, 255, 255, 0.14);
}
.btn-cta:active {
  background: var(--c-accent-strong);
  transform: scale(0.985);
}
.btn-cta:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

/* ===== 页脚 ===== */
.footer {
  border-top: 1px solid var(--c-hairline);
  background: var(--c-bg);
}
.footer-inner {
  max-width: 1080px;
  margin: 0 auto;
  padding: 26px 28px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
}
.footer-brand {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 13.5px;
  font-weight: 600;
  color: var(--c-text);
}
.footer-links {
  display: inline-flex;
  align-items: center;
  gap: 18px;
}
.footer-link {
  font-size: 12.5px;
  color: var(--c-text-muted);
  text-decoration: none;
  border-radius: 4px;
  transition: color 0.15s;
}
.footer-link:hover {
  color: var(--c-text);
  text-decoration: underline;
  text-underline-offset: 2px;
}
.footer-link:focus-visible {
  outline: 2px solid var(--c-accent);
  outline-offset: 2px;
}
.footer-copy {
  font-size: 12.5px;
  color: var(--c-text-muted);
}

@media (max-width: 1023px) {
  .hero-inner {
    grid-template-columns: minmax(0, 1fr);
    gap: 44px;
  }
  .hero-mock {
    max-width: 560px;
    width: 100%;
  }
  .facts-inner {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .features-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .chain-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .nav-anchors {
    display: none;
  }
}

@media (max-width: 767px) {
  .hero {
    padding: 44px 20px 60px;
  }
  .nav-inner {
    padding: 0 20px;
    min-height: 56px;
  }
  .btn-ghost,
  .btn-primary-sm {
    min-height: 44px;
  }
  .hero-title {
    font-size: clamp(2rem, 9vw, 2.6rem);
  }
  .hero-actions {
    flex-direction: column;
    align-items: stretch;
  }
  .btn-primary,
  .btn-outline {
    width: 100%;
  }
  .facts-inner {
    padding: 22px 20px;
    gap: 18px;
  }
  .steps-grid {
    grid-template-columns: minmax(0, 1fr);
  }
  .features-grid {
    grid-template-columns: minmax(0, 1fr);
  }
  .chain-grid {
    grid-template-columns: minmax(0, 1fr);
  }
  .section {
    padding: 60px 20px;
  }
  .cta {
    padding: 48px 20px;
  }
  .cta-inner {
    padding: 28px 22px;
    flex-direction: column;
    align-items: flex-start;
    border-radius: 20px;
  }
  .btn-cta {
    width: 100%;
  }
  .footer-inner {
    flex-direction: column;
    align-items: flex-start;
    padding: 24px 20px;
  }
  .mock-compare {
    grid-template-columns: minmax(0, 1fr);
    gap: 8px;
  }
  .mock-arrow {
    justify-self: center;
    transform: rotate(90deg);
  }
  .mock-head {
    flex-wrap: wrap;
  }
  .mock-dots {
    display: none;
  }
}

@media (prefers-reduced-motion: reduce) {
  .btn-ghost,
  .btn-primary-sm,
  .btn-primary,
  .btn-outline,
  .btn-cta {
    transition: none;
  }

  .mock-panel,
  .step-icon,
  .step-card.card-hover,
  .feature-card.card-hover {
    transition: none;
  }

  .hero-mock:hover .mock-panel,
  .step-card:hover .step-icon,
  .step-card.card-hover:hover,
  .feature-card.card-hover:hover {
    transform: none;
  }
}

/* ===== 暗色：只重定义令牌，扁平选择器 ===== */
html.dark .landing {
  --c-bg: #0b1220;
  --c-surface: #111c2e;
  --c-surface-subtle: #172033;
  --c-surface-2: #172033;
  --c-border: rgba(148, 163, 184, 0.18);
  --c-border-strong: rgba(148, 163, 184, 0.34);
  --c-hairline: rgba(148, 163, 184, 0.14);
  --c-text: #e2e8f0;
  --c-text-secondary: #cbd5e1;
  --c-text-muted: #94a3b8;
  --c-accent: #80c4ff;
  --c-accent-strong: #4da8ff;
  --c-success: #6ee7b7;
  --c-success-bg: rgba(4, 120, 87, 0.16);
  --c-warning: #fbbf24;
  --c-warning-bg: rgba(180, 83, 9, 0.16);
  --c-ink: #0f172a;
  --c-on-ink: #f8fafc;
}

html.dark .nav {
  background: var(--c-bg);
}

html.dark .brand-icon {
  background: #0071e3;
}

html.dark .btn-primary-sm {
  background: #0071e3;
  color: #fff;
}

html.dark .btn-primary-sm:hover {
  background: #0066cc;
}

html.dark .btn-primary {
  background: #0071e3;
  color: #fff;
}

html.dark .btn-primary:hover {
  background: #0066cc;
}

html.dark .btn-outline:hover {
  background: #1e293b;
  border-color: rgba(148, 163, 184, 0.5);
}

html.dark .hero-title-accent {
  color: #80c4ff;
}

html.dark .hero-badge {
  background: rgba(128, 196, 255, 0.12);
}

html.dark .hero-badge-dot {
  background: #80c4ff;
}

html.dark .mock-dots i {
  background: #3a4a63;
}

html.dark .mock-diff {
  border-color: rgba(251, 191, 36, 0.45);
}

html.dark .mock-ready {
  border-color: rgba(110, 231, 183, 0.35);
}

html.dark .mock-value-changed {
  border-color: rgba(251, 191, 36, 0.45);
}

html.dark .mock-intact {
  border-color: rgba(110, 231, 183, 0.35);
}

html.dark .mock-sources {
  color: #80c4ff;
}

html.dark .fact-icon,
html.dark .step-icon,
html.dark .feature-icon {
  background: rgba(128, 196, 255, 0.12);
}

html.dark .step-card:hover .step-icon {
  background: #0071e3;
  color: #fff;
}

/* 暗色下 --c-ink 与页面底色几乎同色（约 1.05:1），CTA 带改用纸面 + 边框分层 */
html.dark .cta {
  background: var(--c-surface);
  border-top: 1px solid var(--c-border);
}

html.dark .cta-inner {
  background: var(--c-surface-subtle);
  border-color: var(--c-border);
}

html.dark .cta-desc {
  color: #cbd5e1;
}

html.dark .btn-cta {
  background: #0071e3;
  color: #fff;
}

/* 悬停保持 #0071e3（对 #111c2e >3:1），用内描边给出状态，不再压暗到 2.6:1 */
html.dark .btn-cta:hover {
  background: #0071e3;
  box-shadow: inset 0 0 0 1px #b3dcff;
}
</style>
