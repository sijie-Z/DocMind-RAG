#!/usr/bin/env node
/**
 * 校验 naive-ui「按需本地导入」契约（批次 52）。
 *
 * 两条契约：
 * 1. 每个使用 `<n-xxx>`（或脚本里 h('n-xxx') / <component :is="'n-xxx'">）的
 *    文件，必须在该文件内从 'naive-ui' 具名导入对应组件（NButton 等），或由
 *    本地定义/其它 import 提供绑定——否则首屏会退回隐式全局解析；
 * 2. **禁止全局注册**：`app.use(naive)` / `import naive from 'naive-ui'` 会把
 *    整个 naive-ui 拉回首屏（批次 52 的性能修复根因）。扫描范围包含 `.vue`
 *    与 `.ts/.js` 注册入口（`src/main.ts` 等），不只是 SFC。
 *
 * 用法：node scripts/check-naive-imports.mjs [--json] [--src DIR]
 * 退出码：任一条契约被破坏时为 1，否则为 0。
 */
import { readdirSync, readFileSync, statSync } from 'node:fs'
import { dirname, join, relative } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const HERE = dirname(fileURLToPath(import.meta.url))
export const DEFAULT_SRC = join(HERE, '..', 'src')
const SCAN_EXTENSIONS = ['.vue', '.ts', '.js', '.mjs']
const SKIP_DIRS = new Set(['__tests__', 'node_modules', 'dist', '.git', 'coverage'])

function walk(dir, extensions) {
  const out = []
  for (const name of readdirSync(dir)) {
    if (SKIP_DIRS.has(name)) continue
    const full = join(dir, name)
    const st = statSync(full)
    if (st.isDirectory()) {
      out.push(...walk(full, extensions))
      continue
    }
    if (name.endsWith('.d.ts')) continue
    if (extensions.some((ext) => name.endsWith(ext))) out.push(full)
  }
  return out
}

/** 从 'naive-ui' 的具名导入中收集绑定名（处理 type 前缀与 as 别名）。 */
function collectNaiveImports(src) {
  const ids = new Set()
  for (const m of src.matchAll(/import\s*\{([\s\S]*?)\}\s*from\s*['"]naive-ui['"]/g)) {
    for (const raw of m[1].split(',')) {
      let piece = raw.trim()
      if (!piece) continue
      piece = piece.replace(/^type\s+/, '')
      const alias = piece.match(/\bas\s+([A-Za-z0-9_$]+)$/)
      ids.add(alias ? alias[1] : piece)
    }
  }
  return ids
}

/** 收集文件内所有 import 绑定与本地声明（任何来源都算「有定义」）。 */
function collectLocalBindings(src) {
  const ids = new Set()
  for (const m of src.matchAll(/import\s+(?!type\b)([\s\S]*?)\s+from\s+['"][^'"]+['"]/g)) {
    const clause = m[1].trim()
    const braces = clause.match(/\{([\s\S]*?)\}/)
    if (braces) {
      for (const raw of braces[1].split(',')) {
        let piece = raw.trim().replace(/^type\s+/, '')
        if (!piece) continue
        const alias = piece.match(/\bas\s+([A-Za-z0-9_$]+)$/)
        ids.add(alias ? alias[1] : piece)
      }
    }
    const ns = clause.match(/\*\s+as\s+([A-Za-z0-9_$]+)/)
    if (ns) ids.add(ns[1])
    const def = clause.match(/^([A-Za-z0-9_$]+)/)
    if (def && !clause.startsWith('{') && !clause.startsWith('*')) ids.add(def[1])
  }
  for (const m of src.matchAll(/(?:const|let|var|function|class)\s+([A-Za-z0-9_$]+)/g)) {
    ids.add(m[1])
  }
  // components: { NButton, 'n-button': Foo }
  for (const m of src.matchAll(/components\s*:\s*\{([\s\S]*?)\}/g)) {
    for (const raw of m[1].split(',')) {
      const piece = raw.trim().replace(/^['"]|['"]/g, '')
      if (piece) ids.add(piece.split(':')[0].trim())
    }
  }
  return ids
}

/** 模板标签 + 脚本内字符串引用的 n- 组件名。 */
function collectUsedComponents(src) {
  const used = new Map() // tag -> locations
  const add = (tag, where) => {
    if (!used.has(tag)) used.set(tag, new Set())
    used.get(tag).add(where)
  }
  for (const m of src.matchAll(/<n-([a-z][a-z0-9-]*)/g)) add(`n-${m[1]}`, 'template')
  // 脚本里动态引用：h('n-tooltip', …) / resolveComponent('n-icon')
  for (const m of src.matchAll(/\b(?:h|resolveComponent)\(\s*['"](n-[a-z][a-z0-9-]*)['"]/g)) {
    add(m[1], 'script')
  }
  // <component :is="'n-xxx'"> / :is="'n-xxx'"
  for (const m of src.matchAll(/:is\s*=\s*["']'?(n-[a-z][a-z0-9-]*)'?["']/g)) {
    add(m[1], 'template')
  }
  return used
}

/** 全局 naive 注册检测：默认/命名空间导入后 .use(...) 即视为全局注册。 */
function collectGlobalNaiveRegistrations(src) {
  const globalNames = new Set()
  for (const m of src.matchAll(
    /import\s+([A-Za-z_$][\w$]*)\s*(?:,\s*\{[\s\S]*?\})?\s+from\s*['"]naive-ui['"]/g,
  )) {
    globalNames.add(m[1])
  }
  for (const m of src.matchAll(
    /import\s+\*\s+as\s+([A-Za-z_$][\w$]*)\s+from\s*['"]naive-ui['"]/g,
  )) {
    globalNames.add(m[1])
  }
  const problems = new Set()
  for (const m of src.matchAll(/\.use\s*\(\s*([A-Za-z_$][\w$]*)/g)) {
    if (globalNames.has(m[1])) {
      problems.add(
        `检测到 app.use(${m[1]})：naive-ui 被全局注册，首屏会重新加载整个组件库（应按需本地导入）`,
      )
    }
  }
  // 即使默认导入被拆分/移动，典型字面写法也必须拦截；已有导入级命中时不重复报。
  if (
    problems.size === 0 &&
    /(?:app|createApp\([^)]*\))\s*\.use\s*\(\s*naive\s*[,)]/.test(src)
  ) {
    problems.add('检测到 app.use(naive)：禁止全局注册 naive-ui')
  }
  return [...problems]
}

function camelize(name) {
  return name.replace(/-([a-z])/g, (_, c) => c.toUpperCase())
}

function pascalize(name) {
  const c = camelize(name)
  return c.charAt(0).toUpperCase() + c.slice(1)
}

/**
 * 纯扫描入口：entries = [{ path, content }]（path 为相对 POSIX 路径）。
 * 返回结构化结果，CLI 与 Vitest 门禁共用同一实现。
 */
export function scanSources(entries) {
  const problems = []
  const globalRegistrationProblems = []
  let checkedRefs = 0

  for (const entry of entries) {
    const src = entry.content
    const used = collectUsedComponents(src)
    if (used.size > 0) {
      const naive = collectNaiveImports(src)
      const local = collectLocalBindings(src)
      const missing = []
      for (const [tag, where] of used) {
        checkedRefs++
        const candidates = [tag, camelize(tag), pascalize(tag)]
        const ok = candidates.some((id) => naive.has(id) || local.has(id))
        if (!ok) missing.push({ tag, where: [...where].join('+') })
      }
      if (missing.length) {
        problems.push({
          file: entry.path,
          missing: missing.sort((a, b) => a.tag.localeCompare(b.tag)),
        })
      }
    }
    for (const problem of collectGlobalNaiveRegistrations(src)) {
      globalRegistrationProblems.push({ file: entry.path, message: problem })
    }
  }

  // App.vue 必须提供 useMessage/useDialog/useNotification 对应的 provider
  const appEntry = entries.find((entry) => /(^|\/)App\.vue$/.test(entry.path))
  const appSrc = appEntry?.content ?? ''
  const providerChecks = [
    ['useMessage', 'n-message-provider'],
    ['useDialog', 'n-dialog-provider'],
    ['useNotification', 'n-notification-provider'],
  ]
  const providerWarnings = []
  for (const [hook, provider] of providerChecks) {
    const hookUsed = entries.some(
      (entry) => !/(^|\/)App\.vue$/.test(entry.path) && new RegExp(`\\b${hook}\\b`).test(entry.content),
    )
    if (hookUsed && !appSrc.includes(`<${provider}`)) {
      providerWarnings.push(`${hook}() 被使用，但 App.vue 未挂载 <${provider}>`)
    }
  }

  return {
    checkedFiles: entries.length,
    checkedRefs,
    problems,
    providerWarnings,
    globalRegistrationProblems,
    scannedPaths: entries.map((entry) => entry.path),
  }
}

/** 读取真实源码目录并扫描（CLI 默认入口）。 */
export function scanSourceDir(dir = DEFAULT_SRC) {
  const files = walk(dir, SCAN_EXTENSIONS)
  const entries = files.map((file) => ({
    path: relative(dir, file).replace(/\\/g, '/'),
    content: readFileSync(file, 'utf8'),
  }))
  return scanSources(entries)
}

/** 门禁退出码：任一问题（含全局注册）即为 1。 */
export function exitCodeFor(result) {
  return result.problems.length > 0 ||
    result.providerWarnings.length > 0 ||
    result.globalRegistrationProblems.length > 0
    ? 1
    : 0
}

function runCli() {
  const argv = process.argv.slice(2)
  const json = argv.includes('--json')
  let src = DEFAULT_SRC
  const srcFlagIndex = argv.indexOf('--src')
  if (srcFlagIndex >= 0 && argv[srcFlagIndex + 1]) src = argv[srcFlagIndex + 1]
  const srcEq = argv.find((arg) => arg.startsWith('--src='))
  if (srcEq) src = srcEq.slice('--src='.length)

  const result = scanSourceDir(src)

  if (json) {
    console.log(JSON.stringify(result, null, 2))
  } else {
    console.log(
      `naive-ui 按需导入检查：${result.checkedFiles} 个源码文件，${result.checkedRefs} 处组件引用`,
    )
    if (result.problems.length === 0) {
      console.log('OK：所有 n- 组件均有本地导入/定义。')
    } else {
      console.log(`\n发现 ${result.problems.length} 个文件存在未导入的 n- 组件：`)
      for (const problem of result.problems) {
        console.log(`  ${problem.file}`)
        for (const missing of problem.missing) {
          console.log(`    - ${missing.tag} (${missing.where})`)
        }
      }
    }
    if (result.globalRegistrationProblems.length === 0) {
      console.log('OK：未发现 app.use(naive) / naive-ui 全局注册。')
    } else {
      console.log('\n发现禁止的 naive-ui 全局注册：')
      for (const problem of result.globalRegistrationProblems) {
        console.log(`  ${problem.file}: ${problem.message}`)
      }
    }
    for (const warning of result.providerWarnings) console.log(`警告：${warning}`)
  }

  process.exit(exitCodeFor(result))
}

const invokedPath = process.argv[1] ? pathToFileURL(process.argv[1]).href : ''
if (import.meta.url === invokedPath) runCli()
