"""B.foo 속성 접근 cross-module 추적 데모.

`from . import backend` 로 모듈 별칭을 들이고 `backend.<attr>` 접근을 backend의
cfg 정의 조건과 대조한다.
"""

from . import backend


def use():
    return backend.posix_api()    # BUG: not(unix)에서 backend.posix_api 없음 → YCF002(attr)


def safe():
    return backend.always_here()  # 무조건 정의 → 안전
