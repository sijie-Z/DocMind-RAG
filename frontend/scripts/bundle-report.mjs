#!/usr/bin/env node
/**
 * 首屏体积报告 / 预算闸门（stdlib only，无新增依赖）。
 *
 * 数据源：dist/.vite/manifest.json（vite.config.mts 已开启 build.manifest）。
 * 算法：从 index.html（entry）出发，沿 manifest 的静态 imports 递归求闭包——
 * 即浏览器首屏真正要下载/执行的 JS，加上各 chunk 的 CSS；再用 node:zlib
 * 逐个 gzip（level 9）统计。index.html 中 <script>/<link modulepreload>/<link
 * rel=stylesheet> 显式引用的文件会并入首屏集合（保守口径），并打印差异。
 *
 * 用法：
 *   node scripts/bundle-report.mjs            # 只报告，预算不达标也返回 0
 *   node scripts/bundle-report.mjs --check    # 预算闸门：超标返回 1
 *
 * 预算（首屏，gzip）：
 *   - 首屏 JS           <= 350 KiB (358400 B)
 *   - 首屏 JS + CSS     <= 400 KiB (409600 B)
 */
import { existsSync, readFileSync } from 'node:fs'
import { dirname, join, relative } from 'node:path'
import { fileURLToPath } from 'node:url'
import { gzipSync } from 'node:zlib'

const HERE = dirname(fileURLToPath(import.meta.url))
const ROOT = join(HERE, '..')
const DIST = join(ROOT, 'dist')
const MANIFEST_PATH = join(DIST, '.vite', 'manifest.json')
const CHECK = process.argv.includes('--check')
const JS_BUDGET = 350 * 1024
const TOTAL_BUDGET = 400 * 1024

if (!existsSync(MANIFEST_PATH)) {
  console.error(`找不到 ${relative(ROOT, MANIFEST_PATH)}；请先运行 npm run build（已开启 build.manifest）。`)
  process.exit(2)
}

const manifest = JSON.parse(readFileSync(MANIFEST_PATH, 'utf8'))
const entryKey =
  Object.keys(manifest).find((key) => {
    const chunk = manifest[key]
    return chunk.isEntry && (chunk.src === 'index.html' || key === 'index.html')
  }) ?? 'index.html'

if (!manifest[entryKey]) {
  console.error(`manifest 中找不到入口 ${entryKey}`)
  process.exit(2)
}

const kb = (bytes) => (bytes / 1024).toFixed(1)
const fmt = (bytes) => bytes.toLocaleString('en-US')

const gzipCache = new Map()
function measure(relFile) {
  if (gzipCache.has(relFile)) return gzipCache.get(relFile)
  const abs = join(DIST, relFile)
  let buf
  try {
    buf = readFileSync(abs)
  } catch (err) {
    if (err?.code !== 'ENOENT') throw err
    const miss = { raw: 0, gzip: 0, missing: true }
    gzipCache.set(relFile, miss)
    return miss
  }
  const raw = buf.length
  const gzip = gzipSync(buf, { level: 9 }).length
  const result = { raw, gzip, missing: false }
  gzipCache.set(relFile, result)
  return result
}

// ---- 1) 入口静态闭包 ----
const visitedKeys = new Set()
const closureJs = new Map() // file -> manifest key
const closureCss = new Set()

function visit(key) {
  if (visitedKeys.has(key)) return
  visitedKeys.add(key)
  const chunk = manifest[key]
  if (!chunk) return
  if (chunk.file) closureJs.set(chunk.file, key)
  for (const css of chunk.css ?? []) closureCss.add(css)
  for (const asset of chunk.assets ?? []) {
    if (asset.endsWith('.css')) closureCss.add(asset)
  }
  for (const dep of chunk.imports ?? []) visit(dep)
}
visit(entryKey)

// ---- 2) index.html 显式引用（script / modulepreload / stylesheet）----
const htmlPath = join(DIST, 'index.html')
const html = existsSync(htmlPath) ? readFileSync(htmlPath, 'utf8') : ''
const htmlRefs = new Set()
for (const m of html.matchAll(/(?:src|href)="\/(assets\/[^"]+)"/g)) {
  htmlRefs.add(m[1])
  if (m[1].endsWith('.js')) closureJs.set(m[1], closureJs.get(m[1]) ?? '(index.html)')
  else if (m[1].endsWith('.css')) closureCss.add(m[1])
}
const closureSet = new Set([...closureJs.keys(), ...closureCss])
const closureOnly = [...closureSet].filter((f) => !htmlRefs.has(f)).sort()
const htmlOnly = [...htmlRefs].filter((f) => !closureSet.has(f)).sort()

// ---- 3) 汇总首屏 ----
let jsRaw = 0
let jsGzip = 0
for (const file of closureJs.keys()) {
  const m = measure(file)
  jsRaw += m.raw
  jsGzip += m.gzip
}
let cssRaw = 0
let cssGzip = 0
for (const file of closureCss) {
  const m = measure(file)
  cssRaw += m.raw
  cssGzip += m.gzip
}

// ---- 4) 全量 chunk Top N ----
const byFile = new Map()
for (const [key, chunk] of Object.entries(manifest)) {
  if (!chunk.file || !chunk.file.endsWith('.js')) continue
  if (!byFile.has(chunk.file)) {
    byFile.set(chunk.file, {
      file: chunk.file,
      key,
      origin: chunk.isEntry ? `entry:${chunk.src ?? key}` : key,
    })
  }
}
const chunks = [...byFile.values()]
  .map((c) => ({ ...c, ...measure(c.file) }))
  .sort((a, b) => b.gzip - a.gzip)

// ---- 输出 ----
console.log(`Bundle report — ${relative(process.cwd(), DIST)}  (entry: ${entryKey})\n`)

console.log('== First screen（入口静态闭包 + index.html 显式引用）==')
console.log(`  JS  : ${String(closureJs.size).padStart(3)} files  ${fmt(jsRaw).padStart(12)} B raw  ${fmt(jsGzip).padStart(10)} B gzip  (${kb(jsGzip)} KiB)`)
console.log(`  CSS : ${String(closureCss.size).padStart(3)} files  ${fmt(cssRaw).padStart(12)} B raw  ${fmt(cssGzip).padStart(10)} B gzip  (${kb(cssGzip)} KiB)`)
console.log(`  ALL : ${String(closureSet.size).padStart(3)} files  ${fmt(jsRaw + cssRaw).padStart(12)} B raw  ${fmt(jsGzip + cssGzip).padStart(10)} B gzip  (${kb(jsGzip + cssGzip)} KiB)`)

console.log('\n  首屏文件：')
for (const file of [...closureJs.keys()].sort()) {
  const m = measure(file)
  console.log(`    ${fmt(m.gzip).padStart(9)} B gz  ${fmt(m.raw).padStart(10)} B  ${file}`)
}
for (const file of [...closureCss].sort()) {
  const m = measure(file)
  console.log(`    ${fmt(m.gzip).padStart(9)} B gz  ${fmt(m.raw).padStart(10)} B  ${file}`)
}
if (closureOnly.length || htmlOnly.length) {
  console.log('\n  index.html 与 manifest 闭包差异：')
  for (const f of closureOnly) console.log(`    仅闭包（未 modulepreload）: ${f}`)
  for (const f of htmlOnly) console.log(`    仅 index.html 引用        : ${f}`)
}

console.log(`\n== Top 15 chunks by gzip ==`)
console.log(`  ${'gzip B'.padStart(9)}  ${'raw B'.padStart(10)}  first  file`)
for (const c of chunks.slice(0, 15)) {
  const first = closureSet.has(c.file) ? 'yes' : 'no '
  console.log(`  ${fmt(c.gzip).padStart(9)}  ${fmt(c.raw).padStart(10)}  ${first}    ${c.file}`)
  console.log(`  ${''.padStart(9)}  ${''.padStart(10)}         ↳ ${c.origin}${c.missing ? '  [missing]' : ''}`)
}

const jsOver = jsGzip > JS_BUDGET
const totalOver = jsGzip + cssGzip > TOTAL_BUDGET

// ---- 5) 完整性：闭包文件必须真实存在；PWA 预缓存必须恰好覆盖壳层 ----
const missingAssets = [...closureSet].filter((file) => measure(file).missing)
if (missingAssets.length) {
  console.log('\n== 完整性 FAIL ==')
  for (const file of missingAssets) console.log(`  manifest 引用了不存在的文件: ${file}`)
}

const swPath = join(DIST, 'sw.js')
let pwaProblems = []
if (!existsSync(swPath)) {
  pwaProblems.push('dist/sw.js 不存在（PWA 构建产物缺失）')
} else {
  const swSource = readFileSync(swPath, 'utf8')
  const precacheEntries = new Set(
    [...swSource.matchAll(/url:"([^"]+)"/g)].map((m) => m[1].replace(/^\//, '')),
  )
  const missingFromSw = [...closureSet].filter((file) => !precacheEntries.has(file))
  const extraRouteJs = [...precacheEntries].filter(
    (file) => file.startsWith('assets/') && file.endsWith('.js') && !closureSet.has(file),
  )
  if (missingFromSw.length) {
    pwaProblems.push(`壳层文件未进入 precache: ${missingFromSw.join(', ')}`)
  }
  if (extraRouteJs.length) {
    pwaProblems.push(`路由/非首屏 chunk 被过度预缓存: ${extraRouteJs.join(', ')}`)
  }
}
console.log('\n== PWA precache ==')
if (pwaProblems.length === 0) {
  console.log(`  OK：${closureSet.size} 个首屏文件全部在 sw.js 预缓存白名单内，且无路由 chunk 混入`)
} else {
  console.log('  FAIL')
  for (const problem of pwaProblems) console.log(`  - ${problem}`)
}

console.log('\n== Budget ==')
console.log(`  JS        ${fmt(jsGzip).padStart(10)} B / ${fmt(JS_BUDGET)} B (${kb(JS_BUDGET)} KiB)  ${jsOver ? 'FAIL' : 'OK'}`)
console.log(`  JS + CSS  ${fmt(jsGzip + cssGzip).padStart(10)} B / ${fmt(TOTAL_BUDGET)} B (${kb(TOTAL_BUDGET)} KiB)  ${totalOver ? 'FAIL' : 'OK'}`)

const hardFail = jsOver || totalOver || missingAssets.length > 0 || pwaProblems.length > 0
if (hardFail) {
  console.log('\n预算/完整性未达标。')
  if (CHECK) process.exit(1)
} else {
  console.log('\n预算达标。')
}
