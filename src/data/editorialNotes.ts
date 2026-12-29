import type { DailySlotPlan, EditorialNote } from '../types/radio';

export const EDITORIAL_ALTERNATE_SCRIPTS: EditorialNote[] = [
  {
    id: 'ed-1231',
    label: '12/31 另录稿',
    dateTag: '12 月 31 日',
    text: '台历的最后一张，撕不撕？刚才我已经把手伸过去了。背面有一行字，记的是那盆花第一次发芽的日子。……我换个办法。明天开始，往上面再钉一本。',
  },
  {
    id: 'ed-0101',
    label: '元旦另录稿',
    dateTag: '1 月 1 日',
    text: '新年好。刚才我特地把第一件要做的事，写成了喝咖啡。喝完了。划掉。……嗯，这一年的完成情况，暂时还挑不出什么毛病。',
  },
  {
    id: 'ed-evergreen',
    label: '常青补白',
    dateTag: '常青',
    text: '我把这段多留了一会儿。你要是正在写什么，先把这一行写完。……下一首没有人唱。包括我。',
  },
];

export const FUTURE_DAILY_SCHEDULE_PLAN: DailySlotPlan[] = [
  { time: '07:13', title: '晨间校时', note: '普通日规划 · 静态预告' },
  { time: '10:30', title: '发条诊所', note: '普通日规划 · 静态预告' },
  { time: '15:30', title: '炉边茶会', note: '普通日规划 · 静态预告' },
  { time: '19:30', title: '未经许可的来信', note: '普通日规划 · 虚构来信' },
  { time: '21:30', title: '奇械拆解漫谈', note: '普通日规划 · 静态预告' },
  { time: '23:13', title: '特别篇', note: '固定时刻 · 炉边茶会手记等' },
  { time: '周末 00:30', title: '旧档', note: '周末规划 · 静态预告' },
  { time: '01:00–07:00', title: '休眠时段', note: '不口播，仅保留低噪氛围' },
];
