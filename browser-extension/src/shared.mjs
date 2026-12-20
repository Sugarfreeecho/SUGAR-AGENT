export function loopbackUrl(raw, protocols = ['http:']) {
  const url = new URL(raw);
  if (!protocols.includes(url.protocol) || !['127.0.0.1', 'localhost', '[::1]'].includes(url.hostname)
      || url.username || url.password) throw new Error('仅支持本机 SugarAgent 地址');
  return url;
}
export function localAppUrl(baseUrl, path = '/') {
  const base = loopbackUrl(baseUrl);
  return new URL(path, base.origin).href;
}
export function isPrivateOrLocalHost(hostname) {
  const host = String(hostname || '').trim().toLowerCase().replace(/\.+$/, '');
  if (!host) return true;
  if (host === 'localhost' || host.endsWith('.localhost') || host.endsWith('.local') || host.endsWith('.internal')) return true;
  if (host.startsWith('[') && host.endsWith(']')) {
    const inner = host.slice(1, -1);
    if (inner === '::1' || inner === '::' || inner.startsWith('fe80:') || inner.startsWith('fc') || inner.startsWith('fd')) return true;
    const mapped = inner.match(/^::ffff:([0-9.]+|[0-9a-f]{1,4}:[0-9a-f]{1,4})$/);
    if (mapped) {
      if (mapped[1].includes('.')) return isPrivateOrLocalHost(mapped[1]);
      const [hi, lo] = mapped[1].split(':').map(part => parseInt(part, 16));
      return isPrivateOrLocalHost(`${(hi >> 8) & 255}.${hi & 255}.${(lo >> 8) & 255}.${lo & 255}`);
    }
    return false;
  }
  const ipv4 = host.match(/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/);
  if (ipv4) {
    const [a, b] = ipv4.slice(1).map(Number);
    if (a === 0 || a === 10 || a === 127) return true;
    if (a === 169 && b === 254) return true;
    if (a === 172 && b >= 16 && b <= 31) return true;
    if (a === 192 && b === 168) return true;
    if (a === 100 && b >= 64 && b <= 127) return true;
    return false;
  }
  if (/^\d+$/.test(host) || /^0x[0-9a-f]+$/.test(host)) return true;
  // Single-label hostnames (e.g. intranet, nas, router) resolve inside local networks.
  return !host.includes('.');
}
export function isLocalApiReference(source, localBaseUrl = 'http://127.0.0.1:8192') {
  try {
    const localOrigin = new URL(localBaseUrl).origin;
    const parsed = new URL(source, localOrigin);
    return parsed.origin === localOrigin && (/^\/api\/attachments\//.test(parsed.pathname)
      || ['/api/workspace-media', '/api/workspace-image', '/api/workspace-file-text'].includes(parsed.pathname));
  } catch { return false; }
}
export function classifyImageSource(source, localBaseUrl = 'http://127.0.0.1:8192') {
  const raw = String(source || '').trim();
  if (/^data:image\/(png|jpeg|gif|webp);base64,/i.test(raw)) return 'inline';
  if (/^https?:\/\//i.test(raw)) {
    try {
      const parsed = new URL(raw);
      const localOrigin = new URL(localBaseUrl || 'http://127.0.0.1:8192').origin;
      if (parsed.origin === localOrigin) return 'local';
      return isPrivateOrLocalHost(parsed.hostname) ? 'external-private' : 'external-public';
    } catch { return 'external-private'; }
  }
  return 'local';
}
export function safeDecodeName(raw, fallback = '文件') {
  const text = String(raw || '').trim();
  if (!text) return fallback;
  try { return decodeURIComponent(text); } catch { return text; }
}
export async function readJsonSafe(response) {
  const text = await response.text();
  if (!text) return {};
  try { return JSON.parse(text); } catch { return { _rawText: text.slice(0, 300) }; }
}
export function ordinaryTab(tab) {
  const url = tab.url || tab.pendingUrl || '';
  return !tab.incognito && (url === 'about:blank' || /^https?:\/\//i.test(url));
}

// Durable identity and volatile stream identity are separate namespaces.
export function eventKey(event, sessionId) {
  if (event.ephemeral) return `${sessionId}:live:${event.event_bus_epoch}:${event.event_bus_seq}`;
  const durable=event.runtime_seq ?? event.event_index ?? event.message_id;
  if(durable!==undefined && durable!==null)return `${sessionId}:fact:${durable}:${event.type}:${event.tool_call_id || ''}`;
  if(event.source_seq!=null)return `${sessionId}:source:${event.run_id || event.turn_id || ''}:${event.stream_seq ?? ''}:${event.source_seq}:${event.type}:${event.tool_call_id || ''}`;
  return `${sessionId}:live:${event.event_bus_epoch}:${event.event_bus_seq}:${event.type}:${event.tool_call_id || ''}`;
}
