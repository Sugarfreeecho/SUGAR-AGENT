#!/usr/bin/env node
'use strict'

/**
 * 组装 macOS 桌面版运行时载荷 → packaging/build/payload
 *
 * 与 Windows 版（prepare-payload.mjs）的差别：
 *   · Python 基座不是仓库里的嵌入式 CPython，而是 python-build-standalone
 *     （由 uv 安装）；载荷布局为 python/bin/python3 + python/lib/python3.x/site-packages，
 *     与 electron/main.js 的 darwin 分支、app/agent_tools.py 的 bin/ 查找保持一致。
 *   · 内置 Node 换成 nodejs.org 的 darwin 二进制（版本仍锁在 24.15.0）。
 *   · 飞书 SDK / PPT 图标归档优化与 Windows 版 NSIS 体积优化绑定，macOS 暂不做。
 *
 * 只能在 macOS 上运行：darwin wheel、Electron darwin 包和 codesign 都依赖主机。
 *
 * 用法：
 *   node scripts/prepare-payload-macos.mjs                 # 当前架构
 *   node scripts/prepare-payload-macos.mjs --arch arm64    # 指定架构（arm64 / x64）
 *   node scripts/prepare-payload-macos.mjs --python /path/to/python3.10
 *   node scripts/prepare-payload-macos.mjs --slim-python   # 仅单架构构建，签名前精简
 *   node scripts/prepare-payload-macos.mjs --skip-deps     # 复用已装好的 site-packages
 *   node scripts/prepare-payload-macos.mjs --output build/payload-test
 *
 * 若机器上没有 uv，先装：brew install uv（或 curl -LsSf https://astral.sh/uv/install.sh | sh）
 */

import fs from 'node:fs'
import path from 'node:path'
import os from 'node:os'
import { spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import { createRequire } from 'node:module'
import { copyTree, readPluginTiers, readSkillAllowlist, selectPlugins, selectSkills } from './prepare-payload.mjs'
import { runtimeDependency } from './prepare-browser-bundle.mjs'

const require = createRequire(import.meta.url)
const { sha256, filesUnder, browserInputs } = require('./browser-bundle.cjs')
const { cleanupPyc } = require('./payload-bytecode.cjs')
// 与 Windows 的 browser-runtime.lock.json 分开：那份文件参与浏览器组件摘要计算，
// 往里加 darwin 条目会让已发布的 Windows 载荷被判定过期。
const nodePolicy = require('../browser-runtime-darwin.lock.json')

const HERE = path.dirname(fileURLToPath(import.meta.url))
const PACKAGING = path.resolve(HERE, '..')
const REPO = path.resolve(PACKAGING, '..')
const BUILD = path.join(PACKAGING, 'build')
const REQUIREMENTS = path.join(PACKAGING, 'requirements.desktop.txt')
const PACKAGE_JSON = JSON.parse(fs.readFileSync(path.join(PACKAGING, 'package.json'), 'utf8'))
const PYTHON_BUILD_ENV = { ...process.env, PYTHONPATH: '', PYTHONNOUSERSITE: '1', PYTHONUTF8: '1', PYTHONDONTWRITEBYTECODE: '1' }

const flags = new Set(process.argv.slice(2))
const argValue = name => {
  const index = process.argv.indexOf(name)
  return index > 0 ? process.argv[index + 1] : null
}
const SLIM_PYTHON = flags.has('--slim-python')
const SKIP_DEPS = flags.has('--skip-deps')
const ARCH = argValue('--arch') || process.arch
const OUTPUT = path.resolve(PACKAGING, argValue('--output') || 'build/payload')
const EXPLICIT_PYTHON = argValue('--python') || process.env.SUGARAGENT_MAC_PYTHON || ''
const SKIP_BROWSER = flags.has('--skip-browser')

const APP_EXCLUDE_NAMES = new Set(['__pycache__', '.pytest_cache', '.mypy_cache', 'logs'])
const APP_EXCLUDE_REL = new Set(['.env', '.env.local', '.env.production', '.requirements.installed',
  'config.bin', 'model_profiles.json', 'mcp_servers.json', 'hooks.json', 'tool_search.json',
  'skill_states.json', 'mcp_tools_state.json'])
const PLUGIN_EXCLUDE_NAMES = new Set(['__pycache__', '.pytest_cache', 'node_modules', '.venv', 'venv',
  '.myagent-runtime', '.env', '.state', 'state.json', 'credentials.json', 'state.db', 'state.sqlite', 'state.sqlite3'])

function log(message) {
  process.stdout.write(`${message}\n`)
}

function human(bytes) {
  if (bytes > 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(2)} GB`
  if (bytes > 1024 ** 2) return `${(bytes / 1024 ** 2).toFixed(1)} MB`
  return `${(bytes / 1024).toFixed(0)} KB`
}

function run(command, args, options = {}) {
  const result = spawnSync(command, args, { stdio: 'inherit', shell: false, ...options })
  if (result.error) throw result.error
  if (result.status !== 0) throw new Error(`命令失败（exit=${result.status}）：${command} ${args.join(' ')}`)
  return result
}

function capture(command, args, options = {}) {
  return spawnSync(command, args, { encoding: 'utf8', ...options })
}

function inventory(root) {
  let files = 0
  let bytes = 0
  const stack = [root]
  while (stack.length) {
    const dir = stack.pop()
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name)
      if (entry.isDirectory() && !entry.isSymbolicLink()) stack.push(full)
      else if (entry.isFile()) { files += 1; bytes += fs.statSync(full).size }
    }
  }
  return { files, bytes }
}

// ------------------------------------------------------------------ python ---

function pythonProbe(exe, code) {
  const result = capture(exe, ['-I', '-B', '-S', '-c', code], { env: PYTHON_BUILD_ENV })
  if (result.status !== 0) throw new Error(`无法执行 ${exe}：${(result.stderr || '').trim()}`)
  return result.stdout.trim()
}

function assertStandalone(exe) {
  const info = JSON.parse(pythonProbe(exe, [
    'import json, platform, sys',
    'print(json.dumps({"version": platform.python_version(), "machine": platform.machine(),',
    '  "base_prefix": sys.base_prefix, "prefix": sys.prefix}))',
  ].join('\n')))
  const [major, minor] = info.version.split('.').map(Number)
  if (major !== 3 || minor < 10 || minor > 12) {
    throw new Error(`载荷要求 Python 3.10–3.12，当前是 ${info.version}（${exe}）`)
  }
  // Homebrew / python.org 的框架构建不能整体搬进 .app（install_name 里是绝对路径）。
  const unresolvable = /^\/(opt\/homebrew|usr\/local\/Cellar|Library\/Frameworks)/.test(info.base_prefix)
  if (unresolvable && !flags.has('--allow-system-python')) {
    throw new Error([
      `解释器 ${exe} 来自系统/Homebrew（${info.base_prefix}），复制到应用内无法启动。`,
      '请用 uv 安装独立构建：brew install uv && uv python install 3.10',
      '然后重跑，或显式指定：--python "$(uv python find 3.10)"',
      '（确实要用系统解释器请加 --allow-system-python，风险自负）',
    ].join('\n'))
  }
  const expectedMachine = ARCH === 'arm64' ? 'arm64' : 'x86_64'
  if (info.machine !== expectedMachine) {
    throw new Error([
      `目标架构 ${ARCH} 需要 ${expectedMachine} 的 Python，当前解释器是 ${info.machine}。`,
      'Apple Silicon 上打 x64 包：arch -x86_64 uv python install 3.10 后重试；',
      '或直接在 Intel Mac 上构建 x64。',
    ].join('\n'))
  }
  return info
}

/** 找到可整体搬移的 Python：显式路径 → uv 管理的 3.10 → PATH 上的 python3.10。 */
function resolvePython() {
  if (EXPLICIT_PYTHON) {
    const exe = path.resolve(EXPLICIT_PYTHON)
    if (!fs.existsSync(exe)) throw new Error(`--python 指向的文件不存在：${exe}`)
    return { exe, info: assertStandalone(exe) }
  }

  const uv = capture('uv', ['--version']).status === 0
  if (uv) {
    log('· 用 uv 准备 Python 3.10（python-build-standalone，可整体搬移）…')
    const installDir = path.join(BUILD, 'python-base')
    fs.mkdirSync(installDir, { recursive: true })
    const env = { ...PYTHON_BUILD_ENV, UV_PYTHON_INSTALL_DIR: installDir }
    // 只要 uv 自己装的解释器：系统/Homebrew 的 3.10 不能整体搬进 .app。
    const findManaged = () => capture('uv', ['python', 'find', '--managed-python', '3.10'], { env })
    let found = findManaged()
    if (found.status !== 0 || !found.stdout.trim()) {
      run('uv', ['python', 'install', '3.10'], { env })
      found = findManaged()
    }
    // 老版本 uv 不认 --managed-python 时退回普通查找；随后的 assertStandalone
    // 仍会拒绝 Homebrew / 系统解释器。
    if (found.status !== 0 || !found.stdout.trim()) found = capture('uv', ['python', 'find', '3.10'], { env })
    const exe = found.stdout.trim()
    if (found.status !== 0 || !exe) throw new Error('uv 未能提供 Python 3.10；请执行 uv python install 3.10 后重试')
    return { exe, info: assertStandalone(exe) }
  }

  for (const candidate of ['python3.10', 'python3.11', 'python3.12']) {
    const probe = capture('which', [candidate])
    if (probe.status === 0 && probe.stdout.trim()) {
      const exe = probe.stdout.trim()
      return { exe, info: assertStandalone(exe) }
    }
  }
  throw new Error([
    '未找到可打包的 Python 3.10–3.12。',
    '推荐：brew install uv && uv python install 3.10',
    '或：curl -LsSf https://astral.sh/uv/install.sh | sh',
  ].join('\n'))
}

/**
 * Node 的 fs.cpSync 会把相对符号链接解析成绝对链接（指向构建机路径）。
 * .app 里的 Python 会被判定为 “invalid destination for symbolic link in bundle”，
 * 且搬到别的机器后链接全断。这里把落在 origin 内的绝对链接改回相对链接。
 */
function relativizeSymlinks(root, origin) {
  let changed = 0
  const walk = directory => {
    for (const name of fs.readdirSync(directory)) {
      const full = path.join(directory, name)
      const stat = fs.lstatSync(full)
      if (stat.isSymbolicLink()) {
        const target = fs.readlinkSync(full)
        const resolved = path.isAbsolute(target) ? target : path.resolve(path.dirname(full), target)
        if (resolved !== origin && !resolved.startsWith(origin + path.sep)) continue
        const mapped = path.join(root, path.relative(origin, resolved))
        fs.rmSync(full)
        fs.symlinkSync(path.relative(path.dirname(full), mapped) || '.', full)
        changed += 1
      } else if (stat.isDirectory()) {
        walk(full)
      }
    }
  }
  walk(root)
  return changed
}

function copyPythonBase(exe, info, destination) {
  const version = info.version.split('.').slice(0, 2).join('.')
  // uv 用 <版本全名> 的真实目录 + <版本短名> 的符号链接两层布局；sys.base_prefix 可能返回
  // 符号链接那一层，直接 cpSync（dereference:false）会把载荷做成指向构建机绝对路径的坏链接。
  // 这里始终按真实目录复制，保证 .app 里的 Python 是可整体搬移的实体。
  const basePrefix = fs.realpathSync(info.base_prefix)
  const excludedPrefixes = new Set([
    `lib/python${version}/test`, `lib/python${version}/idle_test`,
    `lib/python${version}/tkinter/test`, 'share/man', 'share/doc',
  ])
  // Fresh builds bootstrap pip from the standard library. Never import
  // third-party packages or stale rg from the build interpreter.
  if (!SKIP_DEPS) {
    excludedPrefixes.add(`lib/python${version}/site-packages`)
    excludedPrefixes.add('bin/rg')
  }
  log(`· 复制 Python ${info.version} 基座（${basePrefix}）…`)
  fs.cpSync(basePrefix, destination, {
    recursive: true,
    dereference: false,
    filter: source => {
      const rel = path.relative(basePrefix, source).split(path.sep).join('/')
      if (!rel) return true
      if (rel.split('/').includes('__pycache__')) return false
      if (rel.endsWith('.pyc') || rel.endsWith('.pyo')) return false
      for (const prefix of excludedPrefixes) if (rel === prefix || rel.startsWith(prefix + '/')) return false
      return true
    },
  })
  const relinked = relativizeSymlinks(destination, basePrefix)
  if (relinked) log(`  · 修正符号链接为相对路径 ${relinked} 个`)
  const binary = path.join(destination, 'bin', 'python3')
  if (!fs.existsSync(binary)) throw new Error(`Python 基座复制后缺少 bin/python3：${binary}`)
  fs.chmodSync(binary, 0o755)
  // 让打包出来的解释器不再看到构建机的绝对前缀。
  for (const name of ['bin/python3.10', 'bin/python3.11', 'bin/python3.12']) {
    const target = path.join(destination, name)
    if (fs.existsSync(target) && !fs.lstatSync(target).isSymbolicLink()) fs.chmodSync(target, 0o755)
  }
  return { version, sitePackages: path.join(destination, 'lib', `python${version}`, 'site-packages') }
}

// ------------------------------------------------------------------- node ----

async function fetchFile(url, destination, expectedSha) {
  if (fs.existsSync(destination) && (!expectedSha || sha256(destination) === expectedSha)) return
  log(`· 下载固定版本 Node：${url}`)
  fs.mkdirSync(path.dirname(destination), { recursive: true })
  const response = await fetch(url, { signal: AbortSignal.timeout(300000) })
  if (!response.ok) throw new Error(`下载失败：${url}（HTTP ${response.status}）`)
  const temporary = `${destination}.partial-${process.pid}`
  try {
    fs.writeFileSync(temporary, Buffer.from(await response.arrayBuffer()))
    if (expectedSha && sha256(temporary) !== expectedSha) throw new Error(`下载校验失败：${url}`)
    fs.renameSync(temporary, destination)
  } finally {
    fs.rmSync(temporary, { force: true })
  }
}

async function stageNode(payload) {
  const target = nodePolicy.targets?.[ARCH]
  if (!target) throw new Error(`browser-runtime-darwin.lock.json 缺少 ${ARCH} 的 Node 锁定信息`)
  const cache = path.join(BUILD, 'browser-cache', `node-v${target.version}-darwin-${ARCH}`)
  const tarball = path.join(BUILD, 'browser-cache', `node-v${target.version}-darwin-${ARCH}.tar.gz`)
  await fetchFile(target.url, tarball, target.sha256)
  if (!fs.existsSync(path.join(cache, 'bin', 'node'))) {
    fs.rmSync(cache, { recursive: true, force: true })
    fs.mkdirSync(cache, { recursive: true })
    run('tar', ['-xzf', tarball, '-C', cache, '--strip-components=1'])
  }
  const binary = path.join(cache, 'bin', 'node')
  if (!fs.existsSync(binary)) throw new Error(`Node 解包后缺少 bin/node：${tarball}`)
  const probe = capture(binary, ['-p', 'JSON.stringify({version:process.versions.node,platform:process.platform,arch:process.arch})'])
  const actual = probe.status === 0 ? JSON.parse(probe.stdout) : {}
  if (actual.version !== target.version || actual.platform !== 'darwin' || actual.arch !== ARCH) {
    throw new Error(`内置 Node 版本或架构校验失败：${JSON.stringify(actual)}`)
  }
  fs.mkdirSync(path.join(payload, 'node'), { recursive: true })
  fs.copyFileSync(binary, path.join(payload, 'node', 'node'))
  fs.chmodSync(path.join(payload, 'node', 'node'), 0o755)
  const licenseCache = path.join(BUILD, 'browser-cache', 'node-LICENSE')
  await fetchFile(nodePolicy.licenseUrl, licenseCache, nodePolicy.licenseSha256)
  fs.copyFileSync(licenseCache, path.join(payload, 'node', 'LICENSE'))
  return { ...target, sha256: sha256(path.join(payload, 'node', 'node')) }
}

// ---------------------------------------------------------------- browser ----

function npmCommand() {
  const probe = capture('which', ['npm'])
  if (probe.status === 0 && probe.stdout.trim()) return probe.stdout.trim()
  throw new Error('未找到 npm：构建 macOS 版需要本机安装 Node.js（含 npm）')
}

function buildExtension(repo) {
  const extension = path.join(repo, 'browser-extension')
  const npm = npmCommand()
  const reuse = process.env.SUGARAGENT_SKIP_BROWSER_BUILD === '1'
    && fs.existsSync(path.join(extension, 'dist', 'manifest.json'))
  if (reuse) {
    log('· 复用现有扩展构建产物（SUGARAGENT_SKIP_BROWSER_BUILD=1）')
    return
  }
  log('· 构建浏览器扩展（npm ci → build → package）…')
  run(npm, ['ci', '--no-audit', '--no-fund'], { cwd: extension })
  run(npm, ['run', 'build'], { cwd: extension })
  run(npm, ['run', 'package'], { cwd: extension })
}

function productionDependencies(repo, mcpVersion) {
  const runtime = path.join(repo, 'plugins/browser-use/node')
  const lockDigest = sha256(path.join(runtime, 'package-lock.json'))
  const cache = path.join(BUILD, 'browser-cache', `mcp-${lockDigest}`)
  const stamp = path.join(cache, 'installed.json')
  const ready = fs.existsSync(stamp)
    && JSON.parse(fs.readFileSync(stamp, 'utf8')).lockDigest === lockDigest
    && ['@playwright/mcp', 'playwright', 'playwright-core']
      .every(name => fs.existsSync(path.join(cache, 'node_modules', name, 'package.json')))
    && JSON.parse(fs.readFileSync(path.join(cache, 'node_modules/@playwright/mcp/package.json'), 'utf8')).version === mcpVersion
  if (!ready) {
    fs.rmSync(cache, { recursive: true, force: true })
    fs.mkdirSync(cache, { recursive: true })
    for (const file of ['package.json', 'package-lock.json']) fs.copyFileSync(path.join(runtime, file), path.join(cache, file))
    log('· 安装锁定版浏览器生产依赖（不下载浏览器内核）…')
    run(npmCommand(), ['ci', '--omit=dev', '--ignore-scripts', '--no-audit', '--no-fund'], {
      cwd: cache,
      env: { ...process.env, PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD: '1', PLAYWRIGHT_SKIP_BROWSER_GC: '1' },
    })
    fs.writeFileSync(stamp, JSON.stringify({ lockDigest }))
  }
  // npm 在 macOS 上会生成 node_modules/.bin 符号链接，而发布清单不允许任何符号链接
  // （assertBrowserBundle 会直接报错）；运行时是 node 直连脚本，删掉不影响功能。
  // 放在缓存判定之外：旧缓存里已经生成的 .bin 也要清掉。
  fs.rmSync(path.join(cache, 'node_modules', '.bin'), { recursive: true, force: true })
  return { cache, lockDigest }
}

async function stageBrowser(payload, repo) {
  const runtime = path.join(repo, 'plugins/browser-use/node')
  const mcpVersion = runtimeDependency(runtime)
  buildExtension(repo)
  const extensionVersion = JSON.parse(fs.readFileSync(path.join(repo, 'browser-extension/package.json'), 'utf8')).version
  const pluginVersion = JSON.parse(fs.readFileSync(path.join(repo, 'plugins/browser-use/.myagent-plugin/plugin.json'), 'utf8')).version
  if (extensionVersion !== pluginVersion) throw new Error('浏览器扩展与后端插件版本不一致')
  const { cache, lockDigest } = productionDependencies(repo, mcpVersion)

  log('· 拷贝浏览器运行组件…')
  const pluginFiles = copyPluginSources(path.join(repo, 'plugins/browser-use'), path.join(payload, 'plugins/browser-use'))
  log(`  · 插件源码 ${pluginFiles} 文件`)
  fs.cpSync(path.join(cache, 'node_modules'), path.join(payload, 'plugins/browser-use/node/node_modules'), { recursive: true })
  for (const file of filesUnder(path.join(repo, 'browser-extension/dist'))) {
    if (file.endsWith('.map')) continue
    const destination = path.join(payload, 'browser-extension/dist', path.relative(path.join(repo, 'browser-extension/dist'), file))
    fs.mkdirSync(path.dirname(destination), { recursive: true })
    fs.copyFileSync(file, destination)
  }
  const archive = `sugaragent-browser-${extensionVersion}.zip`
  fs.mkdirSync(path.join(payload, 'outputs/browser-extension'), { recursive: true })
  for (const suffix of ['', '.sha256']) {
    const source = path.join(repo, 'outputs/browser-extension', archive + suffix)
    if (!fs.existsSync(source)) throw new Error(`缺少扩展发布包：${source}（先在 browser-extension 里执行 npm run package）`)
    fs.copyFileSync(source, path.join(payload, 'outputs/browser-extension', archive + suffix))
  }

  const catalog = capture(path.join(payload, 'node', 'node'), ['--input-type=module', '-e',
    'import {BrowserEngine} from "./plugins/browser-use/node/engine.mjs";const e=new BrowserEngine({generation:0});try{const t=await e.catalog();if(!t.some(x=>x.name==="browser_get_context")||!t.some(x=>x.name==="browser_click"))throw Error("Missing browser tools");console.log("BROWSER_CATALOG_OK "+t.length)}finally{await e.close()}'],
  {
    cwd: payload,
    timeout: 120000,
    env: {
      PATH: `${path.join(payload, 'node')}:${process.env.PATH || ''}`,
      HOME: process.env.HOME || '',
      TMPDIR: process.env.TMPDIR || '/tmp',
      PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD: '1',
    },
  })
  if (catalog.status !== 0 || !String(catalog.stdout || '').includes('BROWSER_CATALOG_OK')) {
    throw new Error(`内置浏览器组件自检失败：${catalog.error?.message || catalog.stderr || catalog.stdout}`)
  }
  log(`· ${catalog.stdout.trim()}`)

  const files = ['node', 'plugins/browser-use', 'browser-extension', 'outputs/browser-extension']
    .flatMap(relative => filesUnder(path.join(payload, relative)))
    .map(file => ({
      path: path.relative(payload, file).split(path.sep).join('/'),
      sha256: sha256(file),
      bytes: fs.statSync(file).size,
    }))
  const info = {
    schemaVersion: 1,
    version: extensionVersion,
    inputDigest: browserInputs(repo),
    lockDigest,
    node: null,
    files,
  }
  fs.writeFileSync(path.join(payload, 'browser-bundle.json'), `${JSON.stringify(info, null, 2)}\n`, 'utf8')
  return info
}

// ------------------------------------------------------------------ stages ---

function installDependencies(pythonBinary, sitePackages) {
  if (SKIP_DEPS) {
    log('· 跳过依赖安装（--skip-deps），复用现有 site-packages')
    return
  }
  ensurePip(pythonBinary, sitePackages)
  fs.mkdirSync(sitePackages, { recursive: true })
  const args = [
    '-B', '-m', 'pip', 'install',
    '--no-compile',
    '--disable-pip-version-check',
    '--no-warn-script-location',
    '--no-input',
    '--target', sitePackages,
    '-r', REQUIREMENTS,
  ]
  if (process.env.SUGARAGENT_PIP_INDEX) args.push('--index-url', process.env.SUGARAGENT_PIP_INDEX)
  log('· 安装精简依赖（首次约 2–5 分钟，全部为 darwin wheel）…')
  run(pythonBinary, args, { cwd: REPO, env: PYTHON_BUILD_ENV })
}

/** python-build-standalone 通常自带 pip；个别精简构建需要先 ensurepip。 */
function ensurePip(pythonBinary, sitePackages) {
  if (capture(pythonBinary, ['-I', '-B', '-m', 'pip', '--version'], { env: PYTHON_BUILD_ENV }).status === 0) return
  log('· 载荷解释器缺少 pip，尝试 ensurepip…')
  // Use a staging root so PEP 668 remains in force on uv interpreters.
  // Only transfer bootstrapped wheels into the newly created payload.
  const stage = fs.mkdtempSync(path.join(os.tmpdir(), 'sugaragent-bootstrap-'))
  try {
    const result = capture(pythonBinary, ['-I', '-B', '-m', 'ensurepip', '--root', stage, '--upgrade'],
      { env: PYTHON_BUILD_ENV, stdio: 'inherit' })
    const source = path.join(stage, fs.realpathSync(path.dirname(sitePackages)), 'site-packages')
    if (result.status !== 0 || !fs.existsSync(path.join(source, 'pip'))) {
      throw new Error('无法从独立解释器的 ensurepip 创建隔离依赖层')
    }
    fs.cpSync(source, sitePackages, {
      recursive: true, errorOnExist: true, force: false,
      filter: file => path.basename(file) !== '__pycache__' && !/\.py[co]$/.test(file),
    })
  } finally {
    fs.rmSync(stage, { recursive: true, force: true })
  }
}

/** 只拷贝插件源码：node_modules / 虚拟环境由各自的安装步骤处理。 */
function copyPluginSources(source, destination) {
  const skip = new Set(['node_modules', '.venv', 'venv', '__pycache__', '.pytest_cache', '.git'])
  let files = 0
  const stack = [[source, destination]]
  while (stack.length) {
    const [from, to] = stack.pop()
    fs.mkdirSync(to, { recursive: true })
    for (const entry of fs.readdirSync(from, { withFileTypes: true })) {
      if (skip.has(entry.name)) continue
      const full = path.join(from, entry.name)
      const target = path.join(to, entry.name)
      if (entry.isSymbolicLink()) continue
      if (entry.isDirectory()) stack.push([full, target])
      else if (entry.isFile()) {
        if (entry.name.endsWith('.pyc') || entry.name.endsWith('.pyo')) continue
        fs.copyFileSync(full, target)
        files += 1
      }
    }
  }
  return files
}

function ensureRipgrep(root, sitePackages) {
  const bin = path.join(root, 'bin')
  fs.mkdirSync(bin, { recursive: true })
  const existing = path.join(bin, 'rg')
  if (fs.existsSync(existing)) { fs.chmodSync(existing, 0o755); return existing }
  const found = []
  const stack = [sitePackages]
  while (stack.length) {
    const dir = stack.pop()
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name)
      if (entry.isDirectory()) stack.push(full)
      else if (entry.name === 'rg') found.push(full)
    }
  }
  if (!found.length) {
    log('· 注意：ripgrep wheel 未提供 bin/rg；文件搜索会退回 Python 扫描')
    return null
  }
  fs.copyFileSync(found[0], existing)
  fs.chmodSync(existing, 0o755)
  log(`· 已安装 ripgrep：${path.relative(path.dirname(root), existing)}`)
  return existing
}

function stagePythonLayer(pythonBinary) {
  const marker = path.join(OUTPUT, '.python-layer-staging')
  fs.writeFileSync(marker, 'new-payload', {flag:'wx', mode:0o600})
  try {
    const result = capture(pythonBinary, [
      '-I', '-B', '-S', path.join(HERE, 'stage-python-macos.py'), OUTPUT,
      ARCH === 'arm64' ? 'arm64' : 'x86_64', SLIM_PYTHON ? 'slim' : 'inventory',
    ], { env: PYTHON_BUILD_ENV })
    if (result.status !== 0) throw new Error(String(result.stderr || 'Python layer validation failed'))
    const layer = JSON.parse(result.stdout)
    const expected = argValue('--python-layer-sha256')
    if (flags.has('--python-layer-sha256') && expected !== layer.sha256) {
      throw new Error('Python 依赖层与期望摘要不符')
    }
    log(`· 内置 Python 层 ${layer.sha256}（${layer.files} 文件）`)
    return { ...layer, source: SKIP_DEPS ? 'reused' : 'desktop-requirements', requirements: sha256(REQUIREMENTS) }
  } finally {
    fs.unlinkSync(marker)
  }
}

function resolveSkillsDir(pythonBinary) {
  const probe = capture(pythonBinary, ['-B', path.join(REPO, 'app', 'workspace_paths.py'), '--project-root', REPO], {
    encoding: 'utf8', env: PYTHON_BUILD_ENV,
  })
  if (probe.status !== 0) throw new Error('无法读取技能模板目录配置：' + String(probe.stderr || '').trim())
  return JSON.parse(probe.stdout).skills_dir
}

function verifyImports(pythonBinary, sitePackages) {
  const probe = [
    'import importlib, sys',
    'sys.path.insert(0, sys.argv[1])',
    'mods = ["fastapi","uvicorn","httpx","openai","PIL","jsonschema","mcp",',
    '        "openpyxl","psutil","dotenv","yaml","orjson",',
    '        "tokenizers","multipart","croniter","tzdata"]',
    'missing = []',
    'for name in mods:',
    '    try: importlib.import_module(name)',
    '    except Exception as exc: missing.append(f"{name}: {exc}")',
    'print("IMPORT_CLEAN" if not missing else "IMPORT_FAIL " + "; ".join(missing))',
  ].join('\n')
  const result = capture(pythonBinary, ['-B', '-c', probe, sitePackages], { encoding: 'utf8', env: PYTHON_BUILD_ENV })
  const output = `${result.stdout || ''}${result.stderr || ''}`.trim()
  log(`· 依赖自检：${output.split(/\r?\n/).pop() || '（无输出）'}`)
  if (!output.includes('IMPORT_CLEAN')) throw new Error(`载荷依赖自检未通过：\n${output}`)
}

function dependenciesList(pythonBinary) {
  const result = capture(pythonBinary, ['-B', '-m', 'pip', 'list', '--format=freeze'], { encoding: 'utf8', env: PYTHON_BUILD_ENV })
  const lines = String(result.stdout || '').split(/\r?\n/).map(line => line.trim()).filter(Boolean)
  return lines.length ? lines : []
}

// ---------------------------------------------------------------------- main ---

async function main() {
  if (process.platform !== 'darwin') {
    throw new Error('macOS 载荷只能在 macOS 上准备（需要 darwin wheel 与内置 Node 的 darwin 二进制）')
  }
  if (!['arm64', 'x64'].includes(ARCH)) throw new Error(`不支持的架构：${ARCH}（只支持 arm64 / x64）`)

  log(`SugarAgent macOS 载荷准备 v${PACKAGE_JSON.version}（${ARCH}）`)
  log(`  仓库：${REPO}`)
  log(`  输出：${OUTPUT}`)

  const { exe, info } = resolvePython()
  log(`· 解释器：${exe}（Python ${info.version}）`)
  if (!fs.existsSync(path.join(REPO, 'app', 'templates', 'dist', 'index.html'))) {
    log('· 警告：app/templates/dist/index.html 不存在，界面会显示后端兜底页；请先构建前端')
  }

  fs.rmSync(OUTPUT, { recursive: true, force: true })
  fs.mkdirSync(OUTPUT, { recursive: true })

  log('· 拷贝 app/ ——')
  const appStats = copyTree(path.join(REPO, 'app'), path.join(OUTPUT, 'app'), {
    excludeNames: APP_EXCLUDE_NAMES,
    excludeRel: APP_EXCLUDE_REL,
    label: 'app',
  })

  const pluginSelection = selectPlugins(path.join(REPO, 'plugins'), readPluginTiers(), {})
  if (pluginSelection.missing.length) throw new Error(`分级表里的插件目录不存在：${pluginSelection.missing.join(', ')}`)
  fs.mkdirSync(path.join(OUTPUT, 'plugins'), { recursive: true })
  log('· 拷贝 plugins/ ——')
  const excludedFromBrowser = new Set(['browser-use'])
  for (const plugin of pluginSelection.packaged) {
    if (excludedFromBrowser.has(plugin.name)) continue // 由 stageBrowser 统一处理（含 node_modules）
    copyTree(path.join(REPO, 'plugins', plugin.name), path.join(OUTPUT, 'plugins', plugin.name), {
      excludeNames: PLUGIN_EXCLUDE_NAMES,
    })
  }

  const pythonDestination = path.join(OUTPUT, 'python')
  const { sitePackages } = copyPythonBase(exe, info, pythonDestination)
  const payloadPython = path.join(pythonDestination, 'bin', 'python3')
  installDependencies(payloadPython, sitePackages)
  fs.copyFileSync(path.join(HERE, 'mac-sitecustomize.py'), path.join(sitePackages, '../sitecustomize.py'))
  const rg = ensureRipgrep(pythonDestination, sitePackages)

  log('· 拷贝技能模板（白名单）——')
  const skillsRoot = resolveSkillsDir(payloadPython)
  const allowlist = readSkillAllowlist()
  const skills = selectSkills(skillsRoot, allowlist.names, {})
  if (skills.missing.length) throw new Error(`白名单里的技能未找到：${skills.missing.join(', ')}`)
  for (const skill of skills.packaged) {
    copyTree(skill.directory, path.join(OUTPUT, 'workspace-template', 'skills', path.basename(skill.directory)), {
      excludeNames: new Set(['__pycache__', '.pytest_cache']),
    })
  }
  log(`  · ${skills.packaged.length} 个技能：${skills.packaged.map(skill => skill.name).join(', ')}`)

  const node = await stageNode(OUTPUT)
  let browser = { version: null }
  if (!SKIP_BROWSER) {
    browser = await stageBrowser(OUTPUT, REPO)
    browser.node = { version: node.version, platform: node.platform, arch: node.arch, sha256: node.sha256 }
    const bundlePath = path.join(OUTPUT, 'browser-bundle.json')
    const bundle = JSON.parse(fs.readFileSync(bundlePath, 'utf8'))
    bundle.node = browser.node
    fs.writeFileSync(bundlePath, `${JSON.stringify(bundle, null, 2)}\n`, 'utf8')
  } else {
    fs.writeFileSync(path.join(OUTPUT, 'browser-bundle.json'), `${JSON.stringify({
      schemaVersion: 1, version: null, node: { version: node.version, platform: node.platform, arch: node.arch, sha256: node.sha256 }, files: [],
    }, null, 2)}\n`, 'utf8')
  }

  // cleanupPyc 只接受名为 payload / runtime 的目录（防止误删），自定义输出跳过。
  let bytecode = { files: 0, directories: 0, bytes: 0 }
  if (['payload', 'runtime'].includes(path.basename(OUTPUT))) {
    bytecode = cleanupPyc(OUTPUT)
    log(`· 清理松散字节码：${bytecode.files} 文件`)
  }
  // Hash the actual shipped tree after cleanup, before any signing.
  const pythonLayer = stagePythonLayer(payloadPython)
  verifyImports(payloadPython, sitePackages)

  const pythonVersion = pythonProbe(payloadPython, 'import platform;print(platform.python_version())')
  const stats = inventory(OUTPUT)
  // Optional local release policy. Never copy plugin code or state into the
  // payload from a previous installation. Only validated digests may enter it.
  const policy = process.env.SUGARAGENT_MAC_PREVIOUS_HOST_PINS
  const pins = policy ? JSON.parse(fs.readFileSync(policy, 'utf8')) : {}
  if (!pins || Array.isArray(pins) || typeof pins !== 'object' ||
      Object.entries(pins).some(([id, digest]) => !/^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(id) ||
        typeof digest !== 'string' || !/^[0-9a-f]{64}$/.test(digest) ||
        fs.existsSync(path.join(OUTPUT, 'plugins', id)))) {
    throw new Error('Invalid or conflicting previous host plugin pins')
  }
  const manifest = {
    ...(policy ? { previousHostPins: pins } : {}),
    schemaVersion: 1,
    product: PACKAGE_JSON.productName || 'SugarAgent',
    persistentLayout: 2,
    version: PACKAGE_JSON.version,
    platform: 'darwin',
    arch: ARCH,
    builtAt: new Date().toISOString(),
    python: pythonVersion,
    pythonLayer,
    dependencies: dependenciesList(payloadPython),
    skills: { mode: 'allowlist', packaged: skills.packaged.map(skill => skill.name) },
    plugins: pluginSelection.packaged.map(item => ({ id: item.name, tier: item.tier })),
    browser: { version: browser.version, node: node.version },
    archiveOptimization: 'skipped-on-macos',
    ripgrep: rg ? path.relative(OUTPUT, rg).split(path.sep).join('/') : null,
    bytecodeCleanup: bytecode,
    stats,
  }
  fs.writeFileSync(path.join(OUTPUT, 'runtime-manifest.json'), `${JSON.stringify(manifest, null, 2)}\n`, 'utf8')

  log('')
  log(`✔ macOS 载荷完成：${stats.files} 文件 / ${human(stats.bytes)} / Python ${pythonVersion} / Node ${node.version}`)
  log(`  app: ${appStats.files} 文件；技能 ${skills.packaged.length} 个；插件 ${pluginSelection.packaged.length} 个`)
}

main().catch(error => {
  console.error(`\n✖ ${error.message}`)
  if (process.env.SUGARAGENT_DEBUG) console.error(error.stack)
  process.exitCode = 1
})
