"""활성 cfg 집합 싱글턴(지연 빌드).

feature를 register_feature/load_features_from_distribution 로 등록한 뒤 처음
cfg를 평가할 때 한 번 빌드된다. 등록을 나중에 바꿨다면 `rebuild()`로 무효화한다.
"""

_active = None


def active():
    global _active
    if _active is None:
        _active = _build()
    return _active


def rebuild() -> None:
    """다음 active() 호출 때 다시 빌드되도록 캐시를 비운다."""
    global _active
    _active = None


def _build():
    from ._cfgset import platform_cfgs
    from ._features import resolve_active

    cs = platform_cfgs()
    features, groups = resolve_active()
    for feat in features:
        cs.add_pair("feature", feat)
    for key, value in groups.items():  # 그룹은 enum 스타일 키로도 노출
        cs.add_pair(key, value)
    return cs
