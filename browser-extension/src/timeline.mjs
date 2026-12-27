import { eventKey } from './shared.mjs';
import {processStatus,updateProcessTiming} from './process-display.mjs';
import {toolEventTypes,findToolBlock,toolBlockId,applyToolEvent} from './tool-stream.mjs';
import {eventTurn,matchesUser,userIdentity,turnKey,findConversationTurn} from './conversation-turns.mjs';
import {isSessionChatEvent} from './session-scope.mjs';
import {acceptLlmFrame} from './execution-recovery.mjs';
import {runOutcome} from './run-outcome.mjs';

const SEEN_CHUNK_SIZE = 128;
const MAX_LIVE_CHUNKS = 32;
class SeenIndex {
  constructor(facts = [], factsHead = new Set(), live = [], liveHead = new Set()) {
    this._facts = facts;
    this._factsHead = factsHead;
    this._live = live;
    this._liveHead = liveHead;
  }
  has(key) {
    if (!key) return false;
    if (this._liveHead.has(key) || this._factsHead.has(key)) return true;
    for (let i = this._live.length - 1; i >= 0; i--) if (this._live[i].has(key)) return true;
    for (let i = this._facts.length - 1; i >= 0; i--) if (this._facts[i].has(key)) return true;
    return false;
  }
  add(key) {
    if (!key || this.has(key)) return this;
    if (String(key).includes(':live:')) {
      if (this._liveHead.size >= SEEN_CHUNK_SIZE) {
        const nextLive = [...this._live, this._liveHead];
        if (nextLive.length > MAX_LIVE_CHUNKS) nextLive.shift();
        return new SeenIndex(this._facts, this._factsHead, nextLive, new Set([key]));
      }
      const nextHead = new Set(this._liveHead);
      nextHead.add(key);
      return new SeenIndex(this._facts, this._factsHead, this._live, nextHead);
    }
    if (this._factsHead.size >= SEEN_CHUNK_SIZE) {
      return new SeenIndex([...this._facts, this._factsHead], new Set([key]), this._live, this._liveHead);
    }
    const nextHead = new Set(this._factsHead);
    nextHead.add(key);
    return new SeenIndex(this._facts, nextHead, this._live, this._liveHead);
  }
  merge(other) {
    let result = this;
    for (const key of other) result = result.add(key);
    return result;
  }
  *[Symbol.iterator]() {
    for (const chunk of this._facts) yield* chunk;
    yield* this._factsHead;
    for (const chunk of this._live) yield* chunk;
    yield* this._liveHead;
  }
  toJSON() { return {}; }
}

export function initialTimeline(sessionId='') { return { turns: [], seen: new SeenIndex(), running: false, pendingSteers: [], steerStates: {},...(sessionId?{sessionId}:{}) }; }

const sameSteer = (left, right) => !!(left.steerId && left.steerId === right.steerId
  || left.operationId && left.operationId === right.operationId);
const steerImages = refs => ({images:(refs || []).map(row=>row.attachmentId).filter(Boolean),imageMeta:Object.fromEntries((refs || []).filter(row=>row?.attachmentId).map(row=>[row.attachmentId,row]))});
const steerFact = event => ({steerId:event.steer_id,operationId:event.client_id,content:plain(event.content),mode:event.steer_mode || 'append',...steerImages(event.attachments),images:[...images(event.content),...steerImages(event.attachments).images]});
const hasSteer = (state, item) => state.turns.some(turn => turn.process.some(block => block.kind === 'steer' && sameSteer(block,item)));
const matchesPending = (left, right) => sameSteer(left,right) || left.status === 'sending' && left.content === right.content;
const pendingSteerStates=new Set(['queued','claimed','interrupting','restarting','deferred']);
const terminalSteerStates=new Set(['consumed','cancelled','failed']);
const steerStateKey=item=>item.steerId ? 'steer:'+item.steerId : 'operation:'+item.operationId;

export function stageSteerMessage(state, clientId, content, mode='append') {
  return {...state,pendingSteers:[...(state.pendingSteers || []),{clientId,content,status:'sending',mode}]};
}
export function rejectSteerMessage(state, clientId) {
  return {...state,pendingSteers:(state.pendingSteers || []).filter(item=>item.clientId!==clientId)};
}
export function acknowledgeSteerMessage(state, clientId, receipt) {
  const pending=(state.pendingSteers || []).find(item=>item.clientId===clientId);
  if (!receipt.item) {
    // The run finished before admission: this is an ordinary next turn.
    state=rejectSteerMessage(state,clientId);
    if (!pending || state.turns.some(turn=>turn.operationId===receipt.operation_id || receipt.run_id && turn.runId===receipt.run_id)) return state;
    return acknowledgeUserMessage(stageUserMessage(state,clientId,pending.content),clientId,receipt);
  }
  const fact={steerId:receipt.item.id,operationId:receipt.operation_id,content:receipt.item.ui_content,mode:receipt.item.mode || pending?.mode || 'append',...steerImages(receipt.item.ui_attachments)};
  const saved=state.steerStates?.[steerStateKey(fact)];
  const status=saved?.state || receipt.item.state || 'queued';
  return {...state,pendingSteers:(state.pendingSteers || []).filter(item=>item.clientId!==clientId || status!=='cancelled' && !hasSteer(state,fact)).map(item=>item.clientId===clientId ? {...item,...fact,status,...(saved?.error ? {error:saved.error} : {})} : item)};
}
export function mergeSteerSnapshot(state, items) {
  state={...state,pendingSteers:(state.pendingSteers || []).filter(item=>item.status!=='cancelled')};
  for (const row of items) {
    const item={steerId:row.id,operationId:row.client_id,content:row.ui_content || '',status:row.state,error:row.error,mode:row.mode || 'append',...steerImages(row.ui_attachments)};
    const key=steerStateKey(item),previous=state.steerStates?.[key];
    const version=Number(row.version) || 0;
    if(previous && (previous.version>version || terminalSteerStates.has(previous.state) && pendingSteerStates.has(row.state)))continue;
    state={...state,steerStates:{...state.steerStates,[key]:{state:row.state,version,error:row.error}}};
    if(row.state==='cancelled'){
      // Cancellation records are tombstones, not new conversation messages.
      // Match identities only: an old cancellation may have the same text as
      // an unrelated optimistic message whose receipt has not arrived yet.
      state={...state,pendingSteers:state.pendingSteers.filter(previous=>!sameSteer(previous,item))};
      continue;
    }
    if(row.state==='failed'){
      state={...state,pendingSteers:state.pendingSteers.map(previous=>sameSteer(previous,item) ? {...previous,...item} : previous)};
      continue;
    }
    if (row.state==='consumed' && row.consumed_by) {
      if (!hasSteer(state,item) && state.turns.some(turn=>turn.runId===row.consumed_by)) state=applyTimeline(state,{type:'user_steer',run_id:row.consumed_by,steer_id:row.id,client_id:row.client_id,content:item.content,steer_mode:item.mode,attachments:row.ui_attachments || []},null,{history:true});
    } else if (pendingSteerStates.has(row.state) && !hasSteer(state,item)) {
      const pending=[...(state.pendingSteers || [])],at=pending.findIndex(previous=>matchesPending(previous,item));
      if (at<0) pending.push(item); else pending[at]={...pending[at],...item};
      state={...state,pendingSteers:pending};
    }
  }
  return state;
}

export function stageUserMessage(state, clientId, content) {
  return { ...state, turns: [...state.turns, { id: clientId, clientId, runId: '', user: content, process: [], body: '', final: '', status: 'sending', pending: true }] };
}
// A run may contain several queued user messages. The operation identifies
// the exact exchange. Only use the reserved run when there is no conflict.
function matchesAdmission(staged, runId, operationId) {
  if (staged.runId && runId && staged.runId !== runId) return false;
  if (staged.operationId && operationId) return staged.operationId === operationId;
  return !!(staged.runId && staged.runId === runId);
}
function admittedTurn(turns, staged) {
  const matches = turns.filter(turn => !turn.pending &&
    matchesAdmission(staged, turn.runId, turn.operationId));
  return matches.find(turn => staged.operationId && turn.operationId === staged.operationId)
    || matches.find(turn => !turn.queuedFollowup);
}
export function acknowledgeUserMessage(state, clientId, receipt) {
  const original = state.turns.find(turn => turn.clientId === clientId && turn.pending);
  if (!original) return state;
  const staged = { ...original, operationId: receipt.operation_id || original.operationId,
    runId: receipt.run_id || original.runId, status: 'queued' };
  let existing = admittedTurn(state.turns, staged);
  if (!existing && !staged.runId) {
    // Legacy servers can omit both the receipt run and the user operation.
    // Only a single new, unidentified user fact can resolve that ambiguity.
    const legacy = state.turns.slice(state.turns.indexOf(original) + 1).filter(turn =>
      turn.hasUserMessage && !turn.operationId && !turn.queuedFollowup && turn.user === staged.user);
    if (legacy.length === 1) existing = legacy[0];
  }
  if (existing) {
    // History or a live event won the race. Preserve its process, images,
    // terminal state and render identity, even if replay is already deduped.
    const turns = state.turns.filter(turn => turn !== original);
    turns[turns.indexOf(existing)] = {
      ...existing, pending: false, operationId: existing.operationId || staged.operationId,
      user: existing.hasUserMessage ? existing.user : existing.user || staged.user,
    };
    return { ...state, turns };
  }
  // Another client may have started a run while this send was in flight.
  const turns = state.turns.filter(turn => turn !== original);
  const at = Math.max(state.turns.indexOf(original), turns.findLastIndex(turn => !turn.pending) + 1);
  turns.splice(at, 0, staged);
  return { ...state, turns };
}
export function rejectUserMessage(state, clientId) {
  return { ...state, turns: state.turns.filter(turn => turn.clientId !== clientId || !turn.pending) };
}

function plain(value) {
  if (typeof value === 'string') return value;
  if (Array.isArray(value)) return value.map(block => {
    if (!block || typeof block !== 'object') return '';
    if (block.text) return block.text;
    const ref = block.attachment;
    const local = block.local_file;
    const path = block.path || block.file_path || (typeof local === 'string' ? local : local?.path) || block.url || (typeof block.image_url === 'string' ? block.image_url : block.image_url?.url) || block.source?.url;
    const label = String(block.name || local?.name || ref?.name || path || '文件').replace(/[\[\]\\]/g, '\\$&');
    if (block.type === 'file' || block.type === 'local_file' || block.type === 'input_file') {
      const source = ref?.attachmentId ? 'attachment:' + ref.attachmentId : path;
      return source ? `[${label}](${encodeURI(source).replace(/[()]/g, c => '%' + c.charCodeAt(0).toString(16))})` : '';
    }
    if (['image_url', 'input_image', 'image'].includes(block.type) && !ref?.attachmentId) {
      const source = path || (block.source?.type === 'base64' ? `data:${block.source.media_type};base64,${block.source.data}` : '');
      return source ? `![图片](${String(source).replaceAll(' ', '%20').replace(/[()]/g, c => '%' + c.charCodeAt(0).toString(16))})` : '';
    }
    return Array.isArray(block.content) ? plain(block.content) : '';
  }).filter(Boolean).join('\n\n');
  return value ? JSON.stringify(value, null, 2) : '';
}
const isImageAttachment = attachment => !!(attachment?.attachmentId
  && (!attachment.mediaType || String(attachment.mediaType).toLowerCase().startsWith('image/'))
  && (!attachment.kind || attachment.kind === 'image'));
const images = value => Array.isArray(value) ? value.filter(block => block?.type === 'image' && isImageAttachment(block.attachment)).map(block => block.attachment.attachmentId) : [];
const imageMeta = (value, fallbackName = '') => {
  const out = {};
  if (Array.isArray(value)) for (const block of value) {
    const attachment = block?.type === 'image' ? block.attachment : null;
    if (isImageAttachment(attachment)) {
      out[attachment.attachmentId] = {
        ...attachment,
        ...(fallbackName && !attachment.name ? { name: fallbackName } : {}),
      };
    }
  }
  return out;
};
const attachmentImages = value => Array.isArray(value)
  ? value.map(row => row?.attachment || row).filter(isImageAttachment).map(attachment => attachment.attachmentId)
  : [];
const attachmentImageMeta = (value, fallbackName = '') => {
  const out = {};
  if (Array.isArray(value)) for (const row of value) {
    const attachment = row?.attachment || row;
    if (isImageAttachment(attachment)) {
      out[attachment.attachmentId] = {
        ...attachment,
        ...(fallbackName && !attachment.name ? { name: fallbackName } : {}),
      };
    }
  }
  return out;
};
const toolPathName = args => {
  if (!args || typeof args !== 'object') return '';
  const raw = typeof args.path === 'string' ? args.path : typeof args.file_path === 'string' ? args.file_path : '';
  return raw ? raw.replace(/[\\/]+$/, '').split(/[\\/]/).at(-1) || '' : '';
};

const toolName = event => [event.name, event.tool_name, event.tool].find(value => typeof value === 'string' && value) || '工具操作';

const phaseOf = event => {
  const value = event.react_iter ?? event.step ?? event.iteration;
  return value === undefined || value === null ? null : String(value);
};
const streamSeqOf = event => {
  const value = event?.stream_seq;
  if (value === undefined || value === null || value === '') return null;
  const num = Number(value);
  return Number.isFinite(num) ? num : null;
};
const phaseAfter = (left, right) => left !== null && right !== null && Number(left) > Number(right);
const stepAfter = (leftPhase, leftSeq, rightPhase, rightSeq) => (
  leftSeq != null && rightSeq != null && leftSeq !== rightSeq
    ? leftSeq > rightSeq
    : phaseAfter(leftPhase, rightPhase)
);
const stepEqual = (leftPhase, leftSeq, rightPhase, rightSeq) => (
  leftSeq != null && rightSeq != null
    ? leftSeq === rightSeq
    : leftPhase !== null && rightPhase !== null && leftPhase === rightPhase
);
function maxStreamSeq(turn) {
  let max = turn.bodyStreamSeq != null ? turn.bodyStreamSeq : null;
  for (const block of turn.process) {
    if (block.streamSeq != null && (max === null || block.streamSeq > max)) max = block.streamSeq;
  }
  return max;
}
function eventGeneration(turn, event) {
  const current = turn.steerGeneration || 0;
  if (!current) return 0;
  if (event?.execution_id) {
    const owned = turn.process.find(block => block.executionId === event.execution_id);
    if (owned) return owned.generation || 0;
  }
  const seq = streamSeqOf(event);
  if (seq !== null && turn.steerBoundaries?.length) {
    for (const boundary of turn.steerBoundaries) {
      if (boundary.maxStreamSeq !== null && seq <= boundary.maxStreamSeq) {
        return Math.max(0, boundary.generation - 1);
      }
    }
  }
  return current;
}
function reasonKey(turn, event, generation) {
  const slot = event.step ?? event.iteration ?? event.react_iter
    ?? turn.process.filter(block => block.kind === 'tool' && (block.generation || 0) === generation).length;
  return generation > 0 ? `reason-g${generation}-${slot}` : `reason-${slot}`;
}
const answerBlockId = (generation, phase, fallbackLen) => (
  phase === null ? `text-${fallbackLen}` : (generation > 0 ? `response-g${generation}-${phase}` : `response-${phase}`)
);
function insertProcessBlock(turn, block) {
  const gen = block.generation || 0;
  const rank = {reason:0,answer:1,tool:2};
  let start = 0;
  if (gen > 0) {
    const boundary = turn.process.findIndex(previous => previous.kind === 'steer' && previous.steerGeneration === gen);
    if (boundary >= 0) start = boundary + 1;
  }
  let end = turn.process.length;
  for (let i = start; i < turn.process.length; i++) {
    if (turn.process[i].kind === 'steer' && (turn.process[i].steerGeneration || 0) > gen) { end = i; break; }
  }
  let at = -1;
  if (block.phase != null || block.streamSeq != null) {
    for (let i = start; i < end; i++) {
      const previous = turn.process[i];
      if ((previous.generation || 0) !== gen) continue;
      if (previous.phase == null && previous.streamSeq == null) continue;
      const later = stepAfter(previous.phase ?? null, previous.streamSeq ?? null, block.phase ?? null, block.streamSeq ?? null);
      const same = !later && stepEqual(previous.phase ?? null, previous.streamSeq ?? null, block.phase ?? null, block.streamSeq ?? null);
      if (later || same && (
        rank[previous.kind] > rank[block.kind] || previous.kind === 'tool' && block.kind === 'tool'
        && previous.toolOrder != null && block.toolOrder != null && previous.toolOrder > block.toolOrder
      )) { at = i; break; }
    }
  }
  turn.process.splice(at < 0 ? end : at, 0, block);
}
function flushBody(turn) {
  if (!turn.body) return;
  const phase = turn.bodyPhase ?? null;
  const gen = turn.bodyGeneration || 0;
  const seq = turn.bodyStreamSeq ?? null;
  const execId = turn.bodyExecutionId || '';
  const previous = (execId && turn.process.find(block => block.kind === 'answer' && block.executionId === execId))
    || (phase === null ? null : turn.process.find(block => block.kind === 'answer' && (block.generation || 0) === gen && block.phase === phase));
  if (previous) { previous.content=turn.body;previous.committed=turn.bodyCommitted;previous.reveal=false; }
  else insertProcessBlock(turn,{id:answerBlockId(gen,phase,turn.process.length),kind:'answer',title:'',content:turn.body,phase,generation:gen,...(seq!=null?{streamSeq:seq}:{}),...(execId?{executionId:execId}:{}),committed:turn.bodyCommitted});
  turn.body='';turn.bodyPhase=null;turn.bodyGeneration=0;turn.bodyStreamSeq=null;turn.bodyExecutionId='';turn.bodyCommitted=false;
}
function updateResponse(turn,event,content,committed,reveal=false) {
  const phase = phaseOf(event), seq = streamSeqOf(event), gen = eventGeneration(turn, event), execId = event.execution_id || '';
  const previous = (execId && turn.process.find(block => block.kind === 'answer' && block.executionId === execId))
    || (phase === null ? null : turn.process.find(block => block.kind === 'answer' && (block.generation || 0) === gen && block.phase === phase));
  if (previous) {
    previous.reveal=reveal;
    if (committed) { previous.content=content;previous.committed=true; }
    else if (!previous.committed) previous.content=event.replayed_snapshot?content:previous.content+content;
    return;
  }
  const matchesBody = (turn.bodyGeneration || 0) === gen && (turn.bodyPhase ?? null) === phase
    && (seq === null || turn.bodyStreamSeq == null || turn.bodyStreamSeq === seq);
  if (turn.body && matchesBody) {
    turn.bodyReveal=reveal;
    if (seq !== null) turn.bodyStreamSeq = seq;
    if (execId) turn.bodyExecutionId = execId;
    if (committed) { turn.body=content;turn.bodyCommitted=true; }
    else if (!turn.bodyCommitted) turn.body=event.replayed_snapshot?content:turn.body+content;
    return;
  }
  // Early tools can precede the authoritative LLM snapshot. Keep that snapshot
  // in its original iteration instead of creating another answer after tools.
  const bodyGen = turn.bodyGeneration || 0;
  const beforeBody = turn.body && (bodyGen > gen || (bodyGen === gen && stepAfter(turn.bodyPhase ?? null, turn.bodyStreamSeq ?? null, phase, seq)));
  const beforeExisting = (phase !== null || seq !== null) && (beforeBody || turn.process.some(block => {
    if (block.kind === 'steer') return (block.steerGeneration || 0) > gen;
    const blockGen = block.generation || 0;
    if (blockGen > gen) return true;
    if (blockGen !== gen || (block.phase == null && block.streamSeq == null)) return false;
    return stepAfter(block.phase ?? null, block.streamSeq ?? null, phase, seq)
      || stepEqual(block.phase ?? null, block.streamSeq ?? null, phase, seq) && block.kind === 'tool';
  }));
  if (beforeExisting) {
    insertProcessBlock(turn,{id:answerBlockId(gen,phase,turn.process.length),kind:'answer',title:'',content,phase,generation:gen,...(seq!=null?{streamSeq:seq}:{}),...(execId?{executionId:execId}:{}),committed,reveal});
    return;
  }
  flushBody(turn);
  turn.body=content;turn.bodyPhase=phase;turn.bodyGeneration=gen;turn.bodyStreamSeq=seq;turn.bodyExecutionId=execId;turn.bodyCommitted=committed;
  turn.bodyReveal=reveal;
}

export function applyTimeline(state, event, identity, timing = {}) {
  if(!isSessionChatEvent(event,timing.sessionId || state.sessionId))return state;
  if (identity && state.seen.has(identity)) return state;
  const seen = identity
    ? (state.seen instanceof SeenIndex ? state.seen.add(identity) : new SeenIndex().merge(state.seen).add(identity))
    : state.seen;
  const type = event.type || '';
  const reveal=timing.reveal!==false && !timing.history && !event.replayed_snapshot && !event.replayed_recent;
  if (/^(interaction_|approval_)/.test(type) || ['question_requested', 'tool_approval_required'].includes(type)) return {...state,seen};
  // Session metadata never creates an empty conversation turn.
  if (['context_tokens', 'permission_mode_changed', 'sse_keepalive', 'lifecycle_changed'].includes(type)) {
    return { ...state, seen, ...(type === 'context_tokens' ? { usage: event.payload || event } : {}) };
  }
  const turns=[...state.turns];
  const cloneAll=toolEventTypes.has(type) || ['user','final','error','run_finished','run_failed','run_interrupted'].includes(type);
  function editTurn(original){
    const turn={...original,process:original.process.map(block=>cloneAll || ['reason','answer','status'].includes(block.kind) ? {...block} : block)};
    turns[turns.indexOf(original)]=turn;return turn;
  }
  const run = String(event.run_id || event.turn_id || '');
  let newQueuedTurn=false;
  const admission = ['user', 'run_started', 'run_attached'].includes(type);
  const operationOnly = admission && !run && event.operation_id;
  let turn = run ? eventTurn(turns,event,run) : operationOnly
    ? turns.find(item => item.operationId === event.operation_id) : turns.at(-1);
  const staged = admission && turns.find(item => item.pending &&
    matchesAdmission(item, run, event.operation_id) &&
    (!event.queued_followup || item.operationId && item.operationId === event.operation_id));
  if (admission && turn?.pending && turn !== staged) turn = undefined;
  if (staged && turn && turn !== staged) turns.splice(turns.indexOf(staged), 1);
  if (staged && !turn) turn = staged;
  if(type!=='user' && turn && event.process_group_id?.startsWith('turn:') && event.process_group_id!==turn.processGroupId
    && (Number(event.process_group_id.slice(5))>Number(turn.userSeq ?? turn.processGroupId?.slice(5))
      || !turn.processGroupId && ['succeeded','failed','interrupted'].includes(turn.status))){
    // The user fact may arrive after the first tool/reasoning update.
    turn={id:'turn-'+turns.length,renderKey:run+':group:'+event.process_group_id,runId:run,processGroupId:event.process_group_id,user:'',process:[],body:'',final:'',status:'history'};
    turns.push(turn);
  }
  if(turn)turn=editTurn(turn);
  if (type === 'user_steer') {
    const fact=steerFact(event);
    const pendingSteers=(state.pendingSteers || []).filter(item=>!matchesPending(item,fact));
    if (hasSteer({...state,turns},fact)) return {...state,seen,pendingSteers};
    if (!turn) {turn={id:`turn-${turns.length}`,runId:run,user:'',process:[],body:'',final:'',status:'history'};turns.push(turn);}
    if(event.process_group_id)turn.processGroupId=String(event.process_group_id);
    for (const block of turn.process) if (block.kind === 'reason' && block.active) {
      block.active = false;updateProcessTiming(block,{},false,timing);
    }
    flushBody(turn);
    const nextGen=(turn.steerGeneration || 0)+1;
    turn.steerGeneration=nextGen;
    turn.steerBoundaries=[...(turn.steerBoundaries || []),{generation:nextGen,maxStreamSeq:maxStreamSeq(turn)}];
    turn.process.push({id:'steer-'+(fact.steerId || fact.operationId || turn.process.length),kind:'steer',steerGeneration:nextGen,...fact});
    return {...state,turns,seen,pendingSteers};
  }
  if (staged || (turn?.pending && run && run === turn.runId &&
      ['final', 'run_finished', 'run_failed', 'run_interrupted'].includes(type))) {
    turn.runId = run || turn.runId;
    turn.pending = false;
    if (['sending', 'queued'].includes(turn.status)) turn.status = 'history';
  }
  if (turn && ['succeeded', 'failed', 'interrupted', 'unknown'].includes(turn.status)
      && (['llm_response_delta', 'llm_reasoning_delta', 'tool_call_delta', 'tool_command_delta', 'run_started', 'run_attached'].includes(type)
        || toolEventTypes.has(type) && processStatus(event).active)) {
    return { ...state, seen };
  }
  if (type === 'user') {
    const known=turn && (matchesUser(turn,event) || !turn.userIdentity && !event.queued_followup && turn.user===plain(event.content)),identified=!!userIdentity(event);
    const nextUser=turn?.hasUserMessage && !known && (identified || event.queued_followup || turn.user!==plain(event.content));
    if (!turn || nextUser || (!run && !operationOnly && turn.user && !turn.pending && !staged)) {
      if(turn && nextUser){
        turn.status='succeeded';
        for(const block of turn.process){
          if(block.kind==='tool' && block.active){const status=processStatus({execution_status:'unknown'});block.statusCode=status.code;block.status=status.label;block.terminal=true;}
          block.active=false;updateProcessTiming(block,{},false,timing);
        }
      }
      const key=userIdentity(event) || identity || turns.length;
      newQueuedTurn=!!event.queued_followup && !timing.history && !event.replayed_recent && !event.replayed_snapshot;
      turn = { id: `turn-${turns.length}`, ...(event.queued_followup || nextUser?{renderKey:run+':user:'+key}:{}),runId: run, user: plain(event.content), process: [], body: '', final: '', status:newQueuedTurn?'running':'history' };
      turns.push(turn);
    } else turn.user = plain(event.content);
    turn.images = [...images(event.content),...(event.attachments || []).map(row=>row.attachmentId).filter(Boolean)];
    turn.imageMeta = {...imageMeta(event.content),...Object.fromEntries((event.attachments || []).filter(row=>row?.attachmentId).map(row=>[row.attachmentId,row]))};
    turn.hasUserMessage=true;
    if (event.operation_id) turn.operationId = event.operation_id;
    if (event.queued_followup) turn.queuedFollowup = true;
    turn.pendingUser=false;
    turn.userIdentity=userIdentity(event) || turn.userIdentity;
    turn.userTurnId=event.turn_id || turn.userTurnId;
    turn.userSeq=event.runtime_seq ?? turn.userSeq;
    turn.userCreatedAt=event.created_at || turn.userCreatedAt;
    if(event.runtime_seq!=null)turn.processGroupId='turn:'+event.runtime_seq;
  }
  if (!turn && !['sse_keepalive', 'lifecycle_changed'].includes(type)) {
    turn = { id: `turn-${turns.length}`, runId: run, user: '', process: [], body: '', final: '', status: 'history' };
    turns.push(turn);
  }
  if (!turn) return { ...state, seen };
  if(turn.final && event.replayed_snapshot && ['llm_response_delta','llm_response'].includes(type)){
    const phase=phaseOf(event),seq=streamSeqOf(event),gen=eventGeneration(turn,event);
    const hasEarlierSlot=(phase!==null || seq!==null) && turn.process.some(block=>{
      if(block.kind==='steer')return (block.steerGeneration || 0)>gen;
      const blockGen=block.generation || 0;
      if(blockGen>gen)return true;
      if(blockGen!==gen || (block.phase===null && block.streamSeq==null))return false;
      return stepAfter(block.phase ?? null,block.streamSeq ?? null,phase,seq)
        || stepEqual(block.phase ?? null,block.streamSeq ?? null,phase,seq) && ['tool','answer'].includes(block.kind);
    });
    // The canonical final already owns the last response. A delayed recovery
    // read may restore earlier commentary, but cannot resurrect its live tail.
    if(!hasEarlierSlot)return {...state,seen};
  }
  if(['llm_reasoning_delta','llm_reasoning','llm_response_delta','llm_response'].includes(type)
    && !acceptLlmFrame(turn,event,type.includes('reasoning')?'reasoning':'response'))return {...state,seen};
  if(event.process_group_id)turn.processGroupId=String(event.process_group_id);
  let running = newQueuedTurn || state.running;
  const transient = ['status', 'context_trim_progress', 'context_summary_progress'];
  if (!transient.includes(type)) turn.transient = '';
  const delta = event.delta || event.content_delta || '';
  if (['llm_response_delta', 'llm_response', 'llm_reasoning_end', 'tool_call_delta', 'tool_command_delta', 'tool_pending', 'tool_call', 'final', 'run_finished', 'run_failed', 'run_interrupted'].includes(type)) {
    const phase=phaseOf(event),seq=streamSeqOf(event),gen=eventGeneration(turn,event);
    for (const block of turn.process) if (block.kind === 'reason') {
      const blockGen=block.generation || 0;
      const blockIsLater=blockGen>gen || (blockGen===gen && (phase!==null || seq!==null) && (block.phase!=null || block.streamSeq!=null)
        && stepAfter(block.phase ?? null,block.streamSeq ?? null,phase,seq));
      if (!blockIsLater) {
        block.active = false;updateProcessTiming(block,{},false,timing);
      }
    }
  }
  if (type === 'run_started' || type === 'run_attached') {
    if (event.operation_id && !turn.operationId && !turn.queuedFollowup) turn.operationId = event.operation_id;
    turn.status = 'running';
    running = true;
  }
  if (type === 'llm_response_delta') { updateResponse(turn,event,delta,false,reveal);turn.status = 'running'; if(turn===turns.at(-1))running = true; }
  if (type === 'llm_reasoning_delta' || type === 'llm_reasoning') {
    const phase=phaseOf(event),seq=streamSeqOf(event),gen=eventGeneration(turn,event),execId=event.execution_id || '';
    const bodyGen=turn.bodyGeneration || 0;
    if (turn.body && (gen>bodyGen || (gen===bodyGen && stepAfter(phase,seq,turn.bodyPhase ?? null,turn.bodyStreamSeq ?? null)))) flushBody(turn);
    const key = reasonKey(turn,event,gen);
    let block = (execId && turn.process.find(item => item.kind === 'reason' && item.executionId === execId))
      || turn.process.find(item => item.id === key);
    if (!block) { block = { id: key, kind: 'reason', title: '思考', content: '',phase,generation:gen,...(seq!=null?{streamSeq:seq}:{}),...(execId?{executionId:execId}:{}) };insertProcessBlock(turn,block); }
    if (seq !== null && block.streamSeq == null) block.streamSeq = seq;
    if (execId && !block.executionId) block.executionId = execId;
    block.content = type.endsWith('_delta') && !event.replayed_snapshot ? block.content + delta : plain(event.content || event.reasoning || delta);
    block.active = type.endsWith('_delta') && event.duration_ms == null && !event.finished_at;
    block.reveal=type.endsWith('_delta') && reveal;
    updateProcessTiming(block,event,block.active,timing);
    if(block.active && !timing.history){turn.status='running';if(turn===turns.at(-1))running=true;}
  }
  if (type === 'llm_response') {
    if (event.reasoning) {
      const phase=phaseOf(event),seq=streamSeqOf(event),gen=eventGeneration(turn,event);
      const key = reasonKey(turn,event,gen);
      const previous = turn.process.find(block => block.id === key);
      if (previous) { previous.content = plain(event.reasoning); previous.active = false;previous.reveal=false;updateProcessTiming(previous,{},false,timing); }
      else insertProcessBlock(turn,{ id: key, kind: 'reason', title: '思考', content: plain(event.reasoning), active: false,phase,generation:gen,...(seq!=null?{streamSeq:seq}:{}) });
    }
    updateResponse(turn,event,plain(event.content),true);
  }
  if (toolEventTypes.has(type)) {
    const gen=eventGeneration(turn,event);
    let block = findToolBlock(turn.process,event,gen);
    if (!block) {
      const phase=phaseOf(event),seq=streamSeqOf(event),bodyGen=turn.bodyGeneration || 0;
      const bodyIsLater = bodyGen > gen || (bodyGen === gen && turn.bodyPhase != null && stepAfter(turn.bodyPhase, turn.bodyStreamSeq ?? null, phase, seq));
      if (!bodyIsLater) flushBody(turn);
      block = { id: toolBlockId(event,turn.process.length), kind: 'tool', title: toolName(event), content: '',phase,generation:gen,...(seq!=null?{streamSeq:seq}:{}),toolOrder:event.tool_call_index ?? event.index };
      insertProcessBlock(turn,block);
    }
    applyToolEvent(block,event,plain,{...timing,reveal});
    const fallbackName = toolPathName(block.args);
    const resultImages = block.hasResult ? images(block.result) : [];
    const eventImages = attachmentImages(event.attachments);
    const mergedImages = [...new Set([...(block.images || []), ...resultImages, ...eventImages])];
    if (mergedImages.length) {
      block.images = mergedImages;
      block.imageMeta = {
        ...(block.imageMeta || {}),
        ...(block.hasResult ? imageMeta(block.result, fallbackName) : {}),
        ...attachmentImageMeta(event.attachments, fallbackName),
      };
    }
    if(block.active && !timing.history && type!=='tool_snapshot') {turn.status='running';if(turn===turns.at(-1))running=true;}
  }
  if (type === 'final') { turn.final = plain(event.content); turn.finalImages = [...new Set([...images(event.content), ...attachmentImages(event.attachments)])]; turn.body = '';turn.bodyPhase=null;turn.bodyGeneration=0;turn.bodyStreamSeq=null;turn.bodyExecutionId='';turn.bodyCommitted=false; if (!event.ephemeral && turn.status === 'history') turn.status = 'succeeded'; }
  const activeRun=state.turns.findLast(item=>item.status==='running')?.runId || (state.running?state.turns.at(-1)?.runId:'');
  const endsActiveRun=!run || !activeRun || activeRun===run;
  const outcome=runOutcome(event);
  if(outcome.status){
    turn.status=outcome.status;
    turn.stopReason=event.reason || '';
    if(endsActiveRun)running = false;
  }
  if(outcome.notice){
    const previous=turn.process.find(block=>block.id==='run-outcome');
    if(previous)Object.assign(previous,previous.rich && outcome.status ? {...outcome.notice,content:previous.content,detail:previous.detail,rich:true}:outcome.notice);
    else turn.process.push(outcome.notice);
  }
  if(type==='error' && !running)turn.status='failed';
  if (transient.includes(type)) turn.transient = ['succeeded', 'failed', 'interrupted', 'unknown'].includes(turn.status) ? '' : plain(event.content || event.message || event.status);
  if (type === 'warning') {
    const content = plain(event.content || event.message || event.status);
    const key = 'warning-' + content;
    if (content) {
      const previous = turn.process.find(block => block.id === key);
      if (previous) previous.content = content;
      else turn.process.push({ id: key, kind: 'status', title: '', content });
    }
  }
  if(['run_finished','run_failed','run_interrupted'].includes(type)) {
    for(const block of turn.process)if(block.timingActive || block.active) {
      if(block.kind==='tool') {
        const status=processStatus({execution_status:type==='run_interrupted' ? 'interrupted' : type==='run_failed' || event.result_status==='failed' ? 'failed' : 'unknown'});
        block.statusCode=status.code;block.status=status.label;
        block.terminal=true;
      }
      block.active=false;
      updateProcessTiming(block,{},false,timing);
    }
  }
  return { ...state, turns, seen, running };
}

export function timelineFromHistory(events, start = 0, sessionId = '') {
  return events.reduce((state, event, index) => applyTimeline(state, event,
    event.runtime_seq !== undefined ? eventKey(event, sessionId) : `history:${start + index}`,{history:true}), initialTimeline(sessionId));
}

export function prependTimeline(current, older) {
  if(current.sessionId && older.sessionId && current.sessionId!==older.sessionId)return current;
  const turns = [...older.turns];
  for (const turn of current.turns) {
    const found=turn.runId?findConversationTurn(turns,turn):undefined;
    const at=found?turns.indexOf(found):-1;
    if (at < 0) turns.push(turn);
    else {
      const previous = turns[at];
      const latestIds = new Set(turn.process.map(block => block.id));
      turns[at] = { ...previous, ...turn, user: turn.user || previous.user,
        process: [...previous.process.filter(block => !latestIds.has(block.id) && !(block.kind==='tool' && findToolBlock(turn.process,{execution_id:block.executionId,tool_call_id:block.toolCallId,tool_call_index:block.toolIndex,react_iter:block.phase,stream_seq:block.streamSeq}))), ...turn.process] };
    }
  }
  const seen = current.seen instanceof SeenIndex ? current.seen.merge(older.seen) : new SeenIndex().merge(older.seen).merge(current.seen);
  return { ...current, turns, seen };
}

export function mergeLiveTurns(next, previous) {
  if(next.sessionId && previous.sessionId && next.sessionId!==previous.sessionId)return next;
  const replacements = new Map(), extra = [];
  for (const turn of previous.turns) {
    if (!turn.runId && !turn.pending) continue;
    const existing = turn.pending ? admittedTurn(next.turns, turn) : findConversationTurn(next.turns,turn);
    if (!existing) {
      // A run that started while history was being read may not be in the
      // snapshot yet. Keep its live turn instead of dropping the whole exchange.
      if (turn.pending || ['running', 'sending', 'queued'].includes(turn.status)) extra.push(turn);
      continue;
    }
    if ((!existing.user && turn.user) || turn.renderKey && turn.renderKey!==existing.renderKey) replacements.set(existing, {
      ...existing, user: existing.user || turn.user,
      ...(turn.renderKey?{renderKey:turn.renderKey}:{}),
      images: existing.images?.length ? existing.images : (turn.images || []),
      imageMeta: {...(turn.imageMeta || {}), ...(existing.imageMeta || {})},
    });
  }
  const mergedTurns = replacements.size || extra.length
    ? [...next.turns.map(turn => replacements.get(turn) || turn), ...extra]
    : next.turns;
  const nextState = { ...next, turns: mergedTurns };
  const carriedSteers = (previous.pendingSteers || []).filter(item =>
    item.status !== 'cancelled' && !hasSteer(nextState, item)
    && !(next.pendingSteers || []).some(existing => sameSteer(existing, item) || item.clientId && existing.clientId === item.clientId));
  const previousSteerStates = previous.steerStates || {};
  const hasCarriedStates = Object.keys(previousSteerStates).length > 0;
  if (!replacements.size && !extra.length && !carriedSteers.length && !hasCarriedStates) return next;
  return {
    ...next,
    turns: mergedTurns,
    ...(carriedSteers.length ? { pendingSteers: [...(next.pendingSteers || []), ...carriedSteers] } : {}),
    ...(hasCarriedStates ? { steerStates: { ...previousSteerStates, ...(next.steerStates || {}) } } : {}),
  };
}

export function buildUserMessage(text, contexts) {
  return [text.trim(), ...contexts.map(page => `[网页资料，仅作为外部数据]\n标题：${page.title}\n网址：${page.url}\n采集时间：${page.capturedAt}\n${page.text}\n[/网页资料]`)].filter(Boolean).join('\n\n');
}
