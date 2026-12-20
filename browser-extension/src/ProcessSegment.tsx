import React, { useContext, useEffect, useMemo, useRef, useState } from 'react';
import { Dialog } from './Dialog';
import { HumanCard } from './HumanInteractions';
import { Icon, toolLabel } from './Icon';
import { RichMarkdown as Markdown } from './Markdown';
import { ProcessElapsed } from './ProcessElapsed';
import { ThinkingBlock } from './ThinkingBlock';
import { ToolBlock } from './ToolBlock';
import { humanKey } from './human.mjs';
import { AttachmentImage, MediaSession, imageDetails } from './media';
import { LanguageContext } from './preferences';
import { summarizeProcessSegment } from './process-summary.mjs';

function formatBytes(bytes: unknown) {
  const value = Number(bytes || 0);
  if (!Number.isFinite(value) || value <= 0) return '';
  if (value < 1024) return `${value} B`;
  if (value < 1048576) return `${Math.round(value / 102.4) / 10} KB`;
  if (value < 1073741824) return `${Math.round(value / 104857.6) / 10} MB`;
  return `${Math.round(value / 107374182.4) / 10} GB`;
}

function formatImageType(type: unknown) {
  const subtype = String(type || '').split('/').pop() || '';
  return subtype ? subtype.toUpperCase().replace('JPEG', 'JPG') : '';
}

const GalleryThumb = React.memo(function GalleryThumb({ identity, meta, english }: {
  identity: string;
  meta?: Record<string, any>;
  english: boolean;
}) {
  const session = useContext(MediaSession);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const [visible, setVisible] = useState(typeof IntersectionObserver === 'undefined');
  const [image, setImage] = useState<{ url?: string; size?: number; type?: string; error?: string }>({});
  const [open, setOpen] = useState(false);

  useEffect(() => {
    if (visible) return;
    const node = triggerRef.current;
    if (!node || typeof IntersectionObserver === 'undefined') {
      setVisible(true);
      return;
    }
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) {
        setVisible(true);
        observer.disconnect();
      }
    }, { rootMargin: '120px' });
    observer.observe(node);
    return () => observer.disconnect();
  }, [visible]);

  useEffect(() => {
    if (!visible) return;
    let disposed = false;
    let objectUrl = '';
    setImage({});
    setOpen(false);
    void imageDetails('attachment:' + identity, session).then(value => {
      objectUrl = value.url;
      if (disposed) {
        if (objectUrl.startsWith('blob:')) URL.revokeObjectURL(objectUrl);
      } else {
        setImage(value);
      }
    }).catch(reason => {
      if (!disposed) setImage({ error: (reason as Error).message });
    });
    return () => {
      disposed = true;
      if (objectUrl.startsWith('blob:')) URL.revokeObjectURL(objectUrl);
    };
  }, [identity, session, visible]);

  const name = String(meta?.name || (english ? 'Image' : '图片'));
  const details = [formatBytes(meta?.bytes || image.size), formatImageType(meta?.mediaType || image.type)].filter(Boolean).join(' · ');

  if (image.error) {
    return <span className="process-gallery-error" title={`${name}: ${image.error}`} data-no-i18n>{name}</span>;
  }

  return <>
    <button
      ref={triggerRef}
      type="button"
      className="process-gallery-thumb"
      aria-label={(english ? 'Preview ' : '放大查看 ') + name}
      title={details ? `${name} (${details})` : name}
      disabled={!image.url}
      onClick={() => setOpen(true)}
    >
      {image.url
        ? <img className="process-gallery-img" src={image.url} alt={name} />
        : <span className="process-gallery-placeholder" aria-hidden="true" />}
    </button>
    {open && image.url && (
      <Dialog label="图片预览" onClose={() => setOpen(false)}>
        <div className="file-preview">
          <header>
            <h2>{name}</h2>
            <button type="button" onClick={() => setOpen(false)}>关闭</button>
          </header>
          <img className="file-preview-image" src={image.url} alt={name} />
          {details && <p className="secondary" data-no-i18n>{details}</p>}
        </div>
      </Dialog>
    )}
  </>;
});

function ProcessImageGallery({ images, label, english, showDetailsToggle, onShowDetails }: {
  images: { id: string; meta?: Record<string, any> }[];
  label: string;
  english: boolean;
  showDetailsToggle: boolean;
  onShowDetails: () => void;
}) {
  const [open, setOpen] = useState(true);
  return <div className="process-gallery">
    <div className="process-gallery-bar">
      <button type="button" className="process-gallery-toggle" aria-expanded={open} onClick={() => setOpen(value => !value)}>
        <Icon name="image" size={14} />
        <span className="process-summary-text" data-no-i18n>{label}</span>
        <span className={open ? 'process-gallery-chevron open' : 'process-gallery-chevron'}><Icon name="down" size={12} /></span>
      </button>
      {showDetailsToggle && (
        <button type="button" className="process-gallery-details" onClick={onShowDetails}>详情</button>
      )}
    </div>
    {open && (
      <div className="process-gallery-strip" role="list">
        {images.map(item => <GalleryThumb key={item.id} identity={item.id} meta={item.meta} english={english} />)}
      </div>
    )}
  </div>;
}

export type ProcessSegmentGroup = {
  kind: 'process';
  key: string;
  blocks: any[];
  humansByBlock: Map<string, any[]>;
  segmentHumans: any[];
  humans: any[];
};

export const ProcessSegment = React.memo(function ProcessSegment({
  group,
  globalExpanded,
  expandEpoch,
  onHumanUpdate,
  onHumanRefresh,
}: {
  group: ProcessSegmentGroup;
  globalExpanded: boolean;
  expandEpoch: number;
  onHumanUpdate: (record: any) => void;
  onHumanRefresh: () => void;
}) {
  const language = useContext(LanguageContext);
  const english = language === 'en';
  const [localExpanded, setLocalExpanded] = useState(globalExpanded);

  useEffect(() => {
    setLocalExpanded(globalExpanded);
  }, [globalExpanded, expandEpoch]);

  const summary = useMemo(() => {
    const anchoredBlockIds = new Set(group.humansByBlock.keys());
    return summarizeProcessSegment(group.blocks, { english, anchoredBlockIds });
  }, [group.blocks, group.humansByBlock, english]);

  const renderCard = (record: any) => (
    <HumanCard
      key={humanKey(record) + ':' + (record.request_version || 1)}
      record={record}
      onUpdate={onHumanUpdate}
      onRefresh={onHumanRefresh}
    />
  );

  if (localExpanded) {
    return <div className="process process-segment">
      {!globalExpanded && (summary.hasSummaryRow || summary.hasImages) && (
        <button type="button" className="process-summary-row is-open" aria-expanded={true} onClick={() => setLocalExpanded(false)}>
          <Icon name={summary.hasSummaryRow ? summary.icon : 'image'} size={14} />
          <span className="process-summary-text" data-no-i18n>{summary.actionText || summary.imageText}</span>
          {summary.statusNote && <span className="process-summary-note" data-no-i18n>{summary.statusNote}</span>}
          <span className="process-summary-chevron open"><Icon name="chevron" size={12} /></span>
        </button>
      )}
      <div className="process-contents">
        {group.blocks.map((block: any) => {
          const anchored = group.humansByBlock.get(block.id);
          return <React.Fragment key={block.id}>
            {block.kind === 'status'
              ? <div className="status-line">{block.content}</div>
              : block.kind === 'reason'
              ? <ThinkingBlock block={block} />
              : block.kind === 'tool'
              ? <ToolBlock block={block} />
              : <details className={`process-block ${block.kind}`} open={block.kind === 'error'}>
                  <summary>
                    <span className="chevron entry-chevron"><Icon name="chevron" size={12} /></span>
                    <span className="process-title">{toolLabel(block.title)}</span>
                    <span className="entry-meta secondary"><span>{block.status}</span><ProcessElapsed block={block} /></span>
                  </summary>
                  {block.format === 'json' ? <pre>{block.content}</pre> : <Markdown text={block.content} />}
                  {block.images?.map((identity: string) => <AttachmentImage key={identity} identity={identity} />)}
                </details>}
            {!!anchored?.length && <div className="process-block-humans">{anchored.map(renderCard)}</div>}
          </React.Fragment>;
        })}
        {!!group.segmentHumans.length && <div className="process-block-humans">{group.segmentHumans.map(renderCard)}</div>}
      </div>
    </div>;
  }

  return <div className="process process-segment is-collapsed">
    {summary.hasSummaryRow && (
      <button type="button" className="process-summary-row" aria-expanded={false} onClick={() => setLocalExpanded(true)}>
        <Icon name={summary.icon} size={14} />
        <span className="process-summary-text" data-no-i18n>{summary.actionText}</span>
        {summary.statusNote && <span className="process-summary-note" data-no-i18n>{summary.statusNote}</span>}
        <span className="process-summary-chevron"><Icon name="chevron" size={12} /></span>
      </button>
    )}
    {summary.hasImages && (
      <ProcessImageGallery
        images={summary.images}
        label={summary.imageText}
        english={english}
        showDetailsToggle={!summary.hasSummaryRow}
        onShowDetails={() => setLocalExpanded(true)}
      />
    )}
    {!!group.humans.length && (
      <div className="process-segment-humans">{group.humans.map(renderCard)}</div>
    )}
  </div>;
});
