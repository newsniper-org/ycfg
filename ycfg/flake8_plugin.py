"""flake8 플러그인 — cfg로 잘려나갈 수 있는 참조/임포트를 보고.

flake8이 entry point(`flake8.extension` 그룹, 코드 접두사 `YCF`)로 이 클래스를
찾아 파일마다 `Plugin(tree, filename)`을 만들고 `run()`을 호출한다. flake8 자체를
import하지 않으므로 ycfg의 런타임 의존성은 여전히 0이다.

주의: 이 플러그인은 **ruff에서 그대로 쓸 수 없다**. ruff는 Python 플러그인 API가
없고 룰을 Rust로 재구현하기 때문이다. ruff 사용자는 독립 실행 `ycfg-lint`(동일한
진단을 ruff 형식으로 출력) + pre-commit 훅으로 통합하고, `# noqa: YCF00x`를 ruff가
존중하도록 `[tool.ruff.lint] external = ["YCF"]`를 설정한다. 자세한 건 README 참고.
"""

from .lint import _Analyzer, _default_roots, _env_setup, load_setup

try:  # 설치돼 있으면 배포 버전을, 아니면 폴백
    from importlib.metadata import PackageNotFoundError, version

    try:
        __version__ = version("ycfg")
    except PackageNotFoundError:
        __version__ = "0+unknown"
except Exception:  # pragma: no cover
    __version__ = "0+unknown"

_STDIN = {"-", "stdin", "<stdin>"}


class Plugin:
    name = "ycfg"
    version = __version__
    _setup_modules = []  # parse_options에서 채워짐(--ycfg-setup / setup.cfg)

    # flake8 옵션 등록 — feature 그룹 선언을 주입하는 통로(그룹 배타 정밀도↑).
    @classmethod
    def add_options(cls, option_manager):
        option_manager.add_option(
            "--ycfg-setup", comma_separated_list=True, parse_from_config=True,
            default="", help="검사 전에 import할 모듈들(register_feature_group 등). "
                             "setup.cfg의 [flake8] ycfg-setup 으로도 설정 가능.",
        )

    @classmethod
    def parse_options(cls, options):
        cls._setup_modules = list(getattr(options, "ycfg_setup", []) or [])

    def __init__(self, tree, filename):
        self._tree = tree
        self._filename = filename
        load_setup(list(type(self)._setup_modules) + _env_setup())

    def run(self):
        # stdin이면 cross-module 해석 불가 → intra-module만(roots 비움).
        roots = [] if self._filename in _STDIN else _default_roots([self._filename])
        for f in _Analyzer(roots).lint_tree(self._tree, self._filename):
            # flake8 규약: (line, col, "CODE message", type) — col은 0-기반을 그대로.
            yield f.lineno, f.col, f"{f.code} {f.message()}", type(self)
