'use strict'
const fs = require('node:fs')
const path = require('node:path')

// Only for a supervised, fresh Mac install. No user-controlled paths in the
// marker. A missing generation, partial initialization or override is an error,
// never permission to seed an empty replacement for an existing workspace.
function persistentLayout({runtime, user, env, platform}) {
  if (platform !== 'darwin') return null
  const root = path.join(user, 'runtime-data-v1')
  const marker = path.join(user, '.sugaragent-profile')
  const stat = dir => fs.lstatSync(dir, {throwIfNoEntry:false})
  const saved = stat(marker)
  if (!saved && env.SUGARAGENT_NEW_PROFILE !== '1' && !stat(root)) return null
  const workDir = path.join(root, 'workspace')
  const hostSite = path.join(root, 'python-site')
  const conflict = () => { throw new Error('持久目录缺失、不安全或与旧配置冲突。请检查原有工作区及机主依赖目录。') }
  const unsafe = (file, mask = 0o077) => !file || file.uid !== process.getuid() || (file.mode & mask)
  const parent = stat(user)
  if (unsafe(parent, 0o022) || !parent.isDirectory() || fs.realpathSync(user) !== user) conflict()
  if (env.WORK_DIR || env.SKILLS_DIR || env.AGENT_HOST_SITE_DIR) conflict()
  if (stat(path.join(user, 'workspace')) || stat(path.join(runtime, 'workspace')) ||
      stat(path.join(runtime, '.config', 'python-site'))) conflict()
  if (!saved) {
    if (stat(root) || ['.config', '.sugaragent', 'app/.env'].some(p => stat(path.join(runtime,p)))) conflict()
    for (const directory of [root, workDir, hostSite]) fs.mkdirSync(directory, {mode:0o700})
    fs.writeFileSync(marker, 'v1\n', {flag:'wx', mode:0o600})
  } else if (unsafe(saved) || !saved.isFile() || saved.nlink !== 1 || saved.size !== 3 ||
             fs.readFileSync(marker, 'utf8') !== 'v1\n') conflict()
  for (const directory of [root, workDir, hostSite]) {
    const info = stat(directory)
    if (unsafe(info) || !info.isDirectory()) conflict()
  }
  return {workDir, hostSite}
}
module.exports = { persistentLayout }
