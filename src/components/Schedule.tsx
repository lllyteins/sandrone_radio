import { useCallback, useEffect, useRef, useState } from 'react';
import type { ProgrammeDataset, ProgrammeEvent, TimelineSnapshot } from '../types/radio';
import { formatDurationMs, getEventTemporalStatus } from '../engine/timeline';

interface ScheduleProps {
  dataset: ProgrammeDataset;
  snapshot: TimelineSnapshot;
  onJumpToEvent: (event: ProgrammeEvent) => void;
  onClose?: () => void;
  showHeaderClose?: boolean;
}

const KIND_LABELS: Record<ProgrammeEvent['kind'], string> = {
  S: '报时',
  M: '音乐位',
  L: '串词',
  P: '特别栏目',
  B: '台标',
};

export function Schedule({
  dataset,
  snapshot,
  onJumpToEvent,
  onClose,
  showHeaderClose = false,
}: ScheduleProps) {
  const listRef = useRef<HTMLDivElement | null>(null);
  const itemRefs = useRef<Map<string, HTMLElement>>(new Map());
  const programmaticScrollRef = useRef(false);

  const [autoFollow, setAutoFollow] = useState(true);
  const [expandedPastIds, setExpandedPastIds] = useState<Record<string, boolean>>({});

  // Reset expansion state when switching dataset mode
  useEffect(() => {
    setExpandedPastIds({});
    setAutoFollow(true);
  }, [dataset.mode]);

  const scrollToCurrent = useCallback((smooth: boolean) => {
    const container = listRef.current;
    const currentId = snapshot.currentEvent?.id;
    if (!container || !currentId) return;
    const node = itemRefs.current.get(currentId);
    if (!node) return;

    const targetTop = Math.max(0, node.offsetTop - container.clientHeight * 0.28);
    programmaticScrollRef.current = true;
    container.scrollTo({
      top: targetTop,
      behavior: smooth ? 'smooth' : 'auto',
    });
    window.setTimeout(() => {
      programmaticScrollRef.current = false;
    }, smooth ? 360 : 60);
  }, [snapshot.currentEvent?.id]);

  // Auto-follow current event near upper 1/3 when autoFollow is active
  useEffect(() => {
    if (!autoFollow || !snapshot.currentEvent) return;
    scrollToCurrent(true);
  }, [autoFollow, snapshot.currentEvent?.id, scrollToCurrent]);

  // Pause auto-follow when user selects text inside the schedule list
  useEffect(() => {
    const handleSelectionChange = () => {
      const sel = window.getSelection();
      if (!sel || sel.isCollapsed) return;
      const container = listRef.current;
      if (container && sel.anchorNode && container.contains(sel.anchorNode)) {
        setAutoFollow(false);
      }
    };
    document.addEventListener('selectionchange', handleSelectionChange);
    return () => document.removeEventListener('selectionchange', handleSelectionChange);
  }, []);

  const handleManualScroll = () => {
    if (programmaticScrollRef.current) return;
    setAutoFollow(false);
  };

  const handleLocateCurrent = () => {
    setAutoFollow(true);
    scrollToCurrent(true);
  };

  const toggleExpandPast = (id: string) => {
    setExpandedPastIds((prev) => ({ ...prev, [id]: !prev[id] }));
  };

  return (
    <section className="panel-card panel-card--schedule" aria-label="正在预演节目流">
      <div className="panel-head">
        <div className="panel-head__left">
          <h2 className="panel-title">正在预演</h2>
          <span className="panel-meta">
            {dataset.events.length} 项 · {dataset.badge}
          </span>
        </div>
        <div className="panel-head__right">
          {!autoFollow && (
            <button
              type="button"
              className="locate-btn"
              onClick={handleLocateCurrent}
              title="仅滚动列表到当前项，不改变播放时间"
            >
              定位当前
            </button>
          )}
          {showHeaderClose && onClose && (
            <button
              type="button"
              className="panel-close-btn"
              onClick={onClose}
              aria-label="收起右侧节目单"
              title="收起节目单 (Q)"
            >
              收起
            </button>
          )}
        </div>
      </div>

      {!autoFollow && (
        <div className="schedule-follow-bar" aria-live="polite">
          已暂停自动跟随 · 可自由翻阅历史，点击「定位当前」回到此刻
        </div>
      )}

      <div
        ref={listRef}
        className="schedule-list"
        onScroll={handleManualScroll}
        onWheel={() => setAutoFollow(false)}
        onTouchMove={() => setAutoFollow(false)}
      >
        <ol className="timeline-track">
          {dataset.events.map((ev, index) => {
            const status = getEventTemporalStatus(ev, snapshot.timeMs, dataset.durationMs);
            const isCurrent = status === 'current';
            const isPast = status === 'past';
            const isFuture = status === 'future';
            const isExpanded = Boolean(expandedPastIds[ev.id]);
            const nextEv = index + 1 < dataset.events.length ? dataset.events[index + 1] : null;
            const durationText = formatDurationMs(ev.endMs - ev.startMs);

            return (
              <li
                key={ev.id}
                ref={(el) => {
                  if (el) itemRefs.current.set(ev.id, el);
                  else itemRefs.current.delete(ev.id);
                }}
                className={`timeline-item timeline-item--${status} timeline-item--kind-${ev.kind}`}
              >
                <div className="timeline-rail" aria-hidden="true">
                  <span className="timeline-dot" />
                  <span className="timeline-line" />
                </div>

                <article className="event-card">
                  <div className="event-card__top">
                    <span className="event-card__time">{ev.stationTime}</span>
                    <span className={`event-card__kind event-card__kind--${ev.kind}`}>
                      {ev.code} · {KIND_LABELS[ev.kind]}
                    </span>
                    <span className="event-card__dur">{durationText}</span>
                  </div>

                  <h3 className="event-card__title">{ev.title}</h3>

                  {/* Music card: ONLY author/credit, track name, progress, and next item */}
                  {ev.kind === 'M' && (
                    <div className="event-card__music">
                      <div className="event-card__credit">
                        {ev.credit ?? '本台原创工作名'}
                        {ev.slotMs ? ` · 预留 ${formatDurationMs(ev.slotMs)}` : ''}
                        {ev.referenceDurationMs
                          ? `（参考录音 ${formatDurationMs(ev.referenceDurationMs)}）`
                          : ''}
                      </div>
                      {isCurrent && (
                        <div className="event-card__progress-bar" aria-label="当前曲目进度">
                          <span
                            className="event-card__progress-fill"
                            style={{ width: `${(snapshot.currentEventProgress * 100).toFixed(1)}%` }}
                          />
                        </div>
                      )}
                      {nextEv && (
                        <div className="event-card__next">
                          下一项：{nextEv.code} {nextEv.title}
                        </div>
                      )}
                    </div>
                  )}

                  {/* Spoken / Special / Stinger card: strict anti-spoiler rules */}
                  {ev.kind !== 'M' && (
                    <div className="event-card__body">
                      {isFuture && (
                        <p className="event-card__teaser">
                          {ev.teaser
                            ? `预告：${ev.teaser}`
                            : ev.spokenLines && ev.spokenLines.length > 0
                              ? `首句预告：${ev.spokenLines[0]}`
                              : ev.arrangementNote ?? '即将进入'}
                        </p>
                      )}

                      {isCurrent && (
                        <p className="event-card__teaser">
                          {ev.teaser ?? ev.arrangementNote ?? '此刻正在预演'}
                        </p>
                      )}

                      {isPast && (
                        <>
                          {ev.teaser && <p className="event-card__teaser">{ev.teaser}</p>}
                          {ev.spokenLines && ev.spokenLines.length > 0 && (
                            <div className="event-card__past-wrap">
                              <button
                                type="button"
                                className="event-card__text-btn"
                                onClick={() => toggleExpandPast(ev.id)}
                                aria-expanded={isExpanded}
                              >
                                {isExpanded ? '收起已过台词' : `展开已过台词（${ev.spokenLines.length} 句）`}
                              </button>
                              {isExpanded && (
                                <ul className="event-card__lines">
                                  {ev.spokenLines.map((line, i) => (
                                    <li key={i}>{line}</li>
                                  ))}
                                </ul>
                              )}
                            </div>
                          )}
                        </>
                      )}
                    </div>
                  )}

                  <div className="event-card__actions">
                    <button
                      type="button"
                      className="event-card__jump-btn"
                      onClick={() => onJumpToEvent(ev)}
                    >
                      从这里预演
                    </button>
                    {isCurrent && <span className="event-card__now-tag">此刻</span>}
                  </div>
                </article>
              </li>
            );
          })}
        </ol>
      </div>
    </section>
  );
}
