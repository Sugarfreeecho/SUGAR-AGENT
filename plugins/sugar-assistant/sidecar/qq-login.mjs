#!/usr/bin/env node
/**
 * QQ 机器人扫码绑定（走腾讯官方 `@tencent-connect/qqbot-connector`）。
 *
 * 协议与 `wechat-login.mjs` 对齐：
 *   - 向 stdout 输出 `SUGAR_LOGIN_EVENT {...}`，供宿主 `host.py` 轮询并在控制台内联展示二维码
 *   - 传 `--emit-secret`（仅由 host.py 使用）时，在最终 `SUGAR_LOGIN_CREDENTIALS {...}` 中把
 *     AppID / AppSecret / userOpenid 交给宿主，由宿主用 DPAPI 加密写入 `credentials.json`
 *   - 传 `--web` 时额外起本地扫码页（http://127.0.0.1:8788/）
 */
import http from "node:http"
import readline from "node:readline"
import { exec } from "node:child_process"

let startQrConnect
try {
  ;({ startQrConnect } = await import("@tencent-connect/qqbot-connector"))
} catch (error) {
  console.log(
    `SUGAR_LOGIN_EVENT ${JSON.stringify({
      phase: "failed",
      step: "failed",
      error: `缺少 @tencent-connect/qqbot-connector，请在 sidecar 目录执行 npm install：${String(error?.message || error)}`,
    })}`,
  )
  process.exit(3)
}

let qrRenderer = null
try {
  const mod = await import("qrcode")
  qrRenderer = mod.default ?? mod
} catch {
  qrRenderer = null
}

async function renderQrDataUrl(url) {
  if (!qrRenderer || !url) return ""
  try {
    return await qrRenderer.toDataURL(url, { width: 480, margin: 2 })
  } catch {
    return ""
  }
}

const useWeb = process.argv.includes("--web")
const emitSecret = process.argv.includes("--emit-secret")
const view = { phase: "running", step: "requesting", qrUrl: "", qrDataUrl: "", accountId: "", userOpenid: "", message: "", error: "" }

function emitEvent(patch = {}) {
  Object.assign(view, patch)
  console.log(`SUGAR_LOGIN_EVENT ${JSON.stringify(view)}`)
}

let stopConnect = null
function cleanup() {
  if (typeof stopConnect === "function") {
    try {
      stopConnect()
    } catch {
      /* ignore */
    }
    stopConnect = null
  }
}

process.on("SIGINT", () => {
  cleanup()
  process.exit(0)
})

if (!process.stdin.isTTY) {
  const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity })
  rl.on("line", (rawLine) => {
    const line = rawLine.trim()
    if (!line) return
    try {
      const msg = JSON.parse(line)
      if (msg.type === "cancel") {
        cleanup()
        process.exit(0)
      }
    } catch {
      /* ignore */
    }
  })
}

if (useWeb) {
  const page = `<!doctype html><meta charset="utf-8"><title>QQ 机器人扫码绑定 · 小Sugar助手</title>
<style>body{background:#0f1115;color:#e6e8ee;font:14px/1.6 "Microsoft YaHei",system-ui;display:flex;
justify-content:center;padding-top:8vh}main{width:420px}h1{font-size:18px;margin:0 0 6px}
p{color:#8b93a7;font-size:13px}img{width:240px;height:240px;background:#fff;padding:8px;border-radius:10px}</style>
<main><h1>QQ 机器人扫码绑定</h1><p id="msg">正在申请绑定二维码…</p>
<img id="qr" alt="二维码" style="display:none"/>
<p id="foot"></p></main>
<script>
let timer=setInterval(refresh,1200);
async function refresh(){
  const s=await (await fetch('/state')).json();
  document.getElementById('msg').textContent = s.message ||
    ({running:'请用手机 QQ 扫码绑定',succeeded:'绑定成功，可以关闭此页',failed:'绑定失败：'+s.error})[s.phase]||s.phase;
  const src=s.qrDataUrl||'';
  if(src){const img=document.getElementById('qr');img.style.display='block';img.src=src}
  if(s.phase==='succeeded'||s.phase==='failed')clearInterval(timer);
}
</script>`

  const server = http.createServer((req, res) => {
    if (req.url === "/") {
      res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" })
      res.end(page)
      return
    }
    if (req.url === "/state") {
      res.writeHead(200, { "Content-Type": "application/json; charset=utf-8" })
      res.end(JSON.stringify(view))
      return
    }
    res.writeHead(404)
    res.end()
  })
  await new Promise((resolve) => server.listen(8788, "127.0.0.1", resolve))
  const url = "http://127.0.0.1:8788/"
  console.log(`绑定页面：${url}`)
  if (!process.env.SUGAR_NO_OPEN) {
    if (process.platform === "win32") exec(`start "" "${url}"`)
    else if (process.platform === "darwin") exec(`open "${url}"`)
    else exec(`xdg-open "${url}"`)
  }
}

emitEvent({ phase: "running", step: "requesting", message: "正在向 QQ 开放平台申请扫码绑定任务…" })

try {
  stopConnect = startQrConnect(
    {
      onQrDisplayed: async (url) => {
        const qrDataUrl = await renderQrDataUrl(url)
        emitEvent({
          phase: "running",
          step: "waiting",
          qrUrl: url,
          qrDataUrl,
          message: "请用手机 QQ 扫描二维码完成机器人绑定",
        })
        if (!emitSecret) {
          console.log("\n请用手机 QQ 扫码或打开绑定链接：\n")
          console.log(url)
        }
      },
      onQrExpired: () => {
        emitEvent({
          phase: "running",
          step: "refreshing",
          message: "二维码已过期，正在自动刷新…",
        })
      },
      onSuccess: (credentials) => {
        const first = Array.isArray(credentials) ? credentials[0] : credentials
        if (!first?.appId || !first?.appSecret) {
          emitEvent({ phase: "failed", step: "failed", error: "扫码成功但未返回有效凭据" })
          cleanup()
          process.exit(1)
          return
        }
        const appId = String(first.appId)
        const appSecret = String(first.appSecret)
        const userOpenid = typeof first.userOpenid === "string" ? first.userOpenid : ""
        if (emitSecret) {
          console.log(
            `SUGAR_LOGIN_CREDENTIALS ${JSON.stringify({ appId, appSecret, userOpenid })}`,
          )
        }
        emitEvent({
          phase: "succeeded",
          step: "done",
          qrUrl: "",
          qrDataUrl: "",
          accountId: appId,
          userOpenid,
          message: `QQ 机器人绑定成功（AppID: ${appId}）`,
        })
        cleanup()
        process.exit(0)
      },
      onFailure: (error) => {
        emitEvent({ phase: "failed", step: "failed", error: String(error?.message || error) })
        cleanup()
        process.exit(1)
      },
    },
    { displayQrCodeToConsole: false, source: "sugar-assistant" },
  )
} catch (error) {
  emitEvent({ phase: "failed", step: "failed", error: String(error?.message || error) })
  cleanup()
  process.exit(1)
}
