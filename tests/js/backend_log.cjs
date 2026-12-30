'use strict'
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const os = require('node:os')
const path = require('node:path')
const { promisify } = require('node:util')
const { finished } = require('node:stream/promises')
const { gunzipSync } = require('node:zlib')
const { createBackendLog, compressClosedLog } = require('../../packaging/electron/backend-log')

async function temporary(t) {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'backend-log-'))
  t.after(() => fs.rm(dir, {recursive:true, force:true}))
  return dir
}

test('UTC date and size rotate a single ordered pipe, only closed generations gzip', async t => {
  const dir = await temporary(t)
  const first = Buffer.from('stdout 日志\n'.repeat(8192))
  const second = Buffer.from('stderr 日志\n'.repeat(4096))
  const last = Buffer.from('final\n'.repeat(2048))
  let day = '2026-12-29'
  const errors = []
  const log = createBackendLog(dir, {day: () => day, maxBytes:first.length, warn:e => errors.push(e)})
  const write = promisify(log.write.bind(log))
  const file = log.currentPath
  await write(first)
  assert.deepEqual(await fs.readFile(file), first)
  await write(second)
  const next = log.currentPath
  assert.notEqual(file, next)
  day = '2026-12-30'
  await write(last)
  const end = log.currentPath
  assert.match(path.basename(end), /^backend-2026-12-30-/)
  assert.deepEqual(await fs.readFile(end), last)
  log.end()
  await finished(log)
  await log.archived()
  for (const [name, data] of [[file,first],[next,second],[end,last]]) {
    const packed = await fs.readFile(name+'.gz')
    assert.deepEqual(gunzipSync(packed),data)
    assert(packed.length < data.length)
  }
  assert.deepEqual(errors, [])
  assert.equal((await fs.readdir(dir)).length, 3)
})

test('never overwrite archives or remove linked inputs', async t => {
  const dir = await temporary(t)
  const src = path.join(dir,'backend-test.log')
  await fs.writeFile(src, 'x'.repeat(16384))
  const stat = await fs.stat(src,{bigint:true})
  await fs.writeFile(src+'.gz','keep')
  await assert.rejects(compressClosedLog(src,stat),{code:'EEXIST'})
  assert.equal(await fs.readFile(src+'.gz','utf8'), 'keep')
  await fs.link(src,src+'.alias')
  await assert.rejects(compressClosedLog(src,stat))
  assert.equal((await fs.readFile(src)).length,16384)
  assert.equal((await fs.readdir(dir)).length,3)
})

test('a new backend cannot append to or rotate the previous backend log', async t => {
  const dir = await temporary(t)
  const old = createBackendLog(dir)
  const next = createBackendLog(dir)
  assert.notEqual(old.currentPath,next.currentPath)
  next.write('second')
  old.end('old')
  await finished(old)
  await old.archived()
  next.end(' remains live')
  await finished(next)
  await next.archived()
  assert.equal(await fs.readFile(old.currentPath,'utf8'),'old')
  assert.equal(await fs.readFile(next.currentPath,'utf8'),'second remains live')
})
