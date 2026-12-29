import type { CaptionCue, ProgrammeDataset, ProgrammeEvent, SoundCue } from '../types/radio';

/**
 * Exact 90-second text preview dataset: 《第四只茶杯》
 * Derived from 23:12:45–23:14:15 (765000–855000ms) of the 1-hour programme.
 * All caption timings and silent pauses are preserved verbatim.
 */
export const SAMPLE_90S_OFFSET_IN_HOUR_MS = 765_000;

export const SAMPLE_90S_EVENTS: ProgrammeEvent[] = [
  {
    id: 'smp-m03',
    code: 'M03',
    kind: 'M',
    title: '窗上的六角星（尾奏）',
    subtitle: '本台原创工作名 · 截选尾奏',
    stationTime: '23:12:45',
    startMs: 0,
    endMs: 6_000,
    credit: '本台原创工作名',
    arrangementNote: '6/8，后半段只剩钢琴，最后几小节渐弱让位',
    slotMs: 244_000,
    durationMs: null,
  },
  {
    id: 'smp-l03',
    code: 'L03',
    kind: 'L',
    title: '试音',
    subtitle: '串词',
    stationTime: '23:12:51',
    startMs: 6_000,
    endMs: 15_000,
    teaser: '有点杂音，来源在桌子的另一头。',
    spokenLines: [
      '先别调。',
      '那点儿杂音是我这里的。',
      '……法洁欧，把柜门打开。',
    ],
  },
  {
    id: 'smp-p01',
    code: 'P01',
    kind: 'P',
    title: '第四只茶杯',
    subtitle: '炉边茶会手记 · 特别栏目',
    stationTime: '23:13:00',
    startMs: 15_000,
    endMs: 75_000,
    teaser: '柜门一开，杯沿的金线被火光照亮了。她伸手把图纸往旁边推了推。',
    isSpecial: true,
    spokenLines: [
      '这排杯子，按杯口的厚度排。',
      '对，最薄的那只放在最后。',
      '一、二、三。',
      '……法洁欧，第四只呢？',
      '我知道今晚只有我。',
      '嗯，金边有道缺口。',
      '不是摔的。',
      '……有人拿小勺敲着它，给一首歌打拍子。',
      '往左挪一点。',
      '她以前伸手就够得着。',
      '……以后，就照这样摆。',
    ],
  },
  {
    id: 'smp-b01',
    code: 'B01',
    kind: 'B',
    title: '第四拍 · 瓷',
    subtitle: '台标',
    stationTime: '23:14:00',
    startMs: 75_000,
    endMs: 81_000,
    arrangementNote: '八音盒 0、0.6、1.2 秒，1.8 秒留空；3 秒同只瓷杯轻收。下方和声不抢最后的泛音。',
  },
  {
    id: 'smp-m04',
    code: 'M04',
    kind: 'M',
    title: '给空位的圆舞曲（开头）',
    subtitle: '本台原创工作名 · 截选开头',
    stationTime: '23:14:06',
    startMs: 81_000,
    endMs: 90_000,
    credit: '本台原创工作名',
    arrangementNote: '轻三拍，第一下接瓷杯余音，第二段才有中提琴应答',
    slotMs: 264_000,
    durationMs: null,
  },
];

export const SAMPLE_90S_CAPTIONS: CaptionCue[] = [
  { id: 'smp-c01', eventId: 'smp-l03', startMs: 6_220, spokenEndMs: 7_098, hideMs: 7_638, text: '先别调。' },
  { id: 'smp-c02', eventId: 'smp-l03', startMs: 7_780, spokenEndMs: 9_854, hideMs: 10_394, text: '那点儿杂音是我这里的。' },
  { id: 'smp-c03', eventId: 'smp-l03', startMs: 11_280, spokenEndMs: 13_793, hideMs: 14_333, text: '……法洁欧，把柜门打开。' },
  { id: 'smp-c04', eventId: 'smp-p01', startMs: 15_520, spokenEndMs: 18_587, hideMs: 19_127, text: '这排杯子，按杯口的厚度排。' },
  { id: 'smp-c05', eventId: 'smp-p01', startMs: 20_490, spokenEndMs: 23_247, hideMs: 23_787, text: '对，最薄的那只放在最后。' },
  { id: 'smp-c06', eventId: 'smp-p01', startMs: 31_460, spokenEndMs: 33_119, hideMs: 33_659, text: '一、二、三。' },
  { id: 'smp-c07', eventId: 'smp-p01', startMs: 35_360, spokenEndMs: 37_411, hideMs: 37_951, text: '……法洁欧，第四只呢？' },
  { id: 'smp-c08', eventId: 'smp-p01', startMs: 40_920, spokenEndMs: 42_811, hideMs: 43_351, text: '我知道今晚只有我。' },
  { id: 'smp-c09', eventId: 'smp-p01', startMs: 46_230, spokenEndMs: 48_244, hideMs: 48_784, text: '嗯，金边有道缺口。' },
  { id: 'smp-c10', eventId: 'smp-p01', startMs: 49_110, spokenEndMs: 49_933, hideMs: 50_473, text: '不是摔的。' },
  { id: 'smp-c11', eventId: 'smp-p01', startMs: 51_030, spokenEndMs: 54_819, hideMs: 55_359, text: '……有人拿小勺敲着它，给一首歌打拍子。' },
  { id: 'smp-c12', eventId: 'smp-p01', startMs: 56_580, spokenEndMs: 57_900, hideMs: 58_440, text: '往左挪一点。' },
  { id: 'smp-c13', eventId: 'smp-p01', startMs: 59_640, spokenEndMs: 61_887, hideMs: 62_427, text: '她以前伸手就够得着。' },
  { id: 'smp-c14', eventId: 'smp-p01', startMs: 70_620, spokenEndMs: 72_768, hideMs: 73_308, text: '……以后，就照这样摆。' },
];

/**
 * Sound / transition cues (strictly non-spoiler, text-only).
 * Rules:
 * - 29.6s MUST have no cue (never explain "missing fourth cup").
 * - 64.8s–66.2s shows "第四声，较轻"; 66.2s–69.0s stays silent without explanation.
 * - 25s–81s must NOT insert any extra prop cues beyond the specified beats.
 */
export const SAMPLE_90S_SOUND_CUES: SoundCue[] = [
  { id: 'smp-s01', eventId: 'smp-m03', startMs: 5_780, endMs: 6_200, label: '前曲让位', kind: 'transition' },
  { id: 'smp-s02', eventId: 'smp-l03', startMs: 7_220, endMs: 10_260, label: '余音渐隐', kind: 'music-fade' },
  { id: 'smp-s03', eventId: 'smp-l03', startMs: 14_100, endMs: 14_900, label: '柜门打开', kind: 'sfx' },
  { id: 'smp-s04', eventId: 'smp-p01', startMs: 26_000, endMs: 26_700, label: '杯底落桌', kind: 'sfx' },
  { id: 'smp-s05', eventId: 'smp-p01', startMs: 27_200, endMs: 27_900, label: '杯底落桌', kind: 'sfx' },
  { id: 'smp-s06', eventId: 'smp-p01', startMs: 28_400, endMs: 29_100, label: '杯底落桌', kind: 'sfx' },
  // 29600ms: intentionally empty beat — no cue!
  { id: 'smp-s07', eventId: 'smp-p01', startMs: 39_320, endMs: 40_120, label: '伺服微转', kind: 'sfx' },
  { id: 'smp-s08', eventId: 'smp-p01', startMs: 64_800, endMs: 66_200, label: '第四声，较轻', kind: 'sfx' },
  // 66200–69000ms: intentional silence without explanation
  { id: 'smp-s09', eventId: 'smp-p01', startMs: 71_088, endMs: 75_000, label: '弦乐轻浮 · 《给空位的圆舞曲》', kind: 'music-fade' },
  { id: 'smp-s10', eventId: 'smp-b01', startMs: 75_000, endMs: 75_500, label: '八音盒 · 一', kind: 'stinger' },
  { id: 'smp-s11', eventId: 'smp-b01', startMs: 75_600, endMs: 76_100, label: '八音盒 · 二', kind: 'stinger' },
  { id: 'smp-s12', eventId: 'smp-b01', startMs: 76_200, endMs: 76_700, label: '八音盒 · 三', kind: 'stinger' },
  // 76800ms: empty fourth beat — intentionally no cue!
  { id: 'smp-s13', eventId: 'smp-b01', startMs: 78_000, endMs: 79_200, label: '瓷杯轻收', kind: 'stinger' },
  { id: 'smp-s14', eventId: 'smp-m04', startMs: 81_000, endMs: 84_000, label: '钢琴主句 · 《给空位的圆舞曲》', kind: 'music-fade' },
];

export const SAMPLE_90S_BOUNDARIES_MS: number[] = [
  0, 6_000, 15_000, 25_000, 31_000, 39_000, 46_000, 56_000, 64_000, 69_000, 75_000, 81_000, 90_000,
];

export const SAMPLE_90S_DATASET: ProgrammeDataset = {
  mode: 'sample-90s',
  namespace: 'smp',
  title: '《第四只茶杯》90 秒文字预演',
  subtitle: '23:12:45 – 23:14:15 · 截选预演',
  badge: '无声预演',
  durationMs: 90_000,
  startClockSeconds: 23 * 3600 + 12 * 60 + 45, // 23:12:45 UTC+8
  segmentBoundariesMs: SAMPLE_90S_BOUNDARIES_MS,
  events: SAMPLE_90S_EVENTS,
  captions: SAMPLE_90S_CAPTIONS,
  soundCues: SAMPLE_90S_SOUND_CUES,
};
