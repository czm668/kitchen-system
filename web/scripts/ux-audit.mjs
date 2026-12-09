#!/usr/bin/env node
/**
 * 以人为本 · 前端体验契约静态体检（a11y 护栏）。
 *
 * 为什么需要它：可访问性靠「写代码时记得加 aria-label」是不够的——后续任何一次
 * 改动都可能悄悄漏掉。把「以人为本」变成可重复执行的机器护栏，才不会退化。
 *
 * 保守、低误报规则（只报确定的问题）：
 *   R1 纯图标按钮缺可访问名（<button> 内只有 <Icon>/<svg>，且无 aria-label / title）
 *   R2 <img> 缺 alt
 *   R3 role="img"（图表）缺 aria-label
 *
 * 用法：
 *   node scripts/ux-audit.mjs            # 打印报告（有违规退出码仍为 0）
 *   node scripts/ux-audit.mjs --strict   # 有违规则退出码 1（供 CI 卡关）
 */
import { readdirSync, readFileSync } from 'node:fs'
import { join, relative } from 'node:path'
import { fileURLToPath } from 'node:url'

const here = fileURLToPath(new URL('.', import.meta.url))
const SRC = join(here, '..', 'src')

function walk(dir) {
  const out = []
  for (const name of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, name.name)
    if (name.isDirectory()) out.push(...walk(full))
    else if (name.name.endsWith('.vue')) out.push(full)
  }
  return out
}

function lineOf(text, index) {
  return text.slice(0, index).split('\n').length
}

const issues = []
const files = walk(SRC)

for (const file of files) {
  const text = readFileSync(file, 'utf8')
  const rel = relative(SRC, file).replace(/\\/g, '/')

  // R1：纯图标按钮缺可访问名
  const buttonRe = /<button\b([^>]*)>([\s\S]*?)<\/button>/g
  let m
  while ((m = buttonRe.exec(text)) !== null) {
    const attrs = m[1]
    const inner = m[2]
    const hasName = /\baria-label\s*=|\btitle\s*=/.test(attrs)
    const onlyIcon = /<Icon\b/.test(inner) || /<svg\b/i.test(inner)
    const textContent = inner.replace(/<[^>]*>/g, '').replace(/&[^;]+;/g, '').trim()
    if (onlyIcon && textContent === '' && !hasName) {
      issues.push({ rel, line: lineOf(text, m.index), rule: 'R1',
        msg: '纯图标按钮缺 aria-label/title，读屏用户无法知道按钮作用' })
    }
  }

  // R2：img 缺 alt
  const imgRe = /<img\b([^>]*?)\/?>/g
  while ((m = imgRe.exec(text)) !== null) {
    if (!/\balt\s*=/.test(m[1])) {
      issues.push({ rel, line: lineOf(text, m.index), rule: 'R2', msg: '<img> 缺 alt' })
    }
  }

  // R3：role="img" 缺 aria-label
  const roleImgRe = /<([a-zA-Z][\w-]*)([^>]*\brole="img"[^>]*)>/g
  while ((m = roleImgRe.exec(text)) !== null) {
    if (!/\baria-label\s*=/.test(m[2])) {
      issues.push({ rel, line: lineOf(text, m.index), rule: 'R3',
        msg: 'role="img" 缺 aria-label，读屏用户拿不到图表结论' })
    }
  }
}

const byRule = issues.reduce((acc, it) => {
  acc[it.rule] = (acc[it.rule] || 0) + 1
  return acc
}, {})

console.log(`体验契约体检：扫描 ${files.length} 个 .vue，发现 ${issues.length} 处问题`)
if (issues.length) {
  for (const it of issues) console.log(`  [${it.rule}] ${it.rel}:${it.line}  ${it.msg}`)
  console.log('规则命中统计:', JSON.stringify(byRule))
} else {
  console.log('  ✅ 无 R1/R2/R3 违规')
}

if (process.argv.includes('--strict') && issues.length) process.exit(1)