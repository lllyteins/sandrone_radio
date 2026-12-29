import { useCallback, useEffect, useRef, useState } from 'react';
import type { ProgrammeDataset, ProgrammeEvent, TimelineSnapshot } from '../types/radio';
import { formatDurationMs, getEventTemporalStatus } from '../engine/timeline';

interface ScheduleProps {
  dataset: ProgrammeDataset;
  snapshot: TimelineSnapshot;
  onJumpToEvent: (event: ProgrammeEvent) => void;
  onClose?: () => void;
  showHeaderClose?: boolean;
  /** When true (official live radio), hides internal codes/debug durations and uses live copy */
  isLiveRadio?: boolean;
  /** Optional button to jump back to live station clock when listening in replay */
  onReturnToLive?: () => void;
  isBehindLive?: boolean;
  /** Whether the schedule container is currently visible (used to re-locate on drawer reopen) */
  isVisible?: boolean;
}

const KIND_LABELS: Record<ProgrammeEvent['kind'], string> = {
  S: '报时',
  M: '音乐',
  L: '口播',
  P: '特别栏目',
  B: '台标',
};

/**
 * Strictly public preview text for future/current non-music cards.
 * NEVER reads director notes (`arrangementNote` / `directorNote`) or future full scripts.
 */
export function getPublicEventTeaser(ev: ProgrammeEvent): string {
  if (ev.teaser && ev.teaser.trim().length > 0) {
    return ev.teaser.trim();
  }
  if (ev.kind === 'B') {
    return '台标 · 即将播出';
  }
  return '即将播出';
}

export function Schedule({
  dataset,
  snapshot,
  onJumpToEvent,
  onClose,
  showHeaderClose = false,
  isLiveRadio = false,
  onReturnToLive,
  isBehindLive = false,
  isVisible = true,
}: ScheduleProps) {
  const listRef = useRef<HTMLDivElement | null>(null);
  const itemRefs = useRef<Map<string, HTMLElement>>(new Map());
  const isProgrammaticScrollRef = useRef(false);
  const scrollAnimFrameRef = useRef<number | null>(null);
  const wasVisibleRef = useRef(isVisible);

  const [autoFollow, setAutoFollow] = useState(true);
  const [expandedPastIds, setExpandedPastIds] = useState<Record<string, boolean>>({});
  const [expandedDetailIds, setExpandedDetailIds] = useState<Record<string, boolean>>({});

  useEffect(() => {
    setExpandedPastIds({});
    setExpandedDetailIds({});
    setAutoFollow(true);
  }, [dataset.mode]);

  const cancelProgrammaticScroll = useCallback(() => {
    isProgrammaticScrollRef.current = false;
    if (scrollAnimFrameRef.current !== null) {
      cancelAnimationFrame(scrollAnimFrameRef.current);
      scrollAnimFrameRef.current = null;
    }
  }, []);

  /**
   * Scroll list so the current event sits cleanly at ~28% from the top of the scroll container,
   * using getBoundingClientRect() relative to listRef (NOT offsetParent!) and clamping cleanly.
   */
  const scrollToCurrent = useCallback(
    (smooth: boolean) => {
      const container = listRef.current;
      const currentId = snapshot.currentEvent?.id;
      if (!container || !currentId || container.clientHeight === 0) return;
      const node = itemRefs.current.get(currentId);
      if (!node) return;

      const listRect = container.getBoundingClientRect();
      const itemRect = node.getBoundingClientRect();
      const maxScroll = Math.max(0, container.scrollHeight - container.clientHeight);
      const rawTarget =
        container.scrollTop + (itemRect.top - listRect.top) - container.clientHeight * 0.28;
      const targetTop = Math.max(0, Math.min(maxScroll, rawTarget));

      isProgrammaticScrollRef.current = true;
      if (typeof container.scrollTo === 'function') {
        container.scrollTo({
          top: targetTop,
          behavior: smooth ? 'smooth' : 'auto',
        });
      } else {
        container.scrollTop = targetTop;
      }

      if (scrollAnimFrameRef.current !== null) {
        cancelAnimationFrame(scrollAnimFrameRef.current);
      }
      scrollAnimFrameRef.current = requestAnimationFrame(() => {
        scrollAnimFrameRef.current = requestAnimationFrame(() => {
          isProgrammaticScrollRef.current = false;
          scrollAnimFrameRef.current = null;
        });
      });
    },
    [snapshot.currentEvent?.id]
  );

  // Auto-follow current event when visible and enabled
  useEffect(() => {
    if (!isVisible || !autoFollow || !snapshot.currentEvent) return;
    scrollToCurrent(true);
  }, [isVisible, autoFollow, snapshot.currentEvent?.id, scrollToCurrent]);

  // Re-locate once layout settles when drawer/tab transitions from hidden -> visible (autoFollow ON only)
  useEffect(() => {
    const becameVisible = isVisible && !wasVisibleRef.current;
    wasVisibleRef.current = isVisible;
    if (becameVisible && autoFollow && snapshot.currentEvent) {
      requestAnimationFrame(() => {
        requestAnimationFrame(() => {
          scrollToCurrent(false);
        });
      });
    }
  }, [isVisible, autoFollow, snapshot.currentEvent, scrollToCurrent]);

  // Pause auto-follow when user selects text inside the schedule list
  useEffect(() => {
    const handleSelectionChange = () => {
      const sel = window.getSelection();
      if (!sel || sel.isCollapsed) return;
      const container = listRef.current;
      if (container && sel.anchorNode && container.contains(sel.anchorNode)) {
        cancelProgrammaticScroll();
        setAutoFollow(false);
      }
    };
    document.addEventListener('selectionchange', handleSelectionChange);
    return () => document.removeEventListener('selectionchange', handleSelectionChange);
  }, [cancelProgrammaticScroll]);

  useEffect(() => cancelProgrammaticScroll, [cancelProgrammaticScroll]);

  const handleUserIntentPauseFollow = useCallback(() => {
    cancelProgrammaticScroll();
    setAutoFollow(false);
  }, [cancelProgrammaticScroll]);

  const handleScroll = useCallback(() => {
    if (isProgrammaticScrollRef.current) return;
    setAutoFollow(false);
  }, []);

  /**
   * "回到当前条目" / "定位当前" ONLY scrolls the list; NEVER alters playback clock.
   * Re-runs once after follow bar collapses so layout height is settled.
   */
  const handleLocateCurrent = useCallback(() => {
    setAutoFollow(true);
    scrollToCurrent(false);
    requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        scrollToCurrent(false);
      });
    });
  }, [scrollToCurrent]);

  const toggleExpandPast = (id: string) => {
    setExpandedPastIds((prev) => ({ ...prev, [id]: !prev[id] }));
  };

  const toggleDetail = (id: string) => {
    setExpandedDetailIds((prev) => ({ ...prev, [id]: !prev[id] }));
  };

  return (
    <section className="panel-card panel-card--schedule" aria-label={isLiveRadio ? '节目单' : '正在预演节目流'}>
      <div className="panel-head">
        <div className="panel-head__left">
          <h2 className="panel-title">{isLiveRadio ? '节目单' : '正在预演'}</h2>
          <span className="panel-meta">
            {isLiveRadio ? `${dataset.events.length} 项` : `${dataset.events.length} 项 · ${dataset.badge}`}
          </span>
        </div>
        <div className="panel-head__right">
          {!autoFollow && (
            <button
              type="button"
              className="locate-btn"
              onClick={handleLocateCurrent}
              title="仅滚动列表到当前条目，不改变播放时间"
            >
              {isLiveRadio ? '回到当前条目' : '定位当前'}
            </button>
          )}
          {isLiveRadio && isBehindLive && onReturnToLive && (
            <button
              type="button"
              className="locate-btn locate-btn--live"
              onClick={onReturnToLive}
              title="追上电台当前播出时刻"
            >
              回到正在播出
            </button>
          )}
          {showHeaderClose && onClose && (
            <button
              type="button"
              className="panel-close-btn"
              onClick={onClose}
              aria-label="收起节目单"
              title="收起节目单 (Q)"
            >
              收起
            </button>
          )}
        </div>
      </div>

      {!autoFollow && (
        <div className="schedule-follow-bar" aria-live="polite">
          <span className="schedule-follow-bar__dot" aria-hidden="true" />
          <span className="schedule-follow-bar__text">
            {snapshot.currentEvent
              ? `正在播出：${snapshot.currentEvent.title}`
              : '已暂停自动跟随'}
          </span>
        </div>
      )}

      <div
        ref={listRef}
        className="schedule-list"
        onScroll={handleScroll}
        onWheel={handleUserIntentPauseFollow}
        onTouchStart={handleUserIntentPauseFollow}
        onPointerDown={handleUserIntentPauseFollow}
      >
        <ol className="timeline-track">
          {dataset.events.map((ev, index) => {
            const status = getEventTemporalStatus(ev, snapshot.timeMs, dataset.durationMs);
            const isCurrent = status === 'current';
            const isPast = status === 'past';
            const isFuture = status === 'future';
            const isExpanded = Boolean(expandedPastIds[ev.id]);
            const isDetailOpen = Boolean(expandedDetailIds[ev.id]);
            const nextEv = index + 1 < dataset.events.length ? dataset.events[index + 1] : null;
            const durationText = formatDurationMs(ev.endMs - ev.startMs);
            const publicTeaser = getPublicEventTeaser(ev);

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
                      {isLiveRadio ? KIND_LABELS[ev.kind] : `${ev.code} · ${KIND_LABELS[ev.kind]}`}
                    </span>
                    <span className="event-card__dur">{durationText}</span>
                  </div>

                  <h3 className="event-card__title">
                    <button
                      type="button"
                      className="event-card__title-btn"
                      onClick={() => toggleDetail(ev.id)}
                      aria-expanded={isDetailOpen}
                    >
                      {ev.title}
                    </button>
                  </h3>

                  {/* Music card: ONLY author/credit, track name, progress, and next item */}
                  {ev.kind === 'M' && (
                    <div className="event-card__music">
                      <div className="event-card__credit">
                        {ev.credit ?? (isLiveRadio ? '第七频段器乐' : '本台原创工作名')}
                        {!isLiveRadio && ev.slotMs ? ` · 预留 ${formatDurationMs(ev.slotMs)}` : ''}
                        {!isLiveRadio && ev.referenceDurationMs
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
                          下一项：{isLiveRadio ? nextEv.title : `${nextEv.code} ${nextEv.title}`}
                        </div>
                      )}
                    </div>
                  )}

                  {/* Spoken / Special / Stinger card: STRICT anti-spoiler (public teaser ONLY) */}
                  {ev.kind !== 'M' && (
                    <div className="event-card__body">
                      {isFuture && (
                        <p className="event-card__teaser">
                          {ev.teaser ? `预告：${publicTeaser}` : publicTeaser}
                        </p>
                      )}

                      {isCurrent && (
                        <p className="event-card__teaser">{publicTeaser}</p>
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

                  {isDetailOpen && isPast && ev.kind === 'M' && (
                    <p className="event-card__teaser">
                      已播曲目 · {ev.stationTime} 开始，时长 {durationText}
                    </p>
                  )}

                  <div className="event-card__actions">
                    {(!isLiveRadio || isPast || isCurrent) && (
                      <button
                        type="button"
                        className="event-card__jump-btn"
                        onClick={() => onJumpToEvent(ev)}
                      >
                        {isLiveRadio ? '从此回听' : '从这里预演'}
                      </button>
                    )}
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
