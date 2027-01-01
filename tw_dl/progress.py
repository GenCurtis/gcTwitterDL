# -*- coding: utf-8 -*-
# 事件缝:渲染层无关的结构化进度出口(零第三方依赖)。
#
# 以前进度只有两个来源:main.py 的模块级全局计数器(request_count / down_count)、
# 以及 stdout 的 print 文本。任何界面层(仪表盘 / 全屏 TUI / Web 面板)想显示进度,
# 都只能去猜 stdout 或读全局变量 —— 既与业务逻辑耦合,也无法在并发场景下使用
# (全局计数器分不清是哪个用户的、模块全局 start_label 在多用户并发时会互相污染)。
#
# 现在:
#   - 计数挂在每次运行的 User_info.stats 上(RunStats),随该次运行生灭,没有模块全局
#   - 下载过程通过 download_many(on_progress=...) 与 emit(ui, event) 发出结构化事件
#   - 渲染层实现一个 sink(任何可调用对象)即可订阅,与业务逻辑完全解耦
#
# 现有 print 全部保留 —— 它们就是当前的默认 sink,保证行为零变化;
# 界面层落地后再逐步把 print 换成订阅事件。
import threading
import time
from dataclasses import asdict, dataclass, field


@dataclass
class RunStats:
    """一次拉取(一个用户)的计数。挂在 User_info 上,随该次运行生灭。"""
    api_calls: int = 0          # GraphQL/API 调用次数 ≈ 配额消耗(最重要的一个数)
    media_seen: int = 0         # 解析到的媒体条目数(即使已被缓存跳过也算,见 main.py 的计数位置)
    downloaded: int = 0         # 成功落盘的文件数
    downloaded_images: int = 0  # 成功落盘的图片数
    downloaded_videos: int = 0  # 成功落盘的视频数
    bytes_downloaded: int = 0   # 成功落盘的总字节数
    cached: int = 0             # 命中下载缓存(cache_data.log)跳过的文件数
    deduped: int = 0            # 内容重复被丢弃(CSV 仍记录该推文)
    failed: int = 0             # 下载失败(已放弃)
    filtered: int = 0           # 被过滤规则跳过、根本没下载的媒体数(表情包等,见 tw_dl/filters.py)
    started_at: float = field(default_factory=time.time)
    finished_at: float = 0.0    # 0 = 未结束

    @property
    def elapsed(self):
        """已耗时(秒);未结束则按当前时刻算。started_at 未设置(0)时返回 0,
        不拿 1970 纪元当起点算出几十亿秒"""
        if not self.started_at:
            return 0.0
        return max(0.0, (self.finished_at or time.time()) - self.started_at)

    @property
    def completed(self):
        """CSV 记过一笔的媒体数 = 落盘 + 去重丢弃(等价于旧版 down_count 口径)"""
        return self.downloaded + self.deduped

    def reset(self):
        """归零并重新开始计时。复用 User_info 对象跑第二次 main() 前必须调用,
        否则计数跨轮累加、elapsed 从对象创建时刻算起。"""
        self.api_calls = 0
        self.media_seen = 0
        self.downloaded = 0
        self.downloaded_images = 0
        self.downloaded_videos = 0
        self.bytes_downloaded = 0
        self.cached = 0
        self.deduped = 0
        self.failed = 0
        self.filtered = 0
        self.started_at = time.time()
        self.finished_at = 0.0
        return self

    def merge(self, other):
        """累加另一个 RunStats(批次汇总用);返回 self 便于链式"""
        self.api_calls += other.api_calls
        self.media_seen += other.media_seen
        self.downloaded += other.downloaded
        self.downloaded_images += other.downloaded_images
        self.downloaded_videos += other.downloaded_videos
        self.bytes_downloaded += other.bytes_downloaded
        self.cached += other.cached
        self.deduped += other.deduped
        self.failed += other.failed
        self.filtered += other.filtered
        if other.finished_at:
            self.finished_at = max(self.finished_at, other.finished_at)
        return self

    def as_dict(self):
        d = asdict(self)
        d['elapsed'] = round(self.elapsed, 2)
        d['completed'] = self.completed
        return d


@dataclass
class Event:
    """事件基类:kind 作判别式,as_dict() 供后续 JSONL/Web 消费方直接序列化。"""
    kind: str = 'event'
    ts: float = field(default_factory=time.time)

    def as_dict(self):
        return asdict(self)


@dataclass
class MediaEvent(Event):
    """单个媒体文件的结果(来自 download_many 的 on_progress)。
    size 是成功下载的字节数(int),渲染层不必去字符串解析 detail。"""
    kind: str = 'media'
    screen_name: str = ''
    filename: str = ''
    status: str = ''          # 'done' / 'deduped' / 'failed'
    size: int = None          # 仅 done 时有值;0 字节文件是合法的 0
    detail: str = ''          # 失败原因等


@dataclass
class UserEvent(Event):
    """单个用户的阶段结果"""
    kind: str = 'user'
    screen_name: str = ''
    status: str = ''          # 'start'/'done'/'skipped'/'suspended'/'not_found'/'protected'/'error'/'aborted'
    detail: str = ''
    api_calls: int = 0
    downloaded: int = 0
    cached: int = 0
    deduped: int = 0
    filtered: int = 0
    failed: int = 0
    bytes_downloaded: int = 0
    elapsed: float = 0.0      # 该用户耗时(秒)


@dataclass
class RunEvent(Event):
    """整批运行的汇总(sync 结束时发一次)。
    六个计数齐全,渲染层不必再去数 SyncReport 的各个列表。"""
    kind: str = 'run'
    users_total: int = 0
    succeeded: int = 0      # 成功建基线
    pulled: int = 0         # 实际执行了拉取(含未建基线)
    skipped: int = 0        # 无变化跳过
    inactive: int = 0       # 封号/注销
    failed: int = 0
    pending: int = 0        # 未轮到(提前退出)
    stats: dict = field(default_factory=dict)


class EventCollector:
    """最简单的 sink:把事件攒进内存列表。测试、以及「先看到数据再决定上什么界面」都用它。
    带锁:将来拉取跑在工作线程、界面线程读取时,不会读到不一致的中间状态。"""

    def __init__(self, limit=None):
        self.events = []
        self.limit = limit      # 只保留最近 N 条(简易限流,替代虚拟列表)
        self._lock = threading.Lock()

    def __call__(self, event):
        with self._lock:
            self.events.append(event)
            if self.limit and len(self.events) > self.limit:
                del self.events[:len(self.events) - self.limit]

    def of(self, kind):
        with self._lock:
            return [e for e in self.events if e.kind == kind]

    def clear(self):
        with self._lock:
            self.events.clear()


def emit(ui, event):
    """从 User_info 上取 sink 发射事件;没有 sink 就静默丢弃(默认路径零开销)。
    事件处理方的异常不能影响下载主流程,故吞掉并记日志。"""
    sink = getattr(ui, 'on_event', None)
    if sink is None:
        return
    try:
        sink(event)
    except Exception as e:  # 渲染层的问题绝不能中断下载
        from .logger import logger
        logger.warning(f'事件处理方出错(已忽略): {e}')


_VIDEO_EXTS = ('.mp4', '.mov', '.webm', '.mkv', '.m4v')


def is_video_filename(filename):
    """根据落盘文件名判断是否为视频(用于统计图/视频分类)。"""
    return bool(filename) and str(filename).lower().endswith(_VIDEO_EXTS)


def format_bytes(num_bytes):
    """字节数 → 人类可读紧凑串(0B / 512B / 12.3KB / 1.4MB / 2.35GB)。"""
    size = max(0, int(num_bytes or 0))
    if size < 1024:
        return f'{size}B'
    if size < 1024 * 1024:
        return f'{size / 1024:.1f}KB'
    if size < 1024 ** 3:
        return f'{size / (1024 * 1024):.1f}MB'
    return f'{size / (1024 ** 3):.2f}GB'


def format_download_detail(stats):
    """新落盘的细粒度括号说明,如 '(2图 1视频, 18.2MB)';无明细返回空串。"""
    if stats.downloaded <= 0:
        return ''
    types = []
    if stats.downloaded_images:
        types.append(f'{stats.downloaded_images}图')
    if stats.downloaded_videos:
        types.append(f'{stats.downloaded_videos}视频')
    parts = []
    if types:
        parts.append(' '.join(types))
    if stats.bytes_downloaded > 0:
        parts.append(format_bytes(stats.bytes_downloaded))
    return f'({", ".join(parts)})' if parts else ''


def format_stats_breakdown(stats, *, kv_sep='=', item_sep=', ', download_unit='', always_show_all=False):
    """把 RunStats 格式化为清晰的控制台拆解串:
    新下载(含图/视频数与体积)始终展示;缓存跳过/去重/过滤/失败默认仅非零项展示,
    always_show_all=True 时全部展示(适合批次总汇总)。"""
    detail = format_download_detail(stats)
    parts = [f'新下载{kv_sep}{stats.downloaded}{download_unit}{detail}']
    for label, val in (
        ('缓存跳过', stats.cached),
        ('去重', stats.deduped),
        ('过滤', stats.filtered),
        ('失败', stats.failed),
    ):
        if always_show_all or val > 0:
            parts.append(f'{label}{kv_sep}{val}')
    return item_sep.join(parts)