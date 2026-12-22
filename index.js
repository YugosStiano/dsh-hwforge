// HWF Host plugin: project memory tools, unit annotations, the task mailbox that wakes
// the bound Session, ERC/DRC reporting, and the hardware-design-sop skill.
import { spawn } from 'node:child_process'
import { existsSync, readdirSync } from 'node:fs'
import { appendFile, mkdir, readFile } from 'node:fs/promises'
import { createConnection } from 'node:net'
import { randomUUID } from 'node:crypto'
import { homedir } from 'node:os'
import { basename, dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

import {
  createProject, findKicadCli, listTasks, readProject, runKicadCli, summarizeDrc, summarizeErc, MEMORY_FILES,
} from './src/project.js'
import { renderLayoutPrompt, renderRoutePrompt, renderUnitPrompt } from './src/prompts.js'
import {
  appendEvent, backupFile, exists, listDir, nowIso, projectRoot, readJson, readJsonOr, shortHash,
  taskId, truncate, writeJsonAtomic, writeTextAtomic,
} from './src/util.js'

export const name = 'hwforge'
export const inject = ['tools', 'sessionController', 'skills', 'commands', 'sessions']

const HERE = dirname(fileURLToPath(import.meta.url))
const SKILL_DIR = join(HERE, 'skill', 'hardware-design-sop')

// Projects this profile has ever opened, so a *new* Session still watches the
// mailbox of a project bound by an earlier one.
const WATCH_LOG = join(process.env.DSH_HOME || join(homedir(), '.dsh'), 'hwforge', 'watcher.log')

const watchLog = async (message) => {
  try {
    await mkdir(dirname(WATCH_LOG), { recursive: true })
    await appendFile(WATCH_LOG, `${new Date().toISOString()} ${message}\n`)
  } catch {
    /* diagnostics must never break the watcher */
  }
}

const REGISTRY = join(process.env.DSH_HOME || join(homedir(), '.dsh'), 'hwforge', 'projects.json')

const loadRegistry = async () => {
  try {
    const data = JSON.parse(await readFile(REGISTRY, 'utf8'))
    return Array.isArray(data.roots) ? data.roots.filter((root) => typeof root === 'string') : []
  } catch {
    return []
  }
}

const saveRegistry = async (roots) => {
  try {
    await mkdir(dirname(REGISTRY), { recursive: true })
    await writeTextAtomic(REGISTRY, `${JSON.stringify({ roots: [...roots] }, null, 2)}\n`)
  } catch {
    /* registry is a cache; never fail a tool because of it */
  }
}

const TASK_TYPES = ['change.apply', 
  'sch.edit', 'sch.review', 'pcb.layout', 'pcb.route.unit', 'pcb.route.board', 'pcb.pour', 'unit.annotate',
  'prompt.rewrite',
]

const asText = (value) => [{ type: 'text', text: typeof value === 'string' ? value : JSON.stringify(value, null, 2) }]

function stripFrontmatter(markdown) {
  if (!markdown.startsWith('---')) return markdown
  const end = markdown.indexOf('\n---', 3)
  if (end < 0) return markdown
  return markdown.slice(markdown.indexOf('\n', end + 1) + 1)
}


// KiCad ships its own Python. Studio's file-based features work on it directly;
// an environment with kicad-python (install.ps1) is optional and enables live IPC.
const kicadPythons = () => {
  const out = []
  const roots = [join(process.env.ProgramFiles ?? 'C:\\Program Files', 'KiCad'), 'D:\\Program Files\\KiCad']
  for (const root of roots) {
    try {
      const versions = readdirSync(root, { withFileTypes: true })
        .filter((entry) => entry.isDirectory())
        .map((entry) => entry.name)
        .sort()
        .reverse()
      for (const version of versions) {
        const exe = join(root, version, 'bin', 'python.exe')
        if (existsSync(exe)) out.push(exe)
      }
    } catch { /* KiCad is not installed on this drive */ }
  }
  return out
}

export function apply(ctx, config = {}) {
  try {
    return applyInner(ctx, config)
  } catch (error) {
    // Surface activation failures: a bundle that fails here is silently absent.
    void (async () => {
      try {
        const file = join(process.env.DSH_HOME || join(homedir(), '.dsh'), 'hwforge', 'apply.log')
        await mkdir(dirname(file), { recursive: true })
        await appendFile(file, `${new Date().toISOString()} apply failed: ${String(error?.stack ?? error)}\n`)
      } catch {
        /* ignore */
      }
    })()
    throw error
  }
}

function applyInner(ctx, config = {}) {
  void (async () => {
    try {
      const file = join(process.env.DSH_HOME || join(homedir(), '.dsh'), 'hwforge', 'apply.log')
      await mkdir(dirname(file), { recursive: true })
      await appendFile(
        file,
        `${new Date().toISOString()} apply start (commands=${typeof ctx.commands}, sessionController=${typeof ctx.sessionController})\n`,
      )
    } catch {
      /* ignore */
    }
  })()
  const allowedRoots = (config.projectRoots ?? []).map((r) => projectRoot(r))
  const pollMs = Number(config.pollMs ?? 1000)
  const autoClaim = config.autoClaim !== false
  const maxAttempts = Number(config.maxAttempts ?? 3)
  const knownRoots = new Set(allowedRoots)

  const rootOf = (raw) => {
    const root = projectRoot(raw, allowedRoots)
    knownRoots.add(root)
    void saveRegistry(knownRoots)
    return root
  }

  // Re-enable tasks that were parked after failed prompts (binding changed since).
  const resetTasks = async (root) => {
    let revived = 0
    for (const task of await listTasks(root)) {
      if (task.state !== 'pending') continue
      if (!task.blocked && !(task.attempts ?? 0)) continue
      const file = join(root, 'hw', 'tasks', `${task.id}.json`)
      await writeJsonAtomic(file, { ...task, attempts: 0, blocked: false, blockedReason: null, lastError: null })
      revived += 1
    }
    if (revived > 0) await appendEvent(root, 'tasks.revived', { count: revived })
    return revived
  }

  void (async () => {
    try {
      const file = join(process.env.DSH_HOME || join(homedir(), '.dsh'), 'hwforge', 'apply.log')
      await appendFile(file, `${new Date().toISOString()} apply done tools=${ctx.tools ? 'object' : 'none'}\n`)
    } catch {
      /* ignore */
    }
  })()

  // ------------------------------------------------------------ /hwf command
  // The Web panel and the agent tools share one implementation: the panel sends
  // `/hwf <sub> [path]` and gets the same text a tool result would carry.
  const flowPython = () => {
    const options = [
      config.pythonPath,
      process.env.HWF_PYTHON,
      join(process.env.LOCALAPPDATA ?? '', 'HWF', 'venv', 'Scripts', 'python.exe'),
      join(process.env.LOCALAPPDATA ?? '', 'KiCad', '10.0', 'python-environments', 'com.hwforge.kicad10', 'Scripts', 'python.exe'),
      ...kicadPythons(),
      'python',
    ].filter(Boolean)
    for (const candidate of options) if (existsSync(candidate)) return candidate
    return options[options.length - 1] || 'python'
  }
  const flowPluginDir = () => {
    const options = [
      config.pluginPath,
      process.env.HWF_PLUGIN_DIR,
      join(dirname(fileURLToPath(import.meta.url)), 'plugin'),
      join(dirname(fileURLToPath(import.meta.url)), '..', 'plugin'),
      join(process.env.LOCALAPPDATA ?? '', 'HWF', 'plugin'),
    ].filter(Boolean)
    for (const candidate of options) if (existsSync(join(candidate, 'hwforge', 'studio'))) return candidate
    return options[0] || '.'
  }

  // Prompt snapshots live in the project, so a fresh checkout carries the same text
  // the agent sees. Sources stay unit.json / layout.json; rebinding regenerates them.
  const writePromptSnapshots = async (root, hw) => {
    const dir = join(root, 'hw', 'prompts')
    await mkdir(dir, { recursive: true })
    const written = []
    const layout = await readJsonOr(join(root, 'hw', 'pcb', 'layout.json'), null)
    if (layout) {
      await writeTextAtomic(join(dir, 'layout.md'), renderLayoutPrompt(hw, layout, hw.units ?? []))
      written.push('hw/prompts/layout.md')
      await writeTextAtomic(join(dir, 'route-board.md'), renderRoutePrompt(hw, layout, null))
      written.push('hw/prompts/route-board.md')
      for (const unit of hw.units ?? []) {
        const unitDir = await findUnitDir(root, unit.id)
        const unitJson = unitDir ? await readJsonOr(join(unitDir, 'unit.json'), unit) : unit
        await writeTextAtomic(join(dir, `route-${unit.id}.md`), renderRoutePrompt(hw, layout, unitJson))
        written.push(`hw/prompts/route-${unit.id}.md`)
        await writeTextAtomic(
          join(dir, `unit-${unit.id}.md`),
          renderUnitPrompt(unitJson, hw, Number(unitJson?.prompt?.version ?? 0)),
        )
        written.push(`hw/prompts/unit-${unit.id}.md`)
      }
    }
    await writeTextAtomic(
      join(dir, 'README.md'),
      [
        '# HWF 提示词快照',
        '',
        '绑定工程时自动生成；内容来自 hw/units/*/unit.json 与 hw/pcb/layout.json。',
        '要改内容请改源文件后重新绑定（或运行 hw_prompt_build 工具），不要直接改这里。',
        '',
      ].join('\n'),
    )
    written.push('hw/prompts/README.md')
    return written
  }

  const describeProject = async (root) => {
    const hw = await readProject(root)
    const tasks = await listTasks(root)
    const units = (hw.units ?? []).map((u) => `${u.id} ${u.title}`).join(' / ') || '无'
    const step = hw.workflow?.step ?? '?'
    const status = hw.workflow?.status ?? '?'
    const binding = hw.binding?.sessionId ? `已绑定 ${hw.binding.sessionTitle ?? ''} (${hw.binding.sessionId})` : '未绑定'
    return [
      `工程：${hw.name ?? basename(root)}  ${root}`,
      `流程：第 ${step} 步 / ${status}`,
      `单元：${units}`,
      `任务：共 ${tasks.length}`,
      `绑定：${binding}`,
    ].join('\n')
  }

  const scanProjects = async () => {
    const bases = [...new Set([...knownRoots, process.cwd()])]
    const found = new Map()
    const walk = async (dir, depth) => {
      if (depth > 2) return
      let entries = []
      try {
        entries = await listDir(dir)
      } catch {
        return
      }
      const files = entries.filter((e) => e.isFile()).map((e) => e.name)
      const isKicad = files.some((n) => n.endsWith('.kicad_pro') || n.endsWith('.kicad_sch'))
      const isWorkspace = files.includes('hw.json')
      if (isKicad || isWorkspace) found.set(dir, { dir, workspace: isWorkspace })
      for (const entry of entries) {
        if (!entry.isDirectory()) continue
        if (entry.name.startsWith('.') || ['hw', 'node_modules', '3rdparty', 'dist'].includes(entry.name)) continue
        await walk(join(dir, entry.name), depth + 1)
      }
    }
    for (const base of bases) await walk(base, 0)
    if (found.size === 0) return '没有发现工程：在工作区或 Documents 下新建 KiCad 工程后再试。'
    return [...found.values()]
      .map((item) => `${item.workspace ? '[HWF]' : '[   ]'} ${item.dir}`)
      .join('\n')
  }

  const runFlow = (root) => new Promise((resolve) => {
    const python = flowPython()
    let output = ''
    let child
    try {
      child = spawn(python, ['-m', 'hwforge.flow', 'run', '--root', root, '--copy', `${root}-flow`], {
        cwd: flowPluginDir(),
        env: { ...process.env, PYTHONPATH: flowPluginDir(), PYTHONIOENCODING: 'utf-8' },
        windowsHide: true,
      })
    } catch (error) {
      resolve(`启动七步失败：${error.message}`)
      return
    }
    child.stdout?.on('data', (chunk) => { output += String(chunk) })
    child.stderr?.on('data', (chunk) => { output += String(chunk) })
    child.on('error', (error) => resolve(`启动七步失败：${error.message}`))
    child.on('close', (code) => {
      const lines = output.trim().split(/\r?\n/)
      resolve(`${lines.slice(-14).join('\n')}\n（exit ${code}，结果目录 ${root}-flow）`)
    })
  })

  const pickFolder = () => new Promise((resolve) => {
    const script = [
      "Add-Type -AssemblyName System.Windows.Forms",
      "$f = New-Object System.Windows.Forms.Form",
      "$f.TopMost = $true; $f.ShowInTaskbar = $false; $f.WindowState = 'Minimized'; $f.Show(); $f.Hide()",
      "$d = New-Object System.Windows.Forms.FolderBrowserDialog",
      "$d.Description = '选择 KiCad 工程目录（含 .kicad_pro）'",
      "$d.ShowNewFolderButton = $true",
      "if ($d.ShowDialog($f) -eq 'OK') { Write-Output $d.SelectedPath }",
      "$f.Close()",
    ].join('; ')
    let out = ''
    let child
    try {
      child = spawn('powershell.exe', ['-NoProfile', '-STA', '-Command', script], { windowsHide: true })
    } catch (error) {
      resolve(`ERR 无法启动选择窗口：${error.message}`)
      return
    }
    child.stdout?.on('data', (chunk) => { out += String(chunk) })
    child.stderr?.on('data', () => {})
    child.on('error', (error) => resolve(`ERR ${error.message}`))
    child.on('close', () => {
      const picked = out.trim().split(/\r?\n/).filter(Boolean).pop() ?? ''
      resolve(picked)
    })
  })

  const bindProject = async (root, sessionId, sessionTitle) => {
    if (!(await exists(join(root, 'hw', 'hw.json')))) {
      await createProject(root, {
        name: basename(root),
        units: [{ id: 'U1', title: basename(root) }],
        existingSchematic: await firstSchematic(root),
      })
    }
    const hw = await readProject(root)
    hw.binding = {
      sessionId,
      sessionTitle,
      agentPreset: null,
      model: null,
      currentTaskId: null,
      status: 'idle',
      heartbeatAt: nowIso(),
    }
    await writeJsonAtomic(join(root, 'hw', 'hw.json'), hw)
    knownRoots.add(root)
    await saveRegistry(knownRoots)
    await resetTasks(root)
    const prompts = await writePromptSnapshots(root, hw)
    await appendEvent(root, 'binding.set', { sessionId, via: 'command', prompts })
    return `已把 ${hw.name ?? basename(root)} 绑定到当前会话 ${sessionId ?? '(未知)'}\n`
      + `提示词快照：${prompts.length} 个文件（hw/prompts/）\n\n${await describeProject(root)}`
  }

  const firstSchematic = async (root) => {
    try {
      const entries = await listDir(root)
      const sch = entries.find((entry) => entry.isFile() && entry.name.endsWith('.kicad_sch'))
      return sch ? sch.name : null
    } catch {
      return null
    }
  }

  const runHwfCommand = async (invocation) => {
    const raw = (invocation.rawInput ?? '').trim()
    const [sub, ...rest] = raw ? raw.split(/\s+/) : []
    const argument = rest.join(' ').trim()
    const sessionId = invocation.agent?.session?.id ?? null
    const sessionTitle = invocation.agent?.session?.title ?? null

    try {
      if (!sub || sub === 'status') {
        const root = argument ? rootOf(argument) : [...knownRoots][0]
        if (!root) return { kind: 'error', text: '还没有工程。先 /hwf init <目录> 或 /hwf bind <目录>。' }
        if (!(await exists(join(root, 'hw', 'hw.json')))) {
          return { kind: 'error', text: `${root} 还不是 HWF 工程（缺 hw/hw.json）。用 /hwf init ${root} 创建。` }
        }
        return { kind: 'success', text: await describeProject(root) }
      }
      if (sub === 'projects') {
        return { kind: 'success', text: await scanProjects() }
      }
      if (sub === 'init') {
        if (!argument) return { kind: 'error', text: '用法：/hwf init <工程目录>' }
        const root = projectRoot(argument, allowedRoots)
        knownRoots.add(root)
        if (await exists(join(root, 'hw', 'hw.json'))) {
          return { kind: 'success', text: `${root} 已有 hw/hw.json，无需创建。` }
        }
        let existingSchematic = null
        try {
          const entries = await listDir(root)
          const sch = entries.find((entry) => entry.isFile() && entry.name.endsWith('.kicad_sch'))
          if (sch) existingSchematic = sch.name
        } catch {
          existingSchematic = null
        }
        const created = await createProject(root, {
          name: basename(root),
          units: [{ id: 'U1', title: basename(root) }],
          existingSchematic,
        })
        return { kind: 'success', text: `已创建 HWF 工作区：${root}\n文件：${(created.created ?? []).join(', ') || '已存在跳过'}` }
      }
      if (sub === 'bind') {
        const root = argument ? rootOf(argument) : [...knownRoots][0]
        if (!root) return { kind: 'error', text: '用法：/hwf bind <工程目录>' }
        if (!(await exists(join(root, 'hw', 'hw.json')))) {
          return { kind: 'error', text: `${root} 缺 hw/hw.json，先 /hwf init ${root}` }
        }
        return { kind: 'success', text: await bindProject(root, sessionId, sessionTitle) }
      }
      if (sub === 'state') {
        const root = argument ? rootOf(argument) : [...knownRoots][0]
        if (!root || !(await exists(join(root, 'hw', 'hw.json')))) {
          return { kind: 'success', text: JSON.stringify({ bound: false, root: null }) }
        }
        const hw = await readProject(root)
        const tasks = await listTasks(root)
        const files = await listDir(root).catch(() => [])
        const sch = (hw.kicad?.sch) || files.filter((e) => e.isFile() && e.name.endsWith('.kicad_sch')).map((e) => e.name)[0] || null
        const pcb = (hw.pcb?.file) || files.filter((e) => e.isFile() && e.name.endsWith('.kicad_pcb')).map((e) => e.name)[0] || null
        return {
          kind: 'success',
          text: JSON.stringify({
            bound: Boolean(hw.binding?.sessionId),
            boundHere: Boolean(sessionId) && hw.binding?.sessionId === sessionId,
            sessionTitle: hw.binding?.sessionTitle ?? null,
            root,
            name: hw.name ?? basename(root),
            step: hw.workflow?.step ?? null,
            status: hw.workflow?.status ?? null,
            units: (hw.units ?? []).length,
            tasks: tasks.length,
            sch,
            pcb,
          }),
        }
      }
      if (sub === 'open') {
        const root = argument ? rootOf(argument) : [...knownRoots][0]
        if (!root) return { kind: 'error', text: '还没有工程可打开' }
        const entries = await listDir(root).catch(() => [])
        const project = entries.find((e) => e.isFile() && e.name.endsWith('.kicad_pro'))
          ?? entries.find((e) => e.isFile() && e.name.endsWith('.kicad_pcb'))
          ?? entries.find((e) => e.isFile() && e.name.endsWith('.kicad_sch'))
        if (!project) return { kind: 'error', text: `${root} 里没有 .kicad_pro/.kicad_pcb/.kicad_sch` }
        let cli = null
        try {
          cli = await findKicadCli(config.kicadCliPath)
        } catch {
          cli = null
        }
        const exe = config.kicadExe || (cli ? join(dirname(cli), 'kicad.exe') : null)
        if (!exe) return { kind: 'error', text: '找不到 kicad.exe，可在 cordis.patch.yml 配置 kicadExe' }
        const child = spawn(exe, [join(root, project.name)], { detached: true, stdio: 'ignore' })
        child.unref()
        return { kind: 'success', text: `已打开 ${project.name}` }
      }
      if (sub === 'unbind') {
        const root = argument ? rootOf(argument) : [...knownRoots][0]
        if (!root || !(await exists(join(root, 'hw', 'hw.json')))) {
          return { kind: 'error', text: '没有可解绑的工程' }
        }
        const hw = await readProject(root)
        hw.binding = null
        await writeJsonAtomic(join(root, 'hw', 'hw.json'), hw)
        await appendEvent(root, 'binding.clear', { sessionId })
        return { kind: 'success', text: `已解绑 ${hw.name ?? basename(root)}` }
      }
      if (sub === 'agent') {
        const root = argument ? rootOf(argument) : [...knownRoots][0]
        if (!root) return { kind: 'error', text: '还没有工程：先用 /hwf bind <工程目录>' }
        const soul = join(root, 'hw', 'agents', 'hwf-agent.md')
        const prompt = [
          '【初始任务】（这是你被创建后的第一个任务）',
          '1) 完整阅读 ' + soul + '，这是你的 soul：纪律与默认规则；',
          '2) 用 8 行以内复述你必须遵守的纪律与默认规则（走线/铺铜 90°/45°、感性器件与晶振下方禁布、板边 2mm 禁布、每次任务全新不看历史、改动只写 preview 板、DRC 门禁）；',
          '3) 读取工程根 ' + root + ' 下的 hw/hw.json、hw/units/*/unit.json、hw/pcb/layout.json，报告：单元数量、有标注的单元、区域/指引数量、PCB 偏好条目；',
          '4) 报告当前未完成任务与变更单，并给出一个你建议的下一步。',
          '完成后等待我的下一个任务。',
        ].join('\n')
        const sessions = ctx.sessions
        const newId = `session-${randomUUID()}`
        try {
          // 该服务要求显式传入会话 id，再给选项
          const created = await sessions.create(newId, { prompt, cwd: root, title: 'HWF 智能体' })
          const id = created?.id ?? created?.session?.id ?? newId
          // 写入会话标题，便于在侧栏识别
          try {
            const cachePath = join(process.env.DSH_HOME || join(homedir(), '.dsh'), 'storages', 'session_projcache', 'sessions', `${id}.json`)
            const cache = JSON.parse(await readFile(cachePath, 'utf8'))
            cache.record = cache.record || {}
            cache.record.rows = cache.record.rows || {}
            cache.record.rows.title = { ver: 1, seq: (cache.record.rows.title?.seq ?? 0) + 1, val: 'HWF 智能体' }
            await writeJsonAtomic(cachePath, cache)
          } catch (error) {
            void watchLog(`set session title failed: ${String(error?.message ?? error)}`)
          }
          let registered = false
          try {
            const storePath = join(process.env.DSH_HOME || join(homedir(), '.dsh'), 'storages', 'workspace.json')
            const store = JSON.parse(await readFile(storePath, 'utf8'))
            const workspaceId = store?.global?.defaultWorkspaceId
            const workspace = workspaceId ? store?.tables?.workspaces?.[workspaceId] : null
            if (workspace && Array.isArray(workspace.sessionIds) && !workspace.sessionIds.includes(id)) {
              workspace.sessionIds.push(id)
              workspace.updatedAt = new Date().toISOString()
              await writeJsonAtomic(storePath, store)
              registered = true
            }
          } catch (error) {
            void watchLog(`register session failed: ${String(error?.message ?? error)}`)
          }
          // 没有消息的空会话在侧栏不可见，创建后立即投递引导词
          try {
            if (ctx.sessionController && typeof ctx.sessionController.prompt === 'function') {
              void ctx.sessionController.prompt(
                { requestId: randomUUID(), sessionId: id, mode: 'queue', content: prompt },
              )
            }
          } catch (error) {
            void watchLog(`bootstrap prompt failed: ${String(error?.message ?? error)}`)
          }
          return {
            kind: 'success',
            text: `已创建智能体会话：${id}${registered ? '（已登记到工作区）' : '（未能登记到工作区，重启 DSH 后可能不显示）'}`,
          }
        } catch (error) {
          const message = String(error?.message ?? error)
          return { kind: 'error', text: `创建会话失败：${message}` }
        }
      }
      if (sub === 'studio') {
        const port = Number(config.studioPort ?? 8766)
        const url = `http://127.0.0.1:${port}/`
        try {
          const edge = [
            'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
            'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
          ].find((candidate) => existsSync(candidate))
          const child = edge
            ? spawn(edge, [`--app=${url}`, '--window-size=1280,880'], { detached: true, stdio: 'ignore' })
            : spawn('cmd', ['/c', 'start', '', url], { detached: true, stdio: 'ignore', windowsHide: true })
          child.unref()
          return { kind: 'success', text: `已打开 HWF Studio：${url}` }
        } catch (error) {
          return { kind: 'error', text: `打开失败：${String(error?.message ?? error)}` }
        }
      }
      if (sub === 'pick') {
        const picked = await pickFolder()
        if (!picked) return { kind: 'error', text: '没有选择目录' }
        if (picked.startsWith('ERR')) return { kind: 'error', text: picked.slice(4) }
        const root = projectRoot(picked, allowedRoots)
        knownRoots.add(root)
        return { kind: 'success', text: await bindProject(root, sessionId, sessionTitle) }
      }
      if (sub === 'flow') {
        const root = argument ? rootOf(argument) : [...knownRoots][0]
        if (!root) return { kind: 'error', text: '用法：/hwf flow <工程目录>' }
        return { kind: 'success', text: await runFlow(root) }
      }
      return {
        kind: 'error',
        text: `未知子命令 ${sub}\n用法：/hwf [status|projects|studio|agent|change|init|bind|flow] [工程目录]\nbuild: 2026-12-13 22:47`,
      }
    } catch (error) {
      return { kind: 'error', text: `HWF 命令失败：${error.message}` }
    }
  }

  try {
    ctx.commands?.register({
      name: 'hwf',
      description: 'HWF：绑定 KiCad 工程到当前会话、查看状态、跑七步流程',
      input: { hint: '[status|projects|studio|pick|init|bind|flow] [工程目录]' },
      handler: runHwfCommand,
    })
  } catch (error) {
    void watchLog(`command registration skipped: ${String(error?.message ?? error)}`)
  }

  // ---------------------------------------------------------------- tools
  const register = (definition) => ctx.tools.register({
    name: definition.name,
    description: definition.description,
    parameters: definition.parameters,
    output: { schema: { type: 'string' }, render: (_args, value) => asText(value) },
    execute: definition.execute,
  })

  register({
    name: 'hw_project_create',
    description: 'Create the HWF workspace for a KiCad project: hw/ memory files, hw.json, unit folders, and a KiCad 10 top schematic.',
    parameters: {
      type: 'object',
      properties: {
        root: { type: 'string', description: '工程根目录绝对路径（会在此目录下建 hw/ 与顶层 .kicad_sch）' },
        name: { type: 'string', description: '工程名，用于 .kicad_sch / .kicad_pro 文件名' },
        units: {
          type: 'array',
          description: '单元划分，每个单元一个原理图 sheet 与 hw/units/<id>/',
          items: {
            type: 'object',
            properties: { id: { type: 'string' }, title: { type: 'string' } },
            required: ['title'],
            additionalProperties: false,
          },
        },
        kicadVersion: { type: 'string', description: '目标 KiCad 版本，默认 10.0.0' },
      },
      required: ['root', 'name'],
      additionalProperties: false,
    },
    async execute(args) {
      const root = rootOf(args.root)
      const result = await createProject(root, {
        name: args.name,
        units: args.units ?? [],
        kicadVersion: args.kicadVersion ?? '10.0.0',
      })
      return [
        `已创建工程 ${result.name}：${root}`,
        ...result.created.map((f) => `  + ${f}`),
        '',
        '下一步：填写 hw/memory/00-requirements.md → 用 hw_memory_write 写方案/选型，然后 hw_unit_update 标注单元。',
      ].join('\n')
    },
  })

  register({
    name: 'hw_project_status',
    description: 'Summarize one HWF project: workflow step, units, bound Session, pending tasks, KiCad files, and recent events.',
    parameters: {
      type: 'object',
      properties: { root: { type: 'string', description: '工程根目录绝对路径' } },
      required: ['root'],
      additionalProperties: false,
    },
    async execute(args) {
      const root = rootOf(args.root)
      const hw = await readProject(root)
      const tasks = await listTasks(root)
      const pending = tasks.filter((t) => t.state === 'pending' || t.state === 'accepted' || t.state === 'running')
      const unitDirs = await listDir(join(root, 'hw', 'units'))
      const schFiles = (await listDir(root)).filter((e) => e.isFile() && e.name.endsWith('.kicad_sch')).map((e) => e.name)
      const pcbFiles = (await listDir(root)).filter((e) => e.isFile() && e.name.endsWith('.kicad_pcb')).map((e) => e.name)
      const cli = await findKicadCli(config.kicadCliPath)
      return [
        `# ${hw.name}`,
        `根目录：${root}`,
        `流程：第 ${hw.workflow?.step ?? '?'} 步 / ${hw.workflow?.status ?? '?'}`,
        `绑定会话：${hw.binding?.sessionId ? `${hw.binding.sessionTitle ?? ''} (${hw.binding.sessionId})` : '未绑定'}`,
        `当前任务：${hw.binding?.currentTaskId ?? '无'}（状态 ${hw.binding?.status ?? 'idle'}）`,
        `单元：${(hw.units ?? []).map((u) => `${u.id} ${u.title}`).join(' / ') || '无'}（磁盘目录 ${unitDirs.length} 个）`,
        `任务：共 ${tasks.length}，进行中 ${pending.length}`,
        `KiCad 文件：${[...schFiles, ...pcbFiles].join(', ') || '无'}`,
        `kicad-cli：${cli ?? '未找到'}`,
      ].join('\n')
    },
  })

  register({
    name: 'hw_memory_read',
    description: 'Read a project memory file, or list the memory files when file is omitted.',
    parameters: {
      type: 'object',
      properties: {
        root: { type: 'string', description: '工程根目录绝对路径' },
        file: { type: 'string', description: `记忆文件名，如 ${MEMORY_FILES.join(' / ')}` },
      },
      required: ['root'],
      additionalProperties: false,
    },
    async execute(args) {
      const root = rootOf(args.root)
      if (!args.file) {
        const entries = await listDir(join(root, 'hw', 'memory'))
        return entries.filter((e) => e.isFile()).map((e) => e.name).join('\n') || '（memory 为空）'
      }
      const file = join(root, 'hw', 'memory', args.file)
      if (!(await exists(file))) throw new Error(`不存在：hw/memory/${args.file}`)
      return truncate(await readFile(file, 'utf8'), 12_000)
    },
  })

  register({
    name: 'hw_memory_write',
    description: 'Write one project memory file (backed up first) and record the change in hw/events.',
    parameters: {
      type: 'object',
      properties: {
        root: { type: 'string', description: '工程根目录绝对路径' },
        file: { type: 'string', description: `记忆文件名，如 ${MEMORY_FILES.join(' / ')}` },
        content: { type: 'string', description: '完整文件内容（覆盖写）' },
        by: { type: 'string', description: '写入者标记，默认 agent' },
      },
      required: ['root', 'file', 'content'],
      additionalProperties: false,
    },
    async execute(args) {
      const root = rootOf(args.root)
      const file = join(root, 'hw', 'memory', args.file)
      const backup = await backupFile(root, file)
      await writeTextAtomic(file, args.content)
      await appendEvent(root, 'memory.written', { file: args.file, bytes: args.content.length, by: args.by ?? 'agent', backup })
      return `已写入 hw/memory/${args.file}（${args.content.length} 字符）${backup ? `\n备份：${backup}` : ''}`
    },
  })

  register({
    name: 'hw_unit_list',
    description: 'List units with their annotation state, net count, and prompt version.',
    parameters: {
      type: 'object',
      properties: { root: { type: 'string', description: '工程根目录绝对路径' } },
      required: ['root'],
      additionalProperties: false,
    },
    async execute(args) {
      const root = rootOf(args.root)
      const hw = await readProject(root)
      const rows = []
      for (const unit of hw.units ?? []) {
        const dir = await findUnitDir(root, unit.id)
        const json = dir ? await readJsonOr(join(dir, 'unit.json'), null) : null
        rows.push(
          `${unit.id} ${unit.title}：标注 ${json ? `${(json.criticalSignals ?? []).length} 信号 / ${(json.loops ?? []).length} 环路 / ${(json.powerPins ?? []).length} 电源脚` : '缺失'}` +
          `，网络 ${(json?.nets ?? []).length}，提示词 v${json?.prompt?.version ?? 0}，状态 ${json?.status ?? unit.status ?? '?'}`,
        )
      }
      return rows.join('\n') || '（无单元）'
    },
  })

  register({
    name: 'hw_unit_update',
    description: 'Merge fields into one unit.json: nets, criticalSignals, loops, powerPins, status, or promptVersion.',
    parameters: {
      type: 'object',
      properties: {
        root: { type: 'string', description: '工程根目录绝对路径' },
        unitId: { type: 'string', description: '单元 id，如 U2' },
        patch: {
          type: 'object',
          description: '要合并的字段（nets/criticalSignals/loops/powerPins/status/promptVersion）',
        },
      },
      required: ['root', 'unitId', 'patch'],
      additionalProperties: false,
    },
    async execute(args) {
      const root = rootOf(args.root)
      const dir = await findUnitDir(root, args.unitId)
      if (!dir) throw new Error(`找不到单元 ${args.unitId}（hw/units/*_${args.unitId}*）`)
      const file = join(dir, 'unit.json')
      const unit = await readJson(file)
      const patch = args.patch ?? {}
      const allowed = [
        'nets', 'criticalSignals', 'loops', 'powerPins', 'status',
        'promptVersion', 'title', 'sheetPath', 'keyParts', 'layoutNotes', 'routeNotes',
      ]
      for (const key of Object.keys(patch)) {
        if (!allowed.includes(key)) throw new Error(`不支持修改字段 ${key}`)
        if (key === 'promptVersion') {
          unit.prompt = { ...(unit.prompt ?? {}), version: Number(patch.promptVersion) }
        } else {
          unit[key] = patch[key]
        }
      }
      unit.history = [...(unit.history ?? []), { at: nowIso(), by: 'agent', summary: `update ${Object.keys(patch).join(',')}` }].slice(-20)
      await backupFile(root, file)
      await writeJsonAtomic(file, unit)
      await appendEvent(root, 'unit.updated', { unitId: args.unitId, keys: Object.keys(patch) })
      return `已更新 ${args.unitId}：${Object.keys(patch).join(', ')}`
    },
  })

  register({
    name: 'hw_prompt_build',
    description: 'Render a prompt from the project data and write it to the unit / PCB prompt file: unit annotation, board layout, or unit routing.',
    parameters: {
      type: 'object',
      properties: {
        root: { type: 'string', description: '工程根目录绝对路径' },
        kind: { type: 'string', description: 'unit（单元标注）| layout（布局）| route（布线）' },
        unitId: { type: 'string', description: 'kind=unit 或 route 时的单元 id' },
      },
      required: ['root', 'kind'],
      additionalProperties: false,
    },
    async execute(args) {
      const root = rootOf(args.root)
      const hw = await readProject(root)

      if (args.kind === 'unit') {
        if (!args.unitId) throw new Error('kind=unit 时必须给 unitId')
        const dir = await findUnitDir(root, args.unitId)
        if (!dir) throw new Error(`找不到单元 ${args.unitId}`)
        const unitFile = join(dir, 'unit.json')
        const unit = await readJson(unitFile)
        const version = Number(unit.prompt?.version ?? 0) + 1
        const text = renderUnitPrompt(unit, hw, version)
        const promptFile = join(dir, 'prompt.md')
        await backupFile(root, promptFile)
        await writeTextAtomic(promptFile, text)
        unit.prompt = { version, file: 'prompt.md', hash: shortHash(text) }
        unit.history = [...(unit.history ?? []), { at: nowIso(), by: 'agent', summary: `prompt v${version}` }].slice(-20)
        await writeJsonAtomic(unitFile, unit)
        await appendEvent(root, 'prompt.built', { kind: 'unit', unitId: args.unitId, version })
        return `${args.unitId} 提示词 v${version} 已写入 ${promptFile}\n\n${text}`
      }

      if (args.kind === 'layout') {
        const layout = await readJsonOr(join(root, 'hw', 'pcb', 'layout.json'), {})
        const text = renderLayoutPrompt(hw, layout, hw.units ?? [])
        await writeTextAtomic(join(root, 'hw', 'pcb', 'layout-prompt.md'), text)
        await appendEvent(root, 'prompt.built', { kind: 'layout' })
        return `布局提示词已写入 hw/pcb/layout-prompt.md\n\n${text}`
      }

      if (args.kind === 'route') {
        const layout = await readJsonOr(join(root, 'hw', 'pcb', 'layout.json'), {})
        let unit = null
        let target = join(root, 'hw', 'pcb', 'route-prompt.md')
        if (args.unitId) {
          const dir = await findUnitDir(root, args.unitId)
          if (!dir) throw new Error(`找不到单元 ${args.unitId}`)
          unit = await readJson(join(dir, 'unit.json'))
          target = join(dir, 'prompt-route.md')
        }
        const text = renderRoutePrompt(hw, layout, unit)
        await writeTextAtomic(target, text)
        await appendEvent(root, 'prompt.built', { kind: 'route', unitId: args.unitId ?? null })
        return `布线提示词已写入 ${target}\n\n${text}`
      }

      throw new Error('kind 必须是 unit / layout / route')
    },
  })

  register({
    name: 'hw_task_create',
    description: 'Write one hw/tasks/req-*.json request; the mailbox watcher wakes the bound Session to pick it up.',
    parameters: {
      type: 'object',
      properties: {
        root: { type: 'string', description: '工程根目录绝对路径' },
        type: { type: 'string', description: `任务类型：${TASK_TYPES.join(' | ')}` },
        unitId: { type: 'string', description: '相关单元 id（可空）' },
        instruction: { type: 'string', description: '给智能体的完整指令' },
        requestedBy: { type: 'string', description: '来源，默认 hwforge' },
        guard: { type: 'object', description: '允许范围，如 {onlyThisSheet:true,noRefRenumber:true,maxNewItems:40}' },
      },
      required: ['root', 'type', 'instruction'],
      additionalProperties: false,
    },
    async execute(args) {
      if (!TASK_TYPES.includes(args.type)) throw new Error(`type 必须是：${TASK_TYPES.join(', ')}`)
      const root = rootOf(args.root)
      const hw = await readProject(root)
      const id = taskId()
      const task = {
        schema: 'hwforge/task@1',
        id,
        type: args.type,
        unitId: args.unitId ?? null,
        requestedBy: args.requestedBy ?? 'hwforge',
        state: 'pending',
        instruction: args.instruction,
        guard: args.guard ?? {},
        createdAt: nowIso(),
      }
      await writeJsonAtomic(join(root, 'hw', 'tasks', `${id}.json`), task)
      await appendEvent(root, 'task.created', { id, type: args.type, unitId: task.unitId })
      const bound = hw.binding?.sessionId ? `已投递给绑定会话 ${hw.binding.sessionId}` : '未绑定会话：任务会留在信箱，绑定后立即认领'
      return `任务 ${id} 已写入 hw/tasks/${id}.json；${bound}`
    },
  })

  register({
    name: 'hw_task_list',
    description: 'List mailbox tasks with state, type, unit, and instruction preview.',
    parameters: {
      type: 'object',
      properties: {
        root: { type: 'string', description: '工程根目录绝对路径' },
        state: { type: 'string', description: '只看某个状态（pending/accepted/running/done/failed）' },
      },
      required: ['root'],
      additionalProperties: false,
    },
    async execute(args) {
      const root = rootOf(args.root)
      const tasks = await listTasks(root)
      const rows = tasks
        .filter((t) => !args.state || t.state === args.state)
        .map((t) => `${t.id}  [${t.state}${t.blocked ? '/blocked' : ''}] ${t.type}${t.unitId ? ` ${t.unitId}` : ''}` +
          `  attempts=${t.attempts ?? 0}  ${truncate(String(t.instruction ?? ''), 70).replace(/\n/g, ' ')}` +
          `${t.lastError ? `\n    lastError: ${truncate(String(t.lastError), 120)}` : ''}`)
      return rows.join('\n') || '（无任务）'
    },
  })

  register({
    name: 'hw_binding_set',
    description: 'Bind this project to a Session so mailbox tasks wake it; updates hw.json binding and heartbeat.',
    parameters: {
      type: 'object',
      properties: {
        root: { type: 'string', description: '工程根目录绝对路径' },
        sessionId: { type: 'string', description: '要绑定的会话 id' },
        sessionTitle: { type: 'string', description: '会话标题（展示用）' },
        agentPreset: { type: 'string', description: 'agent preset 名' },
        model: { type: 'string', description: '模型名（展示用）' },
      },
      required: ['root', 'sessionId'],
      additionalProperties: false,
    },
    async execute(args) {
      const root = rootOf(args.root)
      const hw = await readProject(root)
      hw.binding = {
        sessionId: args.sessionId,
        sessionTitle: args.sessionTitle ?? null,
        agentPreset: args.agentPreset ?? null,
        model: args.model ?? null,
        currentTaskId: null,
        status: 'idle',
        heartbeatAt: nowIso(),
      }
      await writeJsonAtomic(join(root, 'hw', 'hw.json'), hw)
      knownRoots.add(root)
      await saveRegistry(knownRoots)
      const revived = await resetTasks(root)
      await appendEvent(root, 'binding.set', { sessionId: args.sessionId, revived })
      return `已绑定 ${args.sessionTitle ?? ''} (${args.sessionId})${revived ? `；重新激活 ${revived} 个任务` : ''}`
    },
  })

  register({
    name: 'hw_erc',
    description: 'Run kicad-cli sch erc --format json on the project schematic and summarize violations.',
    parameters: {
      type: 'object',
      properties: {
        root: { type: 'string', description: '工程根目录绝对路径' },
        schFile: { type: 'string', description: '原理图文件名，默认 <name>.kicad_sch' },
      },
      required: ['root'],
      additionalProperties: false,
    },
    async execute(args) {
      const root = rootOf(args.root)
      const hw = await readProject(root)
      const cli = await findKicadCli(config.kicadCliPath)
      if (!cli) throw new Error('找不到 kicad-cli.exe：请在插件配置里设置 kicadCliPath')
      const sch = join(root, args.schFile ?? `${hw.name}.kicad_sch`)
      if (!(await exists(sch))) throw new Error(`原理图不存在：${sch}`)
      const report = join(root, 'hw', 'backup', `erc-${nowIso().replace(/[:.]/g, '-')}.json`)
      const run = await runKicadCli(cli, ['sch', 'erc', '--format', 'json', '-o', report, sch])
      if (!(await exists(report))) throw new Error(`ERC 未生成报告（exit ${run.code}）：${truncate(run.stderr, 600)}`)
      const summary = summarizeErc(await readJson(report))
      await appendEvent(root, 'erc', { violations: summary.violations, bySeverity: summary.bySeverity })
      return [
        `ERC：${summary.violations} 条违规（${Object.entries(summary.bySeverity).map(([k, v]) => `${k} ${v}`).join(', ') || '无'}），KiCad ${summary.kicadVersion ?? '?'}`,
        ...summary.items.map((v) => `  - [${v.severity}] ${v.type}: ${v.description} (${v.sheet})`),
        `报告：${report}`,
      ].join('\n')
    },
  })

  register({
    name: 'hw_drc',
    description: 'Run kicad-cli pcb drc --format json on the project board and summarize violations.',
    parameters: {
      type: 'object',
      properties: {
        root: { type: 'string', description: '工程根目录绝对路径' },
        pcbFile: { type: 'string', description: '板文件名，默认 <name>.kicad_pcb' },
        refillZones: { type: 'boolean', description: '是否先重填铺铜（默认否）' },
      },
      required: ['root'],
      additionalProperties: false,
    },
    async execute(args) {
      const root = rootOf(args.root)
      const hw = await readProject(root)
      const cli = await findKicadCli(config.kicadCliPath)
      if (!cli) throw new Error('找不到 kicad-cli.exe：请在插件配置里设置 kicadCliPath')
      const pcb = join(root, args.pcbFile ?? `${hw.name}.kicad_pcb`)
      if (!(await exists(pcb))) throw new Error(`板文件不存在：${pcb}`)
      const report = join(root, 'hw', 'backup', `drc-${nowIso().replace(/[:.]/g, '-')}.json`)
      const cliArgs = ['pcb', 'drc', '--format', 'json', '-o', report]
      if (args.refillZones) cliArgs.push('--refill-zones')
      cliArgs.push(pcb)
      const run = await runKicadCli(cli, cliArgs, { timeoutMs: 300_000 })
      if (!(await exists(report))) throw new Error(`DRC 未生成报告（exit ${run.code}）：${truncate(run.stderr, 600)}`)
      const summary = summarizeDrc(await readJson(report))
      await appendEvent(root, 'drc', { violations: summary.violations, unconnected: summary.unconnected })
      return [
        `DRC：${summary.violations} 条违规，${summary.unconnected} 项未连接（${Object.entries(summary.bySeverity).map(([k, v]) => `${k} ${v}`).join(', ') || '无'}）`,
        ...summary.items.map((v) => `  - [${v.severity}] ${v.type}: ${v.description}`),
        `报告：${report}`,
      ].join('\n')
    },
  })

  // ------------------------------------------------------------ mailbox
  const claim = async (root, task) => {
    await watchLog(`claim ${task.id} (${task.type}) root=${root}`)
    const hw = await readProject(root)
    const sessionId = hw.binding?.sessionId
    if (!sessionId) return false
    const file = join(root, 'hw', 'tasks', `${task.id}.json`)
    const attempt = (task.attempts ?? 0) + 1
    const claimed = { ...task, state: 'accepted', attempts: attempt, acceptedAt: nowIso(), claimedBy: 'dsh' }
    await writeJsonAtomic(file, claimed)
    hw.binding = { ...hw.binding, currentTaskId: task.id, status: 'running', heartbeatAt: nowIso() }
    await writeJsonAtomic(join(root, 'hw', 'hw.json'), hw)
    await appendEvent(root, 'task.accepted', { id: task.id, sessionId, attempt })
    const prompt = [
      `【HWF 任务 ${task.id}】${task.type}${task.unitId ? ` / 单元 ${task.unitId}` : ''}`,
      '',
      task.instruction,
      '',
      `工程根：${root}`,
      `允许范围：${JSON.stringify(task.guard ?? {})}`,
      `任务文件：hw/tasks/${task.id}.json`,
      '',
      '完成后：把 hw/tasks/<id>.json 的 state 改为 done 或 failed，并写 res-<id>.json（summary、artifacts、erc/drc 结论）。',
    ].join('\n')
    if (!ctx.sessionController || typeof ctx.sessionController.prompt !== 'function') {
      await writeJsonAtomic(file, { ...task, state: 'pending', attempts: attempt, lastError: 'sessionController unavailable' })
      await watchLog('claim skipped: sessionController unavailable')
      return false
    }
    try {
      await ctx.sessionController.prompt({
        requestId: `hwf-${task.id}-a${attempt}`,
        sessionId,
        mode: 'queue',
        content: [{ type: 'text', text: prompt }],
        clientTimeZone: Intl.DateTimeFormat().resolvedOptions().timeZone,
      }, new AbortController().signal)
      await appendEvent(root, 'task.prompted', { id: task.id, sessionId, attempt })
      return true
    } catch (error) {
      const message = String(error?.message ?? error)
      // Give the task back with its attempt count so the watcher backs off instead of
      // retrying every poll while the binding stays wrong.
      await writeJsonAtomic(file, { ...task, state: 'pending', attempts: attempt, lastError: message, lastTriedAt: nowIso() })
      await appendEvent(root, 'task.prompt-failed', { id: task.id, attempt, error: message })
      return false
    }
  }

  let ticking = false
  const tick = async () => {
    if (ticking || !autoClaim) return
    ticking = true
    try {
      const registered = await loadRegistry()
      for (const root of registered) knownRoots.add(root)
      // Bootstrapping: watch every configured project that already has a mailbox.
      for (const root of knownRoots) void saveRegistry(knownRoots).catch(() => {})
      if (!globalThis.__hwfTick) globalThis.__hwfTick = 0
      globalThis.__hwfTick += 1
      if (globalThis.__hwfTick % 30 === 1) {
        await watchLog(`tick roots=${knownRoots.size} registry=${registered.length}`)
      }
      for (const root of knownRoots) {
        for (const task of await listTasks(root)) {
          // A claim whose prompt never got picked up would otherwise stall forever.
          if (task.state === 'accepted') {
            // 已投递的任务不自动重排（智能体可能工作 >10 分钟，重排会重复发提示词）
            // 需要超时回收时显式配置 config.staleMinutes > 0
            const staleMinutes = Number(config.staleMinutes ?? 0)
            if (staleMinutes > 0) {
              const acceptedAt = Date.parse(task.acceptedAt ?? '')
              if (Number.isFinite(acceptedAt) && Date.now() - acceptedAt > staleMinutes * 60 * 1000) {
                const file = join(root, 'hw', 'tasks', `${task.id}.json`)
                await writeJsonAtomic(file, { ...task, state: 'pending', stale: true, lastTriedAt: nowIso() })
                await appendEvent(root, 'task.stale', { id: task.id })
              }
            }
            continue
          }
          if (task.state !== 'pending') continue
          const file = join(root, 'hw', 'tasks', `${task.id}.json`)
          if ((task.attempts ?? 0) >= maxAttempts) {
            if (!task.blocked) {
              await writeJsonAtomic(file, {
                ...task, blocked: true, blockedReason: 'prompt-failed', blockedAt: nowIso(),
              })
              await appendEvent(root, 'task.blocked', { id: task.id, attempts: task.attempts, error: task.lastError ?? null })
            }
            continue
          }
          if (await claim(root, task)) break
        }
      }
    } catch (error) {
      // A watcher tick must never throw into the plugin fiber, but it must be visible.
      await watchLog(`tick failed: ${String(error?.message ?? error)}`)
    } finally {
      ticking = false
    }
  }

  // ------------------------------------------------------------ studio
  // The in-DSH HWF window is a local page; keep its server alive with the profile.
  const studioPort = Number(config.studioPort ?? 8766)
  const startStudio = () => {
    const probe = createConnection({ host: '127.0.0.1', port: studioPort })
    probe.once('connect', () => { probe.destroy() })
    probe.once('error', () => {
      try {
        const child = spawn(flowPython(), ['-m', 'hwforge.studio.server', '--port', String(studioPort)], {
          cwd: flowPluginDir(),
          env: { ...process.env, PYTHONPATH: flowPluginDir(), PYTHONIOENCODING: 'utf-8' },
          detached: true,
          stdio: 'ignore',
          windowsHide: true,
        })
        child.unref()
      } catch (error) {
        void watchLog(`studio start failed: ${String(error?.message ?? error)}`)
      }
    })
  }
  ctx.effect(() => {
    startStudio()
    const timer = setInterval(startStudio, 60_000)
    if (typeof timer.unref === 'function') timer.unref()
    return () => clearInterval(timer)
  })

  ctx.effect(() => {
    const timer = setInterval(tick, Math.max(250, pollMs))
    if (typeof timer.unref === 'function') timer.unref()
    return () => clearInterval(timer)
  })

  // -------------------------------------------------------------- skill
  if (!ctx.skills || typeof ctx.skills.register !== 'function') {
    void watchLog('skills service unavailable; skipping SOP skill')
  }
  ctx.effect(() => {
    let disposed = false
    void (async () => {
      try {
        const raw = await readFile(join(SKILL_DIR, 'SKILL.md'), 'utf8')
        if (disposed) return
        const body = stripFrontmatter(raw)
        const description = (raw.match(/^description:\s*(.+)$/m)?.[1] ?? 'Hardware design SOP').replace(/^["']|["']$/g, '')
        ctx.skills.register({
          name: 'hardware-design-sop',
          description: truncate(description, 400),
          content: body,
          resourceBase: { kind: 'directory', path: SKILL_DIR },
        })
      } catch {
        // The tools stay usable without the skill.
      }
    })()
    return () => { disposed = true }
  })
}

// Find the hw/units directory whose folder name is `<id>` or starts with `<id>_`.
async function findUnitDir(root, unitId) {
  const dir = join(root, 'hw', 'units')
  for (const entry of await listDir(dir)) {
    if (!entry.isDirectory()) continue
    if (entry.name === unitId || entry.name.startsWith(`${unitId}_`)) {
      return join(dir, entry.name)
    }
  }
  return null
}
