"""린터 검증용 표본 — BUG 2건 + SAFE 여러 건.

`python -m ycfg.lint demo/lint_target.py`로 검사하면 BUG만 보고돼야 한다.
(상호 배타 그룹 관련 항목은 'accelerator' 그룹이 린터 프로세스에 등록돼 있어야
정밀하게 판정된다 — run_demo.py가 등록한 뒤 검사한다.)
"""

from ycfg import cfg


@cfg("unix")
def _posix_only():
    return "posix"


@cfg("not(unix)")
def _win_only():
    return "win"


# ── BUG 1: 무조건 참조 — not(unix)에서 _posix_only가 사라짐 ──────────────────
def bad_unguarded():
    return _posix_only()


# ── SAFE: 같은 cfg 가드로 감싼 참조 (양쪽 명시적 분기) ──────────────────────
def good_guarded():
    if cfg("unix"):
        return _posix_only()
    else:
        return _win_only()  # not(unix) 가지 → _win_only 존재


# ── SAFE: 바깥 함수가 같은 @cfg로 함께 잘림 ─────────────────────────────────
@cfg("unix")
def good_same_decorator():
    return _posix_only()


# ── SAFE: 동명의 로컬(파라미터)이 가림 ──────────────────────────────────────
def shadowed(_posix_only):
    return _posix_only


# ── 상호 배타 변형 ──────────────────────────────────────────────────────────
@cfg('feature = "cu126"')
def _cuda126_kernel():
    return "k126"


# ── BUG 2: cu128 컨텍스트에서 cu126 전용 심볼 참조 ──────────────────────────
def bad_wrong_variant():
    if cfg('feature = "cu128"'):
        return _cuda126_kernel()
    return None


# ── SAFE: 모든 변형에서 정의되는 심볼(정확히-하나 제약으로 오탐 없음) ────────
if cfg('feature = "cpu"'):
    def kernel():
        return "cpu"
elif cfg('feature = "cu126"'):
    def kernel():
        return "cu126"
elif cfg('feature = "cu128"'):
    def kernel():
        return "cu128"
elif cfg('feature = "cu130"'):
    def kernel():
        return "cu130"


def uses_kernel():
    return kernel()  # 어느 변형에서도 정의됨 → 경고 없음
