'use strict'

/**
 * electron-builder 配置：Windows x64 + NSIS 一键安装（按用户安装，无需管理员）；
 * macOS（arm64 / x64）只出未签名的 .app 目录，`.dmg` / `.zip` 由
 * scripts/build-mac.mjs 在 ad-hoc 签名之后用 hdiutil / ditto 生成。
 *
 * 载荷布局（安装后）：
 *   %LOCALAPPDATA%\Programs\SugarAgent\
 *     SugarAgent.exe                       ← 轻量原生启动入口（Logo / 系统启动反馈）
 *     SugarAgentRuntime.exe                ← Electron 外壳
 *     resources\app.asar                   ← 外壳代码（electron/**）
 *     resources\tray.ico                   ← 托盘图标
 *     resources\runtime\…                  ← 内置运行时（python + app + plugins + skills 模板）
 *
 * 卸载策略：除用户数据外不留残留（升级不受影响）。
 *   · 安装目录：只保留 resources\runtime\{workspace,.config,.sugaragent}
 *     （见 nsis/installer.nsh 的 un.SugarAgentRemoveFiles 与 scripts/patch-nsis.mjs）
 *   · %APPDATA%\SugarAgent：由 deleteAppDataOnUninstall 删除；升级走 --updated，用户数据不删
 *   · %LOCALAPPDATA%\SugarAgent、%LOCALAPPDATA%\sugaragent*-updater、%TEMP%\sugaragent-*、
 *     sugaragent-desktop 协议与通知注册表键：由 nsis/installer.nsh 的 customUnInstall 清理
 */

const { existsSync } = require('node:fs')
const path = require('node:path')
const { installStartupLauncher } = require('./scripts/startup-launcher.cjs')
const { assertRuntimeArchives } = require('./scripts/runtime-archives.cjs')
const { assertBrowserBundle } = require('./scripts/browser-bundle.cjs')

const IS_WINDOWS = process.platform === 'win32'

// 安装器形态：assisted（默认，带向导页面）/ oneclick（双击即装，仅进度条）
const INSTALLER_STYLE = process.env.SUGARAGENT_INSTALLER_STYLE === 'oneclick' ? 'oneclick' : 'assisted'
const ASSISTED = INSTALLER_STYLE === 'assisted'
const SETUP_NAME = ASSISTED ? 'SugarAgent-Setup-${version}-x64.${ext}' : 'SugarAgent-Setup-${version}-x64-oneclick.${ext}'

module.exports = {
  appId: 'com.sugaragent.desktop',
  productName: 'SugarAgent',
  copyright: `Copyright © ${new Date().getFullYear()} SugarAgent`,
  // Windows 直接用 node_modules 里已下载好的 Electron 发行版，避免每次构建重复联网拉取。
  // macOS 交给 electron-builder 自己解析（@electron/get 会按 arch 取对应 darwin 包）。
  ...(IS_WINDOWS ? { electronDist: path.join(__dirname, 'node_modules', 'electron', 'dist') } : {}),
  directories: { output: process.env.SUGARAGENT_BUILD_OUTPUT || 'build/dist', buildResources: 'assets' },
  files: ['electron/**/*', 'package.json'],
  asar: true,
  protocols: [{ name: 'SugarAgent Desktop', schemes: ['sugaragent-desktop'] }],
  // 只保留中英两种 Chromium 语言包：默认 55 个语言包占 ~48MB
  electronLanguages: ['zh-CN', 'en-US'],
  extraResources: [
    // 复用载荷时也不把本机用户数据打进安装包，避免覆盖保留的配置/工作区。
    { from: 'build/payload', to: 'runtime', filter: ['**/*', '!.config{,/**}', '!.sugaragent{,/**}', '!workspace{,/**}'] },
    ...(IS_WINDOWS
      ? [{ from: 'assets/tray.ico', to: 'tray.ico' }]
      : [{ from: 'assets/trayTemplate.png', to: 'trayTemplate.png' },
        { from: 'assets/trayTemplate@2x.png', to: 'trayTemplate@2x.png' }]),
  ],
  win: {
    icon: 'assets/app.ico',
    target: [{ target: 'nsis', arch: ['x64'] }],
    executableName: 'SugarAgent',
    artifactName: SETUP_NAME,
  },
  nsis: {
    oneClick: !ASSISTED,
    // 先放开警告以便看清新页面的告警内容（定位后再决定是否恢复严格模式）
    warningsAsErrors: false,
    perMachine: false,
    allowElevation: false,
    // 定制安装器：本项目只做“仅当前用户”安装，跳过“为哪位用户安装”页
    include: path.join(__dirname, 'nsis', 'installer.nsh'),
    // 向导模式：允许用户自选安装位置，并提供“完成页”→ 可勾选立即运行
    allowToChangeInstallationDirectory: ASSISTED,
    createDesktopShortcut: true,
    createStartMenuShortcut: true,
    shortcutName: 'SugarAgent',
    uninstallDisplayName: 'SugarAgent 桌面版',
    // 卸载（非升级）时删除 %APPDATA%\SugarAgent（Electron userData：缓存/日志/状态）；
    // 安装目录内的工作目录与配置由 NSIS 侧另行保留，见 nsis/installer.nsh
    deleteAppDataOnUninstall: true,
    runAfterFinish: true,
    installerLanguages: ['zh_CN', 'en_US'],
    artifactName: SETUP_NAME,
  },
  // macOS：只打包目录。签名（ad-hoc 或 Developer ID）与 dmg 制作在 build-mac.mjs 完成，
  // 这样没证书的机器也能出可启动的包（arm64 必须至少 ad-hoc 签名）。
  mac: {
    category: 'public.app-category.productivity',
    icon: 'assets/app.icns',
    target: [{ target: 'dir', arch: ['arm64', 'x64'] }],
    identity: process.env.SUGARAGENT_MAC_IDENTITY || null,
    hardenedRuntime: false,
    gatekeeperAssess: false,
    darkModeSupport: true,
    extendInfo: {
      CFBundleDisplayName: 'SugarAgent',
      NSMicrophoneUsageDescription: 'SugarAgent 的语音输入需要访问麦克风。',
      NSCameraUsageDescription: 'SugarAgent 的视频相关功能需要访问摄像头。',
      NSAppleEventsUsageDescription: 'SugarAgent 需要控制终端以查看后台日志。',
    },
  },
  compression: process.env.SUGARAGENT_MAX_COMPRESSION === '1' ? 'maximum' : 'normal',
  beforePack: async () => {
    // assertRuntimeArchives / assertBrowserBundle 都以 Windows 载荷布局为准
    // （runtime-archives.json、node/node.exe）；macOS 载荷由
    // prepare-payload-macos.mjs 生成并在 afterPack 的 isMac 分支里校验。
    if (process.platform !== 'darwin') {
      assertRuntimeArchives(path.join(__dirname, 'build', 'payload'))
      assertBrowserBundle(path.join(__dirname, 'build', 'payload'), { repo: path.resolve(__dirname, '..') })
    }
  },
  afterPack: async context => {
    // 用 electron-builder 解析出的目标平台（而不是构建主机）判断，便于在任意主机上验证。
    const isMac = context.electronPlatformName === 'darwin'
    const resources = isMac
      ? path.join(context.appOutDir, `${context.packager.appInfo.productFilename}.app`, 'Contents', 'Resources')
      : path.join(context.appOutDir, 'resources')
    const payload = path.join(resources, 'runtime')
    const python = isMac
      ? path.join(payload, 'python', 'bin', 'python3')
      : path.join(payload, 'python', 'python.exe')
    const entry = path.join(payload, 'app', 'main.py')
    if (!existsSync(python) || !existsSync(entry)) {
      throw new Error(`载荷不完整：缺少 ${python} 或 ${entry}；请先运行 npm run payload`)
    }
    if (isMac) {
      // macOS 载荷由 scripts/prepare-payload-macos.mjs 生成，结构校验在那里完成；
      // Windows 专属的归档优化与浏览器清单校验不适用。
      if (!existsSync(path.join(payload, 'node', 'node'))) throw new Error('macOS 载荷缺少内置 Node：node/node')
      if (!existsSync(path.join(payload, 'browser-bundle.json'))) throw new Error('macOS 载荷缺少 browser-bundle.json')
      if (!existsSync(path.join(payload, 'runtime-manifest.json'))) throw new Error('macOS 载荷缺少 runtime-manifest.json')
      return
    }
    assertRuntimeArchives(payload)
    assertBrowserBundle(payload, { repo: path.resolve(__dirname, '..') })
    context.packager.appInfo.buildNumber = undefined
    await installStartupLauncher(context)
  },
}
