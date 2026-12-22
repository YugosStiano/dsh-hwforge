// Project scaffold, KiCad CLI discovery, and ERC/DRC report parsing.
import { execFile } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { readFileSync, writeFileSync } from 'node:fs'
import { copyFile, mkdir, readFile } from 'node:fs/promises'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import {
  appendEvent, exists, listDir, nowIso, readJsonOr, writeJsonAtomic, writeTextAtomic,
} from './util.js'

const HERE = dirname(fileURLToPath(import.meta.url))
const BUNDLE_ROOT = join(HERE, '..')
const TEMPLATE_SCH = join(BUNDLE_ROOT, 'templates', 'top.kicad_sch')

export const MEMORY_FILES = [
  '00-requirements.md',
  '01-solution.md',
  '02-selection.md',
  '03-bom.json',
  '04-block-diagram.md',
  '05-review-log.md',
]

const MEMORY_TEMPLATES = {
  '00-requirements.md': `# 需求

## 功能
（要做成什么、给谁用、关键指标）

## 接口与电气
（输入电源范围、对外接口、通信总线、隔离要求）

## 环境与机械
（温度、尺寸、安装方式、连接器位置）

## 约束与取舍
（成本、供货、认证、禁选器件）
`,
  '01-solution.md': `# 总体方案

## 框图说明
（模块划分、信号/电源流向；框图文件见 04-block-diagram.md）

## 电源树
| 轨 | 电压 | 电流 | 来源 | 用途 |
|---|---|---|---|---|

## 关键接口
（电平、速率、保护）

## 风险与备选
`,
  '02-selection.md': `# 选型

| 位号 | 型号 | 作用 | 关键参数 | 封装 | 备选 | 理由 |
|---|---|---|---|---|---|---|
`,
  '03-bom.json': `{
  "schema": "hwforge/bom@1",
  "items": []
}
`,
  '04-block-diagram.md': `# 框图

用 Mermaid 或 ASCII 画模块与流向；每个单元对应一个原理图 sheet。

\`\`\`mermaid
flowchart LR
  IN[输入保护] --> DCDC[DC-DC] --> MCU[MCU]
\`\`\`
`,
  '05-review-log.md': `# 评审记录

| 日期 | 阶段 | 结论 | 待办 |
|---|---|---|---|
`,
}

/** Locate kicad-cli.exe: explicit config, env, then common install locations. */
export async function findKicadCli(configured) {
  const candidates = []
  if (configured) candidates.push(configured)
  if (process.env.KICAD_CLI) candidates.push(process.env.KICAD_CLI)
  for (const drive of ['C:', 'D:', 'E:']) {
    for (const version of ['10.0', '9.0']) {
      candidates.push(`${drive}\\Program Files\\KiCad\\${version}\\bin\\kicad-cli.exe`)
    }
  }
  for (const candidate of candidates) {
    if (await exists(candidate)) return candidate
  }
  // Bare-name fallback: resolve the executable through PATH instead of assuming it exists.
  for (const dir of (process.env.PATH ?? '').split(';')) {
    if (!dir) continue
    const candidate = `${dir.replace(/\+$/, '')}\\kicad-cli.exe`
    if (await exists(candidate)) return candidate
  }
  return null
}

/** Run kicad-cli and return its exit code plus captured streams (never throws on non-zero). */
export function runKicadCli(cli, args, { timeoutMs = 120_000 } = {}) {
  return new Promise((resolvePromise) => {
    execFile(cli, args, { timeout: timeoutMs, windowsHide: true, maxBuffer: 8 * 1024 * 1024 }, (error, stdout, stderr) => {
      resolvePromise({
        code: error && typeof error.code === 'number' ? error.code : error ? -1 : 0,
        stdout: String(stdout ?? ''),
        stderr: String(stderr ?? ''),
        message: error?.message ?? null,
      })
    })
  })
}

export function summarizeErc(report) {
  const sheets = Array.isArray(report.sheets) ? report.sheets : []
  const violations = sheets.flatMap((s) => (s.violations ?? []).map((v) => ({ sheet: s.path, ...v })))
  const bySeverity = {}
  for (const v of violations) bySeverity[v.severity] = (bySeverity[v.severity] ?? 0) + 1
  return {
    kicadVersion: report.kicad_version ?? null,
    violations: violations.length,
    bySeverity,
    items: violations.slice(0, 20).map((v) => ({ severity: v.severity, type: v.type, description: v.description, sheet: v.sheet })),
  }
}

export function summarizeDrc(report) {
  const violations = Array.isArray(report.violations) ? report.violations : []
  const unconnected = Array.isArray(report.unconnected_items) ? report.unconnected_items : []
  const bySeverity = {}
  for (const v of violations) bySeverity[v.severity] = (bySeverity[v.severity] ?? 0) + 1
  return {
    kicadVersion: report.kicad_version ?? null,
    violations: violations.length,
    unconnected: unconnected.length,
    bySeverity,
    items: violations.slice(0, 20).map((v) => ({ severity: v.severity, type: v.type, description: v.description })),
  }
}

function freshSchematic(source) {
  return source.replace(/\(uuid "[0-9a-fA-F-]{36}"\)/, `(uuid "${randomUUID()}")`)
}

/** Extract the root schematic's uuid so sheet instances can point at it. */
function rootUuid(text) {
  const match = text.match(/\(uuid "([0-9a-fA-F-]{36})"\)/)
  return match ? match[1] : null
}

/**
 * Insert one hierarchical `(sheet ...)` per unit into the root schematic.
 * Returns the list of sheet files actually inserted (already-referenced ones are skipped).
 */
export function insertSheets(target, units, project, step = { x: 45, y: 35 }) {
  const text = readFileSync(target, 'utf8')
  const uuid = rootUuid(text)
  if (!uuid) throw new Error('根原理图缺少 uuid')

  const referenced = new Set([...text.matchAll(/\(property "Sheetfile" "([^"]+)"/g)].map((m) => m[1]))
  const blocks = []
  let page = 2
  for (const [index, unit] of units.entries()) {
    const sheetFile = unit.sheet ?? `units/${unit.id}.kicad_sch`
    if (referenced.has(sheetFile)) {
      page += 1
      continue
    }
    const column = index % 3
    const row = Math.floor(index / 3)
    const x = 40 + column * step.x
    const y = 40 + row * step.y
    const name = `${unit.id ?? ''} ${unit.title ?? ''}`.trim()
    const body = [
      '\t(sheet',
      `\t\t(at ${x} ${y})`,
      `\t\t(size ${step.x - 10} ${step.y - 15})`,
      '\t\t(fields_autoplaced yes)',
      '\t\t(stroke',
      '\t\t\t(width 0.1524)',
      '\t\t\t(type solid)',
      '\t\t)',
      '\t\t(fill',
      '\t\t\t(color 0 0 0 0.0000)',
      '\t\t)',
      `\t\t(uuid "${randomUUID()}")`,
      `\t\t(property "Sheetname" ${JSON.stringify(name)}`,
      `\t\t\t(at ${x} ${y - 0.8} 0)`,
      '\t\t\t(effects',
      '\t\t\t\t(font',
      '\t\t\t\t\t(size 1.27 1.27)',
      '\t\t\t\t)',
      '\t\t\t\t(justify left bottom)',
      '\t\t\t)',
      '\t\t)',
      `\t\t(property "Sheetfile" ${JSON.stringify(sheetFile)}`,
      `\t\t\t(at ${x} ${y + step.y - 14.2} 0)`,
      '\t\t\t(effects',
      '\t\t\t\t(font',
      '\t\t\t\t\t(size 1.27 1.27)',
      '\t\t\t\t)',
      '\t\t\t\t(justify left top)',
      '\t\t\t)',
      '\t\t)',
      '\t\t(instances',
      `\t\t\t(project ${JSON.stringify(project)}`,
      `\t\t\t\t(path "/${uuid}"`,
      `\t\t\t\t\t(page "${page}")`,
      '\t\t\t\t)',
      '\t\t\t)',
      '\t\t)',
      '\t)',
    ].join('\n')
    blocks.push(body)
    page += 1
  }

  if (blocks.length === 0) return []
  const cut = text.lastIndexOf(')')
  const next = `${text.slice(0, cut)}${blocks.join('\n')}\n${text.slice(cut)}`
  writeFileSync(target, next, 'utf8')
  return blocks.length
}

/** Create the hw/ skeleton, memory files, and a KiCad-10-compatible top schematic. */
export async function createProject(root, { name, units = [], kicadVersion = '10.0.0', existingSchematic = null } = {}) {
  if (!name) throw new Error('name 不能为空')
  const created = []
  for (const dir of ['hw', 'hw/memory', 'hw/units', 'hw/pcb', 'hw/tasks', 'hw/events', 'hw/backup']) {
    await mkdir(join(root, dir), { recursive: true })
  }

  for (const file of MEMORY_FILES) {
    const target = join(root, 'hw', 'memory', file)
    if (!(await exists(target))) {
      await writeTextAtomic(target, MEMORY_TEMPLATES[file])
      created.push(`hw/memory/${file}`)
    }
  }

  const unitRows = units.map((unit, index) => ({
    id: unit.id ?? `U${index + 1}`,
    title: unit.title ?? `单元 ${index + 1}`,
    sheet: unit.sheet ?? (existingSchematic || `units/U${index + 1}.kicad_sch`),
    status: 'draft',
  }))

  const hw = {
    schema: 'hwforge/project@1',
    name,
    kicad: { version: kicadVersion, project: `${name}.kicad_pro`, sch: existingSchematic || `${name}.kicad_sch` },
    workflow: { step: 1, status: 'requirements' },
    binding: null,
    units: unitRows,
    pcb: { file: `${name}.kicad_pcb`, layers: 2, stackup: 'sig-gnd' },
    createdAt: nowIso(),
  }
  const hwFile = join(root, 'hw', 'hw.json')
  if (!(await exists(hwFile))) {
    await writeJsonAtomic(hwFile, hw)
    created.push('hw/hw.json')
  }

  for (const unit of unitRows) {
    const dir = join(root, 'hw', 'units', `${unit.id}_${unit.title}`.replace(/[\\/:*?"<>|\s]+/g, '_'))
    await mkdir(dir, { recursive: true })
    const unitFile = join(dir, 'unit.json')
    if (!(await exists(unitFile))) {
      await writeJsonAtomic(unitFile, {
        schema: 'hwforge/unit@1',
        id: unit.id,
        title: unit.title,
        sheetPath: `/${unit.id}`,
        keyParts: [],
        nets: [],
        criticalSignals: [],
        loops: [],
        powerPins: [],
        prompt: { version: 0, file: 'prompt.md', hash: null },
        status: 'draft',
        history: [],
      })
      await writeTextAtomic(join(dir, 'prompt.md'), `# ${unit.id} ${unit.title} 提示词 v0\n\n（待标注后由 hw_sch 侧生成）\n`)
      created.push(`hw/units/${unit.id}/unit.json`)
    }
  }

  const schematic = join(root, existingSchematic || `${name}.kicad_sch`)
  if (!existingSchematic && !(await exists(schematic))) {
    const template = await readFile(TEMPLATE_SCH, 'utf8')
    await writeTextAtomic(schematic, freshSchematic(template))
    created.push(`${name}.kicad_sch`)
  }

  // One blank sheet per unit so the paths recorded in hw.json really exist.
  // An existing flat project keeps its own schematic: no extra sheets, no hierarchy.
  for (const unit of existingSchematic ? [] : unitRows) {
    const sheetFile = join(root, unit.sheet)
    if (!(await exists(sheetFile))) {
      await writeTextAtomic(sheetFile, freshSchematic(await readFile(TEMPLATE_SCH, 'utf8')))
      created.push(unit.sheet)
    }
  }

  const layoutFile = join(root, 'hw', 'pcb', 'layout.json')
  if (!(await exists(layoutFile))) {
    await writeJsonAtomic(layoutFile, {
      schema: 'hwforge/layout@1',
      board: { widthMm: 100, heightMm: 80, outline: 'rect' },
      regions: [],
      guides: [],
      pours: [],
    })
    created.push('hw/pcb/layout.json')
  }

  // Reference the unit sheets from the root schematic so KiCad opens a real hierarchy.
  const wired = existingSchematic ? 0 : insertSheets(schematic, unitRows, name)
  if (wired > 0) created.push(`hierarchy: ${wired} sheets`)

  await appendEvent(root, 'project.created', { name, units: unitRows.map((u) => u.id), created })
  return { root, name, created, units: unitRows }
}

export async function readProject(root) {
  const hw = await readJsonOr(join(root, 'hw', 'hw.json'), null)
  if (!hw) throw new Error(`未找到工程：${root}/hw/hw.json（先运行 hw_project_create）`)
  return hw
}

export async function listTasks(root) {
  const dir = join(root, 'hw', 'tasks')
  const entries = await listDir(dir)
  const tasks = []
  for (const entry of entries) {
    if (!entry.isFile() || !entry.name.endsWith('.json') || entry.name.startsWith('res-')) continue
    const task = await readJsonOr(join(dir, entry.name), null)
    if (task) tasks.push(task)
  }
  tasks.sort((a, b) => String(a.createdAt ?? '').localeCompare(String(b.createdAt ?? '')))
  return tasks
}

export async function copySchematicTemplate(target) {
  await mkdir(dirname(target), { recursive: true })
  await copyFile(TEMPLATE_SCH, target)
  const text = await readFile(target, 'utf8')
  await writeTextAtomic(target, freshSchematic(text))
}
