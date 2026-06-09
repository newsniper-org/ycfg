"""cross-module 린트 대상 모듈 — 일부 심볼이 cfg로 조건부 정의됨."""

from ycfg import cfg


@cfg("unix")
def posix_api():
    return "posix"


def always_here():
    return "ok"
