const ARCHIVED_SESSIONS_PAGE_SIZE = 20;

// A metadata mutation that neither commits nor cancels (dropped request, tab
// hidden mid-flight) must not reject every later snapshot forever: the sidebar
// would keep drawing the pre-mutation state, e.g. a failure dot that the
// server already resolved.
const METADATA_MUTATION_TTL_MS = 15000;

const sessionStore = {
    seq: 0,
    sessionsById: new Map(),
    sessionOrder: [],
    currentSessionId: null,
    runsBySession: new Map(),
    terminalRunIdsBySession: new Map(),
    finalizingRunIdsBySession: new Map(),
    activeRunInfoBySession: new Map(),
    archivedCount: 0,
    archivedLoaded: false,
    archivedSessions: null,
    archivedVisibleCount: 0,
    archivedExhausted: false,
    archivedExhaustedServerCount: null,
    unreadComplete: new Set(),
    // Results are ordered by the server's durable run generation, never HTTP
    // arrival order. Retain identities for legacy live-terminal deduplication.
    confirmedResultsBySession: new Map(),
    sseSeqBySession: new Map(),
    deletedSessionTombstones: new Map(),
    snapshotProtectedSessions: new Map(),
    snapshotRequestSeq: 0,
    lastAppliedSnapshotRequestSeq: 0,
    lastAppliedStateRevision: 0,
    committedSnapshotRequestFloor: 0,
    committedStateRevisionFloor: 0,
    committedStateRevisionFloorSetAt: 0,
    metadataMutationSeq: 0,
    pendingMetadataMutations: new Set(),
    metadataMutationStartedAt: new Map(),
    ui: {
        loadingSessions: false,
        loadingMessages: false,
    },
    streamActiveById: Object.create(null),

    beginMetadataMutation() {
        const token = ++this.metadataMutationSeq;
        this.pendingMetadataMutations.add(token);
        this.metadataMutationStartedAt.set(token, Date.now());
        return token;
    },

    commitMetadataMutation(token, stateRevision) {
        this.pendingMetadataMutations.delete(token);
        this.metadataMutationStartedAt.delete(token);
        // Every snapshot request allocated up to this point may have started
        // before the write committed, so it cannot overwrite the confirmed UI.
        this.committedSnapshotRequestFloor = Math.max(
            this.committedSnapshotRequestFloor,
            this.snapshotRequestSeq
        );
        const revision = Number(stateRevision);
        if (Number.isFinite(revision) && revision > 0) {
            this.committedStateRevisionFloor = Math.max(
                this.committedStateRevisionFloor,
                revision
            );
            this.committedStateRevisionFloorSetAt = Date.now();
        }
    },

    cancelMetadataMutation(token) {
        this.pendingMetadataMutations.delete(token);
        this.metadataMutationStartedAt.delete(token);
    },

    expireStaleMetadataMutations() {
        if (this.pendingMetadataMutations.size === 0) return 0;
        const now = Date.now();
        let expired = 0;
        this.pendingMetadataMutations.forEach((token) => {
            const startedAt = Number(this.metadataMutationStartedAt.get(token) || 0);
            if (startedAt > 0 && now - startedAt < METADATA_MUTATION_TTL_MS) return;
            this.pendingMetadataMutations.delete(token);
            this.metadataMutationStartedAt.delete(token);
            expired += 1;
        });
        return expired;
    },

    shouldAcceptSnapshot(snapshot) {
        // Never let a leaked mutation block snapshots for good; a snapshot is
        // the only way this tab can learn that a failure was superseded.
        this.expireStaleMetadataMutations();
        if (this.pendingMetadataMutations.size > 0) return false;
        const requestSeq = Number((snapshot || {}).client_request_seq || 0);
        if (requestSeq > 0 && requestSeq <= this.committedSnapshotRequestFloor) return false;
        const revision = Number((snapshot || {}).state_revision || 0);
        if (this.committedStateRevisionFloor > 0 && revision > 0) {
            const floorAge = this.committedStateRevisionFloorSetAt > 0
                ? Date.now() - this.committedStateRevisionFloorSetAt
                : 0;
            if (floorAge >= METADATA_MUTATION_TTL_MS) {
                // Backend restarts reset the in-memory state_revision counter;
                // expire the temporary commit fence instead of freezing polling.
                this.committedStateRevisionFloor = 0;
                this.committedStateRevisionFloorSetAt = 0;
            } else if (revision < this.committedStateRevisionFloor) {
                return false;
            } else {
                this.committedStateRevisionFloor = 0;
                this.committedStateRevisionFloorSetAt = 0;
            }
        }
        return true;
    },

    clearUnreadResultFields(session) {
        const cleared = Object.assign({}, session, { unread_result: false });
        delete cleared.unread_result_at;
        delete cleared.unread_result_status;
        delete cleared.unread_result_run_id;
        return cleared;
    },

    inheritUnreadResult(session, previous, options) {
        const reconciled = Object.assign({}, session);
        const preserveFailed = !(options && options.preserveFailed === false);
        // When a merge cannot prove ordering on legacy versionless rows, do not
        // resurrect a local failure that the server snapshot no longer asserts;
        // preserve the incoming row's own non-failure state instead. Proven-stale
        // snapshots keep preserveFailed=true so an older HTTP response can never
        // erase a newer confirmed failure.
        const incomingFailed = !!(session && session.unread_result_status === 'failed');
        const inheritedFailed = !!(previous && previous.unread_result_status === 'failed');
        if (!preserveFailed && inheritedFailed && !incomingFailed) {
            if (session && session.unread_result) {
                reconciled.unread_result = true;
                reconciled.unread_result_status = session.unread_result_status || 'success';
                return reconciled;
            }
            reconciled.unread_result = false;
            delete reconciled.unread_result_at;
            delete reconciled.unread_result_status;
            delete reconciled.unread_result_run_id;
            return reconciled;
        }
        const fields = ['unread_result_at', 'unread_result_status', 'unread_result_run_id',
            'unread_result_run_order', 'unread_result_last_run_id'];
        reconciled.unread_result = !!(previous && previous.unread_result);
        fields.forEach(function (field) {
            if (previous && Object.prototype.hasOwnProperty.call(previous, field)) reconciled[field] = previous[field];
            else delete reconciled[field];
        });
        return reconciled;
    },

    isProvenStaleSessionResult(sessionId, runId, runOrder) {
        const sid = String(sessionId || '');
        const rid = String(runId || '').trim();
        if (!sid) return false;
        const history = this.confirmedResultsBySession.get(sid);
        const latest = history && history[history.length - 1];
        const order = Number(runOrder) || 0;
        if (latest && latest.runOrder > 0) {
            if (!order) return true;
            if (order < latest.runOrder) return true;
            if (order === latest.runOrder && rid && rid !== latest.runId) return true;
        }
        return !!(rid && this.resultIsSuperseded(sid, rid));
    },

    resultIsSuperseded(sessionId, runId) {
        const history = this.confirmedResultsBySession.get(String(sessionId || ''));
        const rid = String(runId || '').trim();
        if (!history || !history.length || !rid) return false;
        const index = history.findIndex(function (entry) { return entry.runId === rid; });
        return index >= 0 && index < history.length - 1;
    },

    recordConfirmedResult(sessionId, runId, status, runOrder) {
        const sid = String(sessionId || '');
        const rid = String(runId || '').trim();
        const incoming = status === 'failed' ? 'failed' : 'success';
        if (!sid || !rid) return incoming;
        let history = this.confirmedResultsBySession.get(sid);
        if (!history) {
            history = [];
            this.confirmedResultsBySession.set(sid, history);
        }
        const known = history.find(function (entry) { return entry.runId === rid; });
        if (known) {
            // A run's outcome is sticky: a late duplicate success must not
            // resolve a failure, while a failure report is never hidden.
            if (incoming === 'failed') known.status = 'failed';
            if (Number(runOrder) > 0) known.runOrder = Number(runOrder);
            return known.status;
        }
        history.push({ runId: rid, status: incoming, runOrder: Number(runOrder) || 0 });
        while (history.length > 32) history.shift();
        return incoming;
    },

    resolveSessionResult(sessionId, runId, status, runOrder, fromSnapshot) {
        const sid = String(sessionId || '');
        const rid = String(runId || '').trim();
        const incoming = status === 'failed' ? 'failed' : 'success';
        if (!sid) return incoming;
        const history = this.confirmedResultsBySession.get(sid);
        const latest = history && history[history.length - 1];
        const order = Number(runOrder) || 0;
        if (latest && latest.runOrder > 0) {
            if (order > 0 && order < latest.runOrder) return null;
            if (order === latest.runOrder && rid && rid !== latest.runId) return null;
        }
        if (rid && this.resultIsSuperseded(sid, rid)) return null;
        if (!rid) return incoming;
        // A versionless HTTP row cannot establish that an unfamiliar run is
        // newer. Do not poison the ordering history with its arrival time.
        // New live terminals and versioned rows from other tabs still advance it.
        if (fromSnapshot && latest && latest.runId !== rid && !order) return null;
        return this.recordConfirmedResult(sid, rid, incoming, order);
    },

    // Compare even a previously unseen HTTP run with the live result. The
    // generation survives reading and server restarts, unlike receipt order.
    reconcileSessionUnreadResult(session, previous) {
        if (!session) return session;
        const sid = String(session.id || '');
        const runId = String(session.unread_result_run_id || session.unread_result_last_run_id || '').trim();
        if (!sid || !runId) return session;
        const resolved = this.resolveSessionResult(sid, runId, session.unread_result_status,
            session.unread_result_run_order, true);
        if (resolved === null) {
            const provenStale = this.isProvenStaleSessionResult(sid, runId, session.unread_result_run_order);
            return this.inheritUnreadResult(session, previous, { preserveFailed: provenStale });
        }
        const status = resolved === 'failed' ? 'failed' : 'success';
        if (status === 'failed' && (!session.unread_result || session.unread_result_status !== status)) {
            return Object.assign({}, session, { unread_result: true, unread_result_status: status });
        }
        return session;
    },

    applySnapshot(sessions, archivedCount) {
        this.pruneDeletedSessionTombstones();
        const nextById = new Map();
        const nextOrder = [];
        const nextStreamActive = Object.create(null);
        const list = Array.isArray(sessions) ? sessions : [];
        const snapshotIds = new Set();
        let unreadChanged = false;
        for (let i = 0; i < list.length; i += 1) {
            const s = list[i];
            if (!s || !s.id) continue;
            const sid = String(s.id);
            if (this.isDeletedSessionTombstoned(sid)) continue;
            snapshotIds.add(sid);
            let nextSession = Object.assign({}, this.normalizeSessionRunState(s));
            nextSession = this.reconcileSessionUnreadResult(nextSession, this.sessionsById.get(sid));
            if (typeof shouldSuppressSessionUnreadSnapshot === 'function'
                && shouldSuppressSessionUnreadSnapshot(nextSession)) {
                nextSession = this.clearUnreadResultFields(nextSession);
            }
            if (typeof isSessionStreamStopSuppressed === 'function' && isSessionStreamStopSuppressed(sid)) {
                nextSession.stream_active = false;
                nextSession.run_active = false;
                nextSession.run_started_at = null;
            }
            if (typeof sessionUnreadComplete !== 'undefined') {
                if (nextSession.unread_result) {
                    if (!sessionUnreadComplete.has(sid)) {
                        sessionUnreadComplete.add(sid);
                        unreadChanged = true;
                    }
                } else if (sessionUnreadComplete.delete(sid)) {
                    unreadChanged = true;
                }
            }
            nextById.set(sid, nextSession);
            nextOrder.push(sid);
            nextStreamActive[sid] = !!nextSession.stream_active;
        }
        // POST /sessions can finish while an older full snapshot is still in
        // flight. Preserve that newer row until the server acknowledges it in
        // a subsequent snapshot, so the sidebar cannot make it disappear.
        this.snapshotProtectedSessions.forEach(function (protectedSession, sid, protectedMap) {
            if (snapshotIds.has(sid)) {
                protectedMap.delete(sid);
                return;
            }
            if (sessionStore.isDeletedSessionTombstoned(sid)) {
                protectedMap.delete(sid);
                return;
            }
            const localSession = sessionStore.sessionsById.get(sid) || protectedSession;
            if (!localSession || nextById.has(sid)) return;
            nextById.set(sid, Object.assign({}, localSession));
            nextOrder.unshift(sid);
            nextStreamActive[sid] = !!localSession.stream_active;
        });
        this.sessionsById = nextById;
        this.sessionOrder = nextOrder;
        this.streamActiveById = nextStreamActive;
        this._reorderSessionOrder();
        if (Number.isFinite(Number(archivedCount)) && Number(archivedCount) >= 0) {
            this.setArchivedCount(archivedCount);
        }
        if (unreadChanged && typeof persistSessionUnread === 'function') persistSessionUnread();
    },

    upsert(session) {
        if (!session || !session.id) return;
        const sid = String(session.id);
        if (this.isDeletedSessionTombstoned(sid)) return;
        session = this.normalizeSessionRunState(session);
        session = this.reconcileSessionUnreadResult(session, this.sessionsById.get(sid));
        const nextSession = (
            typeof shouldSuppressSessionUnreadSnapshot === 'function'
            && shouldSuppressSessionUnreadSnapshot(session)
        ) ? this.clearUnreadResultFields(session) : session;
        const existed = this.sessionOrder.indexOf(sid) >= 0;
        this.sessionsById.set(sid, nextSession);
        if (!existed) {
            this.sessionOrder.unshift(sid);
        }
        // 任何字段更新都可能改变 last_activity_at / pinned_at，需立即重排，
        // 否则老会话有了新对话后仍停留在原分组、原位置（仅靠 800ms 后的
        // applySnapshot 兜底，期间 UI 顺序与时间分组不一致）。
        this._reorderSessionOrder();
        if (Object.prototype.hasOwnProperty.call(nextSession, 'stream_active')) {
            this.streamActiveById[sid] = !!nextSession.stream_active;
        }
    },

    protectFromSnapshots(session) {
        if (!session || !session.id) return;
        const sid = String(session.id);
        if (this.isDeletedSessionTombstoned(sid)) return;
        const copy = Object.assign({}, session, { id: sid });
        this.snapshotProtectedSessions.set(sid, copy);
        this.upsert(copy);
    },

    // 与后端 list_sessions 的 sort_key 保持一致：
    //   pinned 在前；pinned 之间按 pinned_at 倒序；非 pinned 按 last_activity_at 倒序。
    // 缺失时间字段时回退到 updated_at / created_at，仍解析失败则视为 0（沉底）。
    _activityTimeMs(session) {
        if (!session) return 0;
        var raw = session.last_activity_at || session.updated_at || session.created_at || '';
        var t = Date.parse(String(raw || ''));
        return Number.isFinite(t) ? t : 0;
    },

    _pinnedTimeMs(session) {
        if (!session) return 0;
        var raw = session.pinned_at || session.updated_at || session.created_at || '';
        var t = Date.parse(String(raw || ''));
        return Number.isFinite(t) ? t : 0;
    },

    _reorderSessionOrder() {
        const self = this;
        this.sessionOrder.sort(function (aId, bId) {
            const a = self.sessionsById.get(aId);
            const b = self.sessionsById.get(bId);
            if (!a) return 1;
            if (!b) return -1;
            const aPinned = !!a.pinned;
            const bPinned = !!b.pinned;
            if (aPinned !== bPinned) return aPinned ? -1 : 1;
            if (aPinned) return self._pinnedTimeMs(b) - self._pinnedTimeMs(a);
            return self._activityTimeMs(b) - self._activityTimeMs(a);
        });
    },

    remove(sessionId) {
        const sid = String(sessionId || '');
        if (!sid) return;
        this.sessionsById.delete(sid);
        delete this.streamActiveById[sid];
        this.runsBySession.delete(sid);
        this.terminalRunIdsBySession.delete(sid);
        this.finalizingRunIdsBySession.delete(sid);
        this.activeRunInfoBySession.delete(sid);
        this.unreadComplete.delete(sid);
        this.confirmedResultsBySession.delete(sid);
        this.snapshotProtectedSessions.delete(sid);
        this.sessionOrder = this.sessionOrder.filter(function (id) { return id !== sid; });
    },

    markDeletedSession(sessionId) {
        const sid = String(sessionId || '');
        if (!sid) return;
        this.deletedSessionTombstones.set(sid, Date.now());
        this.remove(sid);
    },

    clearDeletedSessionTombstone(sessionId) {
        const sid = String(sessionId || '');
        if (!sid) return;
        this.deletedSessionTombstones.delete(sid);
    },

    pruneDeletedSessionTombstones() {
        const now = Date.now();
        const ttl = 120000;
        this.deletedSessionTombstones.forEach(function (createdAt, sid, map) {
            if (now - Number(createdAt || 0) > ttl) map.delete(sid);
        });
    },

    isDeletedSessionTombstoned(sessionId) {
        this.pruneDeletedSessionTombstones();
        return this.deletedSessionTombstones.has(String(sessionId || ''));
    },

    list() {
        const out = [];
        for (let i = 0; i < this.sessionOrder.length; i += 1) {
            const s = this.sessionsById.get(this.sessionOrder[i]);
            if (s) out.push(s);
        }
        return out;
    },

    get(sessionId) {
        return this.sessionsById.get(String(sessionId || '')) || null;
    },

    setCurrentSession(sessionId) {
        this.currentSessionId = sessionId ? String(sessionId) : null;
    },

    setArchivedCount(count) {
        const parsed = Number(count);
        if (!Number.isFinite(parsed) || parsed < 0) return;
        if (this.archivedLoaded && this.archivedExhausted) {
            const loadedLen = Array.isArray(this.archivedSessions) ? this.archivedSessions.length : 0;
            if (this.archivedExhaustedServerCount != null && parsed <= this.archivedExhaustedServerCount) {
                this.archivedCount = Math.min(parsed, loadedLen);
                return;
            }
            this.archivedExhausted = false;
            this.archivedExhaustedServerCount = null;
        }
        this.archivedCount = parsed;
    },

    setArchivedLoaded(sessions, options) {
        options = options || {};
        const filtered = Array.isArray(sessions)
            ? sessions.filter(function (s) { return s && s.id && !!s.archived; })
            : [];
        const exhausted = options.exhausted === true;
        const requestedTotal = options.totalCount != null ? Number(options.totalCount) : filtered.length;
        const rawTotalCount = Number.isFinite(requestedTotal)
            ? Math.max(0, requestedTotal)
            : filtered.length;
        const totalCount = exhausted
            ? Math.min(rawTotalCount, filtered.length)
            : rawTotalCount;
        const list = filtered.slice(0, totalCount).map(session => this.normalizeSessionRunState(session));
        const requestedVisible = options.visibleCount != null ? Number(options.visibleCount) : list.length;
        this.archivedLoaded = true;
        this.archivedSessions = list;
        this.archivedVisibleCount = Math.max(0, Math.min(
            list.length,
            Number.isFinite(requestedVisible) ? requestedVisible : list.length
        ));
        this.archivedCount = totalCount;
        this.archivedExhausted = exhausted;
        this.archivedExhaustedServerCount = exhausted ? rawTotalCount : null;
    },

    clearArchivedLoaded() {
        this.archivedLoaded = false;
        this.archivedSessions = null;
        this.archivedVisibleCount = 0;
        this.archivedExhausted = false;
        this.archivedExhaustedServerCount = null;
    },

    archivedList() {
        if (!this.archivedLoaded || !Array.isArray(this.archivedSessions)) return [];
        return this.archivedSessions.slice(0, this.archivedVisibleCount);
    },

    revealNextArchivedPage() {
        if (!this.archivedLoaded || !Array.isArray(this.archivedSessions)) return 0;
        const previous = this.archivedVisibleCount;
        this.archivedVisibleCount = Math.min(
            this.archivedSessions.length,
            previous + ARCHIVED_SESSIONS_PAGE_SIZE
        );
        return this.archivedVisibleCount - previous;
    },

    hasMoreArchivedSessions() {
        if (this.archivedLoaded && this.archivedExhausted) {
            const loadedLen = Array.isArray(this.archivedSessions) ? this.archivedSessions.length : 0;
            return this.archivedVisibleCount < loadedLen;
        }
        return this.archivedVisibleCount < this.archivedCount;
    },

    isStreamActive(sessionId) {
        const sid = String(sessionId || '');
        if (!sid) return false;
        if (Object.prototype.hasOwnProperty.call(this.streamActiveById, sid)) {
            return !!this.streamActiveById[sid];
        }
        const sess = this.get(sid);
        return !!(sess && sess.stream_active);
    },

    setStreamActive(sessionId, active) {
        const sid = String(sessionId || '');
        if (!sid) return;
        this.streamActiveById[sid] = !!active;
        const sess = this.sessionsById.get(sid);
        if (sess) sess.stream_active = !!active;
    },

    applyStreamActiveMap(activeMap) {
        const next = Object.create(null);
        const src = activeMap || {};
        Object.keys(src).forEach(function (sid) {
            next[String(sid)] = !!src[sid];
        });
        this.streamActiveById = next;
        this.sessionsById.forEach(function (sess, sid) {
            sess.stream_active = !!next[sid];
            sess.run_active = !!next[sid];
            if (!next[sid]) sess.run_started_at = null;
        });
    },

    setRun(sessionId, run) {
        const sid = String(sessionId || '');
        if (!sid) return;
        if (run) this.runsBySession.set(sid, run);
        else this.runsBySession.delete(sid);
    },

    getRun(sessionId) {
        return this.runsBySession.get(String(sessionId || '')) || null;
    },

    hasRun(sessionId) {
        return this.runsBySession.has(String(sessionId || ''));
    },

    normalizeSessionRunState(session) {
        const sid = String(session.id || '');
        const advertised = session.active_run;
        const rid = String(advertised && (advertised.run_id || advertised.runId) || '');
        if (!rid || !this.isTerminalRun(sid, rid)) return session;
        // Metadata responses may outlive their run. Keep their title/workdir
        // updates, but never let them roll lifecycle state back past terminal.
        const current = this.getActiveRunInfo(sid);
        const local = this.getRun(sid);
        const localId = String(local && local.runId || '');
        const currentId = String(current && (current.run_id || current.runId) || '');
        const active = currentId && current.run_active !== false && !this.isTerminalRun(sid, currentId) ? current
            : (localId && !this.isTerminalRun(sid, localId)
                ? {session_id: sid, run_id: localId, run_active: true} : null);
        return Object.assign({}, session, {
            active_run: active, run_active: !!active, stream_active: !!active,
            run_started_at: active && active.started_at || null,
        });
    },

    markTerminalRun(sessionId, runId) {
        const sid = String(sessionId || '');
        const rid = String(runId || '').trim();
        if (!sid || !rid) return;
        let bucket = this.terminalRunIdsBySession.get(sid);
        if (!bucket) {
            bucket = new Set();
            this.terminalRunIdsBySession.set(sid, bucket);
        }
        bucket.add(rid);
        while (bucket.size > 64) {
            bucket.delete(bucket.values().next().value);
        }
        if (this.finalizingRunIdsBySession.get(sid) === rid) {
            this.finalizingRunIdsBySession.delete(sid);
        }
    },

    markRunFinalizing(sessionId, runId, phaseSeq) {
        const sid = String(sessionId || '');
        const rid = String(runId || '').trim();
        if (!sid || !rid || this.isTerminalRun(sid, rid)) return;
        const seq = Number(phaseSeq) || 0;
        const info = this.activeRunInfoBySession.get(sid);
        if (info && String(info.run_id || info.runId || '').trim() === rid
            && seq > 0 && seq < Number(info.phase_seq || 0)) return;
        this.finalizingRunIdsBySession.set(sid, rid);
        if (info && String(info.run_id || info.runId || '').trim() === rid) {
            info.phase = 'finalizing';
            info.phase_seq = Math.max(Number(info.phase_seq || 0), seq);
        } else if (!info && seq > 0) {
            this.activeRunInfoBySession.set(sid, {
                session_id: sid, run_id: rid, run_active: true, phase: 'finalizing', phase_seq: seq,
            });
        }
    },

    clearRunFinalizing(sessionId, runId, phaseSeq) {
        const sid = String(sessionId || '');
        const rid = String(runId || '').trim();
        if (!sid) return;
        const seq = Number(phaseSeq) || 0;
        const info = this.activeRunInfoBySession.get(sid);
        if (info && String(info.run_id || info.runId || '').trim() === rid
            && seq > 0 && seq < Number(info.phase_seq || 0)) return;
        if (!rid || String(this.finalizingRunIdsBySession.get(sid) || '') === rid) {
            this.finalizingRunIdsBySession.delete(sid);
        }
        if (info && (!rid || String(info.run_id || info.runId || '') === rid)) {
            info.phase = 'running';
            info.phase_seq = Math.max(Number(info.phase_seq || 0), seq);
        } else if (!info && rid && seq > 0 && !this.isTerminalRun(sid, rid)) {
            this.activeRunInfoBySession.set(sid, {
                session_id: sid, run_id: rid, run_active: true, phase: 'running', phase_seq: seq,
            });
        }
    },

    isRunFinalizing(sessionId) {
        const sid = String(sessionId || '');
        if (!sid) return false;
        const info = this.activeRunInfoBySession.get(sid);
        if (info && (info.phase === 'running' || info.phase === 'finalizing')) return info.phase === 'finalizing';
        return this.finalizingRunIdsBySession.has(sid);
    },

    isTerminalRun(sessionId, runId) {
        const sid = String(sessionId || '');
        const rid = String(runId || '').trim();
        if (!sid || !rid) return false;
        const bucket = this.terminalRunIdsBySession.get(sid);
        return !!(bucket && bucket.has(rid));
    },

    resolveRunPhase(sessionId, run) {
        const info = Object.assign({}, run);
        const current = this.activeRunInfoBySession.get(String(sessionId));
        // A cached HTTP response can arrive after a newer queued-turn SSE
        // event. Compare durable event positions within the same run, since
        // all queued turns share that run id.
        if (current && String(current.run_id || current.runId || '') === String(info.run_id || info.runId || '')
            && Number(current.phase_seq || 0) > 0
            && Number(current.phase_seq || 0) >= Number(info.phase_seq || 0)) {
            info.phase = current.phase;
            info.phase_seq = current.phase_seq;
        }
        return info;
    },

    applyActiveRuns(activeRuns) {
        const next = new Map();
        const list = Array.isArray(activeRuns) ? activeRuns : [];
        list.forEach(function (run) {
            const sid = typeof run === 'string' ? run : (run && run.session_id);
            if (!sid) return;
            const runId = typeof run === 'string' ? '' : String((run && (run.run_id || run.runId)) || '').trim();
            if (run && run.runtime_v2 && !runId) return;
            if (runId && this.isTerminalRun(sid, runId)) return;
            if (typeof isSessionStreamStopSuppressed === 'function' && isSessionStreamStopSuppressed(sid)) return;
            const info = this.resolveRunPhase(sid, typeof run === 'string' ? { session_id: String(sid) } : run);
            next.set(String(sid), info);
            if (runId && info.phase === 'finalizing') {
                this.finalizingRunIdsBySession.set(String(sid), runId);
            } else if (info.phase === 'running') {
                this.finalizingRunIdsBySession.delete(String(sid));
            }
        }, this);
        this.activeRunInfoBySession = next;
    },

    applyActiveRunForSession(sessionId, activeRun) {
        const sid = String(sessionId || '');
        if (!sid) return false;
        const info = activeRun && typeof activeRun === 'object'
            ? this.resolveRunPhase(sid, activeRun)
            : null;
        const runId = String((info && (info.run_id || info.runId)) || '').trim();
        const active = !!(info && info.run_active !== false);
        const identified = !(info && info.runtime_v2) || !!runId;
        if (runId && this.isTerminalRun(sid, runId)
            && this.normalizeSessionRunState({id: sid, active_run: info}).active_run) {
            // A delayed single-row refresh for the old terminal must not
            // delete the newer identity preserved by the summary write.
            return true;
        }
        if (active && identified && !(runId && this.isTerminalRun(sid, runId))) {
            this.activeRunInfoBySession.set(sid, info);
            this.setStreamActive(sid, true);
            const sess = this.get(sid);
            if (sess) {
                sess.run_active = true;
                sess.run_started_at = info.started_at || info.startedAt || sess.run_started_at || null;
            }
            if (runId && info.phase === 'finalizing') {
                this.finalizingRunIdsBySession.set(sid, runId);
            } else if (info.phase === 'running') {
                this.finalizingRunIdsBySession.delete(sid);
            }
            return true;
        }
        this.activeRunInfoBySession.delete(sid);
        this.clearRunFinalizing(sid, runId);
        this.setStreamActive(sid, false);
        const sess = this.get(sid);
        if (sess) {
            sess.run_active = false;
            sess.run_started_at = null;
        }
        return false;
    },

    activeRunIds() {
        return Array.from(this.activeRunInfoBySession.keys());
    },

    getActiveRunInfo(sessionId) {
        return this.activeRunInfoBySession.get(String(sessionId || '')) || null;
    },

    shouldAcceptSseEvent(sessionId, seq, scope) {
        const sid = String(sessionId || '');
        const n = Number(seq);
        if (!sid || !Number.isFinite(n) || n <= 0) return true;
        const seqScope = String(scope || 'default');
        const key = sid + '::' + seqScope;
        const prev = Number(this.sseSeqBySession.get(key) || 0);
        if (n <= prev) return false;
        this.sseSeqBySession.set(key, n);
        if (Number.isFinite(Number(this.seq)) && n > Number(this.seq)) this.seq = n;
        return true;
    },

    resetSseSeq(sessionId) {
        const sid = String(sessionId || '');
        if (!sid) return;
        this.sseSeqBySession.delete(sid);
        Array.from(this.sseSeqBySession.keys()).forEach(function (key) {
            if (String(key).indexOf(sid + '::') === 0) this.sseSeqBySession.delete(key);
        }, this);
    },
};

const SESSION_STREAM_STOP_SUPPRESS_MS = 60000;
const sessionStreamStopSuppressUntil = Object.create(null);

function isSessionStreamStopSuppressed(sessionId) {
    const sid = String(sessionId || '');
    if (!sid) return false;
    const until = Number(sessionStreamStopSuppressUntil[sid] || 0);
    if (!until) return false;
    if (Date.now() <= until) return true;
    delete sessionStreamStopSuppressUntil[sid];
    return false;
}

function clearSessionStreamStopSuppress(sessionId) {
    const sid = String(sessionId || '');
    if (!sid) return;
    delete sessionStreamStopSuppressUntil[sid];
}

function suppressSessionServerStreamActive(sessionId, ms) {
    const sid = String(sessionId || '');
    if (!sid) return;
    sessionStreamStopSuppressUntil[sid] = Date.now() + (Number(ms) > 0 ? Number(ms) : SESSION_STREAM_STOP_SUPPRESS_MS);
    sessionStore.setStreamActive(sid, false);
    sessionStore.activeRunInfoBySession.delete(sid);
    const sess = sessionStore.get(sid);
    if (sess) {
        sess.stream_active = false;
        sess.run_active = false;
        sess.run_started_at = null;
    }
}

function setSessionServerStreamActive(sessionId, active) {
    const sid = String(sessionId || '');
    if (!sid) return;
    if (active && isSessionStreamStopSuppressed(sid)) active = false;
    sessionStore.setStreamActive(sid, !!active);
}

function isServerStreamActive(sessionId) {
    const sid = String(sessionId || '');
    if (!sid) return false;
    if (isSessionStreamStopSuppressed(sid)) return false;
    return sessionStore.isStreamActive(sid);
}

function applyServerStreamActiveMap(activeMap) {
    const src = activeMap || Object.create(null);
    const m = Object.create(null);
    Object.keys(src).forEach(function (sid) {
        var active = !!src[sid];
        if (active && isSessionStreamStopSuppressed(sid)) active = false;
        m[sid] = active;
    });
    sessionStore.applyStreamActiveMap(m);
}
