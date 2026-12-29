export type ProgrammeMode = 'sample-90s' | 'hour-20261229';

export type EventKind = 'S' | 'M' | 'L' | 'P' | 'B';

export type PlaybackSpeed = 1 | 2;

export type ViewMode = 'standard' | 'focus' | 'pure';

export type LibraryCategory = 'P' | 'N' | 'J' | 'A' | 'G';

export type StoreRegion = 'US' | 'JP' | 'CA';

export interface CaptionCue {
  /** Namespaced unique cue ID, e.g. smp-c01 or hr-p01-c01 */
  id: string;
  /** Parent programme card ID */
  eventId: string;
  /** Milliseconds when caption appears and speech starts */
  startMs: number;
  /** Milliseconds when spoken voice finishes (caption may linger until hideMs) */
  spokenEndMs: number;
  /** Milliseconds when caption disappears (half-open: [startMs, hideMs)) */
  hideMs: number;
  /** Pure spoken dialogue text ONLY (never teasers, titles, or SFX) */
  text: string;
}

export type SoundCueKind = 'sfx' | 'music-fade' | 'transition' | 'stinger';

export interface SoundCue {
  id: string;
  eventId: string;
  startMs: number;
  endMs: number;
  label: string;
  kind: SoundCueKind;
}

export interface ProgrammeEvent {
  /** Namespaced unique ID: smp-* for 90s sample, hr-* for 1-hour programme */
  id: string;
  /** Broadcast code: S01, M01, L01, P01, B01, etc. */
  code: string;
  kind: EventKind;
  title: string;
  /** Optional column or category tag, e.g. 炉边茶会手记 / 虚构来信 */
  subtitle?: string;
  /** Station time label in UTC+8, e.g. "23:13:00" */
  stationTime: string;
  /** Start offset in ms relative to programme start (inclusive) */
  startMs: number;
  /** End offset in ms relative to programme start (exclusive) */
  endMs: number;
  /** Teaser text shown for future/preview cards without spoiling full script */
  teaser?: string;
  /** Music credit (composer / artist) for M events */
  credit?: string;
  /** Arrangement or production note for M/B events */
  arrangementNote?: string;
  /** Editorial budget length in ms for M slots */
  slotMs?: number;
  /** Actual produced/licensed recording duration in ms (null for unproduced originals) */
  durationMs?: number | null;
  /** Optional candidate library reference ID (e.g. lib-P06) */
  libraryRefId?: string;
  /** Optional reference recording duration in ms (kept distinct from slotMs) */
  referenceDurationMs?: number;
  /** Whether this card is highlighted in the lower special programme panel */
  isSpecial?: boolean;
  /** Spoken lines belonging to this event (used for past expansion & future first-line preview) */
  spokenLines?: string[];
  /** Director note about music under speech (for editorial inspection, not spoken) */
  directorNote?: string;
}

export interface ProgrammeDataset {
  mode: ProgrammeMode;
  namespace: 'smp' | 'hr';
  title: string;
  subtitle: string;
  badge: string;
  /** Total duration in ms */
  durationMs: number;
  /** Programme UTC+8 start wall-clock seconds since midnight of 2026-12-29 */
  startClockSeconds: number;
  /** Explicit segment jump boundaries in ms */
  segmentBoundariesMs: number[];
  events: ProgrammeEvent[];
  captions: CaptionCue[];
  soundCues: SoundCue[];
}

export interface LibraryTrack {
  /** Namespaced ID with lib- prefix, e.g. lib-P01 */
  id: string;
  code: string;
  category: LibraryCategory;
  title: string;
  credit: string;
  description: string;
  recordingId: string;
  durationMs: number;
  region: StoreRegion;
  rights: 'unverified';
  asset: null;
}

export interface EditorialNote {
  id: string;
  label: string;
  dateTag: string;
  text: string;
}

export interface DailySlotPlan {
  time: string;
  title: string;
  note: string;
}

export interface ClockAnchor {
  baseMs: number;
  anchorPerfMs: number;
  speed: PlaybackSpeed;
  isPlaying: boolean;
}

export interface TimelineSnapshot {
  timeMs: number;
  durationMs: number;
  progress: number;
  isEnded: boolean;
  /** Formatted UTC+8 station time, e.g. "23:13:00" or "次日 00:00:00" */
  stationClockText: string;
  /** Whether time crossed midnight into next day */
  isNextDay: boolean;
  currentEvent: ProgrammeEvent | null;
  currentEventIndex: number;
  currentEventProgress: number;
  nextEvent: ProgrammeEvent | null;
  /** Active caption cue if within [startMs, hideMs) */
  activeCaption: CaptionCue | null;
  /** True only while within [startMs, spokenEndMs) */
  isCaptionVoiceWindow: boolean;
  /** Active sound / director cues within [startMs, endMs) */
  activeSoundCues: SoundCue[];
}
