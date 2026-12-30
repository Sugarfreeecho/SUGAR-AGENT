'use strict'

// Only files created exclusively by this stream are eligible. Existing logs,
// including logs from crashed processes, are never discovered by scanning.
const fs = require('node:fs')
const { promises: fsp } = fs
const path = require('node:path')
const { createHash, randomUUID } = require('node:crypto')
const { createGzip, createGunzip } = require('node:zlib')
const { Writable } = require('node:stream')
const { pipeline } = require('node:stream/promises')

async function compressClosedLog(file, closed) {
  async function unchanged() {
    const now = await fsp.lstat(file, { bigint: true })
    if (!now.isFile() || now.nlink !== 1n ||
        ['dev', 'ino', 'size', 'mtimeNs', 'ctimeNs'].some(key => now[key] !== closed[key])) {
      throw new Error('Log identity changed after close')
    }
  }
  await unchanged()
  const temporary = file + '.' + randomUUID() + '.tmp'
  const target = file + '.gz'
  const original = createHash('sha256')
  const decoded = createHash('sha256')
  const handle = await fsp.open(temporary, 'wx', 0o600)
  try {
    try {
      await pipeline(fs.createReadStream(file), async function* (source) {
        for await (const chunk of source) {
          original.update(chunk)
          yield chunk
        }
      }, createGzip({ level: 1 }), async source => {
        for await (const chunk of source) await handle.writeFile(chunk)
      })
      await handle.sync()
      if ((await handle.stat({ bigint: true })).size >= closed.size) return false
    } finally {
      await handle.close()
    }
    await pipeline(fs.createReadStream(temporary), createGunzip(), decoded)
    if (!decoded.digest().equals(original.digest())) throw new Error('Log verification failed')
    await unchanged()
    // Atomic no-clobber publication on the same filesystem. On unsupported
    // volumes, locked files or collisions, retain the complete original.
    await fsp.link(temporary, target)
    await unchanged()
    await fsp.unlink(file)
    return true
  } finally {
    await fsp.unlink(temporary).catch(() => {})
  }
}

function createBackendLog(directory, {
  day = () => new Date().toISOString().slice(0, 10),
  maxBytes = 16 * 1024 * 1024,
  warn = () => {},
} = {}) {
  const name = date => path.join(directory, 'backend-' + date + '-' + randomUUID() + '.log')
  let date = day()
  let handle = null
  let bytes = 0
  let archives = Promise.resolve()
  let warned = false

  async function closeFile(previous, file) {
    let closed
    try {
      await previous.sync()
      closed = await previous.stat({bigint:true})
    } finally {
      await previous.close()
    }
    if (closed.size >= 4096n) {
      archives = archives.then(() => compressClosedLog(file, closed)).catch(warn)
    }
  }

  async function append(chunk) {
    if (!handle) handle = await fsp.open(stream.currentPath, 'wx', 0o600)
    const today = day()
    if (bytes && (today !== date || bytes + chunk.length > maxBytes)) {
      const next = name(today)
      try {
        const opened = await fsp.open(next, 'wx', 0o600)
        const previous = handle
        const oldPath = stream.currentPath
        handle = opened
        date = today
        bytes = 0
        stream.currentPath = next
        stream.emit('rotate', next)
        await closeFile(previous, oldPath)
      } catch (error) {
        // If rotation fails, keep draining both child pipes into the open file.
        warn(error)
      }
    }
    await handle.writeFile(chunk)
    bytes += chunk.length
  }

  const stream = new Writable({
    write(chunk, encoding, done) {
      append(chunk).then(() => { warned = false; done() }, error => {
        if (!warned) warn(error)
        warned = true
        // Disk failure must not block the child's stdout/stderr.
        done()
      })
    },
    final(done) {
      if (!handle) return done()
      closeFile(handle, stream.currentPath).then(() => done(), error => { warn(error); done() })
    },
  })
  stream.currentPath = name(date)
  stream.archived = () => archives
  return stream
}

module.exports = { createBackendLog, compressClosedLog }
