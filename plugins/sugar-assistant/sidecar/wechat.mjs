#!/usr/bin/env node
/**
 * 微信 sidecar（v2 完整版）：基于 vendored `@dsh-wechat/core`（iLink Bot 协议）。
 *
 * 能力对齐飞书通道与 dsh-wechat：
 *   - 入站文本 + 图片/文件/语音/视频自动下载解密落盘（保留原文件名，重名自动编号）
 *   - 语音自动 SILK → WAV 解码（安装 silk-wasm 时）+ 携带服务端转写 transcript
 *   - 引用消息（ref_msg）解析与本地 500 条持久化引用缓存
 *   - 出站文本（按 2000 字切段）+ 原生图片/视频/文件 AES 加密上传发送
 *   - 输入中状态指示器（setTyping）
 *   - token 过期（errcode -14）结构化上报，不静默吞错
 *   - 退出前通知服务端（notifyStop）
 *
 * 协议：JSON Lines v2（与 SidecarChannel 双向对接）。
 */
import crypto from "node:crypto"
import fs from "node:fs"
import path from "node:path"
import { fileURLToPath } from "node:url"

const corePath =
  process.env.WECHAT_CORE ||
  new URL("../vendor/wechat-core/src/index.ts", import.meta.url).href

const {
  ChannelMonitor,
  STALE_TOKEN_ERRCODE,
  downloadItemMedia,
  sendFile,
  sendImage,
  sendText,
  sendVideo,
  uploadFile,
  uploadImage,
  uploadVideo,
} = await import(corePath)

const dataDir = process.env.SUGAR_DATA_DIR || fileURLToPath(new URL("../state", import.meta.url))
const statePath = process.env.WECHAT_STATE || path.join(dataDir, "wechat-account.json")
const inboundDir = path.join(dataDir, "inbound", "wechat")
const quoteCachePath = path.join(dataDir, "wechat-quote-cache.json")
const groupHistoryPath = path.join(dataDir, "wechat-group-history.json")

if (!statePath || !fs.existsSync(statePath)) {
  console.error("还没有微信登录态，请先扫码登录（控制台 → 微信 → 扫码登录，或执行 node sidecar/wechat-login.mjs）")
  process.exit(2)
}

const state = JSON.parse(fs.readFileSync(statePath, "utf8"))
const account = state.account || state.accounts?.default
if (!account?.token) {
  console.error("状态文件里没有 account.token，请先扫码登录微信")
  process.exit(2)
}

const emit = (payload) => process.stdout.write(JSON.stringify(payload) + "\n")
const TEXT_CHUNK_LIMIT = 2000
const QUOTE_CACHE_MAX = 500
const GROUP_HISTORY_MAX_PER_GROUP = 100
const GROUP_HISTORY_MAX_GROUPS = 50
const IMAGE_EXTS = new Set([".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"])
const VIDEO_EXTS = new Set([".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm"])

/** peerId / chatId → 最近 contextToken */
const lastContextTokens = new Map()

/** 持久化引用消息缓存：msgId → { id, text, sender, ts } */
const quoteCache = new Map()
function loadQuoteCache() {
  try {
    if (!fs.existsSync(quoteCachePath)) return
    const parsed = JSON.parse(fs.readFileSync(quoteCachePath, "utf8"))
    if (Array.isArray(parsed)) {
      for (const entry of parsed.slice(-QUOTE_CACHE_MAX)) {
        if (entry && entry.id && entry.text) quoteCache.set(String(entry.id), entry)
      }
    }
  } catch {
    /* ignore corrupt cache */
  }
}
function rememberQuote(id, text, sender = "", ts = Date.now()) {
  const key = String(id || "").trim()
  const body = String(text || "").trim()
  if (!key || !body) return
  if (quoteCache.has(key)) quoteCache.delete(key)
  const tsMs = Number(ts) > 0 ? Number(ts) : Date.now()
  quoteCache.set(key, { id: key, text: body.slice(0, 600), sender: String(sender || ""), ts: tsMs })
  while (quoteCache.size > QUOTE_CACHE_MAX) {
    const first = quoteCache.keys().next().value
    quoteCache.delete(first)
  }
  try {
    fs.mkdirSync(path.dirname(quoteCachePath), { recursive: true })
    fs.writeFileSync(quoteCachePath, JSON.stringify(Array.from(quoteCache.values())), "utf8")
  } catch {
    /* best effort */
  }
}
loadQuoteCache()

/** 持久化微信群聊本地历史缓存：groupId → [{ id, ts, sender, senderId, text, is_self }] */
const knownGroupIds = new Set()
const groupHistory = new Map()
function loadGroupHistory() {
  try {
    if (!fs.existsSync(groupHistoryPath)) return
    const parsed = JSON.parse(fs.readFileSync(groupHistoryPath, "utf8"))
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      for (const [gid, list] of Object.entries(parsed)) {
        if (gid && Array.isArray(list)) {
          knownGroupIds.add(gid)
          groupHistory.set(gid, list.slice(-GROUP_HISTORY_MAX_PER_GROUP))
        }
      }
    }
  } catch {
    /* ignore corrupt cache */
  }
}
function rememberGroupHistory(groupId, entry) {
  const gid = String(groupId || "").trim()
  const body = String(entry?.text || "").trim()
  if (!gid || !body) return
  knownGroupIds.add(gid)
  const list = groupHistory.get(gid) || []
  const mid = String(entry?.id || "").trim()
  if (mid && list.some((e) => e && e.id === mid)) return
  const tsMs = Number(entry?.ts) > 0 ? Number(entry.ts) : Date.now()
  list.push({
    id: mid,
    ts: tsMs,
    sender: String(entry?.sender || ""),
    senderId: String(entry?.senderId || ""),
    text: body.slice(0, 1200),
    is_self: Boolean(entry?.is_self),
  })
  while (list.length > GROUP_HISTORY_MAX_PER_GROUP) list.shift()
  groupHistory.delete(gid)
  groupHistory.set(gid, list)
  while (groupHistory.size > GROUP_HISTORY_MAX_GROUPS) {
    const first = groupHistory.keys().next().value
    groupHistory.delete(first)
  }
  try {
    fs.mkdirSync(path.dirname(groupHistoryPath), { recursive: true })
    fs.writeFileSync(groupHistoryPath, JSON.stringify(Object.fromEntries(groupHistory.entries())), "utf8")
  } catch {
    /* best effort */
  }
}
loadGroupHistory()

function safeFileName(name, fallback) {
  const base = path.basename(String(name || "").trim()).replace(/[\\/:*?"<>|\x00-\x1f]/g, "_")
  return base || fallback
}

function sha256Buffer(buf) {
  return crypto.createHash("sha256").update(buf).digest("hex")
}

function sha256File(filePath) {
  return crypto.createHash("sha256").update(fs.readFileSync(filePath)).digest("hex")
}

function escapeRegExp(str) {
  return str.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")
}

function saveBufferDedup(dir, rawName, buf) {
  fs.mkdirSync(dir, { recursive: true })
  const clean = safeFileName(rawName, `file-${Date.now()}.bin`)
  const ext = path.extname(clean)
  const stem = ext ? clean.slice(0, -ext.length) : clean
  const incomingHash = sha256Buffer(buf)
  const numberedRe = new RegExp(`^${escapeRegExp(stem)} \\((\\d+)\\)${escapeRegExp(ext)}$`)
  const existing = []
  try {
    for (const entry of fs.readdirSync(dir)) {
      if (entry === clean) {
        existing.push([0, path.join(dir, entry)])
      } else {
        const m = numberedRe.exec(entry)
        if (m) existing.push([Number(m[1]), path.join(dir, entry)])
      }
    }
  } catch {
    /* ignore */
  }
  existing.sort((a, b) => a[0] - b[0])
  for (const [, cand] of existing) {
    try {
      const st = fs.statSync(cand)
      if (st.isFile() && st.size === buf.byteLength && sha256File(cand) === incomingHash) {
        return cand
      }
    } catch {
      /* ignore */
    }
  }
  let candidate = path.join(dir, clean)
  let seq = 2
  while (fs.existsSync(candidate)) {
    candidate = path.join(dir, `${stem} (${seq})${ext}`)
    seq += 1
  }
  fs.writeFileSync(candidate, buf)
  return candidate
}

function mediaKindFor(item) {
  const explicit = String(item?.kind || "").toLowerCase()
  const ext = path.extname(String(item?.path || item?.name || "")).toLowerCase()
  if (explicit === "image" || IMAGE_EXTS.has(ext)) return "image"
  if (explicit === "video" || VIDEO_EXTS.has(ext)) return "video"
  return "file"
}

function chunkText(text, limit = TEXT_CHUNK_LIMIT) {
  const s = String(text || "")
  if (!s) return []
  if (s.length <= limit) return [s]
  const out = []
  let pos = 0
  while (pos < s.length) {
    if (s.length - pos <= limit) {
      out.push(s.slice(pos))
      break
    }
    let cut = s.lastIndexOf("\n", pos + limit)
    if (cut <= pos + Math.floor(limit * 0.4)) cut = pos + limit
    out.push(s.slice(pos, cut))
    pos = cut
    while (pos < s.length && s[pos] === "\n") pos += 1
  }
  return out
}

function extractQuote(raw) {
  const items = Array.isArray(raw?.item_list) ? raw.item_list : []
  for (const item of items) {
    const ref = item?.ref_msg
    if (!ref) continue
    const msgItemId = String(ref.message_item?.msg_id || "").trim()
    const svrId = String(ref.svr_id || "").trim()
    const refId = msgItemId || svrId
    const cached =
      (msgItemId && quoteCache.has(msgItemId) ? quoteCache.get(msgItemId) : null) ||
      (svrId && quoteCache.has(svrId) ? quoteCache.get(svrId) : null)
    let quotedText = ""
    if (ref.message_item?.text_item?.text) {
      quotedText = String(ref.message_item.text_item.text).trim()
    } else if (ref.message_item?.voice_item?.text) {
      quotedText = String(ref.message_item.voice_item.text).trim()
    } else if (ref.partial_text) {
      quotedText = `${ref.partial_text.start || ""}${ref.partial_text.end || ""}`.trim()
    } else if (ref.title) {
      quotedText = String(ref.title).trim()
    }
    if (!quotedText && cached?.text) {
      quotedText = String(cached.text)
    }
    const quotedSender = String(cached?.sender || "").trim()
    const rawTs = Number(ref.message_item?.create_time_ms || ref.message_item?.update_time_ms || cached?.ts || 0)
    const quotedTime = rawTs > 0 ? String(rawTs) : ""
    if (refId || quotedText) {
      return { replyTo: refId, quotedText, quotedSender, quotedTime }
    }
  }
  return { replyTo: "", quotedText: "", quotedSender: "", quotedTime: "" }
}

function describeRawMediaKind(item) {
  if (item?.type === 2) return { kind: "image", name: `image-${Date.now()}.jpg` }
  if (item?.type === 3) return { kind: "voice", name: `voice-${Date.now()}.silk` }
  if (item?.type === 5) return { kind: "video", name: `video-${Date.now()}.mp4` }
  return { kind: "file", name: item?.file_item?.file_name || `file-${Date.now()}.bin` }
}

async function downloadInboundAttachments(message) {
  const mediaList = Array.isArray(message.media) ? message.media : []
  if (mediaList.length === 0) return []
  const attachments = []
  for (const item of mediaList) {
    const fallback = describeRawMediaKind(item)
    try {
      const downloaded = await downloadItemMedia({ item })
      if (!downloaded) {
        attachments.push({
          kind: fallback.kind,
          name: fallback.name,
          downloaded: false,
          transcript: item?.voice_item?.text ? String(item.voice_item.text).trim() : "",
        })
        continue
      }
      const savePath = saveBufferDedup(inboundDir, downloaded.fileName || fallback.name, downloaded.data)
      attachments.push({
        kind: downloaded.kind,
        path: savePath,
        size: downloaded.data.byteLength,
        name: path.basename(savePath),
        downloaded: true,
        mime: downloaded.contentType || "",
        transcript: downloaded.transcript ? String(downloaded.transcript).trim() : "",
        durationMs: Number(downloaded.durationMs || 0),
      })
    } catch (error) {
      console.error(`[wechat] 附件下载失败 (${fallback.kind}): ${String(error?.message || error)}`)
      attachments.push({
        kind: fallback.kind,
        name: fallback.name,
        downloaded: false,
        transcript: item?.voice_item?.text ? String(item.voice_item.text).trim() : "",
      })
    }
  }
  return attachments
}

function classifySendError(error) {
  const msg = String(error?.message || error)
  const errcode = error?.errcode ?? error?.code
  const isStale = Number(errcode) === STALE_TOKEN_ERRCODE || msg.includes("-14")
  if (isStale) {
    emit({ type: "error", code: "-14", staleToken: true, error: "微信登录态已失效（-14），请重新扫码登录" })
    return { status: "failed", code: "-14", error: "微信登录态已失效（-14），请重新扫码登录" }
  }
  const status = /timeout|ETIMEDOUT|ECONNRESET|fetch failed|5\d\d/i.test(msg) ? "retryable" : "failed"
  return { status, code: errcode !== undefined ? String(errcode) : "", error: msg }
}

const controller = new AbortController()

const monitor = new ChannelMonitor({
  account,
  initialSyncBuf: state.syncBuf || undefined,
  onSyncBuf: (buf) => {
    state.syncBuf = buf
    try {
      fs.writeFileSync(statePath, JSON.stringify(state, null, 2))
    } catch (err) {
      console.error(`[wechat] syncBuf 写盘失败: ${String(err?.message || err)}`)
    }
  },
  onMessage: async (message) => {
    const chatId = message.groupId || message.peerId
    if (message.contextToken) {
      lastContextTokens.set(chatId, message.contextToken)
      lastContextTokens.set(message.peerId, message.contextToken)
    }
    const attachments = await downloadInboundAttachments(message)
    const { replyTo, quotedText, quotedSender, quotedTime } = extractQuote(message.raw)
    const msgTs = Number(message.raw?.create_time_ms || message.receivedAt || Date.now())
    const cacheSummary =
      String(message.text || "").trim() ||
      attachments.map((a) => `[${a.kind}] ${a.name || ""}`.trim()).filter(Boolean).join(" ")
    if (message.messageId && cacheSummary) {
      rememberQuote(message.messageId, cacheSummary, message.peerId, msgTs)
    }
    if (message.groupId && cacheSummary) {
      rememberGroupHistory(message.groupId, {
        id: String(message.messageId || `in-${msgTs}`),
        ts: msgTs,
        sender: message.peerId,
        senderId: message.peerId,
        text: cacheSummary,
        is_self: false,
      })
    }
    const isMentionAll = /@所有人|@全体成员/.test(String(message.text || ""))
    emit({
      type: "inbound",
      account: account.accountId || "default",
      peerId: message.peerId,
      chatId,
      groupId: message.groupId || "",
      messageId: message.messageId || "",
      contextToken: message.contextToken || "",
      text: message.text || "",
      attachments,
      isMentionAll,
      replyTo,
      quotedText,
      quotedSender,
      quotedSenderId: quotedSender && quotedSender !== "bot" ? quotedSender : "",
      quotedTime,
      botMentioned: true,
      receivedAt: message.receivedAt || Date.now(),
    })
  },
  onError: (error) => emit({ type: "error", error: String(error?.message || error) }),
  onStop: (reason, detail) => {
    const isStale = reason === "stale-token"
    emit({
      type: "error",
      code: isStale ? "-14" : "",
      staleToken: isStale,
      error: detail || `monitor stopped: ${reason}`,
    })
  },
})

emit({ type: "ready", account: account.accountId || "default" })
monitor.run(controller.signal).catch((error) => emit({ type: "error", error: String(error?.message || error) }))

async function handleSend(command) {
  const to = String(command.to || "").trim()
  const contextToken = command.contextToken || lastContextTokens.get(to) || undefined
  const text = String(command.text || "").trim()
  const mediaItems = Array.isArray(command.media) ? command.media : []
  let lastServerId = ""

  if (text) {
    for (const chunk of chunkText(text)) {
      const res = await sendText({
        account,
        to,
        text: chunk,
        contextToken,
      })
      if (res?.serverMessageId) {
        lastServerId = String(res.serverMessageId)
        const nowMs = Date.now()
        rememberQuote(lastServerId, chunk, "bot", nowMs)
        if (knownGroupIds.has(to) || to.includes("@chatroom")) {
          rememberGroupHistory(to, {
            id: lastServerId,
            ts: nowMs,
            sender: "助手",
            senderId: "bot",
            text: chunk,
            is_self: true,
          })
        }
      }
    }
  }

  for (const item of mediaItems) {
    const localPath = String(item?.path || "").trim()
    if (!localPath || !fs.existsSync(localPath)) {
      throw new Error(`找不到要发送的本地文件：${localPath || "(空路径)"}`)
    }
    const kind = mediaKindFor(item)
    const fileName = String(item?.name || path.basename(localPath))
    let res
    if (kind === "image") {
      const uploaded = await uploadImage({ account, toUserId: to, path: localPath })
      res = await sendImage({ account, to, uploaded, contextToken })
    } else if (kind === "video") {
      const uploaded = await uploadVideo({ account, toUserId: to, path: localPath })
      res = await sendVideo({ account, to, uploaded, contextToken })
    } else {
      const uploaded = await uploadFile({ account, toUserId: to, path: localPath, fileName })
      res = await sendFile({ account, to, uploaded, contextToken })
    }
    if (res?.serverMessageId) {
      lastServerId = String(res.serverMessageId)
      const nowMs = Date.now()
      rememberQuote(lastServerId, `[${kind}] ${fileName}`, "bot", nowMs)
      if (knownGroupIds.has(to) || to.includes("@chatroom")) {
        rememberGroupHistory(to, {
          id: lastServerId,
          ts: nowMs,
          sender: "助手",
          senderId: "bot",
          text: `[${kind}] ${fileName}`,
          is_self: true,
        })
      }
    }
  }

  return lastServerId
}

let buffer = ""
process.stdin.setEncoding("utf8")
process.stdin.on("data", async (chunk) => {
  buffer += chunk
  let index
  while ((index = buffer.indexOf("\n")) >= 0) {
    const line = buffer.slice(0, index).trim()
    buffer = buffer.slice(index + 1)
    if (!line) continue
    let command
    try {
      command = JSON.parse(line)
    } catch {
      continue
    }
    if (command.type === "stop") {
      try {
        await monitor.notifyStop()
      } catch {
        /* best effort */
      }
      controller.abort()
      process.exit(0)
    }
    if (command.type === "typing") {
      const target = String(command.peerId || command.to || "").trim()
      if (target) {
        monitor.setTyping(target, Boolean(command.typing)).catch(() => {})
      }
      continue
    }
    if (command.type === "send") {
      try {
        const serverMessageId = await handleSend(command)
        emit({ type: "sent", id: command.id, ok: true, status: "sent", serverMessageId, via: "wechat" })
      } catch (error) {
        const info = classifySendError(error)
        emit({ type: "sent", id: command.id, ok: false, ...info })
      }
    }
  }
})
