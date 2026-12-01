# -*- coding: utf-8 -*-
# 测试期间不往真实的运行日志(logs/gcTwitterDL.log)里写。
#
# 测试会故意制造大量错误/告警(模拟断网、写盘失败、封号……)。以前这些全都落进同一个滚动日志文件:
# 排查真实同步问题时,几千行 pytest 临时目录的假报错和真实记录混在一起(实测一天能多出 800+ 条 ERROR),
# 还会把真实记录从 5 个滚动文件里挤出去。控制台输出与 caplog 不受影响。
from logging.handlers import RotatingFileHandler

import pytest

from tw_dl.logger import logger


@pytest.fixture(scope='session', autouse=True)
def _no_production_log():
    handlers = [h for h in logger.handlers if isinstance(h, RotatingFileHandler)]
    for h in handlers:
        logger.removeHandler(h)
    yield
    for h in handlers:
        logger.addHandler(h)


@pytest.fixture(autouse=True)
def _no_local_video_rules(monkeypatch):
    """本机 settings.json 里配的视频规则(skip_video_rules)不带进测试。
    配置对象是全进程共用的单例,读的是这台机器的真实配置:真实配置里一加规则,
    「没配任何规则时……」这类测试的结论就变了(实测因此挂过一个)。需要规则的测试自己再设。"""
    from tw_dl.config import config
    monkeypatch.setattr(config, 'skip_video_rules', [], raising=False)
