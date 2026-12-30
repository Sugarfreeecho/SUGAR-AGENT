'use strict'
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const os = require('node:os')
const { persistentLayout } = require('../../packaging/electron/persistent-layout')

function fixture(t) {
  const base = fs.mkdtempSync(path.join(os.tmpdir(), 'layout-'))
  t.after(() => fs.rmSync(base, { recursive: true, force: true }))
  const runtime = path.join(base, 'runtime')
  const user = path.join(base, 'user')
  for (const dir of [runtime, user]) fs.mkdirSync(dir, {mode:0o700})
  return { runtime, user, env:{ SUGARAGENT_NEW_PROFILE: '1' }, platform:'darwin' }
}

test('existing desktop path policy is the default, Windows ACL layout is unchanged', t => {
  const options = fixture(t)
  assert.equal(persistentLayout({...options, env:{}}), null)
  assert.equal(persistentLayout({...options, platform:'win32'}), null)
  assert.deepEqual(fs.readdirSync(options.user), [])
})

test('opt-in never imports or shadows previous workspace, dependencies or overrides', {skip:process.platform==='win32'}, t => {
  const options = fixture(t)
  for (const key of ['WORK_DIR', 'SKILLS_DIR', 'AGENT_HOST_SITE_DIR']) {
    assert.throws(() => persistentLayout({...options, env:{...options.env, [key]:'old'}}))
  }
  for (const old of ['workspace', '.config', '.sugaragent', 'app/.env']) {
    const dir = path.join(options.runtime, old)
    fs.mkdirSync(dir, { recursive:true })
    assert.throws(() => persistentLayout(options))
    fs.rmdirSync(dir)
  }
  assert.deepEqual(fs.readdirSync(options.user), [])
})

test('fresh desktop profile persists and rejects missing or redirected roots', {skip:process.platform==='win32'}, t => {
  const options = fixture(t)
  const result = persistentLayout(options)
  assert.deepEqual(persistentLayout({...options, env:{}}),result)
  for (const dir of [result.workDir, result.hostSite]) {
    assert.equal(fs.statSync(dir).mode & 0o777,0o700)
    assert(!dir.startsWith(options.runtime))
    assert(dir.startsWith(options.user + path.sep))
  }
  assert(!result.hostSite.startsWith(result.workDir))
  fs.rmdirSync(result.hostSite)
  assert.throws(() => persistentLayout({...options, env:{}}))
  fs.symlinkSync(options.runtime, result.hostSite)
  assert.throws(() => persistentLayout(options))
})
