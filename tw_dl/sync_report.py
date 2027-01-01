# -*- coding: utf-8 -*-
# 增量拉取的结构化结果(事件缝的另一半)
#
# 以前 sync() 只返回 bool changed(「有没有用户成功建基线」),界面层想显示
# 「谁成功了 / 谁被跳过 / 谁失败 / 配额花了多少」只能去解析 print 或重读状态文件。
# 现在 sync() 返回 SyncReport:纯数据、无副作用、可直接 JSON 序列化,
# 渲染层(仪表盘 / TUI / Web)与业务逻辑彻底解耦。
from dataclasses import asdict, dataclass, field

from .progress import EventCollector, RunStats


@dataclass
class UserOutcome:
    """单个用户的处理结果。

    bucket:所属结果桶 —— 'baselined'/'pulled'/'skipped'/'inactive'/'failed'/'pending'。
           与 SyncReport 的六个列表一一对应,渲染层按桶分组显示。
    status:细分状态 —— 'done'/'skipped'/'suspended'/'not_found'/'protected'/'rate_limit'/'auth'/
           'structure'/'error'/'aborted'。同一桶内可能有多种 status(例如 failed 桶里
           既有单个用户的结构异常,也有整轮的配额耗尽),需要区分时读它。
    """
    user: str = ''
    bucket: str = ''
    status: str = ''
    detail: str = ''      # 人类可读原因
    api_calls: int = 0    # 该用户消耗的 API 次数(≈配额)
    downloaded: int = 0   # 该用户本次落盘文件数
    cached: int = 0       # 命中下载缓存跳过的文件数
    deduped: int = 0      # 内容去重丢弃的文件数
    filtered: int = 0     # 按规则过滤跳过的文件数
    failed: int = 0       # 下载失败的文件数
    bytes_downloaded: int = 0  # 本次落盘总字节数
    elapsed: float = 0.0  # 该用户耗时(秒)

    def as_dict(self):
        d = asdict(self)
        d['elapsed'] = round(self.elapsed, 2)
        return d


# UserEvent.status → 结果桶。注意 status='done' 时无法从事件本身判断是 baselined 还是
# pulled(侦测器给不出媒体 ID 时也是 done),故这两个桶由 sync() 显式指定,不在此表内。
_BUCKET_BY_STATUS = {
    'skipped': 'skipped',
    'suspended': 'inactive',
    'not_found': 'inactive',
    'protected': 'inactive',      # 私密账号,登录的账号没关注它:看不到内容
    'rate_limit': 'failed',
    'auth': 'failed',
    'structure': 'failed',
    'error': 'failed',
    'aborted': 'failed',
}


@dataclass
class SyncReport:
    """一次 sync 的完整结果。bool(report) 保持旧语义:有用户成功建基线即为真。"""
    users_total: int = 0
    baselined: list = field(default_factory=list)     # 成功建基线的用户(状态已前进)
    pulled: list = field(default_factory=list)        # 实际执行了拉取的用户(含未建基线)
    skipped: list = field(default_factory=list)       # 判定无变化而跳过
    inactive: list = field(default_factory=list)      # 封号/注销/私密看不到(已登记)
    failed: list = field(default_factory=list)        # 拉取失败(配额/结构/异常)
    pending: list = field(default_factory=list)       # 因全局失败(配额/认证)提前退出,本轮没轮到
    outcomes: list = field(default_factory=list)      # [UserOutcome, ...] 逐用户明细
    stats: RunStats = field(default_factory=RunStats)  # 汇总计数
    aborted: bool = False                             # 是否因配额/认证提前退出
    abort_reason: str = ''                            # 提前退出的原因

    def __bool__(self):
        """兼容旧接口:旧 sync() 返回 changed(是否有用户成功建基线)"""
        return bool(self.baselined)

    def of(self, bucket):
        """按结果桶取 UserOutcome 明细(baselined/pulled/skipped/inactive/failed/pending)。
        要按细分状态筛(如只看 rate_limit)用 of_status()。"""
        return [o for o in self.outcomes if o.bucket == bucket]

    def of_status(self, status):
        """按细分状态取明细(如 'rate_limit'/'structure')"""
        return [o for o in self.outcomes if o.status == status]

    @property
    def ok(self):
        """本轮是否一切正常(无失败、无跳过、无提前退出)"""
        return not (self.failed or self.skipped or self.pending or self.aborted)

    def as_dict(self):
        """扁平可序列化形式(给 JSONL / Web / 测试用)"""
        return {
            'users_total': self.users_total,
            'baselined': list(self.baselined),
            'pulled': list(self.pulled),
            'skipped': list(self.skipped),
            'inactive': list(self.inactive),
            'failed': list(self.failed),
            'pending': list(self.pending),
            'aborted': self.aborted,
            'abort_reason': self.abort_reason,
            'stats': self.stats.as_dict(),
            'outcomes': [o.as_dict() for o in self.outcomes],
        }


class ReportCollector(EventCollector):
    """sync 用的 sink:除了收集原始事件,还把 UserEvent 归并成逐用户明细。
    这样界面层既能订阅细粒度事件(媒体级),也能直接拿最终汇总。

    归并规则:同一用户先收到 'start'(无统计量),再收到一条终态事件。
    **终态事件是权威的** —— 它的 api_calls/downloaded 直接覆盖,不做 max():
    否则「拉取成功(9 次调用)之后又失败(1 次)」会被算成 9/4,与用户实际看到的不符。
    """

    def __init__(self, limit=None):
        super().__init__(limit=limit)
        self.outcomes = {}       # user -> UserOutcome(终态那条)

    def __call__(self, event):
        super().__call__(event)
        if getattr(event, 'kind', '') != 'user':
            return
        status = event.status
        if status == 'start':
            bucket = 'pending'          # 进行中,还没进任何结果桶
        else:
            bucket = _BUCKET_BY_STATUS.get(status, 'failed')   # 未知状态归 failed,不静默丢失
        self.outcomes[event.screen_name] = UserOutcome(
            user=event.screen_name,
            bucket=bucket,
            status=status,
            detail=event.detail,
            api_calls=event.api_calls,
            downloaded=event.downloaded,
            cached=getattr(event, 'cached', 0),
            deduped=getattr(event, 'deduped', 0),
            filtered=getattr(event, 'filtered', 0),
            failed=getattr(event, 'failed', 0),
            bytes_downloaded=getattr(event, 'bytes_downloaded', 0),
            elapsed=event.elapsed,
        )

    def set_bucket(self, user, bucket):
        """由 sync() 显式改写桶:'done' 事件无法自证是 baselined 还是 pulled"""
        o = self.outcomes.get(user)
        if o is not None:
            o.bucket = bucket