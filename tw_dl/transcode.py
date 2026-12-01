# -*- coding: utf-8 -*-
# 存量媒体重新编码(sync_down.py compress):把已经下载的视频从 H.264 转成 AV1、把 PNG 转成无损 WebP,省磁盘。
#
# 三条底线:
#   1. 不触发重新下载 —— 下载缓存按「媒体地址」记账,文件换了编码它并不知道,也不需要知道。
#   2. 不破坏去重 —— 每个文件转之前先把原始指纹(md5 / 字节数 / 文件名)记进该用户目录的账本(originals.py),
#      下载时去重、存量去重、索引对账一律按原始指纹认它:以后博主重发同一份内容,照样判重复。
#   3. 不拿内容冒险 ——
#      - PNG → WebP 是无损的,转完逐像素核对(两边解码出的像素哈希必须相同),不同就保留原图
#      - 视频 → AV1 是有损的:转完核对帧数 / 时长 / 音轨,抽样算 VMAF(与原视频逐帧比的画质分),
#        画质不达标、或者体积没省下多少(不值得为它承担一次有损转码),都保留原文件并记下来不再重试
#      - 原文件默认不删:挪到库外的「原件暂存目录」,看过没问题再清掉;--undo 可以整个还原
#
# 外部依赖只有 ffmpeg / ffprobe(需带 libsvtav1、libwebp、libvmaf,gyan.dev 的 full 版都有)。
# 所有外部调用都收在 Tools 里,测试用替身换掉它,不需要真的去编码。
import hashlib
import json
import os
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field

from . import originals
from .dedup import is_media_file
from .library import VIDEO_EXTS, check_media_file, user_dirs
from .logger import logger

TMP_PREFIX = '_tc_'     # 转码中的临时文件:<用户目录>/_tc_<随机>.tmp。
#   必须以 .tmp 结尾(autoSync 找「最新文件」时会跳过、去重不把它当媒体),
#   又不能含 -img / -vid(否则同步开始时会被当成「没下完的半截媒体」清掉)。
PNG_SIG = b'\x89PNG\r\n\x1a\n'


class ToolError(Exception):
    """ffmpeg / ffprobe 调用失败,或者机器上没有它们"""


@dataclass
class Settings:
    """转什么、怎么转、什么情况下保留原文件。默认值来自对真实库的抽样实测(见 README「压缩存量媒体」)。"""
    videos: bool = True
    images: bool = True
    # --- 视频 ---
    preset: int = 6                 # SVT-AV1 预设:数字越小越慢、同画质下文件越小
    crf: int = 28                   # 画质档:数字越大文件越小、画质越低。实测 28 时 VMAF 多在 93~99;
    #                                 34 能再小三分之一,但 4K 片段的 VMAF 中位掉到 91.7,多数过不了下面的画质把关
    min_short_side: int = 1440      # 只转短边不低于这个像素数的视频,默认只碰 4K 这一档(占视频总体积六成)。
    #                                 实测 1080p 在 CRF 28 下只小 30%(五个样本三个没小到 75% 以下),
    #                                 720p 的源码率只有 1 Mbps 上下,转成 AV1 反而会变大
    min_mbps: float = 0.0           # 只转视频码率不低于这个值的(Mbps);0 = 不限
    min_vmaf: float = 93.0          # 抽样 VMAF 均值低于它 → 保留原文件
    min_vmaf_low: float = 85.0      # 最差的 1% 帧低于它 → 保留原文件(防止个别片段糊掉而均值看不出来)
    max_ratio: float = 0.75         # 转出来的文件超过原文件的这个比例 → 不值得,保留原文件
    # --- 图片 ---
    webp_method: int = 4            # libwebp 无损压缩档(0-6);6 再小 2% 左右,但慢好几倍
    webp_effort: int = 75           # libwebp 无损 effort(0-100)
    image_max_ratio: float = 0.95   # 无损转完还不小于原图的 95% → 不折腾,保留原图
    # --- 通用 ---
    min_bytes: int = 0              # 只处理不小于这个字节数的文件
    workers: int = 4                # 同时转几个视频
    image_workers: int = 4          # 同时转几张图片。曾经是 32:每张图都要读原图、写新图、账本落盘(fsync),
    #                                 实测 32 路并发加上同时在跑的下载,把 USB 硬盘盒压到掉线(三个盘一起消失)
    originals_dir: str = ''         # 原件暂存目录;空 = <库目录>_originals(与库同一个盘,挪过去不费时间)
    delete_originals: bool = False  # True = 不暂存,转完直接删原件(不可还原)

    def video_params(self):
        """写进账本的参数标识:参数变了,以前「试过保留原样」的文件值得重新评估"""
        return (f'av1 svt p{self.preset} crf{self.crf} vmaf>={self.min_vmaf:g}/{self.min_vmaf_low:g} '
                f'ratio<={self.max_ratio:g} side>={self.min_short_side} mbps>={self.min_mbps:g}')

    def image_params(self):
        return f'webp lossless m{self.webp_method} q{self.webp_effort} ratio<={self.image_max_ratio:g}'


@dataclass
class Result:
    user: str
    name: str
    kind: str               # 'video' / 'image'
    status: str             # 'converted' / 'kept' / 'failed' / 'skipped'
    why: str = ''
    before: int = 0         # 原文件字节数
    after: int = 0          # 转换后字节数(converted 时)
    new_name: str = ''      # 转换后的文件名(图片会换扩展名)
    vmaf: float = 0.0
    seconds: float = 0.0


@dataclass
class Totals:
    results: list = field(default_factory=list)

    def of(self, status):
        return [r for r in self.results if r.status == status]

    @property
    def saved(self):
        return sum(r.before - r.after for r in self.of('converted'))


# ---------- 外部工具 ----------

class Tools:
    """对 ffmpeg / ffprobe 的全部调用。测试里用替身换掉。"""

    def __init__(self, threads=None):
        self.ffmpeg = shutil.which('ffmpeg')
        self.ffprobe = shutil.which('ffprobe')
        self.threads = threads or os.cpu_count() or 4

    def available(self):
        """缺什么 → 说明文字;都齐了返回 None"""
        if not self.ffmpeg or not self.ffprobe:
            return '找不到 ffmpeg / ffprobe(需要装好并加进 PATH)'
        try:
            out = subprocess.run([self.ffmpeg, '-hide_banner', '-encoders'], capture_output=True, timeout=60).stdout
            flt = subprocess.run([self.ffmpeg, '-hide_banner', '-filters'], capture_output=True, timeout=60).stdout
        except (OSError, subprocess.SubprocessError) as e:
            return f'ffmpeg 无法运行: {e}'
        missing = [n for n in ('libsvtav1', 'libwebp') if n.encode() not in out]
        if b'libvmaf' not in flt:
            missing.append('libvmaf')
        return f'这个 ffmpeg 缺少: {", ".join(missing)}(换成 full 版的构建)' if missing else None

    def _run(self, cmd, cwd=None, timeout=None):
        # SVT_LOG=1:SVT-AV1 自己往 stderr 打的启动信息不归 ffmpeg 的 -v error 管,不压掉的话出错时
        # 真正的报错会被埋在几十行编码器参数后面
        env = dict(os.environ, SVT_LOG='1')
        try:
            p = subprocess.run(cmd, capture_output=True, cwd=cwd, timeout=timeout, env=env)
        except (OSError, subprocess.SubprocessError) as e:
            raise ToolError(f'{os.path.basename(cmd[0])} 调用失败: {e}') from e
        if p.returncode != 0:
            lines = [ln.strip() for ln in p.stderr.decode('utf-8', 'replace').splitlines()
                     if ln.strip() and not ln.startswith('Svt[')]
            raise ToolError(' | '.join(lines[-3:])[-400:] or f'{os.path.basename(cmd[0])} 异常退出(退出码 {p.returncode})')
        return p.stdout

    def probe(self, path, count=True):
        """视频文件的基本参数 → dict(codec, width, height, fps, frames, duration, mbps, audio, audio_frames)。
        count=False:只读文件头(快),不数帧 —— frames / audio_frames 为 0。用来先筛掉分辨率不够门槛的文件:
        库里一万多个 720p 小视频,没必要为了「不转它」把每个都完整数一遍帧。"""
        out = self._run([self.ffprobe, '-v', 'error', *(['-count_packets'] if count else []), '-show_entries',
                         'stream=codec_type,codec_name,width,height,avg_frame_rate,r_frame_rate,nb_read_packets,bit_rate'
                         ':format=duration', '-of', 'json', path], timeout=600)
        try:
            data = json.loads(out.decode('utf-8', 'replace') or '{}')
        except ValueError as e:
            raise ToolError(f'ffprobe 输出解析失败: {e}') from e
        streams = data.get('streams') or []
        v = next((s for s in streams if s.get('codec_type') == 'video'), None)
        a = next((s for s in streams if s.get('codec_type') == 'audio'), None)
        if not v:
            raise ToolError('没有视频流')

        def rate(s):
            try:
                n, d = (s or '0/1').split('/')
                return float(n) / float(d) if float(d) else 0.0
            except ValueError:
                return 0.0

        def num(x):
            try:
                return float(x)
            except (TypeError, ValueError):
                return 0.0

        return {'codec': v.get('codec_name'), 'width': int(num(v.get('width'))), 'height': int(num(v.get('height'))),
                'fps': rate(v.get('avg_frame_rate')) or rate(v.get('r_frame_rate')),
                'frames': int(num(v.get('nb_read_packets'))), 'duration': num((data.get('format') or {}).get('duration')),
                'mbps': num(v.get('bit_rate')) / 1e6, 'audio': (a or {}).get('codec_name'),
                'audio_frames': int(num((a or {}).get('nb_read_packets')))}

    def encode_video(self, src, dst, settings, note):
        """H.264 → AV1(10 bit),音轨原样复制,帧与时间戳一一对应。note 写进文件的 comment 元数据
        (原始指纹再留一份在文件自己身上:账本万一丢了,还能从文件里找回来)。

        -enc_time_base demux:时间戳原样直通。ffmpeg 默认把编码器的时间基取成 1/帧率,可变帧率的视频
        (手机录屏、60fps 的短视频里很常见)每一帧的时间戳都会被取整到最近的整帧位置,实测偏差最多 8ms ——
        播放看不出来,但它让输出不再与原视频逐帧对齐:VMAF 会把错开一帧的画面拿来比,给出接近 0 的分数。
        不指定 SVT-AV1 的线程参数:它自己用满所有核;同时转几个文件由 workers 控制
        (4K 10bit 每个编码进程要吃 10GB 以上内存,内存小的机器把 workers 调低)。"""
        self._run([self.ffmpeg, '-v', 'error', '-nostdin', '-y', '-i', src, '-map', '0:v:0', '-map', '0:a?',
                   '-c:v', 'libsvtav1', '-preset', str(settings.preset), '-crf', str(settings.crf),
                   '-pix_fmt', 'yuv420p10le', '-c:a', 'copy',
                   '-fps_mode', 'passthrough', '-enc_time_base', 'demux',
                   '-map_metadata', '0', '-metadata', f'comment={note}',
                   '-movflags', '+faststart', '-f', 'mp4', dst])

    def vmaf(self, src, dst, info):
        """转码结果对原视频的 VMAF → (均值, 最差 1% 帧的分数)。
        短视频整段比(隔几帧取一帧);长视频均匀取 8 个 3 秒的窗口 —— 整段解码两遍 4K 长视频要几十分钟。"""
        graph = ('[0:v]setpts=PTS-STARTPTS,format=yuv420p10le[d];[1:v]setpts=PTS-STARTPTS,format=yuv420p10le[r];'
                 '[d][r]libvmaf=n_threads={t}:n_subsample={k}:log_fmt=json:log_path=vmaf.json')
        scores = []
        with tempfile.TemporaryDirectory(prefix='gctw_vmaf_') as work:    # 日志用相对路径:滤镜参数里写盘符要转义,绕开
            def measure(extra_in, k):
                self._run([self.ffmpeg, '-v', 'error', '-nostdin', *extra_in, '-i', dst, *extra_in, '-i', src,
                           '-lavfi', graph.format(t=min(16, self.threads), k=k), '-f', 'null', '-'], cwd=work)
                with open(os.path.join(work, 'vmaf.json'), encoding='utf-8') as f:
                    scores.extend(fr['metrics']['vmaf'] for fr in json.load(f)['frames'])

            duration = info.get('duration') or 0
            if duration <= 90:
                measure([], max(1, (info.get('frames') or 0) // 600))
            else:
                for i in range(8):
                    measure(['-ss', f'{duration * (i + 0.5) / 8:.3f}', '-t', '3'], 1)
        if not scores:
            raise ToolError('VMAF 没有算出任何帧')
        scores.sort()
        return sum(scores) / len(scores), scores[int(len(scores) * 0.01)]

    def encode_png(self, src, dst, settings):
        """PNG → 无损 WebP。必须指定 bgra:让 ffmpeg 自己挑像素格式的话可能挑成 yuv420p,那就不是无损了"""
        self._run([self.ffmpeg, '-v', 'error', '-nostdin', '-y', '-i', src, '-frames:v', '1', '-c:v', 'libwebp',
                   '-lossless', '1', '-compression_level', str(settings.webp_method),
                   '-quality', str(settings.webp_effort), '-pix_fmt', 'bgra', '-f', 'webp', dst])

    def pixel_hash(self, path):
        """图片解码成 RGBA 之后的像素哈希:两个文件的哈希相同 = 逐像素完全一致"""
        out = self._run([self.ffmpeg, '-v', 'error', '-nostdin', '-i', path, '-frames:v', '1',
                         '-pix_fmt', 'rgba', '-f', 'md5', '-'], timeout=600)
        return out.decode('ascii', 'replace').strip()


# ---------- 找出要处理的文件 ----------

def png_is_plain(path):
    """这个 PNG 是不是「只有图像数据」:8 位 RGB/RGBA,图像数据之前没有任何附加块。
    带色彩配置(iCCP / gAMA / cHRM)、调色板、透明色、16 位的都不转 —— 像素能做到一致,但这些附加信息 WebP 里
    未必留得住,丢了颜色就可能显示得不一样。实测库里 98.5% 的 PNG(按体积 99.9%)都是纯图像数据(X 重新编码过)。"""
    try:
        with open(path, 'rb') as f:
            head = f.read(33)
            if head[:8] != PNG_SIG or head[12:16] != b'IHDR':
                return False
            depth, ctype = head[24], head[25]
            if depth != 8 or ctype not in (2, 6):
                return False
            chunk = f.read(8)
            return len(chunk) == 8 and chunk[4:8] == b'IDAT'
    except OSError:
        return False


def scan(root, settings, users=None):
    """列出候选文件 → [(user, name, size, kind)],大的在前(先转大的,省空间见效最快)。
    已经转过的(账本里有、大小对得上)、用同样参数试过决定保留的,都不再列出。
    只看文件名和大小,不读文件内容;视频的分辨率 / 码率门槛到真正处理时才探测。"""
    out = []
    for user in user_dirs(root, users):
        udir = os.path.join(root, user)
        ledger = originals.load(udir)
        try:
            entries = [(e.name, e.stat().st_size) for e in os.scandir(udir) if e.is_file() and is_media_file(e.name)]
        except OSError:
            continue
        for name, size in entries:
            low = name.lower()
            kind = 'video' if low.endswith(VIDEO_EXTS) else 'image' if low.endswith('.png') else None
            if not kind or size < max(1, settings.min_bytes):
                continue
            if (kind == 'video' and not settings.videos) or (kind == 'image' and not settings.images):
                continue
            if ledger.identity(name, size):
                continue
            if ledger.was_kept(name, size, settings.video_params() if kind == 'video' else settings.image_params()):
                continue
            out.append((user, name, size, kind))
    return sorted(out, key=lambda c: -c[2])


# ---------- 处理单个文件 ----------

def _md5_and_size(path, chunk=1 << 20):
    m, n = hashlib.md5(), 0
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(chunk), b''):
            m.update(block)
            n += len(block)
    return m.hexdigest(), n


def _tmp_path(user_dir):
    return os.path.join(user_dir, f'{TMP_PREFIX}{uuid.uuid4().hex[:12]}.tmp')


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _replace(src, dst):
    """os.replace,遇到「文件被占用」稍等重试(几秒内)。目标文件此刻可能正被别人开着:
    同步进程在给它算 md5、杀毒软件在扫、或者你正好在播放器里预览它。一直占着就放弃,这个文件下次再转。"""
    for attempt in range(12):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 11:
                raise
            time.sleep(0.25 * (attempt + 1))


def holding_dir(root, settings):
    """原件暂存目录:默认是库目录旁边的 <库目录名>_originals(同一个盘,挪过去是瞬间的事)"""
    if settings.delete_originals:
        return None
    return settings.originals_dir or (os.path.normpath(root).rstrip('\\/') + '_originals')


def _stash(src, hold_root, user, name, keep_src):
    """把原文件留一份到暂存目录。keep_src=True(视频:随后原地被新文件替换)时用硬链接,
    这样库里任何时刻都有一个完整的文件;跨盘建不了硬链接就复制。keep_src=False(图片:换了名字)直接挪。"""
    if not hold_root:
        if not keep_src:
            os.remove(src)
        return
    dst_dir = os.path.join(hold_root, user)
    os.makedirs(dst_dir, exist_ok=True)
    dst = os.path.join(dst_dir, name)
    if os.path.exists(dst):
        os.remove(dst)      # 上次没做完留下的同名暂存件:以库里现在这份(仍是原件)为准
    if keep_src:
        try:
            os.link(src, dst)
        except OSError:
            shutil.copy2(src, dst)
    else:
        try:
            os.replace(src, dst)
        except OSError:
            shutil.copy2(src, dst)
            os.remove(src)


class Session:
    """一次 compress 运行。同一个用户目录的账本只有一个实例,读写都在该目录的锁里:
    几个文件并行转码时各自「读账本 → 加一条 → 写回」的话,后写的会把先写的那条冲掉 ——
    丢掉的正是某个已经转完的文件的原始指纹。"""

    def __init__(self, root, settings, tools):
        self.root, self.settings, self.tools = root, settings, tools
        self._guard = threading.Lock()
        self._ledgers = {}
        self._locks = {}

    def ledger(self, user):
        """(账本, 锁);账本读不出来时抛 LedgerError(该目录的文件一律不动)"""
        with self._guard:
            if user not in self._ledgers:
                self._ledgers[user] = originals.Ledger(os.path.join(self.root, user))
                self._locks[user] = threading.Lock()
            return self._ledgers[user], self._locks[user]

    def flush(self):
        """把攒着没写的「保留原样」决定落盘(运行结束时调用)。
        转码成功的登记是当场落盘的,不经过这里;这里攒的只是「分辨率不够门槛」这类一眼就能重新得出的结论 ——
        库里一万多个小视频,每判一个就重写一遍账本太浪费,没来得及写也只是下次再看一眼。"""
        with self._guard:
            pairs = [(self._ledgers[u], self._locks[u]) for u in self._ledgers]
        for ledger, lock in pairs:
            with lock:
                try:
                    ledger.save()
                except (OSError, originals.LedgerError) as e:
                    logger.warning(f'账本写入失败 {ledger.path}: {e}')


def convert_video(session, user, name):
    """处理一个视频 → Result"""
    root, settings, tools = session.root, session.settings, session.tools
    ledger, lock = session.ledger(user)
    udir = os.path.join(root, user)
    src = os.path.join(udir, name)
    params = settings.video_params()
    t0 = time.perf_counter()
    res = Result(user, name, 'video', 'kept')

    def keep(why, md5=None, save=True, **extra):
        res.status, res.why, res.seconds = 'kept', why, time.perf_counter() - t0
        with lock:
            ledger.keep(name, md5, res.before, why, params, **extra)
            if save:
                ledger.save()
        return res

    stat0 = os.stat(src)
    res.before = stat0.st_size
    if check_media_file(src, res.before) is not None:
        res.status, res.why = 'skipped', '文件本身是坏的(先用 fsck 处理)'
        return res
    # 先只读文件头筛一遍(见 Tools.probe);这几类结论攒到运行结束再落盘(见 Session.flush)
    info = tools.probe(src, count=False)
    if info['codec'] != 'h264':
        return keep(f'已经是 {info["codec"]} 编码', save=False)
    if min(info['width'], info['height']) < settings.min_short_side:
        return keep(f'分辨率 {info["width"]}x{info["height"]} 低于门槛', save=False)
    if settings.min_mbps and info['mbps'] < settings.min_mbps:
        return keep(f'码率 {info["mbps"]:.2f} Mbps 低于门槛', save=False)
    info = tools.probe(src)
    md5, size = _md5_and_size(src)
    tmp = _tmp_path(udir)
    try:
        tools.encode_video(src, tmp, settings, f'gcTwitterDL original md5={md5} size={size}')
        out = tools.probe(tmp)
        problem = None
        if out['codec'] != 'av1' or (out['width'], out['height']) != (info['width'], info['height']):
            problem = '输出的编码/分辨率不对'
        elif out['frames'] != info['frames']:
            problem = f'帧数不一致({info["frames"]} → {out["frames"]})'
        elif abs(out['duration'] - info['duration']) > max(0.1, 2 / max(1.0, info['fps'])):
            problem = f'时长不一致({info["duration"]:.2f}s → {out["duration"]:.2f}s)'
        elif out['audio_frames'] != info['audio_frames']:
            problem = '音轨没有完整复制'
        if problem:
            return keep(f'校验没通过: {problem}', md5)
        res.after = os.path.getsize(tmp)
        if res.after > size * settings.max_ratio:
            return keep(f'只小了 {1 - res.after / size:.0%},不值得', md5, ratio=round(res.after / size, 3))
        mean, low = tools.vmaf(src, tmp, info)
        res.vmaf = round(mean, 1)
        if mean < settings.min_vmaf or low < settings.min_vmaf_low:
            return keep(f'画质不达标(VMAF 均值 {mean:.1f},最差 1% {low:.1f})', md5, vmaf=round(mean, 1), vmaf_low=round(low, 1))
        # 提交:先记账并落盘,再替换(顺序见 Ledger.record)
        stat = os.stat(src)
        if (stat.st_size, stat.st_mtime_ns) != (stat0.st_size, stat0.st_mtime_ns):
            res.status, res.why = 'skipped', '转码期间原文件被改动了(同步正在重下它?),这次不动'
            return res
        with lock:
            ledger.record(name, md5, size, name, res.after, 'av1', params, vmaf=round(mean, 1), vmaf_low=round(low, 1))
            ledger.save()
        _stash(src, holding_dir(root, settings), user, name, keep_src=True)
        _replace(tmp, src)
        os.utime(src, (stat.st_atime, stat.st_mtime))       # 保留原来的修改时间:按日期排序/备份工具不受影响
        res.status, res.new_name, res.seconds = 'converted', name, time.perf_counter() - t0
        return res
    finally:
        _remove(tmp)


def convert_image(session, user, name):
    """处理一个 PNG → Result(成功时文件改名为 .webp,返回的 new_name 是新名字)"""
    root, settings, tools = session.root, session.settings, session.tools
    ledger, lock = session.ledger(user)
    udir = os.path.join(root, user)
    src = os.path.join(udir, name)
    params = settings.image_params()
    t0 = time.perf_counter()
    res = Result(user, name, 'image', 'kept')

    def keep(why, md5=None):
        res.status, res.why, res.seconds = 'kept', why, time.perf_counter() - t0
        with lock:
            ledger.keep(name, md5, res.before, why, params)
            ledger.save()
        return res

    res.before = os.path.getsize(src)
    if check_media_file(src, res.before) is not None:
        res.status, res.why = 'skipped', '文件本身是坏的(先用 fsck 处理)'
        return res
    new_name = os.path.splitext(name)[0] + '.webp'
    dst = os.path.join(udir, new_name)
    if os.path.exists(dst):
        res.status, res.why = 'skipped', f'{new_name} 已经存在'
        return res
    if not png_is_plain(src):
        return keep('带色彩配置/调色板/透明色等附加信息,或不是 8 位色')
    md5, size = _md5_and_size(src)
    tmp = _tmp_path(udir)
    try:
        tools.encode_png(src, tmp, settings)
        res.after = os.path.getsize(tmp)
        if res.after > size * settings.image_max_ratio:
            return keep(f'只小了 {1 - res.after / size:.0%},不值得', md5)
        if tools.pixel_hash(src) != tools.pixel_hash(tmp):
            return keep('转换后像素不完全一致', md5)
        stat = os.stat(src)
        with lock:
            ledger.record(new_name, md5, size, name, res.after, 'webp-lossless', params)
            ledger.save()
        _replace(tmp, dst)
        os.utime(dst, (stat.st_atime, stat.st_mtime))
        _stash(src, holding_dir(root, settings), user, name, keep_src=False)
        res.status, res.new_name, res.seconds = 'converted', new_name, time.perf_counter() - t0
        return res
    finally:
        _remove(tmp)


def cleanup(root, users=None, settings=None):
    """收拾上次被打断留下的东西 → (清掉的临时文件数, 补做完的改名数)。
    - _tc_*.tmp:转到一半的输出
    - 图片转完、原图还没来得及挪走(两个文件并存):原图内容与账本对得上就把它挪进暂存目录
      (settings 没给、或设了 delete_originals 时是删掉),完成那一步"""
    removed = finished = 0
    hold_root = holding_dir(root, settings) if settings is not None else None
    for user in user_dirs(root, users):
        udir = os.path.join(root, user)
        try:
            names = set(os.listdir(udir))
        except OSError:
            continue
        for n in names:
            if n.startswith(TMP_PREFIX) and n.endswith('.tmp'):
                _remove(os.path.join(udir, n))
                removed += 1
        ledger = originals.load(udir)
        for new_name, entry in list(ledger.files.items()):
            old = entry.get('name')
            if not old or old == new_name or old not in names or new_name not in names:
                continue
            try:
                if (ledger.identity(new_name, os.path.getsize(os.path.join(udir, new_name)))
                        and _md5_and_size(os.path.join(udir, old)) == (entry['md5'], entry['size'])):
                    _stash(os.path.join(udir, old), hold_root, user, old, keep_src=False)
                    finished += 1
            except OSError as e:
                logger.warning(f'收尾失败 {user}/{old}: {e}')
    return removed, finished


def convert_one(session, user, name, kind):
    """处理一个文件(线程池里跑):任何异常都变成 failed 结果,不影响别的文件。
    账本读不出来(LedgerError)也在这里变成 failed —— 该目录的文件一律不动。"""
    try:
        return (convert_video if kind == 'video' else convert_image)(session, user, name)
    except (ToolError, OSError, originals.LedgerError, struct.error, ValueError) as e:
        return Result(user, name, kind, 'failed', why=str(e)[-300:])


LOCK_FILENAME = '_compress.lock'


class RunLock:
    """库根目录下的锁文件:同一时间只允许一个 compress 在跑。
    两个进程各自拿着一份账本往回写,后写的会冲掉先写的(见 Session)。"""

    def __init__(self, root):
        self.path = os.path.join(root, LOCK_FILENAME)
        self.held = False

    def __enter__(self):
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            raise ToolError(f'另一个 compress 正在运行;如果确认没有(上次异常退出),删掉 {self.path} 再试') from None
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(f'pid={os.getpid()} started={time.strftime("%Y-%m-%d %H:%M:%S")}\n')
        self.held = True
        return self

    def __exit__(self, *exc):
        if self.held:
            _remove(self.path)
        return False


def undo(root, settings, users=None):
    """把暂存目录里的原件放回库里,撤销转码 → (还原的文件数, 没找到原件的文件数, {user: {现名: 原名}})。
    只能撤销原件还在暂存目录里的(--delete-originals 转的、或暂存目录已经清掉的,撤不了)。
    最后一项是改回了扩展名的图片,调用方据此把去重索引里的文件名改回去。"""
    hold_root = holding_dir(root, settings)
    restored = missing = 0
    renames = {}
    for user in user_dirs(root, users):
        udir = os.path.join(root, user)
        ledger = originals.Ledger(udir)
        for cur, entry in list(ledger.files.items()):
            old = entry.get('name') or cur
            held = os.path.join(hold_root, user, old) if hold_root else None
            if not held or not os.path.exists(held):
                missing += 1
                continue
            try:
                if os.path.getsize(held) != entry.get('size'):
                    missing += 1
                    continue
                target = os.path.join(udir, old)
                try:
                    os.replace(held, target)
                except OSError:
                    shutil.copy2(held, target)
                    os.remove(held)
                if cur != old:
                    _remove(os.path.join(udir, cur))
                    renames.setdefault(user, {})[cur] = old
                ledger.forget(cur)
                restored += 1
            except OSError as e:
                logger.warning(f'还原失败 {user}/{old}: {e}')
                missing += 1
        ledger.save()
    return restored, missing, renames
