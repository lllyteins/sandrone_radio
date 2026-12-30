"""Fresh, synthetic text only. Separate audition, timing and coverage workloads."""
import itertools
import random

LISTEN = [
    '嗯？你还真把那颗螺丝找回来了！我都准备拆掉半张桌子了。好吧，今天算你赢。',
    '雨停了。先别开窗……你听，屋檐上还剩最后几滴。刚才那一阵，倒像是给这架旧钢琴伴了个奏。',
    '刚收到一张明信片。背面只写了一句，到了，勿念。正面呢？是一整片蓝得不像话的海。',
    '有人点了 Cody Fry 的 Photograph。说是想起了第一次洗照片的那个下午。那，好好听。',
    '下一首是 Clair de Lune。灯我调暗一些，你不用说话，坐一会儿就好。',
    '等一下，别按！那可是我试了整整一个星期才调好的。啊……原来你只是，想替我把灯打开啊。',
    '这里是零七一三。离午夜还有三分钟。要是今天有件什么事没能做完，就把它写在纸上，折起来。明早的你，兴许会想出个更有趣的办法。',
    '嘘。那只总在窗台打盹的猫，今天带了个小家伙来。你看，它俩连歪脑袋的方向都一模一样。',
]

EXTRA = ['Fly Me to the Moon','Hotel California','Merry Christmas Mr. Lawrence',
         'Shape of You','Let It Be','A Thousand Years','La vie en rose','City of Stars',
         'What a Wonderful World','Yesterday Once More','Genshin Impact','Moon River']

def workload(n=256):
    openings = ['今天第一班车经过桥面的时候，','天快亮那会儿，','下午收拾工作台的时候，','上星期四，',
                '刚才换唱片的时候，','说件有点好笑的事，','昨天等雨停的时候，','茶还冒着热气呢，',
                '还记得上次我跟你说过的事吗？','哎，有件小事一直忘了告诉你。','离整点只差几分钟了。','今天的来信里提到，']
    middle = ['我在抽屉里发现了两张去年的车票。','门口那个坏了半年的铃铛，忽然响了两声。',
              '窗外的麻雀把一小段红毛线叼走了。','有个孩子送来一张自己画的星图。','巷口那间很小的书店终于重新开门了。',
              '有人在修好的八音盒上贴了朵小黄花。','隔壁的老先生居然还记得我爱吃哪种点心。',
              '有位听众把他的第一张黑胶唱片借给了我。','钟楼下面又有人开始拉小提琴了。',
              '朋友寄来一卷老录音带，里面全是海边的风。','那盏总爱闪个不停的台灯，终于肯好好亮着了。']
    endings = ['这算不算是个好兆头？','我愣了一下，然后就忍不住笑了。','你猜怎么着？我第一个就想告诉你。','嗯，先把这个小秘密放在我们这儿吧。',
               '要是你也在场，八成会笑出声来。','听完这首曲子，我想出去走一走。','难得碰上这么个好日子，下一支曲子，送给你。',
               '别急，等我把这一段放完，再慢慢跟你讲后来发生的事。','这倒让我想起你上一次的留言。你那边呢，还好吗？']
    lines = [''.join(parts) for parts in itertools.product(openings,middle,endings)]
    random.Random(7134).shuffle(lines)
    assert 0<n<=len(lines) and len(set(lines))==len(lines) and set(LISTEN).isdisjoint(lines)
    return lines[:n]

def coverage():
    return LISTEN+workload(512)+[f'接下来请听 {x}。' for x in EXTRA]
