"""린터에 feature 선언을 주입하는 setup 모듈.

    python -m ycfg.lint --setup lint_setup demo/lint_target.py

처럼 -s/--setup으로 먼저 import하면, 여기서 등록한 그룹의 상호 배타 제약이
린터 SAT에 반영되어 'accelerator' 변형 관련 오탐이 사라진다.
"""

import ycfg

ycfg.register_feature_group(
    "accelerator", ["cpu", "cu126", "cu128", "cu130"], default="cpu"
)
