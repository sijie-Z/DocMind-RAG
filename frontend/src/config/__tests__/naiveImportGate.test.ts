/**
 * 批次 52 门禁回归（变异缺口 m8）：
 * `scripts/check-naive-imports.mjs` 必须同时守护
 * 1) 每个 SFC/脚本的 n- 组件都有本地导入；
 * 2) **禁止全局注册** `app.use(naive)`——扫描范围必须包含 `src/main.ts` 这类
 *    TS 注册入口，而不只是 src 目录下的 .vue 文件。
 *
 * 若把 `import naive from 'naive-ui'; app.use(naive)` 加回 main.ts，本文件与
 * `npm run check:naive-imports` 都必须变红。
 */
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, it } from 'vitest'

import {
  exitCodeFor,
  scanSourceDir,
  scanSources,
} from '../../../scripts/check-naive-imports.mjs'

const REAL_SRC = join(process.cwd(), 'src')

const APP_VUE_CLEAN = `<template>
  <n-config-provider><n-message-provider><slot /></n-message-provider></n-config-provider>
</template>
<script setup lang="ts">
import { NConfigProvider, NMessageProvider } from 'naive-ui'
</script>`

const MAIN_TS_CLEAN = `import { createApp } from 'vue'
import App from './App.vue'
const app = createApp(App)
app.mount('#app')`

function cleanEntries() {
  return [
    { path: 'src/main.ts', content: MAIN_TS_CLEAN },
    { path: 'src/App.vue', content: APP_VUE_CLEAN },
  ]
}

describe('naive-ui 按需导入门禁', () => {
  it('干净入口（本地导入 + 无全局注册）通过', () => {
    const result = scanSources(cleanEntries())
    expect(result.globalRegistrationProblems).toEqual([])
    expect(exitCodeFor(result)).toBe(0)
  })

  it('把 app.use(naive) 加回 main.ts → 门禁必须失败', () => {
    const result = scanSources([
      {
        path: 'src/main.ts',
        content: `import naive from 'naive-ui'
import { createApp } from 'vue'
import App from './App.vue'
const app = createApp(App)
app.use(naive)
app.mount('#app')`,
      },
      { path: 'src/App.vue', content: APP_VUE_CLEAN },
    ])

    expect(result.globalRegistrationProblems.length).toBeGreaterThan(0)
    expect(result.globalRegistrationProblems[0].file).toBe('src/main.ts')
    expect(exitCodeFor(result)).toBe(1)
  })

  it('命名空间别名注册（import * as Naive; app.use(Naive)）同样失败', () => {
    const result = scanSources([
      {
        path: 'src/main.ts',
        content: `import * as Naive from 'naive-ui'\nconst app = { use: () => {} }\napp.use(Naive)`,
      },
    ])
    expect(result.globalRegistrationProblems.length).toBeGreaterThan(0)
    expect(exitCodeFor(result)).toBe(1)
  })

  it('即使默认导入被移走，字面 app.use(naive) 也被拦截', () => {
    const result = scanSources([{ path: 'src/bootstrap.ts', content: 'app.use(naive)' }])
    expect(result.globalRegistrationProblems.length).toBeGreaterThan(0)
    expect(exitCodeFor(result)).toBe(1)
  })

  it('n- 组件缺失本地导入仍然失败（原契约不回归）', () => {
    const result = scanSources([
      {
        path: 'src/components/Broken.vue',
        content: '<template><n-button>ok</n-button></template><script setup lang="ts"></script>',
      },
    ])
    expect(result.problems).toHaveLength(1)
    expect(exitCodeFor(result)).toBe(1)
  })

  it(
    '真实源码树通过，且扫描集合包含 main.ts（不只是 .vue）',
    () => {
      const result = scanSourceDir(REAL_SRC)

      expect(result.scannedPaths).toContain('main.ts')
      expect(result.scannedPaths.some((file) => file.endsWith('.vue'))).toBe(true)
      expect(result.globalRegistrationProblems).toEqual([])
      expect(result.problems).toEqual([])
      expect(result.providerWarnings).toEqual([])
      expect(exitCodeFor(result)).toBe(0)
    },
    30_000,
  )

  it('真实 main.ts 不含 naive-ui 全局注册', () => {
    const mainTs = readFileSync(join(REAL_SRC, 'main.ts'), 'utf8')
    expect(mainTs).not.toMatch(/from\s*['"]naive-ui['"]/)
    expect(mainTs).not.toMatch(/\.use\s*\(\s*naive\s*[,)]/)
  })
})
