
# -*- coding: utf-8 -*-
from tw_dl.progress import RunStats


class User_info():
    def __init__(self, screen_name:str):
        self.screen_name = screen_name      #用户id( @后面的 )
        self.rest_id = None      #用户数字ID
        self.name = None         #用户昵称
        self.statuses_count = None #总推数(含转推)
        self.media_count = None  #含图片视频的推数(不含转推)

        self.save_path = None
        self.cursor = None       #下一页
        self.count = 0           #已获取计数,用于计算进度
        self.last_error = None   #最近一次失败原因:'rate_limit'/'auth'/'structure'/'error';None=未失败(供 sync_down 区分 break/continue)
        self.complete = False    #本次是否把时间线拉到了尽头(True=历史完整;False=中途结束/被中断)
        self.rescan = False     #强制全量重扫(忽略本地最新文件日期,从 1990 起)——用于补齐中断留下的历史缺口
        self.rescan_since = None  #重扫的起点(毫秒时间戳);None = 从 1990 起。只为修坏文件而重扫时设它,不必翻完整条时间线
        self.transient_failures = 0  #本次下载失败里「不是资源没了」的个数(网络/服务端问题;404/403 这类不算)
        self.retry_since = None      #本次瞬时下载失败媒体的最早日期('YYYY-MM-DD'),供下轮自动有界回溯补拉
        self.retry_since_stamp = None  #调用方(sync_down)传入的瞬时失败回溯起点(毫秒时间戳)
        self.shared_api = None       #单轮批量 sync 复用的 TwitterAPI 连接池(None = main 内部自建自销)
        self.shared_dedup = None     #单轮批量 sync 复用的去重索引会话(None = main 内部自建自销)

        # 解析状态:曾是 main.py 的模块全局,多用户并发时会互相污染 → 收到每次运行的上下文对象上
        self.start_label = True  #是否仍在目标时间范围内
        self.first_page = True   #首页提取内容时特殊处理

        # 进度事件缝(见 tw_dl/progress.py):计数与事件出口都跟着这次运行走,不再有模块全局
        self.stats = RunStats()  #本次拉取的计数
        self.on_event = None     #事件 sink(任何可调用对象);None = 只打印,零开销

        pass
