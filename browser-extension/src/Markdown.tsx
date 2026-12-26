import React, { createContext, useContext, useEffect, useMemo, useRef, useState } from 'react';
import { imageSource, fileSource, relativeReference, MediaSession, MediaBaseUrl } from './media';
import { classifyImageSource, isLocalApiReference, safeDecodeName } from './shared.mjs';
import { Dialog } from './Dialog';
import {Icon} from './Icon';
import {localResourceLinks} from './resource-links.mjs';
import { marked } from 'marked';
import DOMPurify from 'dompurify';
import katex from 'katex';
import hljs from 'highlight.js/lib/core';
import javascript from 'highlight.js/lib/languages/javascript';
import typescript from 'highlight.js/lib/languages/typescript';
import python from 'highlight.js/lib/languages/python';
import bash from 'highlight.js/lib/languages/bash';
import json from 'highlight.js/lib/languages/json';
import css from 'highlight.js/lib/languages/css';
import xml from 'highlight.js/lib/languages/xml';
import 'katex/dist/katex.min.css';

export const ThemeContext = createContext<'light' | 'dark'>('dark');

for (const [name, language] of Object.entries({ javascript, typescript, python, bash, json, css, xml })) hljs.registerLanguage(name, language);
const escapeHtml = (value: string) => value.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
const attribute = (value: string) => escapeHtml(value).replaceAll('"', '&quot;');
const resourceName = (source:string) => {
  if(/^data:image\//i.test(source))return '图片.'+(source.match(/^data:image\/(\w+)/i)?.[1] || 'png');
  return safeDecodeName(source.replace(/[\\/]+$/,'').split(/[\\/]/).at(-1), '文件');
};
function hostLabel(source: string) {
  try { return new URL(source).host; } catch { return source.slice(0, 60); }
}
marked.use({ renderer: {
  html: ({ text }) => escapeHtml(text),
  code({ text, lang }) {
    const language = (lang || '').trim().split(/\s+/)[0]?.toLowerCase() || '';
    if (language === 'mermaid') return `<pre><code class="language-mermaid">${escapeHtml(text)}</code></pre>`;
    if (language && hljs.getLanguage(language)) {
      return `<pre><code class="hljs language-${attribute(language)}">${hljs.highlight(text, { language }).value}</code></pre>`;
    }
    return `<pre><code${language ? ` class="language-${attribute(language)}"` : ''}>${escapeHtml(text)}</code></pre>`;
  },
  image: ({ href, text }) => `<a href="#" data-reference="${attribute(href)}" data-resource-image="true"><img data-source="${attribute(href)}" alt="${attribute(text)}"></a>`,
  link({href, tokens}) { return `<a href="${/^https?:/i.test(href) ? attribute(href) : '#'}" data-reference="${attribute(href)}">${this.parser.parseInline(tokens)}</a>`; }
}, extensions: [
  localResourceLinks,
  { name: 'blockMath', level: 'block', start: source => source.indexOf('$$'), tokenizer(source) {
    const match = /^\$\$\s*\n?([\s\S]+?)\n?\$\$(?:\n|$)/.exec(source);
    if (match) return { type: 'blockMath', raw: match[0], text: match[1] };
  }, renderer: token => katex.renderToString(token.text, { displayMode: true, throwOnError: false, trust: false }) },
  { name: 'inlineMath', level: 'inline', start: source => source.indexOf('$'), tokenizer(source) {
    const match = /^\$([^\n$]+?)\$(?!\d)/.exec(source);
    if (match) return { type: 'inlineMath', raw: match[0], text: match[1] };
  }, renderer: token => katex.renderToString(token.text, { displayMode: false, throwOnError: false, trust: false }) },
] });
let diagramQueue: Promise<unknown> = Promise.resolve();

export const RichMarkdown=React.memo(function RichMarkdown({ text, basePath = '' }: { text: string; basePath?: string }) {
  const root = useRef<HTMLDivElement>(null);
  const session = useContext(MediaSession);
  const baseUrl = useContext(MediaBaseUrl);
  const resolvedTheme = useContext(ThemeContext);
  const [preview, setPreview] = useState<{name: string; source: string; text?: string | null; markdown?: boolean; image?:boolean;directory?:any;url?: string; error?: string} | null>(null);
  const previewEpoch = useRef(0);
  const imageCache = useRef(new Map<string, string>());
  const inFlightImages = useRef(new Map<string, Promise<string>>());
  const activeSourcesRef = useRef(new Set<string>());
  const sessionEpoch = useRef(0);
  const approvedExternal = useRef(new Set<string>());
  const mermaidCache = useRef(new Map<string, string>());
  useEffect(() => () => { ++previewEpoch.current; }, []);
  useEffect(() => () => { if (preview?.url?.startsWith('blob:')) URL.revokeObjectURL(preview.url); }, [preview?.url]);
  useEffect(() => () => {
    ++sessionEpoch.current;
    activeSourcesRef.current.clear();
    for (const value of imageCache.current.values()) if (value.startsWith('blob:')) URL.revokeObjectURL(value);
    imageCache.current.clear();
    inFlightImages.current.clear();
  }, [session]);
  async function openFile(source: string, image = false) {
    const epoch = ++previewEpoch.current;
    setPreview({name: resourceName(source), source});
    try {
      if(image || /\.(?:png|jpe?g|gif|webp|bmp|svg|ico|tiff?|avif)(?:[?#]|$)/i.test(source)) {
        const url=await imageSource(source,session,{allowExternal:true});
        if(epoch!==previewEpoch.current){if(url.startsWith('blob:'))URL.revokeObjectURL(url);return;}
        setPreview({name:resourceName(source),source,image:true,url});return;
      }
      const file = await fileSource(source, session);
      if (epoch !== previewEpoch.current) return;
      setPreview({...file, source, ...(file.blob ? {url:URL.createObjectURL(file.blob)} : {})});
    } catch (error) { if (epoch === previewEpoch.current) setPreview({name:'无法打开文件', source, error:(error as Error).message}); }
  }
  const html = useMemo(() => DOMPurify.sanitize(marked.parse(text || '', { async: false, gfm: true, breaks: true }) as string,
    { FORBID_TAGS: ['iframe', 'form', 'input'] }), [text]);
  useEffect(() => {
    const container = root.current;
    if (!container) return;
    const epoch = sessionEpoch.current;
    const activeSources = new Set<string>();
    const loadImg = (img: HTMLImageElement, resolved: string, allowExternal: boolean) => {
      const cached = imageCache.current.get(resolved);
      if (cached) { img.src = cached; return; }
      let pending = inFlightImages.current.get(resolved);
      if (!pending) {
        pending = imageSource(resolved, session, { allowExternal }).then(value => {
          if (sessionEpoch.current !== epoch || !activeSourcesRef.current.has(resolved)) {
            if (value.startsWith('blob:')) URL.revokeObjectURL(value);
            return '';
          }
          imageCache.current.set(resolved, value);
          return value;
        }).finally(() => {
          if (sessionEpoch.current === epoch && inFlightImages.current.get(resolved) === pending) {
            inFlightImages.current.delete(resolved);
          }
        });
        inFlightImages.current.set(resolved, pending);
      }
      void pending.then(value => {
        if (value && sessionEpoch.current === epoch && img.isConnected) img.src = value;
      }).catch(error => {
        if (sessionEpoch.current === epoch && img.isConnected) {
          const label = document.createElement('span');
          label.className = 'media-error';
          label.textContent = `${img.alt || '图片'}：${error.message}`;
          img.replaceWith(label);
        }
      });
    };
    const nodes = [...container.querySelectorAll<HTMLImageElement>('img[data-source]')];
    for (const img of nodes) activeSources.add(relativeReference(img.dataset.source || '', basePath));
    activeSourcesRef.current = activeSources;
    for (const img of nodes) {
      const resolved = relativeReference(img.dataset.source || '', basePath);
      const kind = classifyImageSource(resolved, baseUrl);
      if (kind === 'inline' || kind === 'local' || approvedExternal.current.has(resolved)) {
        loadImg(img, resolved, approvedExternal.current.has(resolved));
        continue;
      }
      const anchor = img.closest('a[data-resource-image="true"]');
      const gate = document.createElement('button');
      gate.type = 'button';
      gate.className = 'external-image-gate' + (kind === 'external-private' ? ' is-private' : '');
      gate.dataset.externalSource = resolved;
      const host = hostLabel(resolved);
      gate.textContent = kind === 'external-private'
        ? `已拦截本机/局域网图片（${host}）· 仍要加载`
        : `外部图片（${host}）· 点击加载`;
      gate.title = resolved;
      gate.addEventListener('click', event => {
        event.preventDefault();
        event.stopPropagation();
        approvedExternal.current.add(resolved);
        gate.disabled = true;
        gate.textContent = '正在读取图片…';
        void imageSource(resolved, session, { allowExternal: true }).then(value => {
          if (sessionEpoch.current !== epoch || !gate.isConnected) {
            if (value.startsWith('blob:')) URL.revokeObjectURL(value);
            return;
          }
          imageCache.current.set(resolved, value);
          const link = document.createElement('a');
          link.href = '#';
          link.dataset.reference = img.dataset.source || resolved;
          link.dataset.resourceImage = 'true';
          const loaded = document.createElement('img');
          loaded.dataset.source = img.dataset.source || resolved;
          loaded.alt = img.alt;
          loaded.src = value;
          link.append(loaded);
          gate.replaceWith(link);
        }).catch(error => {
          if (sessionEpoch.current === epoch && gate.isConnected) {
            const label = document.createElement('span');
            label.className = 'media-error';
            label.textContent = `${img.alt || '图片'}：${error.message}`;
            gate.replaceWith(label);
          }
        });
      });
      if (anchor) anchor.replaceWith(gate);
      else img.replaceWith(gate);
    }
    for (const [key, url] of [...imageCache.current.entries()]) {
      if (!activeSources.has(key)) {
        if (url.startsWith('blob:')) URL.revokeObjectURL(url);
        imageCache.current.delete(key);
      }
    }
  }, [html, session, baseUrl, basePath]);
  useEffect(() => {
    let disposed = false;
    const container = root.current;
    if (!container) return;
    for (const previewNode of container.querySelectorAll('.mermaid-preview')) previewNode.remove();
    for (const details of container.querySelectorAll('.diagram-source')) {
      const pre = details.querySelector('pre'); if (pre) details.replaceWith(pre);
    }
    const blocks = [...container.querySelectorAll<HTMLElement>('pre code.language-mermaid')];
    if (!blocks.length) return;
    const mountDiagram = (block: HTMLElement, svg: string) => {
      const pre = block.parentElement;
      if (!pre || !pre.isConnected) return;
      const previewNode = document.createElement('div'); previewNode.className = 'mermaid-preview';
      previewNode.innerHTML = svg;
      const details = document.createElement('details'); details.className = 'diagram-source';
      const summary = document.createElement('summary'); summary.textContent = 'Mermaid';
      pre.before(previewNode, details); details.append(summary, pre);
    };
    const pendingBlocks: HTMLElement[] = [];
    for (const block of blocks) {
      const source = block.textContent || '';
      const cached = mermaidCache.current.get(resolvedTheme + '\0' + source);
      if (cached) mountDiagram(block, cached);
      else pendingBlocks.push(block);
    }
    if (!pendingBlocks.length) return;
    const timer = setTimeout(() => {
      for (const block of pendingBlocks) {
        const source = block.textContent || '';
        const cacheKey = resolvedTheme + '\0' + source;
        diagramQueue = diagramQueue.catch(() => {}).then(async () => {
          if (disposed || !block.isConnected) return;
          const mermaid = (await import('mermaid')).default;
          mermaid.initialize({ startOnLoad: false, securityLevel: 'strict', theme: resolvedTheme === 'dark' ? 'dark' : 'default', flowchart: { htmlLabels: false } });
          try {
            const result = await mermaid.render('diagram' + crypto.randomUUID().replaceAll('-', ''), source);
            if (disposed || !block.isConnected) return;
            const clean = DOMPurify.sanitize(result.svg, { USE_PROFILES: { svg: true, svgFilters: true } });
            if (mermaidCache.current.size > 32) mermaidCache.current.delete(mermaidCache.current.keys().next().value!);
            mermaidCache.current.set(cacheKey, clean);
            mountDiagram(block, clean);
          } catch { /* Preserve the complete source when a diagram is incomplete or invalid. */ }
        });
      }
    }, 200);
    return () => { disposed = true; clearTimeout(timer); };
  }, [html, resolvedTheme]);
  return <><div ref={root} className="markdown" dangerouslySetInnerHTML={{ __html: html }} onClick={event => {
    const anchor = (event.target as Element).closest('a');
    if (!anchor) return;
    event.preventDefault();
    const source = anchor.dataset.reference || anchor.getAttribute('href') || '';
    if (source.startsWith('#')) { if (source.length > 1) document.getElementById(source.slice(1))?.scrollIntoView(); return; }
    const image=anchor.dataset.resourceImage==='true';
    if (!image && /^https?:\/\//i.test(source) && !isLocalApiReference(source, baseUrl)) { void chrome.tabs.create({url:source}); return; }
    if (/^(?:javascript|blob):/i.test(source) || /^data:/i.test(source) && !(image && /^data:image\/(?:png|jpeg|gif|webp);base64,/i.test(source))) return;
    void openFile(relativeReference(source, basePath),image);
  }} />{preview && <Dialog label={preview.directory ? '文件夹预览' : preview.image ? '图片预览' : '文件预览'} onClose={() => {++previewEpoch.current; setPreview(null);}}><div className="file-preview"><header><h2>{preview.name}</h2><button className="dialog-close-btn" aria-label="关闭" title="关闭" onClick={() => {++previewEpoch.current; setPreview(null);}}><Icon name="close" size={16} /></button></header>
    {preview.error ? <p className="file-preview-error" role="alert">{preview.error}</p> : preview.directory ? <><p className="directory-path">{preview.directory.path}</p><div className="directory-list">{preview.directory.parent && <button onClick={()=>void openFile(preview.directory.parent)}><Icon name="folder" size={15}/><span>上一级</span><Icon name="chevron" size={13}/></button>}{preview.directory.entries.map((entry:any)=><button key={entry.name} onClick={()=>void openFile(preview.directory.path.replace(/[\\/]+$/,'')+'/'+entry.name)}><Icon name={entry.type==='directory' ? 'folder' : 'attach'} size={15}/><span>{entry.name}</span><Icon name="chevron" size={13}/></button>)}{!preview.directory.entries.length && <p className="secondary">文件夹为空</p>}</div>{preview.directory.truncated && <p className="secondary">仅显示前 200 项。</p>}</> : preview.url ? <>{preview.image ? <img className="file-preview-image" src={preview.url} alt={preview.name}/> : preview.text !== null && preview.text !== undefined ? preview.markdown ? <RichMarkdown text={preview.text} basePath={preview.source} /> : <pre>{preview.text}</pre> : <p>此文件可下载后查看。</p>}<a href={preview.url} download={preview.name}>下载文件</a></> : <p className="secondary">正在读取文件…</p>}
  </div></Dialog>}</>;
});
