# coding: ycfg
"""소스 코덱 방식 데모 — install() 없이 코딩 쿠키만으로 스트리핑된다.

이 파일은 'app' 패키지 밖이라 import 훅의 대상이 아니다. 그럼에도 첫 줄의
`# coding: ycfg` 덕분에 표준 import 과정에서 코덱을 거쳐 스트리핑된다.
"""

import functools

from ycfg import cfg, cfg_attr


@cfg("unix")
def kept():
    return "kept by codec"


@cfg("not(unix)")
def dropped():
    return totally_undefined  # noqa: F821  unix에서 정의째 사라짐


@cfg_attr("unix", functools.cache)
def memoized(x):
    return x * 2


if cfg("not(unix)"):
    return 99  # 모듈 스코프 return: 스트리핑 안 되면 SyntaxError
else:
    VIA = "codec"

CODEC_OK = True
