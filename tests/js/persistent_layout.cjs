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
  const cwd = path.join(user, 'runtime-data-v1')
  const result = {cwd, workDir:path.join(cwd,'workspace'), skillsDir:path.join(cwd,'workspace','skills'),
    logDir:path.join(cwd,'logs'), hostSite:path.join(cwd,'python-site')}
  const python = path.join(runtime, 'python', 'bin', 'python3')
  const spawnSync = (interpreter, args, opts) => {
    assert.equal(interpreter, python)
    assert.deepEqual(args, ['-I', '-B', path.join(runtime,'app','mac_profile.py'), user])
    assert.equal(opts.cwd, user)
    return {status:0, stdout:JSON.stringify(result)}
  }
  return { runtime, user, env:{}, platform:'darwin', python, spawnSync, result }
}

test('Mac always delegates to the signed interpreter without an opt-in', t => {
  const options = fixture(t)
  assert.deepEqual(persistentLayout(options), {...options.result, writable:false})
  assert.deepEqual(fs.readdirSync(options.runtime), [])
  assert.deepEqual(fs.readdirSync(options.user), [])
  assert.equal(persistentLayout({...options, platform:'win32'}),null)
})

test('an unavailable or unsuccessful probe cannot fall back to the bundle', t => {
  const options = fixture(t)
  assert.throws(() => persistentLayout({...options, python:null}))
  assert.throws(() => persistentLayout({...options, spawnSync:() => ({status:1})}), /migrate-mac/)
  assert.throws(() => persistentLayout({...options, spawnSync:() => ({status:null})}))
})

test('require the expected userData location and absolute paths', t => {
  const options = fixture(t)
  for (const key of Object.keys(options.result)) {
    const data = {...options.result, [key]:key === 'cwd' ? options.runtime : 'relative'}
    assert.throws(() => persistentLayout({...options, spawnSync:() => ({status:0,stdout:JSON.stringify(data)})}))
  }
})
