const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.resolve(__dirname, '../../frontend/src/app/modules/sse-handling.js'), 'utf8');
const helpers = source.slice(source.indexOf('function nowPipelineMs('), source.indexOf('\n}', source.indexOf('function reportClientPipelineStep(')) + 2);
let now = 130;
const frames = [], reports = [];
const env = vm.createContext({
    currentSessionId: 's', console: {info() {}},
    requestAnimationFrame: callback => frames.push(callback),
    performance: {now: () => now},
    document: {hidden: false, addEventListener() {}, removeEventListener() {}},
    Blob: class {constructor(parts) { this.body = parts[0]; }},
    navigator: {sendBeacon(url, blob) {
        assert.equal(url, '/api/client_timing');
        reports.push(JSON.parse(blob.body));
        return true;
    }}
});
vm.runInContext(helpers, env);
function run() {
    const ctx = {runId: 'r', firstProcessTiming: {label: 'client_first_process_timing',
        sessionId: 's', runId: 'r', startedAt: 10, fetchStartedAt: 30}};
    env.observeFirstProcessFrame(ctx, 's');
    assert.equal(ctx.firstProcessTiming, null);
    ctx.currentProcessGroup = {isConnected: true, getClientRects: () => [{}]};
    return ctx;
}
run();
assert.equal(reports.length, 0);
frames.shift()();
now = 150;
frames.shift()();
assert.equal(reports[0].steps.send_to_status.ms, 120);
assert.equal(reports[0].steps.fetch_to_status.ms, 100);
assert.equal(reports[0].steps.status_to_frame.ms, 20);
assert.equal(reports[0].steps.send_to_frame.ms, 140);
assert.equal(reports[0].run_id, 'r');
run();
frames.shift()();
env.currentSessionId = 'another';
frames.shift()();
assert.equal(reports[1].final_step, 'status_only');
assert.equal(reports[1].steps.send_to_frame, undefined);
env.currentSessionId = 's';
env.document.hidden = true;
run();
assert.equal(reports[2].final_step, 'status_only');
assert.equal(frames.length, 0);
console.log('First process timing and background isolation passed');
