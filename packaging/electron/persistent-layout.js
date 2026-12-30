'use strict'
const fs = require('node:fs')
const path = require('node:path')

// mac_profile.py is the sole owner of layout creation, validation and legacy paths.
function persistentLayout({runtime, user, env, platform, python, spawnSync}) {
  if (platform !== 'darwin') return null
  if (!python || typeof spawnSync !== 'function') throw new Error('缺少 macOS 用户目录校验器')
  fs.mkdirSync(user, {recursive:true, mode:0o700})
  const probe = spawnSync(python, ['-I', '-B', path.join(runtime, 'app', 'mac_profile.py'), user], {
    env, encoding:'utf8', timeout:30000, cwd:user,
  })
  if (probe.status !== 0) throw new Error('无法确认外置用户目录，请用 migrate-mac.sh 核对旧版迁移状态。')
  const result = JSON.parse(probe.stdout)
  if (result.cwd !== path.join(user, 'runtime-data-v1') ||
      ['workDir','skillsDir','logDir','hostSite'].some(k => !path.isAbsolute(result[k]))) {
    throw new Error('无效的用户数据目录')
  }
  return { ...result, writable:false }
}
module.exports = { persistentLayout }
