// Shared filesystem, JSON, id, and event-log helpers for the HWF Host plugin.
import { createHash, randomUUID } from 'node:crypto'
import { appendFile, copyFile, mkdir, readFile, readdir, rename, stat, unlink, writeFile } from 'node:fs/promises'
import { dirname, isAbsolute, join, resolve } from 'node:path'

const encoder = new TextEncoder()

/** Write UTF-8 text (no BOM) atomically: temp file in the same directory, then rename. */
const writeQueues = new Map()
export function writeTextAtomic(file, text) {
  // Serialize writes to the same file in this process. Windows rename() can
  // return EPERM when two writers race on one target, leaving stale .tmp files.
  const previous = writeQueues.get(file) ?? Promise.resolve()
  const task = previous.catch(() => {}).then(() => atomicWrite(file, text))
  writeQueues.set(file, task)
  return task.finally(() => { if (writeQueues.get(file) === task) writeQueues.delete(file) })
}

async function atomicWrite(file, text) {
  await mkdir(dirname(file), { recursive: true })
  const tmp = `${file}.${process.pid}.${Date.now()}.${randomUUID().slice(0, 8)}.tmp`
  await writeFile(tmp, text, { encoding: 'utf8' })
  try {
    for (let attempt = 0; ; attempt += 1) {
      try {
        await rename(tmp, file)
        return
      } catch (error) {
        if (attempt >= 4 || !['EPERM', 'EACCES', 'EBUSY'].includes(error?.code)) throw error
        await new Promise((resolve) => setTimeout(resolve, 15 * (attempt + 1)))
      }
    }
  } catch (error) {
    try { await unlink(tmp) } catch { /* best effort */ }
    throw error
  }
}

export async function writeJsonAtomic(file, value) {
  await writeTextAtomic(file, `${JSON.stringify(value, null, 2)}\n`)
}

export async function readJson(file) {
  return JSON.parse(await readFile(file, 'utf8'))
}

export async function readJsonOr(file, fallback) {
  try {
    return await readJson(file)
  } catch {
    return fallback
  }
}

export async function exists(file) {
  try {
    await stat(file)
    return true
  } catch {
    return false
  }
}

export async function listDir(dir) {
  try {
    return await readdir(dir, { withFileTypes: true })
  } catch {
    return []
  }
}

/** Resolve and validate a project root. `allowed` limits which roots agents may touch. */
export function projectRoot(root, allowed = []) {
  if (typeof root !== 'string' || root.trim() === '') throw new Error('root 不能为空')
  if (!isAbsolute(root)) throw new Error(`root 必须是绝对路径：${root}`)
  const abs = resolve(root)
  if (allowed.length > 0) {
    const ok = allowed.some((a) => abs === resolve(a) || abs.startsWith(`${resolve(a)}\\`) || abs.startsWith(`${resolve(a)}/`))
    if (!ok) throw new Error(`root 不在允许的 projectRoots 内：${abs}`)
  }
  return abs
}

export const nowIso = () => new Date().toISOString()

/** Task id: req-YYYYMMDD-HHMMSS-<6 hex>. */
export function taskId(date = new Date()) {
  const p = (n, w = 2) => String(n).padStart(w, '0')
  const stamp = `${date.getFullYear()}${p(date.getMonth() + 1)}${p(date.getDate())}-${p(date.getHours())}${p(date.getMinutes())}${p(date.getSeconds())}`
  return `req-${stamp}-${randomUUID().slice(0, 6)}`
}

export const shortHash = (text) => createHash('sha256').update(text).digest('hex').slice(0, 12)

/** Append one line to hw/events/YYYY-MM-DD.jsonl.
 *
 * Appends instead of rewriting: a read-modify-write of the whole log grows quadratically
 * and leaves an unreadable file if the process dies mid-write.
 */
export async function appendEvent(root, type, data = {}) {
  const day = nowIso().slice(0, 10)
  const file = join(root, 'hw', 'events', `${day}.jsonl`)
  const line = `${JSON.stringify({ at: nowIso(), type, ...data })}\n`
  await mkdir(dirname(file), { recursive: true })
  await appendFile(file, line, 'utf8')
}

/** Copy a file into hw/backup/<stamp>-<name> and return the backup path. */
export async function backupFile(root, file) {
  if (!(await exists(file))) return null
  const stamp = nowIso().replace(/[:.]/g, '-')
  const target = join(root, 'hw', 'backup', `${stamp}-${file.split(/[\\/]/).pop()}`)
  await mkdir(dirname(target), { recursive: true })
  await copyFile(file, target)
  return target
}

export function truncate(text, max = 4000) {
  if (text.length <= max) return text
  return `${text.slice(0, max)}\n…（已截断，共 ${text.length} 字符）`
}

export const utf8ByteLength = (text) => encoder.encode(text).length
