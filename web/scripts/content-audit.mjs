#!/usr/bin/env node
/**
 * 内容体检：常显文案体量 + 属性文案 + 硬编码样式（供「文案减负 / token 化」量化对照）。
 *
 * 口径：
 *   - 常显中文：<template> 内【文本节点】里的中文字符（标签之间、去插值、去注释）。
 *     折叠进 InfoHint text="..." / title / aria-label 的文案会转入「属性」不再计入常显，
 *     因此该口径能真实反映「页面上一眼看到的字」减少量。
 *   - 属性中文：模板标签属性值（text/title/aria-label/placeholder…）里的中文字符。
 *   - 硬编码色值：style 块 + 模板中 #hex / rgb()/rgba()/hsl()（排除 var(--...)）。
 *
 * 用法：node scripts/content-audit.mjs [--json]
 */
import { readdirSync, readFileSync } from 'node:fs'
import { join, relative } from 'node:path'
import { fileURLToPath } from 'node:url'

const here = fileURLToPath(new URL('.', import.meta.url))
const SRC = join(here, '..', 'src')
const HAN = /[\u4e00-\u9fff]/g
const countHan = (s) => (s.match(HAN) || []).length

function walk(dir) {
  const out = []
  for (const name of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, name.name)
    if (name.isDirectory()) out.push(...walk(full))
    else if (name.name.endsWith('.vue') || name.name.endsWith('.js')) out.push(full)
  }
  return out
}

const rows = []
let sumVisible = 0, sumAttr = 0, sumHex = 0
for (const file of walk(SRC)) {
  const raw = readFileSync(file, 'utf8')
  const rel = relative(SRC, file).replace(/\\/g, '/')
  const tplM = raw.match(/<template>([\s\S]*)<\/template>/)
  const tpl = tplM ? tplM[1] : ''
  const sty = (raw.match(/<style[^>]*>[\s\S]*?<\/style>/g) || []).join('\n')
  const scrM = raw.match(/<script[^>]*>([\s\S]*?)<\/script>/)
  const scr = scrM ? scrM[1] : ''

  // 常显：去插值、去注释后，标签之间即文本节点
  const clean = tpl.replace(/\{\{[\s\S]*?\}\}/g, ' ').replace(/<!--[\s\S]*?-->/g, ' ')
  const visible = countHan(clean.split(/<[^>]+>/).join(''))
  // 属性文案：所有标签属性值里的中文
  let attr = 0
  for (const tag of clean.match(/<[^>]+>/g) || []) {
    for (const a of tag.match(/=\s*"[^"]*"/g) || []) attr += countHan(a)
  }
  // script 提示中文（仅参考，不计入常显）
  const hint = countHan(scr)
  // 硬编码色值
  const colorRe = /#(?:[0-9a-fA-F]{3,8})\b|(?:rgba?|hsla?)\([^)]*\)/g
  const hex = ((sty + tpl).match(colorRe) || []).length
  // 手搓白色高光 rgba(255,255,255)：材质系统覆盖的反向指标（组件层应为 0）
  const white = ((sty + tpl).match(/rgba?\(255,\s*255,\s*255/g) || []).length

  if (visible || attr || hint || hex || white) {
    rows.push({ rel, visible, attr, hint, hex, white })
    sumVisible += visible; sumAttr += attr; sumHex += hex
  }
}

const sumWhite = rows.reduce((a, r) => a + (r.white || 0), 0)

if (process.argv.includes('--json')) {
  console.log(JSON.stringify({ rows, sumVisible, sumAttr, sumHex, sumWhite }, null, 2))
} else {
  rows.sort((a, b) => b.visible - a.visible)
  console.log('文件'.padEnd(42), '常显中文', '属性中文', '提示中文', '硬编码色', '白高光')
  for (const r of rows) {
    console.log(r.rel.padEnd(42), String(r.visible).padStart(7), String(r.attr).padStart(8),
      String(r.hint).padStart(8), String(r.hex).padStart(8), String(r.white || 0).padStart(6))
  }
  console.log('-'.repeat(82))
  console.log('合计: 常显中文', sumVisible, '| 属性中文', sumAttr, '| 硬编码色值', sumHex, '| 白高光', sumWhite)
}