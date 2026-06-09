"""cross-module 소비자 — backend의 cfg 심볼을 가드 없이 임포트(BUG)."""

# BUG: posix_api는 backend에서 @cfg("unix") — not(unix)에서 이 임포트가 실패할 수 있음.
from .backend import always_here, posix_api


def use():
    return posix_api() + always_here()
