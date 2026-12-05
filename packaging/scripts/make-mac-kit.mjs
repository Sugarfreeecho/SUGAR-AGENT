#!/usr/bin/env node
'use strict'

/**
 * 生成 macOS 构建迁移包：把「在 Mac 上打出 dmg」所需的一切打成一个 zip。
 *
 *   node scripts/make-mac-kit.mjs                 # → ../outputs/SugarAgent-mac-build-kit-<版本>.zip
 *   node scripts/make-mac-kit.mjs --output D:/x   # 指定输出目录
 *
 * 收录范围与桌面版安装包一致：
 *   app/（含已构建前端 dist）、白名单技能、分级插件、浏览器扩展源码+dist、
 *   frontend 源码（载荷摘要需要）、当前扩展发布包、packaging 工程与图标。
 * 不收录：node_modules、仓库里的 python/（Windows 解释器）、packaging/build、
 *        用户配置与工作区数据。
 */

import fs from 'node:fs'
import path from 'node:path'
import crypto from 'node:crypto'
import { spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import { createRequire } from 'node:module'
import { copyTree, readPluginTiers, readSkillAllowlist, selectPlugins, selectSkills } from './prepare-payload.mjs'

const require = createRequire(import.meta.url)
const PACKAGE_JSON = JSON.parse(fs.readFileSync(path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'package.json'), 'utf8'))

const HERE = path.dirname(fileURLToPath(import.meta.url))
const PACKAGING = path.resolve(HERE, '..')
const REPO = path.resolve(PACKAGING, '..')
const VERSION = PACKAGE_JSON.version
const KIT_NAME = `SugarAgent-mac-build-kit-${VERSION}`
const STAGE_ROOT = path.join(PACKAGING, 'build', 'mac-kit')

const args = process.argv.slice(2)
const value = name => {
  const index = args.indexOf(name)
  return index >= 0 ? args[index + 1] : null
}
const OUTPUT_DIR = path.resolve(REPO, value('--output') || 'outputs')

const SKIP_NAMES = new Set([
  '__pycache__', '.pytest_cache', '.mypy_cache', 'node_modules', '.venv', 'venv',
  '.git', '.DS_Store', 'logs', '.build',
])

function log(message) {
  process.stdout.write(`${message}\n`)
}

function human(bytes) {
  return bytes > 1024 ** 3 ? `${(bytes / 1024 ** 3).toFixed(2)} GB` : `${(bytes / 1024 ** 2).toFixed(1)} MB`
}

function shouldSkip(relative) {
  const parts = relative.split(/[\\/]/)
  if (parts.some(part => SKIP_NAMES.has(part))) return true
  if (parts.some(part => part.startsWith('.build-'))) return true
  const base = parts[parts.length - 1]
  if (base.startsWith('.env')) return true
  return /\.(pyc|pyo)$/i.test(base)
}

/** 复制目录，按名字/后缀过滤；保留符号链接。 */
function copyFiltered(source, destination, extra = () => true) {
  fs.cpSync(source, destination, {
    recursive: true,
    dereference: false,
    filter: current => {
      const relative = path.relative(source, current)
      if (!relative) return true
      return !shouldSkip(relative) && extra(relative.split(path.sep).join('/'))
    },
  })
}

function copyFile(source, destination) {
  if (!fs.existsSync(source)) throw new Error(`缺少迁移包输入：${source}`)
  fs.mkdirSync(path.dirname(destination), { recursive: true })
  fs.copyFileSync(source, destination)
}

function measure(root) {
  let files = 0
  let bytes = 0
  const stack = [root]
  while (stack.length) {
    const directory = stack.pop()
    for (const entry of fs.readdirSync(directory, { withFileTypes: true })) {
      const full = path.join(directory, entry.name)
      if (entry.isDirectory() && !entry.isSymbolicLink()) stack.push(full)
      else if (entry.isFile()) { files += 1; bytes += fs.statSync(full).size }
    }
  }
  return { files, bytes }
}

function sha256(file) {
  return crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex')
}

const README = `# SugarAgent macOS 构建包（v${VERSION}）

这是一个「在 Mac 上打出 SugarAgent 桌面版 dmg」的完整迁移包：解压后按下面三步执行即可。
包内范围与 Windows 安装包一致（app 源码 + 已构建前端 + 白名单技能 + 分级插件 + 浏览器组件 + 打包工程）。

## 0. 前置（只需一次）

- macOS 12 及以上（Apple Silicon 出 arm64，Intel 出 x64）
- Xcode 命令行工具：\`xcode-select --install\`
- Node.js ≥ 20：\`node -v\` 确认
- uv（用来准备可搬移的 Python 3.10）：\`brew install uv\`
- 网络：首次 \`npm install\` 要下载 Electron darwin（约 100MB），pip 要装 darwin wheel

## 1. 构建

\`\`\`bash
bash build.sh                 # 当前架构
bash build.sh --arch x64      # Intel
bash build.sh --arch both     # 两种架构各一份
\`\`\`

等价的手动步骤：

\`\`\`bash
cd packaging
npm install
export SUGARAGENT_SKIP_BROWSER_BUILD=1   # 复用包内已构建的扩展；想重建就设 0
npm run dist:mac
\`\`\`

## 2. 产物

\`packaging/build/dist-mac/\` 下：

- \`SugarAgent-${VERSION}-arm64.dmg\` / \`.zip\`
- 若打 x64：\`SugarAgent-${VERSION}-x64.dmg\`

## 3. 安装与首次打开

把 \`SugarAgent.app\` 拖进「应用程序」，首次启动右键 →「打开」（未公证的包会被 Gatekeeper 拦一次），
或执行 \`xattr -dr com.apple.quarantine /Applications/SugarAgent.app\`。

## 包内有什么 / 没有什么

| 收录 | 不收录（会在 Mac 上生成或不需要） |
|---|---|
| \`app/\`（含 \`app/templates/dist\` 已构建前端） | \`node_modules\`（Mac 上 \`npm install\`） |
| \`workspace/skills/\`（白名单技能） | 仓库根的 \`python/\`（Windows 嵌入式解释器，约 100MB） |
| \`plugins/\`（system / system-external / extension 分级） | \`packaging/build/\` 中间产物 |
| \`browser-extension/\`（源码 + 已构建 dist） | 用户配置、workspace 会话、日志 |
| \`outputs/browser-extension/\`（当前版本 zip） | \`.git\`、缓存目录 |
| \`python/\` 由 uv 安装，Node 由官方包下载 |  |

包内 Python 依赖不预装：\`scripts/prepare-payload-macos.mjs\` 会用 uv 的 3.10 解释器
\`pip install --target\` 安装 \`requirements.desktop.txt\`（需联网）。

## 出问题看哪里

- 详细步骤与排错：\`packaging/HOWTO-macOS-build.md\`
- 构建脚本：\`packaging/scripts/build-mac.mjs\`、\`prepare-payload-macos.mjs\`
- 后端日志：\`~/Library/Application Support/SugarAgent/logs/\`

> 解压提示：macOS 自带 \`unzip\` 对非 ASCII 文件名不友好（会报 “write error”）。
> 本包内文件名已全部改为 ASCII；若仍异常，用 \`ditto -x -k <zip> <目标目录>\` 解压。
`

const BUILD_SH = `#!/usr/bin/env bash
# SugarAgent macOS 一键构建（由迁移包提供）
set -euo pipefail
cd "$(dirname "$0")"
ROOT="$(pwd)"

# 包内已带构建好的浏览器扩展；需要改扩展源码时用 SUGARAGENT_SKIP_BROWSER_BUILD=0
export SUGARAGENT_SKIP_BROWSER_BUILD="\${SUGARAGENT_SKIP_BROWSER_BUILD:-1}"

# zip 不保留可执行位时补一下（egress helper 的 shell 启动器）
chmod +x "$ROOT/app/native/sugaragent-egress-helper" 2>/dev/null || true

cd "$ROOT/packaging"
if [ ! -d node_modules ]; then
  echo "· 安装构建依赖（首次会下载 Electron darwin）…"
  npm install
fi
exec npm run dist:mac -- "$@"
`

function stage() {
  fs.rmSync(STAGE_ROOT, { recursive: true, force: true })
  const root = path.join(STAGE_ROOT, KIT_NAME)
  fs.mkdirSync(root, { recursive: true })

  log('· 拷贝 app/ …')
  copyFiltered(path.join(REPO, 'app'), path.join(root, 'app'))

  const allowlist = readSkillAllowlist()
  const skills = selectSkills(path.join(REPO, 'workspace', 'skills'), allowlist.names, {})
  if (skills.missing.length) throw new Error(`白名单技能缺失：${skills.missing.join(', ')}`)
  log(`· 拷贝技能（${skills.packaged.length} 个）…`)
  for (const skill of skills.packaged) {
    copyTree(skill.directory, path.join(root, 'workspace', 'skills', path.basename(skill.directory)), {
      excludeNames: new Set(['__pycache__', '.pytest_cache']),
    })
  }

  const plugins = selectPlugins(path.join(REPO, 'plugins'), readPluginTiers(), {})
  if (plugins.missing.length) throw new Error(`分级表插件缺失：${plugins.missing.join(', ')}`)
  log(`· 拷贝插件（${plugins.packaged.length} 个）…`)
  for (const plugin of plugins.packaged) {
    copyFiltered(path.join(REPO, 'plugins', plugin.name), path.join(root, 'plugins', plugin.name))
  }

  log('· 拷贝浏览器扩展（源码 + dist，排除 node_modules 与构建残留）…')
  const extension = path.join(REPO, 'browser-extension')
  for (const file of ['package.json', 'package-lock.json', 'sidepanel.html', 'tsconfig.json', 'vite.config.js',
    'LICENSE.playwright', 'README.md', 'upstream.json']) {
    copyFile(path.join(extension, file), path.join(root, 'browser-extension', file))
  }
  for (const directory of ['src', 'public', 'scripts']) {
    const source = path.join(extension, directory)
    if (fs.existsSync(source)) copyFiltered(source, path.join(root, 'browser-extension', directory))
  }
  copyFiltered(path.join(extension, 'dist'), path.join(root, 'browser-extension', 'dist'),
    relative => !relative.endsWith('.map'))

  log('· 拷贝 frontend 源码（载荷摘要与可选重建）…')
  for (const file of ['index.html', 'package.json', 'package-lock.json', 'vite.config.js', 'README.md']) {
    copyFile(path.join(REPO, 'frontend', file), path.join(root, 'frontend', file))
  }
  copyFiltered(path.join(REPO, 'frontend', 'src'), path.join(root, 'frontend', 'src'))

  const extensionVersion = JSON.parse(fs.readFileSync(path.join(extension, 'package.json'), 'utf8')).version
  log(`· 拷贝扩展发布包 ${extensionVersion} …`)
  for (const suffix of ['', '.sha256']) {
    copyFile(path.join(REPO, 'outputs', 'browser-extension', `sugaragent-browser-${extensionVersion}.zip${suffix}`),
      path.join(root, 'outputs', 'browser-extension', `sugaragent-browser-${extensionVersion}.zip${suffix}`))
  }

  log('· 拷贝 packaging 工程 …')
  for (const directory of ['electron', 'scripts', 'assets']) {
    copyFiltered(path.join(PACKAGING, directory), path.join(root, 'packaging', directory))
  }
  for (const file of ['package.json', 'package-lock.json', 'electron-builder.config.cjs', 'requirements.desktop.txt',
    'skills.allowlist.txt', 'browser-runtime.lock.json', 'browser-runtime-darwin.lock.json',
    'README.md']) {
    copyFile(path.join(PACKAGING, file), path.join(root, 'packaging', file))
  }
  // 包内文件名保持纯 ASCII：macOS 自带 unzip 遇到中文名会解压失败。
  copyFile(path.join(PACKAGING, 'HOWTO-macOS打包.md'), path.join(root, 'packaging', 'HOWTO-macOS-build.md'))

  fs.writeFileSync(path.join(root, 'README-FIRST.md'), README, 'utf8')
  fs.writeFileSync(path.join(root, 'build.sh'), BUILD_SH, 'utf8')
  // Windows 上 chmod 只是尽力而为；README 也让用户用 bash 方式运行。
  try { fs.chmodSync(path.join(root, 'build.sh'), 0o755) } catch { /* ignore */ }
  try { fs.chmodSync(path.join(root, 'app', 'native', 'sugaragent-egress-helper'), 0o755) } catch { /* ignore */ }

  return root
}

function zipFolder(root) {
  fs.mkdirSync(OUTPUT_DIR, { recursive: true })
  let target = path.join(OUTPUT_DIR, `${KIT_NAME}.zip`)
  for (let index = 2; fs.existsSync(target); index += 1) {
    target = path.join(OUTPUT_DIR, `${KIT_NAME}_v${index}.zip`)
  }
  log('· 压缩（bsdtar → zip）…')
  const result = spawnSync('tar.exe', ['-a', '-c', '-f', target, '-C', STAGE_ROOT, KIT_NAME], { stdio: 'inherit' })
  if (result.error) throw result.error
  if (result.status !== 0) throw new Error(`压缩失败（exit=${result.status}）`)
  return target
}

function main() {
  log(`SugarAgent macOS 构建迁移包 v${VERSION}`)
  const root = stage()
  const stats = measure(root)
  const archive = zipFolder(root)
  const digest = sha256(archive)
  fs.writeFileSync(`${archive}.sha256`, `${digest}  ${path.basename(archive)}\n`, 'utf8')

  const zipStats = fs.statSync(archive)
  log('')
  log(`✔ 迁移包：${archive}`)
  log(`  解压后 ${stats.files} 文件 / ${human(stats.bytes)}；zip ${human(zipStats.size)}`)
  log(`  sha256：${digest}`)
}

try {
  main()
} catch (error) {
  console.error(`\n✖ ${error.message}`)
  if (process.env.SUGARAGENT_DEBUG) console.error(error.stack)
  process.exitCode = 1
}
