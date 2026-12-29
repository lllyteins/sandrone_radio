import type { CaptionCue, ProgrammeDataset, ProgrammeEvent, SoundCue } from '../types/radio';
import {
  SAMPLE_90S_CAPTIONS,
  SAMPLE_90S_OFFSET_IN_HOUR_MS,
  SAMPLE_90S_SOUND_CUES,
} from './sample90s';

function sec(mm: number, ss: number): number {
  return (mm * 60 + ss) * 1000;
}

/**
 * Distribute spoken lines within a card window [startMs, speechEndMs)
 * proportionally by character count and punctuation weight, leaving natural pauses.
 */
function buildSpokenCaptions(
  eventId: string,
  startMs: number,
  speechEndMs: number,
  lines: string[]
): CaptionCue[] {
  if (lines.length === 0) return [];
  const leadInMs = 350;
  const pauseBetweenMs = 420;
  const lingerMs = 320;
  const availableStart = startMs + leadInMs;
  const totalPause = pauseBetweenMs * Math.max(0, lines.length - 1);
  const usableMs = Math.max(lines.length * 800, speechEndMs - availableStart - totalPause - lingerMs);

  const weights = lines.map((line) => {
    const cleanLen = line.replace(/\s+/g, '').length;
    const punctCount = (line.match(/[，。？！……、：；]/g) ?? []).length;
    return Math.max(4, cleanLen + punctCount * 1.6);
  });
  const totalWeight = weights.reduce((a, b) => a + b, 0);

  let cursor = availableStart;
  return lines.map((text, idx) => {
    const sliceMs = Math.round((weights[idx] / totalWeight) * usableMs);
    const cueStart = cursor;
    const spokenEnd = Math.min(speechEndMs - lingerMs, cueStart + Math.max(700, sliceMs));
    const hideMs = Math.min(speechEndMs, spokenEnd + lingerMs);
    cursor = Math.min(speechEndMs - 200, spokenEnd + pauseBetweenMs);
    return {
      id: `${eventId}-c${String(idx + 1).padStart(2, '0')}`,
      eventId,
      startMs: cueStart,
      spokenEndMs: spokenEnd,
      hideMs,
      text,
    };
  });
}

interface MusicOverlapSpec {
  eventId: string;
  eventStartMs: number;
  trackTitle: string;
  fadeStartSec: number;
  underVoiceSec: number;
  speechEndSec: number;
  normalSec: number;
  leadSec: number;
}

function buildOverlapCues(spec: MusicOverlapSpec): SoundCue[] {
  const base = spec.eventStartMs;
  return [
    {
      id: `${spec.eventId}-ov-fade`,
      eventId: spec.eventId,
      startMs: base + Math.round(spec.fadeStartSec * 1000),
      endMs: base + Math.round(spec.normalSec * 1000),
      label: `前奏轻浮 · 《${spec.trackTitle}》`,
      kind: 'music-fade',
    },
    {
      id: `${spec.eventId}-ov-lead`,
      eventId: spec.eventId,
      startMs: base + Math.round(spec.normalSec * 1000),
      endMs: base + Math.round((spec.leadSec + 2) * 1000),
      label: `音乐接手 · 《${spec.trackTitle}》`,
      kind: 'transition',
    },
  ];
}

export const HOUR_20261229_EVENTS: ProgrammeEvent[] = [
  {
    id: 'hr-s01',
    code: 'S01',
    kind: 'S',
    title: '报时 · 那颗星先别摘',
    subtitle: '开场报时',
    stationTime: '23:00:00',
    startMs: sec(0, 0),
    endMs: sec(0, 24),
    teaser: '十一点，收纳匣盖不上。窗上还剩一颗纸星。',
    directorNote: 'M01 从 +16s 起，+20s 到话下，+23s 前收话，+25s 回常态，+27s 主奏',
    spokenLines: [
      '法洁欧，停。窗上那颗先别摘。',
      '……开着呢？',
      '晚上十一点。这里是第七频段，我是桑多涅。',
      '你们那边，圣诞节过完第四天，就一定要把星星收起来吗？',
      '我倒是找到了个很好的理由。等我拿把尺。',
    ],
  },
  {
    id: 'hr-m01',
    code: 'M01',
    kind: 'M',
    title: '低温玻璃',
    subtitle: '本台原创工作名',
    stationTime: '23:00:24',
    startMs: sec(0, 24),
    endMs: sec(4, 12),
    credit: '本台原创工作名',
    arrangementNote: 'D 大调，4/4，72 BPM，弱音钢琴、弓擦玻璃、极轻的低音提琴',
    slotMs: 228_000,
    durationMs: null,
  },
  {
    id: 'hr-l01',
    code: 'L01',
    kind: 'L',
    title: '那一下是踏板',
    subtitle: '串词',
    stationTime: '23:04:12',
    startMs: sec(4, 12),
    endMs: sec(4, 44),
    teaser: '曲子收了，还有一声木头响。先别把这台老收音机拆了。',
    directorNote: 'M02 从 +25s 起，+28s 到话下，+31s 前收话，+32.6s 回常态，+34s 主奏',
    spokenLines: [
      '最后那一小下，咔。你听到了吧？',
      '我把唱针往回挪过两次。每次都在同一个地方。是演奏的人把脚从踏板上抬起来了。',
      '录音师问我要不要去掉。我说，要去掉，就连他坐的那把椅子也去掉好了。',
      '嗯。现在，左手先走。萨蒂，《第一号吉姆诺佩迪》。',
    ],
  },
  {
    id: 'hr-m02',
    code: 'M02',
    kind: 'M',
    title: 'Gymnopédie nº 1 · 第一号吉姆诺佩迪',
    subtitle: '另行委托独奏钢琴录制',
    stationTime: '23:04:44',
    startMs: sec(4, 44),
    endMs: sec(8, 12),
    credit: '埃里克·萨蒂',
    arrangementNote: '另行委托独奏钢琴录制；参考 P06',
    slotMs: 208_000,
    durationMs: null,
    libraryRefId: 'lib-P06',
    referenceDurationMs: 202_213,
  },
  {
    id: 'hr-l02',
    code: 'L02',
    kind: 'L',
    title: '至冬 · 少了三毫米',
    subtitle: '串词',
    stationTime: '23:08:12',
    startMs: sec(8, 12),
    endMs: sec(8, 47),
    teaser: '纸星放不回匣子。翻过来，背面有一排很小的铅笔印。',
    directorNote: 'M03 从 +27s 起，+31s 到话下，+34s 前收话，+36s 回常态，+38s 主奏',
    spokenLines: [
      '量好了。匣子窄了三毫米。',
      '奇怪，我做的东西，怎么会差三毫米……哦。',
      '哥伦比娅在背后又糊了一层纸。你看这一排，全是她试笔留下来的小月亮。最后一个，画到星星外头去了。',
      '要是把那一角剪掉，倒是刚好。',
      '法洁欧，把剪刀放回去。',
      '这首叫《窗上的六角星》。',
    ],
  },
  {
    id: 'hr-m03',
    code: 'M03',
    kind: 'M',
    title: '窗上的六角星',
    subtitle: '本台原创工作名',
    stationTime: '23:08:47',
    startMs: sec(8, 47),
    endMs: sec(12, 51),
    credit: '本台原创工作名',
    arrangementNote: '6/8，钢琴与钢片琴做六个不等长的散点，后半段只剩钢琴',
    slotMs: 244_000,
    durationMs: null,
  },
  {
    id: 'hr-l03',
    code: 'L03',
    kind: 'L',
    title: '试音',
    subtitle: '串词',
    stationTime: '23:12:51',
    startMs: sec(12, 51),
    endMs: sec(13, 0),
    teaser: '有点杂音，来源在桌子的另一头。',
    spokenLines: [
      '先别调。',
      '那点儿杂音是我这里的。',
      '……法洁欧，把柜门打开。',
    ],
  },
  {
    id: 'hr-p01',
    code: 'P01',
    kind: 'P',
    title: '第四只茶杯',
    subtitle: '炉边茶会手记 · 特别栏目',
    stationTime: '23:13:00',
    startMs: sec(13, 0),
    endMs: sec(14, 0),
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
    id: 'hr-b01',
    code: 'B01',
    kind: 'B',
    title: '第四拍 · 瓷',
    subtitle: '台标',
    stationTime: '23:14:00',
    startMs: sec(14, 0),
    endMs: sec(14, 6),
    arrangementNote: '八音盒 0、0.6、1.2 秒，1.8 秒留空；3 秒同只瓷杯轻收。下方和声不抢最后的泛音。',
  },
  {
    id: 'hr-m04',
    code: 'M04',
    kind: 'M',
    title: '给空位的圆舞曲',
    subtitle: '本台原创工作名',
    stationTime: '23:14:06',
    startMs: sec(14, 6),
    endMs: sec(18, 30),
    credit: '本台原创工作名',
    arrangementNote: '轻三拍，第一下接瓷杯余音，第二段才有中提琴应答',
    slotMs: 264_000,
    durationMs: null,
  },
  {
    id: 'hr-m05',
    code: 'M05',
    kind: 'M',
    title: 'Träumerei · 梦幻曲，作品 15 之 7',
    subtitle: '《童年情景》选段',
    stationTime: '23:18:30',
    startMs: sec(18, 30),
    endMs: sec(21, 26),
    credit: '罗伯特·舒曼',
    arrangementNote: '《童年情景》选段，另录钢琴独奏；参考 P05',
    slotMs: 176_000,
    durationMs: null,
    libraryRefId: 'lib-P05',
    referenceDurationMs: 166_467,
  },
  {
    id: 'hr-l04',
    code: 'L04',
    kind: 'L',
    title: '枫丹 · 他把等号写在哪儿',
    subtitle: '串词 · 角色故事',
    stationTime: '23:21:26',
    startMs: sec(21, 26),
    endMs: sec(22, 6),
    teaser: '一张稿纸上只有答案。找了一圈，她决定把两张纸都留在原处。',
    directorNote: 'M06 从 +34s 起，+37s 到话下，+39s 前收话，+41s 回常态，+42s 主奏',
    spokenLines: [
      '舒曼的《梦幻曲》。',
      '刚刚，我把手边这两页纸对了半天。',
      '以前在枫丹，阿兰有个坏习惯。一个算式，这边写一半，剩下的跑到屋子那头去了。',
      '我给他做了一块很长的写字板，长到从桌子这头，能一直写到窗边。',
      '你猜他后来怎么用的？',
      '一头放墨水，另一头搁点心。中间干干净净。',
      '……倒是再也没有墨水洒在点心上了。',
    ],
  },
  {
    id: 'hr-m06',
    code: 'M06',
    kind: 'M',
    title: '绒面与黄铜',
    subtitle: '本台原创工作名',
    stationTime: '23:22:06',
    startMs: sec(22, 6),
    endMs: sec(25, 54),
    credit: '本台原创工作名',
    arrangementNote: '约 86 BPM 轻摇摆，尼龙弦吉他、刷鼓、低音提琴',
    slotMs: 228_000,
    durationMs: null,
  },
  {
    id: 'hr-l05',
    code: 'L05',
    kind: 'L',
    title: '谁把十二月寄晚了',
    subtitle: '串词 · 虚构来信',
    stationTime: '23:25:54',
    startMs: sec(25, 54),
    endMs: sec(26, 20),
    teaser: '一张来自另一头的明信片到了。邮戳倒比贺词更有意思。',
    directorNote: 'M07 从 +19s 起，+22s 到话下，+25s 前收话，+27s 回常态，+28s 主奏',
    spokenLines: [
      '有人问，圣诞节过去了，还能不能点圣诞曲。',
      '信上的邮戳是二十四号。让我算算……这是邮差的责任。准了。',
      '柴可夫斯基，《四季》里的十二月。',
      '你会跳圆舞曲吗？我会数。勉强算我们两个合起来会吧。',
    ],
  },
  {
    id: 'hr-m07',
    code: 'M07',
    kind: 'M',
    title: '《四季》十二月 · 圣诞节，作品 37a 之 12',
    subtitle: '另录完整钢琴版',
    stationTime: '23:26:20',
    startMs: sec(26, 20),
    endMs: sec(30, 0),
    credit: '彼得·伊里奇·柴可夫斯基',
    arrangementNote: '另录完整钢琴版，保留舞步的弹性；不另加雪橇铃；参考 P08',
    slotMs: 220_000,
    durationMs: null,
    libraryRefId: 'lib-P08',
    referenceDurationMs: 240_507,
  },
  {
    id: 'hr-l06',
    code: 'L06',
    kind: 'L',
    title: '旧片柜 · 飞行时请把收音机系好',
    subtitle: '串词',
    stationTime: '23:30:00',
    startMs: sec(30, 0),
    endMs: sec(30, 30),
    teaser: '送货要带上包裹、猫，还有收音机。可扫帚上究竟哪儿能装托架？',
    directorNote: 'M08 从 +22s 起，+26s 到话下，+29s 前收话，+31s 回常态，+32s 主奏',
    spokenLines: [
      '上半小时那封信，倒让我想起一部动画。你们寄来的，《魔女宅急便》。',
      '我看了两遍出发那一段。第一遍在看天，第二遍在想，那台收音机到底挂得牢不牢。',
      '法洁欧，记一下，明天试做一个托架。要轻。',
      '听，风起来了。久石让，《能看见海的街道》。',
    ],
  },
  {
    id: 'hr-m08',
    code: 'M08',
    kind: 'M',
    title: '海の見える街 · 能看见海的街道',
    subtitle: '《魔女宅急便》器乐选曲（授权候选）',
    stationTime: '23:30:30',
    startMs: sec(30, 30),
    endMs: sec(33, 56),
    credit: '久石让',
    arrangementNote: '《魔女宅急便》器乐选曲，仅为授权候选；参考 A02（预留 206s，参考录音 180333ms）',
    slotMs: 206_000,
    durationMs: null,
    libraryRefId: 'lib-A02',
    referenceDurationMs: 180_333,
  },
  {
    id: 'hr-m09',
    code: 'M09',
    kind: 'M',
    title: '蓝风从码头来',
    subtitle: '本台原创工作名',
    stationTime: '23:33:56',
    startMs: sec(33, 56),
    endMs: sec(37, 44),
    credit: '本台原创工作名',
    arrangementNote: '4/4，78 BPM，软槌颤音琴和低音单簧管',
    slotMs: 228_000,
    durationMs: null,
  },
  {
    id: 'hr-l07',
    code: 'L07',
    kind: 'L',
    title: '挪德卡莱 · 第三班汽笛',
    subtitle: '串词',
    stationTime: '23:37:44',
    startMs: sec(37, 44),
    endMs: sec(38, 22),
    teaser: '设计局里有一扇窗，风朝某个方向吹的时候，竟能把过港的声音学个八九分。',
    directorNote: 'M10 从 +31s 起，+34s 到话下，+37s 前收话，+38.6s 回常态，+40s 主奏',
    spokenLines: [
      '我在挪德卡莱的时候，给设计局的一扇窗记过考勤。',
      '早上七点，呜——中午十二点，呜——每回都跟港口的汽笛一块儿响。',
      '有一天，外面停了，它还在响。',
      '拆下来一看，窗缝里卡着一片卷起来的纸。',
      '换作你，修不修？',
      '……我给它添了个小滑块。往左推，关严。往右推，能换个调。',
      '福雷，《西西里舞曲》。这回是真的长笛。',
    ],
  },
  {
    id: 'hr-m10',
    code: 'M10',
    kind: 'M',
    title: 'Sicilienne · 西西里舞曲，作品 78',
    subtitle: '拟另录长笛与钢琴改编版',
    stationTime: '23:38:22',
    startMs: sec(38, 22),
    endMs: sec(42, 12),
    credit: '加布里埃尔·福雷',
    arrangementNote: '拟另录长笛与钢琴改编版，改编谱权利另核；6/8 摇摆，保留换气；参考 Emmanuel Pahud & Éric Le Sage (689067393, 219627ms)',
    slotMs: 230_000,
    durationMs: null,
    referenceDurationMs: 219_627,
  },
  {
    id: 'hr-p02',
    code: 'P02',
    kind: 'P',
    title: '寄来的放映带 · 少拍了一天',
    subtitle: '从另一头寄来的放映带 · 特别栏目',
    stationTime: '23:42:12',
    startMs: sec(42, 12),
    endMs: sec(43, 28),
    teaser: '同一盆花拍了三十一张照片，翻起来会动。偏偏她把少了一天的地方又看了一遍。',
    isSpecial: true,
    directorNote: 'M11 从 +67s 起，+71s 到话下，+75s 前收话，+76.8s 回常态，+78s 主奏',
    spokenLines: [
      '这盘带子的盒子里，怎么还夹了包种子？',
      '《葬送的芙莉莲》，第二季。看完以后，我又去找了前面讲变出花田的那一段。',
      '你们会学这种魔法吗？',
      '我本来觉得，一下子就能开出一片花，多少有点偷懒。',
      '给你听个东西。',
      '这是我在至冬养的第一盆花。每天同一个钟点，拍一张。把这些纸片的一角捏住，从这儿放开……',
      '嗯，看不见。忘了这是广播。',
      '总之，它开了。往回翻，还能叫它收回去。',
      '只有这儿，叶子突然朝窗边跳了一下。',
      '那天我出去听歌剧了，回来太晚，没拍。第二天，叶子已经转过去了。',
      '法洁欧说可以替我补上一张。',
      '不用。现在我一翻到这儿，还记得那天穿的是哪双鞋。',
      '《温室最短的一天》。翻页的声音，我也留在里面了。',
    ],
  },
  {
    id: 'hr-m11',
    code: 'M11',
    kind: 'M',
    title: '温室最短的一天',
    subtitle: '本台原创工作名',
    stationTime: '23:43:28',
    startMs: sec(43, 28),
    endMs: sec(47, 6),
    credit: '本台原创工作名',
    arrangementNote: '68 BPM，毛毡钢琴、古典吉他泛音，刷过书页的声音渐渐规律',
    slotMs: 218_000,
    durationMs: null,
  },
  {
    id: 'hr-l08',
    code: 'L08',
    kind: 'L',
    title: '未经许可的来信 · 拖到明年',
    subtitle: '串词 · 虚构来信',
    stationTime: '23:47:06',
    startMs: sec(47, 6),
    endMs: sec(47, 40),
    teaser: '写好的一封信在抽屉里过了两个冬天，再寄的时候，要不要先把日期改掉？',
    directorNote: 'M12 从 +27s 起，+30s 到话下，+33s 前收话，+35s 回常态，+36s 主奏',
    spokenLines: [
      '署名是，三楼靠楼梯的那一家。',
      '「有封信，两年前就写好了。要是现在寄，是不是得从头写一遍？」',
      '等我想想。',
      '旧的那张别动。再找张小一点的纸，写上今天的日期，还有……你刚才问我的话。',
      '嗯，就这样，一起装进去。',
      '要是收信的是我，我会先读小的那张。',
      '这首送给你。《邮差停在三楼》。',
    ],
  },
  {
    id: 'hr-m12',
    code: 'M12',
    kind: 'M',
    title: '邮差停在三楼',
    subtitle: '本台原创工作名',
    stationTime: '23:47:40',
    startMs: sec(47, 40),
    endMs: sec(51, 5),
    credit: '本台原创工作名',
    arrangementNote: '钢琴三重奏，刷鼓在每次上行第三个音停住，低音替它多走一级',
    slotMs: 205_000,
    durationMs: null,
  },
  {
    id: 'hr-l09',
    code: 'L09',
    kind: 'L',
    title: '一张唱片听两遍',
    subtitle: '串词',
    stationTime: '23:51:05',
    startMs: sec(51, 5),
    endMs: sec(51, 31),
    teaser: '钢琴的高音很好找。这一次，她想把耳朵借给那些往下走的音。',
    spokenLines: [
      '有一阵，我很不喜欢和哥伦比娅一块儿听唱片。',
      '她总要跟着唱。我要是把声音拧小一点，她倒能跟着再轻一点。',
      '后来有一回，她没来。',
      '……我才知道我跟着哼的，一直是她加上去的那一声。',
      '德彪西，《月光》。',
    ],
  },
  {
    id: 'hr-m13',
    code: 'M13',
    kind: 'M',
    title: 'Clair de lune · 月光',
    subtitle: '《贝加马斯克组曲》第三曲',
    stationTime: '23:51:31',
    startMs: sec(51, 31),
    endMs: sec(56, 14),
    credit: '克洛德·德彪西',
    arrangementNote: '《贝加马斯克组曲》第三曲，另录独奏；参考 Rousseau 钢琴版 (6830239400, 291479ms)',
    slotMs: 283_000,
    durationMs: null,
    referenceDurationMs: 291_479,
  },
  {
    id: 'hr-l10',
    code: 'L10',
    kind: 'L',
    title: '元旦之前 · 给它一个职务',
    subtitle: '串词 · 尾声回收',
    stationTime: '23:56:14',
    startMs: sec(56, 14),
    endMs: sec(56, 51),
    teaser: '星星还在。它换了一个位置，往后只要唱针落下，就看得见它在动。',
    spokenLines: [
      '你还在啊。正好，报告一下那三毫米的处理结果。',
      '我把星星夹在唱机防尘盖的边上了。',
      '这样坐在椅子里，不用站起来，看星星抬没抬头，就知道盖子关好了没有。',
      '法洁欧已经把它登记成了，嗯……盖板开合指示器。',
      '那元旦过完也不用收了。',
      '要是你那边还有一盏舍不得摘的灯，想想看，给它安排个什么职务？',
      '我先不说话了。',
    ],
  },
  {
    id: 'hr-b02',
    code: 'B02',
    kind: 'B',
    title: '第四拍 · 木',
    subtitle: '台标',
    stationTime: '23:56:51',
    startMs: sec(56, 51),
    endMs: sec(56, 57),
    arrangementNote: '低八度软槌木片，三音空一拍，落在合上木盖的轻响。与瓷版同节奏不同材质。',
  },
  {
    id: 'hr-m14',
    code: 'M14',
    kind: 'M',
    title: '指示星',
    subtitle: '本台原创工作名',
    stationTime: '23:56:57',
    startMs: sec(56, 57),
    endMs: sec(60, 0),
    credit: '本台原创工作名',
    arrangementNote: '无鼓，回收开场 E、F♯ 两个音，玻璃换成低八度钢琴',
    slotMs: 183_000,
    durationMs: null,
  },
];

// Speech end offsets (relative to card start) for cards with music-under-speech
const SPEECH_END_OVERRIDES: Record<string, number> = {
  'hr-s01': 23_000,
  'hr-l01': 31_000,
  'hr-l02': 34_000,
  'hr-l04': 39_000,
  'hr-l05': 25_000,
  'hr-l06': 29_000,
  'hr-l07': 37_000,
  'hr-p02': 75_000,
  'hr-l08': 33_000,
};

function buildHourCaptions(): CaptionCue[] {
  const result: CaptionCue[] = [];

  for (const ev of HOUR_20261229_EVENTS) {
    // Reuse exact sample timecodes inside 765000–855000ms (L03 & P01)
    if (ev.id === 'hr-l03' || ev.id === 'hr-p01') {
      continue;
    }
    if (!ev.spokenLines || ev.spokenLines.length === 0) {
      continue;
    }
    const speechEndMs = SPEECH_END_OVERRIDES[ev.id]
      ? ev.startMs + SPEECH_END_OVERRIDES[ev.id]
      : ev.endMs - 300;
    result.push(...buildSpokenCaptions(ev.id, ev.startMs, speechEndMs, ev.spokenLines));
  }

  // Insert exact 90s sample captions shifted by +765000ms
  const sampleEventMap: Record<string, string> = {
    'smp-l03': 'hr-l03',
    'smp-p01': 'hr-p01',
  };
  for (const cue of SAMPLE_90S_CAPTIONS) {
    result.push({
      id: cue.id.replace(/^smp-/, 'hr-smp-'),
      eventId: sampleEventMap[cue.eventId] ?? 'hr-p01',
      startMs: cue.startMs + SAMPLE_90S_OFFSET_IN_HOUR_MS,
      spokenEndMs: cue.spokenEndMs + SAMPLE_90S_OFFSET_IN_HOUR_MS,
      hideMs: cue.hideMs + SAMPLE_90S_OFFSET_IN_HOUR_MS,
      text: cue.text,
    });
  }

  return result.sort((a, b) => a.startMs - b.startMs);
}

const NINE_OVERLAPS: MusicOverlapSpec[] = [
  { eventId: 'hr-s01', eventStartMs: sec(0, 0), trackTitle: '低温玻璃', fadeStartSec: 16, underVoiceSec: 20, speechEndSec: 23, normalSec: 25, leadSec: 27 },
  { eventId: 'hr-l01', eventStartMs: sec(4, 12), trackTitle: '第一号吉姆诺佩迪', fadeStartSec: 25, underVoiceSec: 28, speechEndSec: 31, normalSec: 32.6, leadSec: 34 },
  { eventId: 'hr-l02', eventStartMs: sec(8, 12), trackTitle: '窗上的六角星', fadeStartSec: 27, underVoiceSec: 31, speechEndSec: 34, normalSec: 36, leadSec: 38 },
  { eventId: 'hr-l04', eventStartMs: sec(21, 26), trackTitle: '绒面与黄铜', fadeStartSec: 34, underVoiceSec: 37, speechEndSec: 39, normalSec: 41, leadSec: 42 },
  { eventId: 'hr-l05', eventStartMs: sec(25, 54), trackTitle: '《四季》十二月', fadeStartSec: 19, underVoiceSec: 22, speechEndSec: 25, normalSec: 27, leadSec: 28 },
  { eventId: 'hr-l06', eventStartMs: sec(30, 0), trackTitle: '能看见海的街道', fadeStartSec: 22, underVoiceSec: 26, speechEndSec: 29, normalSec: 31, leadSec: 32 },
  { eventId: 'hr-l07', eventStartMs: sec(37, 44), trackTitle: '西西里舞曲', fadeStartSec: 31, underVoiceSec: 34, speechEndSec: 37, normalSec: 38.6, leadSec: 40 },
  { eventId: 'hr-p02', eventStartMs: sec(42, 12), trackTitle: '温室最短的一天', fadeStartSec: 67, underVoiceSec: 71, speechEndSec: 75, normalSec: 76.8, leadSec: 78 },
  { eventId: 'hr-l08', eventStartMs: sec(47, 6), trackTitle: '邮差停在三楼', fadeStartSec: 27, underVoiceSec: 30, speechEndSec: 33, normalSec: 35, leadSec: 36 },
];

function buildHourSoundCues(): SoundCue[] {
  const cues: SoundCue[] = [];

  for (const spec of NINE_OVERLAPS) {
    cues.push(...buildOverlapCues(spec));
  }

  // Exact sample cues shifted by +765000ms
  const sampleEventMap: Record<string, string> = {
    'smp-m03': 'hr-m03',
    'smp-l03': 'hr-l03',
    'smp-p01': 'hr-p01',
    'smp-b01': 'hr-b01',
    'smp-m04': 'hr-m04',
  };
  for (const s of SAMPLE_90S_SOUND_CUES) {
    cues.push({
      id: s.id.replace(/^smp-/, 'hr-smp-'),
      eventId: sampleEventMap[s.eventId] ?? 'hr-p01',
      startMs: s.startMs + SAMPLE_90S_OFFSET_IN_HOUR_MS,
      endMs: s.endMs + SAMPLE_90S_OFFSET_IN_HOUR_MS,
      label: s.label,
      kind: s.kind,
    });
  }

  // B02 第四拍 · 木 (23:56:51 = 3411000ms)
  const b02Base = sec(56, 51);
  cues.push(
    { id: 'hr-b02-s1', eventId: 'hr-b02', startMs: b02Base, endMs: b02Base + 500, label: '木片 · 一', kind: 'stinger' },
    { id: 'hr-b02-s2', eventId: 'hr-b02', startMs: b02Base + 600, endMs: b02Base + 1100, label: '木片 · 二', kind: 'stinger' },
    { id: 'hr-b02-s3', eventId: 'hr-b02', startMs: b02Base + 1200, endMs: b02Base + 1700, label: '木片 · 三', kind: 'stinger' },
    { id: 'hr-b02-s4', eventId: 'hr-b02', startMs: b02Base + 3000, endMs: b02Base + 4200, label: '合上木盖', kind: 'stinger' }
  );

  return cues.sort((a, b) => a.startMs - b.startMs);
}

export const HOUR_20261229_CAPTIONS: CaptionCue[] = buildHourCaptions();
export const HOUR_20261229_SOUND_CUES: SoundCue[] = buildHourSoundCues();

export const HOUR_20261229_DATASET: ProgrammeDataset = {
  mode: 'hour-20261229',
  namespace: 'hr',
  title: '12 月 29 日 · 年末编排',
  subtitle: '《那颗星先别摘》 · 23:00:00 – 次日 00:00:00',
  badge: '整小时文字模式',
  durationMs: 3_600_000,
  startClockSeconds: 23 * 3600, // 23:00:00 UTC+8
  segmentBoundariesMs: [...HOUR_20261229_EVENTS.map((e) => e.startMs), 3_600_000],
  events: HOUR_20261229_EVENTS,
  captions: HOUR_20261229_CAPTIONS,
  soundCues: HOUR_20261229_SOUND_CUES,
};
