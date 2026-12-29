import { useMemo, useState } from 'react';
import { HOUR_20261229_DATASET } from '../data/hourProgramme';
import {
  EDITORIAL_ALTERNATE_SCRIPTS,
  FUTURE_DAILY_SCHEDULE_PLAN,
} from '../data/editorialNotes';
import {
  filterLibraryTracks,
  LIBRARY_CATEGORY_LABELS,
  LIBRARY_TRACKS,
} from '../data/libraryTracks';
import type { LibraryCategory, ProgrammeDataset, ProgrammeEvent, ProgrammeMode } from '../types/radio';
import { formatDurationMs } from '../engine/timeline';

interface ProgrammeIndexProps {
  currentMode: ProgrammeMode;
  onJumpToHourEvent: (event: ProgrammeEvent) => void;
  onClose?: () => void;
  showHeaderClose?: boolean;
  /** Optional live dataset when rendered inside live radio mode */
  liveDataset?: ProgrammeDataset | null;
  isLiveRadio?: boolean;
}

type IndexTab = 'specials' | 'library' | 'editorial';

const CATEGORY_TABS: { key: LibraryCategory | 'ALL'; label: string }[] = [
  { key: 'ALL', label: '全部 32' },
  { key: 'P', label: '轻古典' },
  { key: 'N', label: '新古典' },
  { key: 'J', label: '轻爵士' },
  { key: 'A', label: '动画原声' },
  { key: 'G', label: '提瓦特' },
];

export function ProgrammeIndex({
  currentMode,
  onJumpToHourEvent,
  onClose,
  showHeaderClose = false,
  liveDataset = null,
  isLiveRadio = false,
}: ProgrammeIndexProps) {
  const [activeTab, setActiveTab] = useState<IndexTab>('specials');
  const [showFullTonight, setShowFullTonight] = useState(false);
  const [libCategory, setLibCategory] = useState<LibraryCategory | 'ALL'>('ALL');
  const [libQuery, setLibQuery] = useState('');

  const sourceDataset = isLiveRadio && liveDataset ? liveDataset : HOUR_20261229_DATASET;

  const specialEvents = useMemo(
    () => sourceDataset.events.filter((e) => e.isSpecial),
    [sourceDataset]
  );

  const filteredTracks = useMemo(
    () => filterLibraryTracks(LIBRARY_TRACKS, libCategory, libQuery),
    [libCategory, libQuery]
  );

  return (
    <section className="panel-card panel-card--index" aria-label="特别节目与候选曲库">
      <div className="panel-head">
        <div className="panel-head__left">
          <h2 className="panel-title">{isLiveRadio ? '特别节目 / 曲库' : '特别节目 · 编排示例'}</h2>
        </div>
        <div className="panel-head__right">
          <div className="index-tabs" role="tablist" aria-label="节目编排与曲库切换">
            <button
              type="button"
              role="tab"
              className={`index-tab ${activeTab === 'specials' ? 'is-active' : ''}`}
              aria-selected={activeTab === 'specials'}
              onClick={() => setActiveTab('specials')}
            >
              栏目
            </button>
            <button
              type="button"
              role="tab"
              className={`index-tab ${activeTab === 'library' ? 'is-active' : ''}`}
              aria-selected={activeTab === 'library'}
              onClick={() => setActiveTab('library')}
            >
              曲库 32
            </button>
            {!isLiveRadio && (
              <button
                type="button"
                role="tab"
                className={`index-tab ${activeTab === 'editorial' ? 'is-active' : ''}`}
                aria-selected={activeTab === 'editorial'}
                onClick={() => setActiveTab('editorial')}
              >
                手记
              </button>
            )}
          </div>
          {showHeaderClose && onClose && (
            <button
              type="button"
              className="panel-close-btn"
              onClick={onClose}
              aria-label="收起特别节目与曲库"
            >
              收起
            </button>
          )}
        </div>
      </div>

      <div className="index-body">
        {activeTab === 'specials' && (
          <div className="index-section">
            <p className="index-caption">
              {isLiveRadio
                ? `${sourceDataset.title} · ${sourceDataset.subtitle}`
                : '2026-12-29 年末特辑《那颗星先别摘》 · 静态编排示例（非实时播出）'}
            </p>

            <div className="special-cards">
              {specialEvents.map((ev) => (
                <article key={ev.id} className="special-card">
                  <div className="special-card__head">
                    <span className="special-card__time">{ev.stationTime}</span>
                    {!isLiveRadio && <span className="special-card__code">{ev.code}</span>}
                    <span className="special-card__sub">{ev.subtitle}</span>
                  </div>
                  <h3 className="special-card__title">{ev.title}</h3>
                  {ev.teaser && <p className="special-card__teaser">{ev.teaser}</p>}
                  <div className="special-card__foot">
                    <span className="special-card__dur">
                      时长 {formatDurationMs(ev.endMs - ev.startMs)}
                    </span>
                    <button
                      type="button"
                      className="event-card__jump-btn"
                      onClick={() => onJumpToHourEvent(ev)}
                    >
                      {isLiveRadio
                        ? '从此回听'
                        : currentMode === 'hour-20261229'
                          ? '跳至此处预演'
                          : '切至整小时并跳转'}
                    </button>
                  </div>
                </article>
              ))}
              {specialEvents.length === 0 && (
                <p className="index-caption">当前编排暂无特别栏目卡片。</p>
              )}
            </div>

            {!isLiveRadio && (
              <div className="tonight-expand">
                <button
                  type="button"
                  className="tonight-expand__toggle"
                  onClick={() => setShowFullTonight((v) => !v)}
                  aria-expanded={showFullTonight}
                >
                  {showFullTonight
                    ? '收起本晚完整编排（29 项）'
                    : '展开本晚完整编排（29 项 · 14 曲位 52:01）'}
                </button>

                {showFullTonight && (
                  <ul className="tonight-mini-list">
                    {HOUR_20261229_DATASET.events.map((ev) => (
                      <li key={ev.id} className="tonight-mini-row">
                        <span className="tonight-mini-row__time">{ev.stationTime}</span>
                        <span className="tonight-mini-row__code">{ev.code}</span>
                        <span className="tonight-mini-row__title" title={ev.title}>
                          {ev.title}
                        </span>
                        <button
                          type="button"
                          className="tonight-mini-row__btn"
                          onClick={() => onJumpToHourEvent(ev)}
                        >
                          前往
                        </button>
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            )}
          </div>
        )}

        {activeTab === 'library' && (
          <div className="index-section">
            <div className="library-controls">
              <input
                type="search"
                className="library-search"
                value={libQuery}
                onChange={(e) => setLibQuery(e.target.value)}
                placeholder="筛选曲名、作曲、演奏者、片名或地区（JP/CA/US）"
                aria-label="筛选候选曲库"
              />
              <div className="library-cats" role="group" aria-label="曲库分类">
                {CATEGORY_TABS.map((cat) => (
                  <button
                    key={cat.key}
                    type="button"
                    className={`cat-chip ${libCategory === cat.key ? 'is-active' : ''}`}
                    onClick={() => setLibCategory(cat.key)}
                    aria-pressed={libCategory === cat.key}
                  >
                    {cat.label}
                  </button>
                ))}
              </div>
            </div>

            <div className="library-count">
              匹配 {filteredTracks.length} / {LIBRARY_TRACKS.length} 首 · 策展建议曲单（非在播音源）
            </div>

            <ul className="library-list">
              {filteredTracks.map((track) => (
                <li key={track.id} className="library-item">
                  <div className="library-item__top">
                    <span className="library-item__code">{track.code}</span>
                    <span className="library-item__cat">
                      {LIBRARY_CATEGORY_LABELS[track.category]}
                    </span>
                    <span className="library-item__region">{track.region}</span>
                    <span className="library-item__dur">
                      {formatDurationMs(track.durationMs)}
                    </span>
                  </div>
                  <div className="library-item__title">{track.title}</div>
                  <div className="library-item__credit">{track.credit}</div>
                  <div className="library-item__desc">{track.description}</div>
                  {!isLiveRadio && (
                    <div className="library-item__meta">
                      <span>ID {track.recordingId}</span>
                      <span>版权未核 · 无本地音源</span>
                    </div>
                  )}
                </li>
              ))}
              {filteredTracks.length === 0 && (
                <li className="library-empty">未找到匹配曲目，可清空关键词或切换分类。</li>
              )}
            </ul>
          </div>
        )}

        {activeTab === 'editorial' && !isLiveRadio && (
          <div className="index-section">
            <p className="index-caption">
              编辑另录稿与后续普通日排播规划（静态参考，不接入实时服务）
            </p>
            <div className="editorial-group">
              <h3 className="editorial-heading">另录稿备存</h3>
              {EDITORIAL_ALTERNATE_SCRIPTS.map((note) => (
                <article key={note.id} className="editorial-card">
                  <div className="editorial-card__head">
                    <span>{note.label}</span>
                    <span>{note.dateTag}</span>
                  </div>
                  <p className="editorial-card__text">{note.text}</p>
                </article>
              ))}
            </div>

            <div className="editorial-group">
              <h3 className="editorial-heading">后续普通日栏目规划</h3>
              <ul className="daily-plan-list">
                {FUTURE_DAILY_SCHEDULE_PLAN.map((slot) => (
                  <li key={slot.time} className="daily-plan-row">
                    <span className="daily-plan-row__time">{slot.time}</span>
                    <span className="daily-plan-row__title">{slot.title}</span>
                    <span className="daily-plan-row__note">{slot.note}</span>
                  </li>
                ))}
              </ul>
            </div>
          </div>
        )}
      </div>
    </section>
  );
}
