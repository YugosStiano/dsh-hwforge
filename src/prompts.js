// Prompt renderers for HWF: unit annotation, board layout, and unit routing.
// The templates follow skill/hardware-design-sop/SKILL.md so the text the agent
// receives matches the SOP a human reads.

const bullet = (items) => items.filter(Boolean).map((line) => `- ${line}`).join('\n')

function partLine(part) {
  const periph = Array.isArray(part.peripherals) && part.peripherals.length ? `；外围：${part.peripherals.join(', ')}` : ''
  return `${part.ref} ${part.value ?? ''} — ${part.role ?? ''}${periph}`
}

function signalLine(signal) {
  const path = signal.path ?? (Array.isArray(signal.nodes) ? signal.nodes.join(' → ') : '')
  const constraints = signal.constraints ? `；约束：${JSON.stringify(signal.constraints)}` : ''
  return `\`${signal.net ?? '?'}\`：${path}；处理：${signal.treatment ?? '（未填）'}${constraints}`
}

function loopLine(loop) {
  const nodes = Array.isArray(loop.nodes) ? loop.nodes.join(' → ') : ''
  return `${loop.name ?? loop.id}：${loop.path ?? nodes}；处理：${loop.treatment ?? '（未填）'}`
}

function powerLine(pin) {
  return `${pin.ref}.${pin.pin} ${pin.pinName ? `(${pin.pinName}) ` : ''}→ ${pin.net}：${pin.handling ?? '（未填）'}`
}

export function renderUnitPrompt(unit, project, version) {
  const boundary = [
    `本单元只改 ${unit.sheetPath ?? `/${unit.id}`} 对应的原理图 sheet；不动其它 sheet；不改已有位号。`,
    project?.kicad?.version ? `目标 KiCad ${project.kicad.version}。` : '',
  ]

  return [
    `# ${unit.id} ${unit.title ?? ''} 提示词 v${version}`,
    '',
    '## 边界',
    bullet(boundary),
    '',
    '## 关键器件',
    bullet((unit.keyParts ?? []).map(partLine)) || '- （待补）',
    '',
    '## 关键信号',
    bullet((unit.criticalSignals ?? []).map(signalLine)) || '- （待补）',
    '',
    '## 环路',
    bullet((unit.loops ?? []).map(loopLine)) || '- （待补）',
    '',
    '## 电源',
    bullet((unit.powerPins ?? []).map(powerLine)) || '- （待补）',
    '',
    '## 网络清单',
    (unit.nets ?? []).length ? (unit.nets ?? []).map((n) => `- ${n}`).join('\n') : '- （待补）',
    '',
    '## 布局约束',
    bullet([
      (unit.layoutNotes ?? '') || '输入电容紧贴对应电源引脚与地；功率环路面积最小；连接器靠板边。',
    ]),
    '',
    '## 布线约束',
    bullet([
      (unit.routeNotes ?? '') || '电源按电流定线宽；关键信号优先短直；开关节点不铺铜到 FB。',
    ]),
    '',
    '## 验收',
    '- ERC 0 error；本页网络命名清晰（无 `Net-(U2-8)` 这类自动名）。',
    '- 关键信号与环路按上文"处理"实现；改动可用一次撤销回退。',
    '',
  ].join('\n')
}

function scopeLines(project, layout) {
  const scope = layout?.scope ?? {}
  const unit = (project?.units ?? []).find((u) => u.id === scope.unitId)
  if (scope.kind === 'custom') {
    return [`自定义范围：${scope.prompt || '（未填写）'}`]
  }
  if (scope.kind === 'unit') {
    return [
      `只处理单元 ${scope.unitId}${unit ? ` ${unit.title}` : ''} 对应的区域与网络，其它单元保持不动。`,
      ...(scope.prompt ? [`附加约束：${scope.prompt}`] : []),
    ]
  }
  return ['整板范围（全部单元与网络）', ...(scope.prompt ? [`附加约束：${scope.prompt}`] : [])]
}

function preferenceLines(layout) {
  const prefs = layout?.preferences ?? []
  if (!prefs.length) return ['（未设置偏好）']
  return prefs.map((p) => {
    const params = Object.entries(p.params ?? {})
      .filter(([, v]) => v !== null && v !== '' && v !== 0)
      .map(([k, v]) => `${k}=${v}`)
      .join(' ')
    const label = p.kindLabel ?? p.kind ?? ''
    const subject = p.name || p.path || ''
    const notes = p.notes ? `；说明：${p.notes}` : ''
    const source = p.source === 'schematic' ? '（来自原理图）' : ''
    return `${label}：${subject}${params ? `｜${params}` : ''}${notes}${source}`
  })
}

function projectPreferenceLines(project) {
  const items = project?.preferences ?? []
  if (!items.length) return []
  return items.map((item) => `${item.kindLabel ?? item.kind ?? "偏好"}：${item.value ?? ""}`)
}

export function renderLayoutPrompt(project, layout, units) {
  const regions = (layout?.regions ?? []).map((r) => {
    const unit = units.find((u) => u.id === r.unitId)
    const label = r.unitId ? `${r.unitId}${unit ? ` ${unit.title}` : ''}` : (r.label ?? '未分配（连接器/预留区）')
    let shape
    if (Array.isArray(r.polygon) && r.polygon.length >= 3) {
      const area = Math.abs(
        r.polygon.reduce((sum, [x, y], i) => {
          const [nx, ny] = r.polygon[(i + 1) % r.polygon.length]
          return sum + (x * ny - nx * y)
        }, 0) / 2,
      )
      shape = `${r.polygon.length} 点多边形 ≈ ${area.toFixed(0)} mm²`
    } else if (r.rect) {
      shape = `矩形 (${r.rect.x},${r.rect.y}) ${r.rect.w}×${r.rect.h} mm`
    } else {
      shape = '（未画）'
    }
    const notes = r.notes ? `；备注：${r.notes}` : ''
    const constraints = r.constraints && Object.keys(r.constraints).length ? `；约束 ${JSON.stringify(r.constraints)}` : ''
    return `${label}：区域 ${shape}${notes}${constraints}`
  })
  const board = layout?.board
    ? `板框 ${layout.board.widthMm}×${layout.board.heightMm} mm（${layout.board.outline ?? 'rect'}）`
    : '板框（未定）'

  return [
    `# ${project?.name ?? '项目'} 布局提示词`,
    '',
    '## 操作范围',
    bullet(scopeLines(project, layout)),
    '',
    '## 板框与叠层',
    bullet([board, project?.pcb ? `层数 ${project.pcb.layers}，叠层 ${project.pcb.stackup}` : '']),
    '',
    '## 工程偏好',
    bullet(projectPreferenceLines(project)) || '',
    '',
    '## 区域划分',
    bullet(regions) || '- （待画）',
    '',
    '## 偏好',
    bullet(preferenceLines(layout)),
    '',
    '## 约束',
    bullet([
      '连接器/安装孔靠板边，功率级远离模拟小信号。',
      '输入电容与功率环路优先靠近开关器件；晶振靠近 MCU 且下方不走线。',
      '发热器件留出铜皮与散热空间，避免被高件遮挡。',
    ]),
    '',
    '## 验收',
    '- 每个单元落在自己的区域内，互不重叠。',
    '- 布局后 DRC 预检 0 error；一次撤销可回退整次移动。',
    '',
  ].join('\n')
}

export function renderRoutePrompt(project, layout, unit) {
  const guides = (layout?.guides ?? []).filter((g) => !unit || g.unitId === unit.id)
  const rows = guides.map((g) => {
    const pts = (g.points ?? []).map(([x, y]) => `${x},${y}`).join(' → ')
    const note = g.notes || g.note
    return `${g.net ?? '?'}：${g.layer ?? 'F.Cu'}，路径 ${pts || '（未画）'}${note ? `；备注：${note}` : ''}`
  })
  const pours = (layout?.pours ?? []).map((p) => `${p.net} on ${(p.layers ?? []).join('/')}，优先级 ${p.priority ?? 0}`)

  return [
    `# ${unit ? `${unit.id} ${unit.title} ` : ''}布线提示词`,
    '',
    '## 操作范围',
    bullet([
      ...scopeLines(project, layout),
      unit ? `只布 ${unit.id} 单元内网络，跨单元网络留到整体布线。` : '布板级主干网络。',
    ]),
    '',
    '## 目标',
    bullet([
      '几何由 A* 引擎计算；智能体负责选网顺序、层策略与失败后换策略。',
    ]),
    '',
    '## 偏好',
    bullet(preferenceLines(layout)),
    '',
    '## 走线指引',
    bullet(rows) || '- （待画）',
    '',
    '## 铺铜',
    bullet(pours) || '- （本步不铺铜）',
    '',
    '## 验收',
    '- 单元内全部网络连通；该区域 DRC 0 违规；一次撤销可回退整批走线。',
    '',
  ].join('\n')
}
