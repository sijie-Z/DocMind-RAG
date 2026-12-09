#!/usr/bin/env node
/**
 * 校验 naive-ui 组件「按需本地导入」契约。
 *
 * 背景：批次 52 移除了 `app.use(naive)` 全局注册（首屏瘦身）。此后每个在模板里
 * 使用 `<n-xxx>`（或脚本里 h('n-xxx') / <component :is="'n-xxx'">）的 SFC，
 * 必须在自己的 <script> 中从 'naive-ui' 导入对应组件（NButton 等 PascalCase
 * 即可被 <n-button> 解析），或由本地定义/其它 import 提供绑定。
 *
 * 用法：node scripts/check-naive-imports.mjs [--json]
 * 退出码：存在未导入引用时为 1，否则为 0。
 */
import { readdirSync, readFileSync, statSync } from 'node:fs'
import { dirname, join, relative } from 'node:path'
import { fileURLToPath } from 'node:url'

const HERE = dirname(fileURLToPath(import.meta.url))
const ROOT = join(HERE, '..', 'src')
const JSON_OUT = process.argv.includes('--json')

function walk(dir) {
  const out = []
  for (const name of readdirSync(dir)) {
    if (name === '__tests__' || name === 'node_modules') continue
    const full = join(dir, name)
    const st = statSync(full)
    if (st.isDirectory()) out.push(...walk(full))
    else if (name.endsWith('.vue')) out.push(full)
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

function camelize(name) {
  return name.replace(/-([a-z])/g, (_, c) => c.toUpperCase())
}

function pascalize(name) {
  const c = camelize(name)
  return c.charAt(0).toUpperCase() + c.slice(1)
}

const files = walk(ROOT)
const problems = []
let checkedRefs = 0

for (const file of files) {
  const src = readFileSync(file, 'utf8')
  const used = collectUsedComponents(src)
  if (used.size === 0) continue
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
      file: relative(ROOT, file).replace(/\\/g, '/'),
      missing: missing.sort((a, b) => a.tag.localeCompare(b.tag)),
    })
  }
}

// App.vue 必须提供 useMessage/useDialog/useNotification 对应的 provider
const appSrc = readFileSync(join(ROOT, 'App.vue'), 'utf8')
const providerChecks = [
  ['useMessage', 'n-message-provider'],
  ['useDialog', 'n-dialog-provider'],
  ['useNotification', 'n-notification-provider'],
]
const providerWarnings = []
for (const [hook, provider] of providerChecks) {
  const hookUsed = files.some(
    (f) => !f.endsWith('App.vue') && new RegExp(`\\b${hook}\\b`).test(readFileSync(f, 'utf8')),
  )
  if (hookUsed && !appSrc.includes(`<${provider}`)) {
    providerWarnings.push(`${hook}() 被使用，但 App.vue 未挂载 <${provider}>`)
  }
}

if (JSON_OUT) {
  console.log(JSON.stringify({ checkedFiles: files.length, checkedRefs, problems, providerWarnings }, null, 2))
} else {
  console.log(`naive-ui 本地导入检查：${files.length} 个 SFC，${checkedRefs} 处组件引用`)
  if (problems.length === 0) {
    console.log('OK：所有 n- 组件均有本地导入/定义。')
  } else {
    console.log(`\n发现 ${problems.length} 个文件存在未导入的 n- 组件：`)
    for (const p of problems) {
      console.log(`  ${p.file}`)
      for (const m of p.missing) console.log(`    - ${m.tag} (${m.where})`)
    }
  }
  for (const w of providerWarnings) console.log(`警告：${w}`)
}

if (problems.length > 0 || providerWarnings.length > 0) process.exit(1)
