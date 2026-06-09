"""Tier C 데모 — 이 모듈은 ycfg.install("app") 이후에만 import 가능하다.

아래 `with cfg('not(unix)'): return 5` 는 모듈 스코프의 return이라 스트리핑이
없으면 compile 단계에서 SyntaxError가 난다. unix 머신에서 not(unix)=거짓이므로
AST에서 통째로 삭제 → 컴파일조차 되지 않음 → import 성공.
이것이 "잘려나간 코드는 의미적으로 유효할 필요가 없다"의 증명이다.
"""

import functools

from ycfg import cfg, cfg_attr


@cfg("unix")
def only_unix():
    return "unix path"


# cfg_attr: unix면 @functools.cache 적용, 아니면 데코레이터 없음.
CALLS = {"n": 0}


@cfg_attr("unix", functools.cache)
def memoized(x):
    CALLS["n"] += 1
    return x * 2


# if cfg(...) 스트리핑: 택하지 않은 가지는 컴파일조차 안 됨.
if cfg("unix"):
    BACKEND = "posix"
else:
    BACKEND = nonexistent_symbol  # noqa: F821  unix에서 이 가지는 삭제됨


@cfg("not(unix)")
def only_non_unix():
    # 이 함수는 unix에서 정의 전체가 사라진다(이름조차 없음).
    return undefined_symbol_that_never_resolves  # noqa: F821


@cfg('feature = "fast"')
def fast_only():
    return "fast backend"


with cfg("not(unix)"):
    return 5  # 스트리핑 안 되면 SyntaxError. unix에서는 삭제됨.


with cfg("unix"):
    UNIX_CONST = 42  # 참 → with 껍데기 벗고 인라인됨


# match 암(case) 게이팅 — `case ... if cfg(...)` 거짓이면 암 삭제
def select(kind):
    match kind:
        case "x" if cfg("unix"):
            return "x-unix"
        case "x" if cfg("not(unix)"):  # unix에선 이 암 자체가 사라짐
            return "x-other"
        case _:
            return "default"


# try 본문 안의 cfg 블록 스트리핑 (+ 비면 자동 pass 보정)
def guarded():
    try:
        with cfg("not(unix)"):
            return risky_undefined()  # noqa: F821  unix에선 블록째 삭제
        with cfg("unix"):
            return "unix-try"
    except Exception:
        return "err"


# 중첩 cfg_attr — 바깥/안쪽 술어가 모두 참일 때만 속성 적용
@cfg_attr("unix", cfg_attr("any(unix, windows)", functools.cache))
def nested(x):
    return x
