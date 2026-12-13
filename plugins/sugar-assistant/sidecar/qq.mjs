#!/usr/bin/env node
/**
 * QQ sidecar（v2 完整版）：基于腾讯官方 `@tencent-connect/qqbot-nodejs`。
 *
 * 能力对齐飞书通道与 dsh-qq-plugin：
 *   - 支持私聊（c2c）与群聊 @ 机器人（group）双向收发
 *   - 入站图片/文件/语音/视频自动下载落盘（4 次重试 + 40MB 上限 + 4xx 不重试 + 保留原文件名）
 *   - 语音优先下载服务端转好的 `voice_wav_url` 并提取服务端转写 `asr_refer_text`
 *   - 引用消息解析（优先 `msgElements` 原文，兜底本地 500 条 refIdx 缓存）
 *   - 出站被动回复优先（5 分钟窗口 + 每 msgId 最多 4 次）→ 自动降级主动推送
 *   - 超长文本按 2000 字自动分块
 *   - 出站原生图片（sendImage）/ 视频（sendVideo）/ 语音（sendVoice）/ 文件（sendFile，含大文件分片）
 *   - 私聊输入中指示器（sendTyping）
 *
 * 用法：
 *   QQBOT_APP_ID=... QQBOT_APP_SECRET=... node qq.mjs
 *
 * 协议：JSON Lines v2（与 SidecarChannel 双向对接）。
 */
import crypto from "node:crypto"
import fs from "node:fs"
import path from "node:path"
import { fileURLToPath } from "node:url"

const appId = (process.env.QQBOT_APP_ID || "").trim()
const appSecret = (process.env.QQBOT_APP_SECRET || "").trim()
if (!appId || !appSecret) {
  console.error("缺少 QQBOT_APP_ID / QQBOT_APP_SECRET（可在控制台「QQ 扫码绑定」或填写应用凭据）")
  process.exit(2)
}

let QQBot
try {
  ;({ QQBot } = await import("@tencent-connect/qqbot-nodejs"))
} catch (error) {
  console.error(
    "缺少 QQ SDK，请在 plugins/sugar-assistant/sidecar 目录执行 `npm install`：",
    String(error?.message || error),
  )
  process.exit(3)
}

const dataDir = process.env.SUGAR_DATA_DIR || fileURLToPath(new URL("../state", import.meta.url))
const inboundDir = path.join(dataDir, "inbound", "qq")
const refCachePath = path.join(dataDir, "qq-ref-cache.json")
const groupHistoryPath = path.join(dataDir, "qq-group-history.json")
const emit = (payload) => process.stdout.write(JSON.stringify(payload) + "\n")

const TEXT_CHUNK_LIMIT = 2000
const MAX_DOWNLOAD_BYTES = 40 * 1024 * 1024
const DOWNLOAD_MAX_ATTEMPTS = 4
const DOWNLOAD_RETRY_DELAY_MS = 600
const PASSIVE_REPLY_LIMIT = 4
const PASSIVE_REPLY_TTL_MS = 5 * 60 * 1000
const REF_CACHE_MAX = 500
const GROUP_HISTORY_MAX_PER_GROUP = 100
const GROUP_HISTORY_MAX_GROUPS = 50

const IMAGE_EXTS = new Set([".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"])
const VIDEO_EXTS = new Set([".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm"])
const VOICE_EXTS = new Set([".wav", ".mp3", ".silk", ".amr", ".ogg", ".opus", ".m4a"])

const logger = {
  info: (message) => console.error(`[qq] info ${message}`),
  warn: (message) => console.error(`[qq] warn ${message}`),
  error: (message) => console.error(`[qq] error ${message}`),
}

const bot = new QQBot({
  appId,
  appSecret,
  accountId: appId,
  markdownSupport: process.env.QQBOT_MARKDOWN === "1",
  logger,
})

/** chatId → { scope: "c2c"|"group", targetId, msgId, receivedAt, used } */
const lastInbound = new Map()

/** 持久化引用消息缓存：refIdx / msgId → { key, text, sender, senderId, ts } */
const refCache = new Map()
function loadRefCache() {
  try {
    if (!fs.existsSync(refCachePath)) return
    const parsed = JSON.parse(fs.readFileSync(refCachePath, "utf8"))
    if (Array.isArray(parsed)) {
      for (const entry of parsed.slice(-REF_CACHE_MAX)) {
        if (entry && entry.key && entry.text) refCache.set(String(entry.key), entry)
      }
    }
  } catch {
    /* ignore corrupt cache */
  }
}
function parseTimestampMs(raw) {
  if (typeof raw === "number" && Number.isFinite(raw) && raw > 0) {
    return raw >= 1e12 ? Math.trunc(raw) : Math.trunc(raw * 1000)
  }
  const s = String(raw || "").trim()
  if (!s) return 0
  if (/^\d+$/.test(s)) {
    const n = Number(s)
    return n >= 1e12 ? n : n * 1000
  }
  const parsed = Date.parse(s)
  return Number.isFinite(parsed) && parsed > 0 ? parsed : 0
}
function rememberRef(key, text, sender = "", ts = Date.now(), senderId = "") {
  const k = String(key || "").trim()
  const body = String(text || "").trim()
  if (!k || !body) return
  if (refCache.has(k)) refCache.delete(k)
  const tsMs = parseTimestampMs(ts) || Date.now()
  refCache.set(k, {
    key: k,
    text: body.slice(0, 600),
    sender: String(sender || ""),
    senderId: String(senderId || ""),
    ts: tsMs,
  })
  while (refCache.size > REF_CACHE_MAX) {
    const first = refCache.keys().next().value
    refCache.delete(first)
  }
  try {
    fs.mkdirSync(path.dirname(refCachePath), { recursive: true })
    fs.writeFileSync(refCachePath, JSON.stringify(Array.from(refCache.values())), "utf8")
  } catch {
    /* best effort */
  }
}
loadRefCache()

/** 持久化群聊本地历史缓存：groupId → [{ id, ts, sender, senderId, text, is_self }] */
const groupHistory = new Map()
function loadGroupHistory() {
  try {
    if (!fs.existsSync(groupHistoryPath)) return
    const parsed = JSON.parse(fs.readFileSync(groupHistoryPath, "utf8"))
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      for (const [gid, list] of Object.entries(parsed)) {
        if (gid && Array.isArray(list)) {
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
  const list = groupHistory.get(gid) || []
  const mid = String(entry?.id || "").trim()
  if (mid && list.some((e) => e && e.id === mid)) return
  list.push({
    id: mid,
    ts: parseTimestampMs(entry?.ts) || Date.now(),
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

function parseGroupMentions(message, rawContent, botAppId) {
  let text = String(rawContent || "")
  const rawMentions = Array.isArray(message.mentions) ? message.mentions : []
  let isMentionAll = /@全体成员|@所有人/.test(text)
  let botMentioned =
    message.kind !== "group" ||
    message.rawEventType === "GROUP_AT_MESSAGE_CREATE"
  const mentions = []
  const botMarkerIds = new Set()
  if (botAppId) botMarkerIds.add(String(botAppId))

  for (const m of rawMentions) {
    if (!m || typeof m !== "object") continue
    if (m.scope === "all") {
      isMentionAll = true
      continue
    }
    const uid = String(m.member_openid || m.user_openid || m.id || "").trim()
    const name = String(m.nickname || m.username || "").trim()
    const isSelfBot = Boolean(m.is_you || (botAppId && uid === String(botAppId)))
    if (isSelfBot) {
      botMentioned = true
      if (uid) botMarkerIds.add(uid)
      if (m.id) botMarkerIds.add(String(m.id))
    }
    if (uid || name) {
      mentions.push({
        id: uid,
        open_id: uid,
        name,
        is_bot: Boolean(isSelfBot || m.bot),
        is_self: isSelfBot,
      })
    }
  }

  for (const bid of botMarkerIds) {
    const testRe = new RegExp(`<@!?${escapeRegExp(bid)}>`)
    if (testRe.test(text)) {
      botMentioned = true
      text = text.replace(new RegExp(`<@!?${escapeRegExp(bid)}>\\s*`, "g"), "")
    }
  }

  for (const m of mentions) {
    if (m.is_self) continue
    const label = m.name || m.id
    if (!m.id || !label) continue
    const re = new RegExp(`<@!?${escapeRegExp(m.id)}>`, "g")
    if (re.test(text)) {
      text = text.replace(re, `@${label}`)
    }
  }
  text = text.replace(/<@!?([A-Za-z0-9_-]+)>/g, "@$1")
  text = text.trim()
  return { text, mentions, isMentionAll, botMentioned }
}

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

function attachmentKind(att) {
  const ct = String(att?.content_type || "").toLowerCase()
  if (ct.startsWith("image/")) return "image"
  if (ct.startsWith("video/")) return "video"
  if (ct.startsWith("audio/") || ct === "voice") return "voice"
  const ext = path.extname(String(att?.filename || "")).toLowerCase()
  if (IMAGE_EXTS.has(ext)) return "image"
  if (VIDEO_EXTS.has(ext)) return "video"
  if (VOICE_EXTS.has(ext)) return "voice"
  return "file"
}

function extensionFor(att, kind) {
  const name = String(att?.filename || "")
  const ext = path.extname(name).toLowerCase()
  if (ext) return ext
  if (kind === "voice" && att?.voice_wav_url) return ".wav"
  const ct = String(att?.content_type || "").toLowerCase()
  const map = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "video/mp4": ".mp4",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/mpeg": ".mp3",
  }
  if (map[ct]) return map[ct]
  return { image: ".png", video: ".mp4", voice: ".wav", file: ".bin" }[kind] || ".bin"
}

async function downloadInboundAttachment(att, index) {
  const kind = attachmentKind(att)
  const url =
    (typeof att?.voice_wav_url === "string" && att.voice_wav_url) ||
    (typeof att?.url === "string" && att.url) ||
    ""
  const transcript = typeof att?.asr_refer_text === "string" ? att.asr_refer_text.trim() : ""
  const fallbackName = att?.filename || `${kind}-${Date.now()}-${index + 1}${extensionFor(att, kind)}`
  if (!url) {
    return { kind, name: fallbackName, downloaded: false, transcript, size: Number(att?.size || 0) }
  }

  let lastReason = ""
  for (let attempt = 1; attempt <= DOWNLOAD_MAX_ATTEMPTS; attempt += 1) {
    try {
      const resp = await fetch(url, { signal: AbortSignal.timeout(30_000) })
      if (!resp.ok) {
        const transient = resp.status >= 500 || resp.status === 429
        lastReason = `HTTP ${resp.status}`
        if (!transient) break
      } else {
        const declared = Number(resp.headers.get("content-length") || "0")
        if (Number.isFinite(declared) && declared > MAX_DOWNLOAD_BYTES) {
          return { kind, name: fallbackName, downloaded: false, transcript, size: declared, url }
        }
        const buf = Buffer.from(await resp.arrayBuffer())
        if (buf.byteLength > MAX_DOWNLOAD_BYTES) {
          return { kind, name: fallbackName, downloaded: false, transcript, size: buf.byteLength, url }
        }
        // 语音拿到的是服务端转好的 WAV 时，确保后缀为 .wav 方便本地识别兜底
        let targetName = fallbackName
        if (kind === "voice" && att?.voice_wav_url && !targetName.toLowerCase().endsWith(".wav")) {
          const base = targetName.replace(/\.[^.]+$/, "")
          targetName = `${base || `voice-${Date.now()}`}.wav`
        }
        const savePath = saveBufferDedup(inboundDir, targetName, buf)
        return {
          kind,
          path: savePath,
          size: buf.byteLength,
          name: path.basename(savePath),
          downloaded: true,
          mime: String(att?.content_type || (kind === "voice" ? "audio/wav" : "")),
          url,
          transcript,
        }
      }
    } catch (error) {
      lastReason = String(error?.message || error)
    }
    if (attempt < DOWNLOAD_MAX_ATTEMPTS) {
      await new Promise((r) => setTimeout(r, DOWNLOAD_RETRY_DELAY_MS))
    }
  }
  console.error(`[qq] 附件下载失败 (${kind}, ${fallbackName}): ${lastReason}`)
  return { kind, name: fallbackName, downloaded: false, transcript, size: Number(att?.size || 0), url }
}

function extractQuote(message) {
  const refIdx = String(message.refMsgIdx || "").trim()
  const elements = Array.isArray(message.msgElements) ? message.msgElements : []
  const first = elements.length > 0 ? elements[0] : null
  const inlineText = String(first?.content || "").trim()
  const cached = refIdx && refCache.has(refIdx) ? refCache.get(refIdx) : null
  const quotedText = inlineText || String(cached?.text || "")
  const quotedSender = String(cached?.sender || "").trim()
  const quotedSenderId = String(cached?.senderId || (quotedSender && quotedSender !== "bot" ? quotedSender : "")).trim()
  const quotedTime = cached?.ts ? String(cached.ts) : ""
  return { replyTo: refIdx, quotedText, quotedSender, quotedSenderId, quotedTime }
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

function mediaKindFor(item) {
  const explicit = String(item?.kind || "").toLowerCase()
  const ext = path.extname(String(item?.path || item?.name || "")).toLowerCase()
  if (explicit === "image" || IMAGE_EXTS.has(ext)) return "image"
  if (explicit === "video" || VIDEO_EXTS.has(ext)) return "video"
  if (explicit === "voice") return "voice"
  return "file"
}

function resolveSendTarget(command) {
  const to = String(command.to || "").trim()
  const rec = lastInbound.get(to)
  const scope =
    command.conversationKind === "group"
      ? "group"
      : command.conversationKind === "p2p"
        ? "c2c"
        : rec?.scope || "c2c"

  const explicitToken = String(command.contextToken || "").trim()
  const candidateMsgId = explicitToken || rec?.msgId || ""
  let usePassive = false
  if (candidateMsgId) {
    if (rec && rec.msgId === candidateMsgId) {
      const fresh = Date.now() - rec.receivedAt < PASSIVE_REPLY_TTL_MS
      if (fresh && rec.used < PASSIVE_REPLY_LIMIT) {
        usePassive = true
        rec.used += 1
      }
    } else if (explicitToken) {
      usePassive = true
    }
  }
  return {
    scope,
    targetId: to,
    passive: usePassive,
    target: usePassive ? { scope, targetId: to, msgId: candidateMsgId } : { scope, targetId: to },
    proactiveTarget: { scope, targetId: to },
  }
}

async function sendWithFallback(resolved, fn) {
  try {
    return await fn(resolved.target)
  } catch (error) {
    if (!resolved.passive) throw error
    console.error(`[qq] 被动回复失败，尝试主动推送兜底: ${String(error?.message || error)}`)
    return await fn(resolved.proactiveTarget)
  }
}

async function handleSend(command) {
  const text = String(command.text || "").trim()
  const mediaItems = Array.isArray(command.media) ? command.media : []
  let lastId = ""

  if (text) {
    for (const chunk of chunkText(text)) {
      const resolved = resolveSendTarget(command)
      const resp = await sendWithFallback(resolved, (target) => bot.sendText(target, chunk))
      if (resp?.id) lastId = String(resp.id)
      const nowMs = Date.now()
      const refIdx = resp?.ext_info?.ref_idx
      if (refIdx) rememberRef(refIdx, chunk, "bot", nowMs)
      if (lastId) rememberRef(lastId, chunk, "bot", nowMs)
      if (resolved.target.scope === "group") {
        rememberGroupHistory(resolved.target.targetId, {
          id: lastId || refIdx || `out-${nowMs}`,
          ts: nowMs,
          sender: "助手",
          senderId: "bot",
          text: chunk,
          is_self: true,
        })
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
    const resolved = resolveSendTarget(command)
    const res = await sendWithFallback(resolved, (target) => {
      if (kind === "image") return bot.sendImage(target, { localPath })
      if (kind === "video") return bot.sendVideo(target, { localPath })
      if (kind === "voice") return bot.sendVoice(target, { localPath })
      return bot.sendFile(target, { localPath }, { fileName })
    })
    const msgId = res?.message?.id || res?.upload?.id
    if (msgId) lastId = String(msgId)
    const refIdx = res?.message?.ext_info?.ref_idx
    const nowMs = Date.now()
    if (refIdx) rememberRef(refIdx, `[${kind}] ${fileName}`, "bot", nowMs)
    if (msgId) rememberRef(msgId, `[${kind}] ${fileName}`, "bot", nowMs)
    if (resolved.target.scope === "group") {
      rememberGroupHistory(resolved.target.targetId, {
        id: msgId || refIdx || `out-media-${nowMs}`,
        ts: nowMs,
        sender: "助手",
        senderId: "bot",
        text: `[${kind}] ${fileName}`,
        is_self: true,
      })
    }
  }

  return lastId
}

bot.on("ready", () => emit({ type: "ready", account: appId }))
bot.on("error", (error) => emit({ type: "error", error: String(error?.message || error) }))

bot.on("message", async (_ctx, message) => {
  if (!message) return
  if (message.kind !== "c2c" && message.kind !== "group") return
  const peerId = String(message.senderId || "").trim()
  if (!peerId) return
  const isGroup = message.kind === "group"
  const groupId = isGroup ? String(message.groupOpenid || message.replyTarget?.targetId || "").trim() : ""
  const chatId = isGroup ? groupId : peerId
  if (!chatId) return

  if (message.messageId) {
    lastInbound.set(chatId, {
      scope: isGroup ? "group" : "c2c",
      targetId: chatId,
      msgId: String(message.messageId),
      receivedAt: Date.now(),
      used: 0,
    })
  }

  const rawAttachments = Array.isArray(message.attachments) ? message.attachments : []
  const attachments = []
  for (let i = 0; i < rawAttachments.length; i += 1) {
    attachments.push(await downloadInboundAttachment(rawAttachments[i], i))
  }

  const rawContent = typeof message.content === "string" ? message.content : ""
  const { text, mentions, isMentionAll, botMentioned } = parseGroupMentions(message, rawContent, appId)
  const { replyTo, quotedText, quotedSender, quotedSenderId, quotedTime } = extractQuote(message)
  const msgTs = parseTimestampMs(message.timestamp) || Date.now()
  const cacheSummary =
    text ||
    attachments.map((a) => `[${a.kind}] ${a.name || ""}`.trim()).filter(Boolean).join(" ")
  const senderLabel = String(message.senderName || peerId)
  if (message.msgIdx && cacheSummary) rememberRef(message.msgIdx, cacheSummary, senderLabel, msgTs, peerId)
  if (message.messageId && cacheSummary) rememberRef(message.messageId, cacheSummary, senderLabel, msgTs, peerId)
  if (isGroup && cacheSummary) {
    rememberGroupHistory(groupId, {
      id: String(message.messageId || message.msgIdx || `in-${msgTs}`),
      ts: msgTs,
      sender: senderLabel,
      senderId: peerId,
      text: cacheSummary,
      is_self: false,
    })
  }

  emit({
    type: "inbound",
    account: appId,
    peerId,
    peerName: String(message.senderName || ""),
    chatId,
    groupId,
    messageId: String(message.messageId || ""),
    contextToken: String(message.messageId || ""),
    text,
    attachments,
    mentions,
    isMentionAll,
    replyTo,
    quotedText,
    quotedSender,
    quotedSenderId,
    quotedTime,
    botMentioned,
    receivedAt: Date.now(),
  })
})

bot.start().catch((error) => emit({ type: "error", error: String(error?.message || error) }))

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
        bot.stop?.()
      } catch {
        /* best effort */
      }
      process.exit(0)
    }
    if (command.type === "typing") {
      const to = String(command.to || "").trim()
      const rec = lastInbound.get(to)
      if (to && command.typing && (!rec || rec.scope === "c2c") && typeof bot.sendTyping === "function") {
        bot.sendTyping({ scope: "c2c", targetId: to, msgId: rec?.msgId }, 15).catch(() => {})
      }
      continue
    }
    if (command.type === "send") {
      try {
        const serverMessageId = await handleSend(command)
        emit({ type: "sent", id: command.id, ok: true, status: "sent", serverMessageId, via: "qq" })
      } catch (error) {
        const msg = String(error?.message || error)
        const bizCode = error?.bizCode ?? error?.httpStatus ?? ""
        const retryable = /timeout|ETIMEDOUT|ECONNRESET|429|5\d\d/i.test(msg)
        emit({
          type: "sent",
          id: command.id,
          ok: false,
          status: retryable ? "retryable" : "failed",
          code: bizCode !== "" ? String(bizCode) : "",
          error: msg,
        })
      }
    }
  }
})
