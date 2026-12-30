#!/usr/bin/env node
'use strict'

/**
 * macOS 一键出包：载荷 → electron-builder（dir）→ 签名（默认 ad-hoc）→ dmg + zip
 *
 *   node scripts/build-mac.mjs                     # 当前架构
 *   node scripts/build-mac.mjs --arch arm64        # 只出 Apple Silicon
 *   node scripts/build-mac.mjs --arch both         # arm64 + x64 各一份
 *   node scripts/build-mac.mjs --skip-payload      # 复用现有 build/payload
 *   node scripts/build-mac.mjs --electron-zip /path/to/electron.zip --zip-only
 *
 * 为什么不用 electron-builder 的 dmg 目标：没证书时 electron-builder 会完全跳过签名，
 * 而 Apple Silicon 上未签名的 .app 会被系统判定为“已损坏”。这里先打目录、用
 * codesign -s - 做 ad-hoc 签名，再用 hdiutil / ditto 产 dmg 与 zip。
 *
 * 有 Developer ID 时：export SUGARAGENT_MAC_IDENTITY="Developer ID Application: ..."
 * 公证（可选）：xcrun notarytool submit <dmg> --apple-id ... --team-id ... --password ...
 */

import fs from 'node:fs'
import { createHash } from 'node:crypto'
import path from 'node:path'
import { spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const PACKAGING = path.resolve(HERE, '..')
const DIST = path.join(PACKAGING, 'build', 'dist-mac')
const PACKAGE_JSON = JSON.parse(fs.readFileSync(path.join(PACKAGING, 'package.json'), 'utf8'))
const IDENTITY = process.env.SUGARAGENT_MAC_IDENTITY || '-'

const args = process.argv.slice(2)
const flag = name => args.includes(name)
const value = name => {
  const index = args.indexOf(name)
  return index >= 0 ? args[index + 1] : null
}

function log(message) {
  process.stdout.write(`${message}\n`)
}

function run(command, commandArgs, options = {}) {
  log(`\n$ ${command} ${commandArgs.join(' ')}`)
  const result = spawnSync(command, commandArgs, { stdio: 'inherit', shell: false, ...options })
  if (result.error) throw result.error
  if (result.status !== 0) throw new Error(`命令失败（exit=${result.status}）：${command}`)
  return result
}

function capture(command, commandArgs, options = {}) {
  return spawnSync(command, commandArgs, { encoding: 'utf8', ...options })
}

function human(bytes) {
  return bytes > 1024 ** 3 ? `${(bytes / 1024 ** 3).toFixed(2)} GB` : `${(bytes / 1024 ** 2).toFixed(1)} MB`
}

function appOutputDir(arch) {
  return path.join(DIST, arch === 'arm64' ? 'mac-arm64' : 'mac')
}

function assertHost() {
  if (process.platform !== 'darwin') throw new Error('macOS 安装包只能在 macOS 上构建（dmg 依赖 hdiutil，签名依赖 codesign）')
  if (!fs.existsSync(path.join(PACKAGING, 'node_modules', 'electron-builder', 'cli.js'))) {
    throw new Error('缺少 electron-builder：先在 packaging/ 执行 npm install')
  }
  for (const tool of ['codesign', 'ditto', ...(flag('--zip-only') ? [] : ['hdiutil'])]) {
    if (capture('which', [tool]).status !== 0) throw new Error(`缺少系统命令：${tool}`)
  }
}

function preparePayload(arch) {
  run(process.execPath, [path.join(HERE, 'prepare-payload-macos.mjs'), '--arch', arch,
    ...(flag('--slim-python') ? ['--slim-python'] : [])], { cwd: PACKAGING })
}

function icons() {
  // 图标已在仓库里（assets/app.icns / trayTemplate*.png）；这里只在缺失时补生成。
  const required = ['app.icns', 'trayTemplate.png', 'trayTemplate@2x.png']
    .map(name => path.join(PACKAGING, 'assets', name))
  if (required.every(file => fs.existsSync(file))) return
  const python = path.join(PACKAGING, 'build', 'payload', 'python', 'bin', 'python3')
  if (!fs.existsSync(python)) throw new Error('缺少图标资源，且没有载荷 Python 可用来生成；先跑一次载荷准备')
  run(python, ['-B', path.join(HERE, 'make-icons.py')], { cwd: PACKAGING })
}

function packDir(arch) {
  const local = []
  if (flag('--electron-zip')) {
    const zip = path.resolve(value('--electron-zip') || '')
    const name = `electron-v${PACKAGE_JSON.devDependencies.electron}-darwin-${arch}.zip`
    const checks = JSON.parse(fs.readFileSync(path.join(PACKAGING, 'node_modules/electron/checksums.json'), 'utf8'))
    if (!fs.lstatSync(zip).isFile() || path.extname(zip) !== '.zip' ||
        createHash('sha256').update(fs.readFileSync(zip)).digest('hex') !== checks[name]) {
      throw new Error(`本地 Electron 包与 ${name} 校验值不符`)
    }
    local.push(`--config.electronDist=${zip}`)
  }
  run(process.execPath, [
    path.join(PACKAGING, 'node_modules', 'electron-builder', 'cli.js'),
    '--config', 'electron-builder.config.cjs',
    '--mac', '--dir', `--${arch}`, '--publish', 'never', ...local,
  ], {
    cwd: PACKAGING,
    env: { ...process.env, CSC_IDENTITY_AUTO_DISCOVERY: 'false', SUGARAGENT_BUILD_OUTPUT: DIST },
  })
}

function signApp(appPath) {
  log(`\n· 签名（${IDENTITY === '-' ? 'ad-hoc' : IDENTITY}）…`)
  run('codesign', ['--force', '--deep', '--sign', IDENTITY, '--timestamp=none', appPath])
  run('codesign', ['--verify', '--deep', '--strict', '--verbose=2', appPath])
  const info = capture('codesign', ['-dv', '--verbose=4', appPath])
  const signature = String(info.stderr || '').match(/Signature=(.+)/)
  log(`· 签名校验通过${signature ? `（${signature[1].trim()}）` : ''}`)
}

function makeDmg(appPath, arch) {
  const dmg = path.join(DIST, `SugarAgent-${PACKAGE_JSON.version}-${arch}.dmg`)
  fs.rmSync(dmg, { force: true })
  log('\n· 生成 dmg…')
  run('hdiutil', ['create', '-volname', 'SugarAgent', '-srcfolder', appPath, '-ov', '-format', 'UDZO', dmg])
  return dmg
}

function makeZip(appPath, arch) {
  const zip = path.join(DIST, `SugarAgent-${PACKAGE_JSON.version}-${arch}.zip`)
  fs.rmSync(zip, { force: true })
  log('\n· 生成 zip（保留 .app 的符号链接与权限）…')
  run('ditto', ['-c', '-k', '--sequesterRsrc', '--keepParent', appPath, zip])
  return zip
}

function build(arch) {
  log(`\n===== SugarAgent ${PACKAGE_JSON.version} · macOS ${arch} =====`)
  if (!flag('--skip-payload')) preparePayload(arch)
  icons()
  packDir(arch)

  const appPath = path.join(appOutputDir(arch), 'SugarAgent.app')
  if (!fs.existsSync(appPath)) throw new Error(`未找到打包结果：${appPath}`)
  const payload = path.join(appPath, 'Contents', 'Resources', 'runtime')
  for (const required of ['python/bin/python3', 'app/main.py', 'node/node', 'runtime-manifest.json']) {
    if (!fs.existsSync(path.join(payload, required))) throw new Error(`应用内载荷缺少 ${required}：${appPath}`)
  }

  signApp(appPath)
  // Lock the shipped runtime after signing. Never follow a symlink while
  // changing modes. The bundle is replaced as a unit on subsequent upgrades.
  function readOnly(entry) {
    const info = fs.lstatSync(entry)
    if (info.isSymbolicLink()) return
    if (info.isDirectory()) {
      for (const name of fs.readdirSync(entry)) readOnly(path.join(entry, name))
    }
    fs.chmodSync(entry, info.mode & 0o555)
  }
  readOnly(payload)
  run('codesign', ['--verify', '--deep', '--strict', appPath])
  return [...(flag('--zip-only') ? [] : [makeDmg(appPath, arch)]), makeZip(appPath, arch)]
}

function main() {
  assertHost()
  const requested = value('--arch') || process.arch
  const arches = requested === 'both' ? ['arm64', 'x64'] : [requested]
  for (const arch of arches) if (!['arm64', 'x64'].includes(arch)) throw new Error(`不支持的架构：${arch}`)
  if (flag('--electron-zip') && arches.length > 1) throw new Error('--electron-zip 只支持单一架构')
  if (flag('--skip-payload') && arches.length > 1) {
    throw new Error('--skip-payload 只能配合单一架构使用：载荷里的 Python / Node 是区分架构的')
  }

  const artifacts = []
  for (const arch of arches) artifacts.push(...build(arch))

  log('\n构建产物：')
  for (const file of artifacts) log(`  ${file}（${human(fs.statSync(file).size)}）`)
  log('\n已验证本地签名。发布前仍需验证 Developer ID、时间戳、公证与 Gatekeeper。')
}

try {
  main()
} catch (error) {
  console.error(`\n✖ ${error.message}`)
  if (process.env.SUGARAGENT_DEBUG) console.error(error.stack)
  process.exitCode = 1
}
