"""stdlib unittest만 사용(외부 의존성 0). `python -m unittest`로 실행."""

import os
import sys
import textwrap
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import ycfg
from ycfg import all_, any_, cfg, enabled, feature, flag, not_, parse
from ycfg._cfgset import CfgSet


class TestPredicate(unittest.TestCase):
    def setUp(self):
        # unix + target_os=linux + feature=fast 인 가짜 집합
        self.cs = CfgSet(
            flags={"unix", "debug_assertions"},
            pairs={"target_os": {"linux"}, "feature": {"fast"}},
        )

    def test_flag_and_kv(self):
        self.assertTrue(flag("unix").eval(self.cs))
        self.assertFalse(flag("windows").eval(self.cs))
        self.assertTrue(feature("fast").eval(self.cs))
        self.assertFalse(feature("slow").eval(self.cs))

    def test_combinators(self):
        self.assertTrue(all_("unix", ("target_os", "linux")).eval(self.cs))
        self.assertFalse(all_("unix", "windows").eval(self.cs))
        self.assertTrue(any_("windows", "unix").eval(self.cs))
        self.assertTrue(not_("windows").eval(self.cs))

    def test_operators(self):
        self.assertTrue((flag("unix") & feature("fast")).eval(self.cs))
        self.assertTrue((flag("windows") | flag("unix")).eval(self.cs))
        self.assertTrue((~flag("windows")).eval(self.cs))

    def test_parser_roundtrip(self):
        p = parse('all(unix, not(test), any(feature = "fast", feature = "slow"))')
        self.assertTrue(p.eval(self.cs))
        # __str__가 다시 파싱 가능한 형태를 내는지
        self.assertEqual(parse(str(p)), p)

    def test_parser_errors(self):
        with self.assertRaises(SyntaxError):
            parse("all(unix")  # 괄호 미닫힘
        with self.assertRaises(SyntaxError):
            parse("target_os = unix")  # 따옴표 없는 값


class TestRuntime(unittest.TestCase):
    def test_enabled_matches_platform(self):
        # 현재 플랫폼에서 unix/windows 중 하나는 참이어야 한다.
        self.assertEqual(enabled("unix"), os.name == "posix")
        self.assertNotEqual(enabled("unix"), enabled("windows"))

    def test_cfg_as_bool(self):
        self.assertIsInstance(bool(cfg("unix")), bool)

    def test_decorator_strip(self):
        @cfg("not(all(unix, windows))")  # 항상 참(unix와 windows 동시 불가)
        def keep():
            return 1

        self.assertEqual(keep(), 1)

        @cfg("all(unix, windows)")  # 항상 거짓
        def drop():
            return 2

        with self.assertRaises(ycfg.StrippedError):
            drop()

    def test_prune_removes_poison(self):
        ns = {}
        exec("from ycfg import cfg\n@cfg('all(unix, windows)')\ndef gone():\n    pass\n", ns)
        self.assertIn("gone", ns)
        ycfg.prune(ns)
        self.assertNotIn("gone", ns)


class TestCfgAttr(unittest.TestCase):
    def test_runtime_true_applies(self):
        from ycfg import cfg_attr

        def triple(f):
            return lambda *a, **k: f(*a, **k) * 3

        @cfg_attr("any(unix, windows)", triple)  # 항상 참
        def g():
            return 2

        self.assertEqual(g(), 6)

    def test_runtime_false_skips(self):
        from ycfg import cfg_attr

        def boom(f):
            raise AssertionError("적용되면 안 됨")

        @cfg_attr("all(unix, windows)", boom)  # 항상 거짓
        def h():
            return 2

        self.assertEqual(h(), 2)


class TestHookStripping(unittest.TestCase):
    """Tier C: 컴파일 이전 AST 스트리핑 — 의미적으로 유효할 필요가 없다."""

    def _strip_and_compile(self, source):
        import ast

        from ycfg._hook import strip_tree
        from ycfg._state import active

        tree = strip_tree(ast.parse(source), active())  # _fix_empty 포함(프로덕션 경로)
        return compile(tree, "<test>", "exec")

    def test_false_block_removed_before_compile(self):
        always_false = "all(unix, windows)"
        src = textwrap.dedent(f"""
            from ycfg import cfg
            with cfg({always_false!r}):
                return 5      # 스트리핑 안 되면 SyntaxError
            X = 1
        """)
        with self.assertRaises(SyntaxError):
            compile(src, "<raw>", "exec")  # 스트리핑 전: 컴파일 불가
        ns = {}
        exec(self._strip_and_compile(src), ns)  # 스트리핑 후: 정상
        self.assertEqual(ns["X"], 1)

    def test_true_block_inlined(self):
        always_true = "any(unix, windows)"
        src = textwrap.dedent(f"""
            from ycfg import cfg
            with cfg({always_true!r}):
                Y = 7
        """)
        ns = {}
        exec(self._strip_and_compile(src), ns)
        self.assertEqual(ns["Y"], 7)

    def test_false_decorated_def_removed(self):
        src = textwrap.dedent("""
            from ycfg import cfg
            @cfg('all(unix, windows)')
            def gone():
                return 1
        """)
        ns = {}
        exec(self._strip_and_compile(src), ns)
        self.assertNotIn("gone", ns)  # 이름 자체가 없음

    def test_if_cfg_strips_untaken_branch(self):
        src = textwrap.dedent("""
            from ycfg import cfg
            if cfg('any(unix, windows)'):
                R = 'taken'
            else:
                return 1      # 안 택한 가지: 스트리핑 안 되면 SyntaxError
        """)
        with self.assertRaises(SyntaxError):
            compile(src, "<raw>", "exec")
        ns = {}
        exec(self._strip_and_compile(src), ns)
        self.assertEqual(ns["R"], "taken")

    def test_cfg_attr_true_applies(self):
        src = textwrap.dedent("""
            import functools
            @cfg_attr('any(unix, windows)', functools.cache)
            def f(x):
                return x
        """)
        ns = {}
        exec(self._strip_and_compile(src), ns)
        self.assertTrue(hasattr(ns["f"], "cache_info"))  # @functools.cache 적용됨

    def test_cfg_attr_false_drops(self):
        src = textwrap.dedent("""
            import functools
            @cfg_attr('all(unix, windows)', functools.cache)
            def f(x):
                return x
        """)
        ns = {}
        exec(self._strip_and_compile(src), ns)
        self.assertFalse(hasattr(ns["f"], "cache_info"))  # 속성 미적용

    def test_cfg_attr_multiple_and_nested(self):
        # 다중 속성 + 중첩 cfg_attr: 바깥·안쪽 모두 참일 때만 둘 다 적용
        src = textwrap.dedent("""
            import functools
            def tag_a(f): f.a = True; return f
            @cfg_attr('any(unix, windows)', tag_a,
                      cfg_attr('any(unix, windows)', functools.cache))
            def f(x):
                return x
        """)
        ns = {}
        exec(self._strip_and_compile(src), ns)
        self.assertTrue(getattr(ns["f"], "a", False))      # 다중: tag_a 적용
        self.assertTrue(hasattr(ns["f"], "cache_info"))    # 중첩: cache 적용

    def test_cfg_attr_nested_inner_false(self):
        src = textwrap.dedent("""
            import functools
            @cfg_attr('any(unix, windows)', cfg_attr('all(unix, windows)', functools.cache))
            def f(x):
                return x
        """)
        ns = {}
        exec(self._strip_and_compile(src), ns)
        self.assertFalse(hasattr(ns["f"], "cache_info"))   # 안쪽 거짓 → 미적용

    def test_match_arm_gating(self):
        src = textwrap.dedent("""
            from ycfg import cfg
            def pick(v):
                match v:
                    case 1 if cfg('all(unix, windows)'):   # 항상 거짓 → 암 삭제
                        return undefined_arm
                    case 1 if cfg('any(unix, windows)'):   # 항상 참 → guard 제거
                        return 'one'
                    case _:
                        return 'other'
        """)
        ns = {}
        exec(self._strip_and_compile(src), ns)
        self.assertEqual(ns["pick"](1), "one")
        self.assertEqual(ns["pick"](2), "other")

    def test_cfg_block_inside_try_with_empty_fixup(self):
        # try 본문의 유일한 문장이 거짓 cfg 블록 → 삭제되면 본문이 빈다 → pass 보정
        src = textwrap.dedent("""
            from ycfg import cfg
            def g():
                try:
                    with cfg('all(unix, windows)'):   # 삭제됨
                        return undefined_call()
                except Exception:
                    return 'handled'
                return 'done'
        """)
        ns = {}
        exec(self._strip_and_compile(src), ns)  # 빈 try 본문이 pass로 보정되어 컴파일됨
        self.assertEqual(ns["g"](), "done")

    def test_try_finally_emptied_fixup(self):
        # finally의 유일한 문장이 삭제되면 except도 finally도 없는 try가 된다 → 보정
        src = textwrap.dedent("""
            from ycfg import cfg
            try:
                X = 1
            finally:
                with cfg('all(unix, windows)'):
                    Y = undefined_name
        """)
        ns = {}
        exec(self._strip_and_compile(src), ns)
        self.assertEqual(ns["X"], 1)
        self.assertNotIn("Y", ns)

    def test_irrefutable_arm_with_true_guard(self):
        # `case _ if cfg(참)` 뒤에 다른 암이 있어도 guard 제거로 SyntaxError가 나면 안 됨
        src = textwrap.dedent("""
            from ycfg import cfg
            def pick(v):
                match v:
                    case _ if cfg('any(unix, windows)'):
                        return 'first'
                    case _:
                        return 'second'
        """)
        ns = {}
        exec(self._strip_and_compile(src), ns)
        self.assertEqual(ns["pick"](0), "first")


class TestFeatureGroups(unittest.TestCase):
    """상호 배타적 feature 그룹(PyTorch cpu/cu126/... 스타일)."""

    GROUP = "accel_test"
    MEMBERS = ["cpu_t", "cu126_t", "cu128_t"]

    @classmethod
    def setUpClass(cls):
        ycfg.register_feature_group(cls.GROUP, cls.MEMBERS, default="cpu_t")

    def tearDown(self):
        from ycfg import _features

        _features._forced_on.clear()
        _features._forced_off.clear()
        ycfg.rebuild()

    def _pairs(self):
        ycfg.rebuild()
        return ycfg.active_cfgs()["pairs"]

    def test_default_when_none_selected(self):
        pairs = self._pairs()
        self.assertEqual(pairs.get(self.GROUP), ["cpu_t"])
        self.assertIn("cpu_t", pairs.get("feature", []))

    def test_explicit_is_exclusive(self):
        ycfg.enable("cu128_t")
        pairs = self._pairs()
        self.assertEqual(pairs.get(self.GROUP), ["cu128_t"])
        self.assertIn("cu128_t", pairs.get("feature", []))
        self.assertNotIn("cpu_t", pairs.get("feature", []))  # 배타: default 비활성

    def test_conflict_raises(self):
        ycfg.enable("cu126_t", "cu128_t")
        ycfg.rebuild()
        with self.assertRaises(ycfg.CfgConflict):
            ycfg.active_cfgs()


class TestCodec(unittest.TestCase):
    """Tier C 대안: 소스 코덱 — install() 없이 코딩 쿠키로 스트리핑."""

    def test_codec_decode_strips(self):
        from ycfg import codec

        codec.register()
        src = (
            "# coding: ycfg\n"
            "if cfg('all(unix, windows)'):\n"   # 항상 거짓
            "    return 1\n"
            "Z = 5\n"
        )
        out = src.encode("utf-8").decode("ycfg")
        self.assertNotIn("return", out)  # 거짓 가지 삭제됨
        self.assertIn("Z = 5", out)

    def test_codec_via_compile_bytes(self):
        from ycfg import codec

        codec.register()
        raw = (
            "# coding: ycfg\n"
            "if cfg('all(unix, windows)'):\n"
            "    return 1\n"          # 스트리핑 안 되면 compile에서 SyntaxError
            "W = 9\n"
        ).encode("utf-8")
        ns = {}
        exec(compile(raw, "<codec>", "exec"), ns)  # compile(bytes)가 코덱 경유
        self.assertEqual(ns["W"], 9)

    SRC_LINES = textwrap.dedent("""\
        # coding: ycfg
        import functools
        from ycfg import cfg, cfg_attr
        if cfg('all(unix, windows)'):
            A = undefined
        elif cfg('any(unix, windows)'):
            A = 'yes'
        else:
            A = also_undefined
        with cfg('all(unix, windows)'):
            return 5
        @cfg('all(unix, windows)')
        def gone(): return undefined
        @cfg('any(unix, windows)')
        @cfg_attr('any(unix, windows)', functools.cache)
        def boom(x):
            raise ValueError(x)
        def pick(v):
            match v:
                case _ if cfg('any(unix, windows)'):
                    return 'first'
                case _:
                    return 'second'
        """)

    def test_codec_preserves_line_numbers(self):
        import ast

        from ycfg import codec

        codec.register()
        out = self.SRC_LINES.encode("utf-8").decode("ycfg")
        src_lines, out_lines = self.SRC_LINES.splitlines(), out.splitlines()
        self.assertEqual(len(out_lines), len(src_lines))
        # 살아남은 코드 줄은 원문과 글자 그대로 같다(열까지 보존).
        for i in (1, 2, 6, 15, 16, 17, 18, 20, 21, 22):
            self.assertEqual(out_lines[i], src_lines[i], i + 1)
        self.assertNotIn("undefined", out)
        # 훅 결과의 모든 문장이 같은 (줄, 열)에 있다.
        from ycfg._hook import strip_tree
        from ycfg._state import active

        def stmts(tree):
            return {(type(n).__name__, n.lineno, n.col_offset) for n in ast.walk(tree)
                    if isinstance(n, ast.stmt) and not isinstance(n, ast.Pass)}

        hook = strip_tree(ast.parse(self.SRC_LINES), active())
        self.assertLessEqual(stmts(hook), stmts(ast.parse(out)))

    def test_codec_file_import_traceback_line(self):
        import importlib
        import shutil
        import tempfile
        import traceback

        from ycfg import codec

        codec.register()
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        with open(os.path.join(d, "ycfg_codec_lines_mod.py"), "w", encoding="utf-8") as f:
            f.write(self.SRC_LINES)
        sys.path.insert(0, d)
        self.addCleanup(sys.path.remove, d)
        self.addCleanup(sys.modules.pop, "ycfg_codec_lines_mod", None)
        sys.dont_write_bytecode, old = True, sys.dont_write_bytecode
        self.addCleanup(setattr, sys, "dont_write_bytecode", old)
        m = importlib.import_module("ycfg_codec_lines_mod")
        self.assertEqual(m.A, "yes")
        self.assertFalse(hasattr(m, "gone"))
        self.assertEqual(m.pick(0), "first")
        self.assertTrue(hasattr(m.boom, "cache_info"))  # cfg_attr 참 → functools.cache
        try:  # assertRaises는 traceback을 지우므로 직접 잡는다
            m.boom(1)
        except ValueError as exc:
            frame = traceback.extract_tb(exc.__traceback__)[-1]
        else:
            self.fail("ValueError expected")
        self.assertEqual(frame.lineno, 17)  # 원문의 `raise ValueError(x)` 줄
        self.assertEqual(frame.line.strip(), "raise ValueError(x)")

    def test_codec_all_false_match_removed_like_hook(self):
        # 모든 암이 cfg-거짓이면 훅처럼 match 문째 사라져 subject도 평가되지 않는다.
        from ycfg import codec

        codec.register()
        raw = (
            "# coding: ycfg\n"
            "from ycfg import cfg\n"
            "match undefined_fn():\n"
            "    case 1 if cfg('all(unix, windows)'):\n"
            "        X = 1\n"
            "Y = 2\n"
        ).encode("utf-8")
        ns = {}
        exec(compile(raw, "<codec>", "exec"), ns)
        self.assertEqual(ns["Y"], 2)

    def test_codec_stream_readlines_terminates(self):
        # TextIOWrapper는 EOF에서 decode(b"", final=True)를 반복 호출한다 —
        # 빈 입력에 "\n"을 내면 readlines()/linecache가 무한 루프에 빠진다.
        import io

        from ycfg import codec

        codec.register()
        self.assertEqual(b"".decode("ycfg"), "")
        stream = io.TextIOWrapper(io.BytesIO(self.SRC_LINES.encode("utf-8")), encoding="ycfg")
        self.assertEqual(len(stream.readlines()), len(self.SRC_LINES.splitlines()))

    def test_codec_multi_attr_falls_back(self):
        from ycfg import codec

        codec.register()
        src = (
            "# coding: ycfg\n"
            "import functools\n"
            "from ycfg import cfg_attr\n"
            "@cfg_attr('any(unix, windows)', functools.wraps(len), functools.cache)\n"
            "def f(x): return x\n"
        )
        ns = {}
        exec(compile(src.encode("utf-8"), "<codec>", "exec"), ns)  # unparse 폴백
        self.assertTrue(hasattr(ns["f"], "cache_info"))


class TestLint(unittest.TestCase):
    """cfg-aware 린터: 잘린 심볼 참조 정적 검출."""

    def _names(self, src):
        return sorted(f.name for f in ycfg.lint.lint_source(src))

    def test_unguarded_reference_flagged(self):
        src = textwrap.dedent("""
            from ycfg import cfg
            @cfg('unix')
            def helper(): ...
            def use():
                return helper()   # not(unix)에서 helper 없음
        """)
        self.assertEqual(self._names(src), ["helper"])

    def test_guarded_reference_ok(self):
        src = textwrap.dedent("""
            from ycfg import cfg
            @cfg('unix')
            def helper(): ...
            def use():
                if cfg('unix'):
                    return helper()
                else:
                    return None
        """)
        self.assertEqual(self._names(src), [])

    def test_same_decorator_ok(self):
        src = textwrap.dedent("""
            from ycfg import cfg
            @cfg('unix')
            def helper(): ...
            @cfg('unix')
            def use():
                return helper()   # 함께 잘림
        """)
        self.assertEqual(self._names(src), [])

    def test_local_shadow_not_flagged(self):
        src = textwrap.dedent("""
            from ycfg import cfg
            @cfg('unix')
            def helper(): ...
            def use(helper):     # 파라미터가 가림
                return helper
        """)
        self.assertEqual(self._names(src), [])

    def test_unconditional_def_never_flagged(self):
        src = textwrap.dedent("""
            from ycfg import cfg
            def helper(): ...     # 무조건 정의
            def use():
                return helper()
        """)
        self.assertEqual(self._names(src), [])

    def test_mutually_exclusive_variant_flagged(self):
        src = textwrap.dedent("""
            from ycfg import cfg
            @cfg('feature = "cu126"')
            def k126(): ...
            def use():
                if cfg('feature = "cu128"'):
                    return k126()
        """)
        self.assertEqual(self._names(src), ["k126"])

    def test_all_variants_defined_no_false_positive(self):
        ycfg.register_feature_group("accel_lint", ["cpu_l", "cu_l"], default="cpu_l")
        self.addCleanup(ycfg.rebuild)
        src = textwrap.dedent("""
            from ycfg import cfg
            if cfg('feature = "cpu_l"'):
                def kern(): return 1
            elif cfg('feature = "cu_l"'):
                def kern(): return 2
            def use():
                return kern()
        """)
        self.assertEqual(self._names(src), [])


class TestLintGuardsAndFlow(unittest.TestCase):
    """게이트 인식(not/and/or/enabled/삼항/단락)과 제어흐름(early return) 반영."""

    HEAD = "from ycfg import cfg, enabled\n@cfg('unix')\ndef helper(): ...\n"

    def _names(self, body):
        return sorted(f.name for f in ycfg.lint.lint_source(self.HEAD + textwrap.dedent(body)))

    def test_safe_patterns_not_flagged(self):
        safe = {
            "enabled": """
                def use():
                    if enabled('unix'):
                        return helper()
            """,
            "not_early_return": """
                def use():
                    if not cfg('unix'):
                        return None
                    return helper()
            """,
            "early_raise": """
                def use():
                    if cfg('not(unix)'):
                        raise RuntimeError
                    return helper()
            """,
            "and_with_runtime": """
                def use(x):
                    if cfg('unix') and x:
                        return helper()
            """,
            "ifexp": """
                def use():
                    return helper() if cfg('unix') else None
            """,
            "short_circuit": """
                def use():
                    return enabled('unix') and helper()
            """,
            "else_terminates": """
                def use():
                    if cfg('unix'):
                        pass
                    else:
                        return None
                    return helper()
            """,
            "loop_continue": """
                def use(xs):
                    for x in xs:
                        if not cfg('unix'):
                            continue
                        helper()
            """,
            "try_else": """
                def use():
                    try:
                        if not cfg('unix'):
                            return None
                    except OSError:
                        return None
                    else:
                        return helper()
            """,
            "module_level_raise": """
                if not cfg('unix'):
                    raise ImportError('unix only')
                X = helper()
            """,
        }
        for name, body in safe.items():
            with self.subTest(name):
                self.assertEqual(self._names(body), [])

    def test_real_bugs_still_flagged(self):
        bugs = {
            "or_with_runtime": """
                def use(x):
                    if cfg('unix') or x:
                        return helper()
            """,
            "guard_without_terminator": """
                def use():
                    if not cfg('unix'):
                        print('warn')
                    return helper()
            """,
            "wrong_branch_terminates": """
                def use():
                    if cfg('unix'):
                        return 1
                    return helper()
            """,
            "handler_falls_through": """
                def use():
                    try:
                        if not cfg('unix'):
                            return None
                    except OSError:
                        pass
                    return helper()
            """,
            "ifexp_wrong_side": """
                def use():
                    return None if cfg('unix') else helper()
            """,
        }
        for name, body in bugs.items():
            with self.subTest(name):
                self.assertEqual(self._names(body), ["helper"])

    def test_foreign_enabled_method_is_not_a_gate(self):
        # `flags.enabled("beta")`는 ycfg와 무관 → 그 아래 정의는 무조건으로 본다.
        src = textwrap.dedent("""
            import flags
            if flags.enabled("beta"):
                def f(): ...
            def use(): return f()
        """)
        self.assertEqual(ycfg.lint.lint_source(src), [])
        # ycfg.enabled는 게이트
        src2 = src.replace("import flags", "import ycfg").replace("flags.enabled", "ycfg.enabled")
        self.assertEqual([f.name for f in ycfg.lint.lint_source(src2)], ["f"])

    def test_raise_inside_suppressing_with_is_not_an_exit(self):
        body = """
            import contextlib
            def use():
                if not cfg('unix'):
                    with contextlib.suppress(Exception):
                        raise RuntimeError
                return helper()
        """
        self.assertEqual(self._names(body), ["helper"])

    def test_negated_gate_in_definition(self):
        # `if not cfg(...)` 안의 정의도 조건부로 본다(전엔 무조건 정의로 놓침).
        src = textwrap.dedent("""
            from ycfg import cfg
            if not cfg('unix'):
                def win_helper(): ...
            def use():
                return win_helper()
        """)
        self.assertEqual(sorted(f.name for f in ycfg.lint.lint_source(src)), ["win_helper"])


class TestCrossModule(unittest.TestCase):
    """cross-module: `from .backend import x` 를 대상 모듈 정의 조건과 대조."""

    def _pkg(self, files):
        import tempfile

        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(d, ignore_errors=True))
        os.makedirs(os.path.join(d, "app"))
        open(os.path.join(d, "app", "__init__.py"), "w").close()
        for name, content in files.items():
            with open(os.path.join(d, "app", name), "w") as f:
                f.write(textwrap.dedent(content))
        return d

    BACKEND = """
        from ycfg import cfg
        @cfg('unix')
        def posix_api(): ...
        def always_here(): ...
    """

    def test_unguarded_import_flagged(self):
        d = self._pkg({
            "backend.py": self.BACKEND,
            "consumer.py": """
                from .backend import always_here, posix_api
                def use(): return posix_api()
            """,
        })
        findings = ycfg.lint.lint_file(os.path.join(d, "app", "consumer.py"))
        self.assertEqual([(f.name, f.kind) for f in findings], [("posix_api", "import")])
        self.assertEqual(findings[0].code, "YCF002")

    def test_guarded_import_ok(self):
        d = self._pkg({
            "backend.py": self.BACKEND,
            "consumer.py": """
                from ycfg import cfg
                if cfg('unix'):
                    from .backend import posix_api
                def use():
                    if cfg('unix'):
                        return posix_api()
                    return None
            """,
        })
        findings = ycfg.lint.lint_file(os.path.join(d, "app", "consumer.py"))
        self.assertEqual(findings, [])

    def test_unconditional_import_ok(self):
        d = self._pkg({
            "backend.py": self.BACKEND,
            "consumer.py": """
                from .backend import always_here
                def use(): return always_here()
            """,
        })
        findings = ycfg.lint.lint_file(os.path.join(d, "app", "consumer.py"))
        self.assertEqual(findings, [])

    def test_attr_access_unguarded_flagged(self):
        d = self._pkg({
            "backend.py": self.BACKEND,
            "ac.py": """
                from . import backend
                def use(): return backend.posix_api()
                def safe(): return backend.always_here()
            """,
        })
        findings = ycfg.lint.lint_file(os.path.join(d, "app", "ac.py"))
        self.assertEqual(
            [(f.name, f.kind, f.code) for f in findings],
            [("backend.posix_api", "attr", "YCF002")],
        )

    def test_attr_access_guarded_ok(self):
        d = self._pkg({
            "backend.py": self.BACKEND,
            "ac.py": """
                from ycfg import cfg
                from . import backend
                def use():
                    if cfg('unix'):
                        return backend.posix_api()
                    return None
            """,
        })
        self.assertEqual(ycfg.lint.lint_file(os.path.join(d, "app", "ac.py")), [])

    def test_import_as_alias_attr_flagged(self):
        d = self._pkg({
            "backend.py": self.BACKEND,
            "ac.py": """
                import app.backend as be
                def use(): return be.posix_api()
            """,
        })
        findings = ycfg.lint.lint_file(os.path.join(d, "app", "ac.py"))
        self.assertEqual([(f.name, f.kind) for f in findings], [("be.posix_api", "attr")])

    def test_import_finding_points_at_alias(self):
        d = self._pkg({
            "backend.py": self.BACKEND,
            "consumer.py": "from .backend import always_here, posix_api\n",
        })
        (f,) = ycfg.lint.lint_file(os.path.join(d, "app", "consumer.py"))
        self.assertEqual((f.lineno, f.col), (1, 34))  # 'posix_api' 자리(문장 시작 아님)
        self.assertEqual(f.end_col, 43)

    def test_deep_attribute_chain(self):
        d = self._pkg({
            "backend.py": self.BACKEND,
            "deep.py": """
                import app.backend
                def use(): return app.backend.posix_api()
                def ok(): return app.backend.always_here()
            """,
        })
        findings = ycfg.lint.lint_file(os.path.join(d, "app", "deep.py"))
        self.assertEqual([(f.name, f.code) for f in findings],
                         [("app.backend.posix_api", "YCF002")])

    def test_chain_through_package_reexport(self):
        # 패키지 __init__의 `from . import backend` 별칭을 따라간다.
        d = self._pkg({
            "backend.py": self.BACKEND,
            "__init__.py": "from . import backend\n",
            "re.py": """
                import app
                def use(): return app.backend.posix_api()
            """,
        })
        findings = ycfg.lint.lint_file(os.path.join(d, "app", "re.py"))
        self.assertEqual([f.name for f in findings], ["app.backend.posix_api"])

    def test_chain_guarded_ok(self):
        d = self._pkg({
            "backend.py": self.BACKEND,
            "deep.py": """
                from ycfg import cfg
                import app.backend
                def use():
                    if not cfg('unix'):
                        return None
                    return app.backend.posix_api()
            """,
        })
        self.assertEqual(ycfg.lint.lint_file(os.path.join(d, "app", "deep.py")), [])


class TestStarImport(unittest.TestCase):
    """`from m import *`: 대상 모듈을 해석해 들여오는 이름의 정의 조건을 병합."""

    _pkg = TestCrossModule._pkg
    BACKEND = TestCrossModule.BACKEND

    def test_star_imported_conditional_flagged(self):
        d = self._pkg({
            "backend.py": self.BACKEND,
            "s.py": """
                from .backend import *
                def use(): return posix_api()
                def ok(): return always_here()
            """,
        })
        findings = ycfg.lint.lint_file(os.path.join(d, "app", "s.py"))
        self.assertEqual([(f.name, f.code) for f in findings], [("posix_api", "YCF001")])

    def test_star_import_condition_is_conjoined(self):
        d = self._pkg({
            "backend.py": self.BACKEND,
            "s.py": """
                from ycfg import cfg
                if cfg('unix'):
                    from .backend import *
                def use():
                    if cfg('unix'):
                        return posix_api()
            """,
        })
        self.assertEqual(ycfg.lint.lint_file(os.path.join(d, "app", "s.py")), [])

    def test_star_unconditional_def_removes_false_positive(self):
        # 로컬은 @cfg지만 star가 무조건 제공 → 항상 정의됨(전엔 거짓양성).
        d = self._pkg({
            "backend.py": "def helper(): ...\n",
            "s.py": """
                from ycfg import cfg
                @cfg('unix')
                def helper(): ...
                from .backend import *
                def use(): return helper()
            """,
        })
        self.assertEqual(ycfg.lint.lint_file(os.path.join(d, "app", "s.py")), [])

    def test_star_respects_all(self):
        d = self._pkg({
            "backend.py": "from ycfg import cfg\n__all__ = ['always_here']\n"
                          "@cfg('unix')\ndef posix_api(): ...\ndef always_here(): ...\n",
            "s.py": """
                from ycfg import cfg
                @cfg('unix')
                def posix_api(): ...
                from .backend import *
                def use(): return posix_api()   # __all__에 없으므로 star로 안 들어옴
            """,
        })
        findings = ycfg.lint.lint_file(os.path.join(d, "app", "s.py"))
        self.assertEqual([f.name for f in findings], ["posix_api"])


class TestLintCLI(unittest.TestCase):
    """noqa 억제, ruff 호환 1-기반 문자 열, 디렉터리/구문오류 처리."""

    HEAD = "from ycfg import cfg\n@cfg('unix')\ndef helper(): ...\n"

    def test_noqa_variants(self):
        cases = {
            "def a(): return helper()  # noqa\n": [],
            "def a(): return helper()  # noqa: YCF001\n": [],
            "def a(): return helper()  # NOQA:YCF\n": [],          # 접두사
            "def a(): return helper()  # noqa: E501,YCF001\n": [],
            "def a(): return helper()  # noqa: YCF002\n": ["helper"],  # 다른 코드
        }
        for body, want in cases.items():
            with self.subTest(body):
                got = [f.name for f in ycfg.lint.lint_source(self.HEAD + body)]
                self.assertEqual(got, want)
        # 명시적으로 끄면 억제하지 않는다.
        src = self.HEAD + "def a(): return helper()  # noqa\n"
        self.assertEqual(len(ycfg.lint.lint_source(src, noqa=False)), 1)

    def test_form_feed_does_not_shift_lines(self):
        # str.splitlines()는 \f에서도 나눠 noqa/열이 다른 줄에 붙었었다.
        src = ("from ycfg import cfg\n\x0c\n@cfg('unix')\ndef helper(): ...\n"
               "def a(): return helper()  # noqa\ndef b(): return helper()\n")
        self.assertEqual([f.lineno for f in ycfg.lint.lint_source(src)], [6])

    def test_format_uses_one_based_char_column(self):
        src = self.HEAD + 'def b():\n    s = "한글"; return helper()\n'
        (f,) = ycfg.lint.lint_source(src, "m.py")
        self.assertEqual(f.col, 25)        # ast: UTF-8 바이트 열(flake8/내부용)
        self.assertEqual(f.char_col, 21)   # 0-기반 문자 열
        self.assertTrue(f.format().startswith("m.py:5:22: YCF001 "), f.format())

    def test_check_paths_directory_and_syntax_error(self):
        import io
        import shutil
        import tempfile

        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        os.makedirs(os.path.join(d, "pkg", "__pycache__"))
        with open(os.path.join(d, "pkg", "m.py"), "w") as f:
            f.write(self.HEAD + "def a(): return helper()\n")
        with open(os.path.join(d, "pkg", "bad.py"), "w") as f:
            f.write("def (:\n")
        with open(os.path.join(d, "pkg", "__pycache__", "skip.py"), "w") as f:
            f.write("def (:\n")
        out = io.StringIO()
        n = ycfg.lint.check_paths([d], stream=out)
        lines = out.getvalue().splitlines()
        self.assertEqual(n, 2, lines)
        self.assertIn("YCF999 syntax error", lines[0])
        self.assertTrue(lines[0].startswith(os.path.join(d, "pkg", "bad.py") + ":1:"))
        self.assertIn("m.py:4:17: YCF001", lines[1])


class TestFlake8Plugin(unittest.TestCase):
    """flake8 플러그인은 flake8 없이도 단위 테스트 가능(클래스만 사용)."""

    def test_run_yields_coded_diagnostics(self):
        import ast

        from ycfg.flake8_plugin import Plugin

        src = textwrap.dedent("""
            from ycfg import cfg
            @cfg('unix')
            def helper(): ...
            def use():
                return helper()
        """)
        tree = ast.parse(src)
        results = list(Plugin(tree, "<stdin>").run())  # stdin → intra-module만
        self.assertEqual(len(results), 1)
        line, col, msg, typ = results[0]
        self.assertTrue(msg.startswith("YCF001 "), msg)
        self.assertIs(typ, Plugin)
        self.assertIsInstance(line, int)


class TestLSP(unittest.TestCase):
    """최소 LSP 서버: stdio JSON-RPC로 publishDiagnostics."""

    def _frame(self, obj):
        import json

        data = json.dumps(obj).encode("utf-8")
        return b"Content-Length: %d\r\n\r\n" % len(data) + data

    def _drive(self, *messages):
        import io

        from ycfg import lsp

        inp = io.BytesIO(b"".join(self._frame(m) for m in messages))
        out = io.BytesIO()
        lsp._Server(inp, out).serve()
        return out.getvalue().decode("utf-8")

    def _diag_notes(self, raw):
        # 출력 바이트에서 publishDiagnostics 통지의 params만 모아 반환
        import json

        notes = []
        i = 0
        while True:
            h = raw.find("Content-Length:", i)
            if h < 0:
                break
            start = raw.find("\r\n\r\n", h) + 4
            length = int(raw[h + len("Content-Length:"):raw.find("\r\n", h)].strip())
            body = raw[start:start + length]
            i = start + length
            msg = json.loads(body)
            if msg.get("method") == "textDocument/publishDiagnostics":
                notes.append(msg["params"])
        return notes

    def test_publish_diagnostics_on_open(self):
        src = (
            "from ycfg import cfg\n"
            "@cfg('unix')\n"
            "def helper(): ...\n"
            "def use():\n"
            "    return helper()\n"
        )
        raw = self._drive(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "initialized", "params": {}},
            {"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": {
                "textDocument": {"uri": "file:///x.py", "text": src}}},
            {"jsonrpc": "2.0", "id": 2, "method": "shutdown", "params": {}},
            {"jsonrpc": "2.0", "method": "exit", "params": {}},
        )
        self.assertIn('"capabilities"', raw)  # initialize 응답
        notes = self._diag_notes(raw)
        self.assertEqual(len(notes), 1)
        diags = notes[0]["diagnostics"]
        self.assertEqual(len(diags), 1)
        d = diags[0]
        self.assertEqual(d["code"], "YCF001")
        self.assertEqual(d["source"], "ycfg")
        self.assertEqual(d["range"]["start"]["line"], 4)  # 0-기반: 5번째 줄
        self.assertEqual(d["severity"], 2)

    def test_syntax_error_diagnostic(self):
        raw = self._drive(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": {
                "textDocument": {"uri": "file:///bad.py", "text": "def (:\n"}}},
        )
        diags = self._diag_notes(raw)[0]["diagnostics"]
        self.assertEqual(diags[0]["code"], "YCF999")
        self.assertEqual(diags[0]["severity"], 1)

    def test_didclose_clears(self):
        raw = self._drive(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "textDocument/didClose", "params": {
                "textDocument": {"uri": "file:///x.py"}}},
        )
        notes = self._diag_notes(raw)
        self.assertEqual(notes[-1], {"uri": "file:///x.py", "diagnostics": []})


class TestCodeActions(unittest.TestCase):
    SRC = (
        "from ycfg import cfg\n"
        "@cfg('unix')\n"
        "def helper(): ...\n"
        "def use():\n"
        "    return helper()\n"
    )

    def _replies(self, raw):
        import json

        out, i = [], 0
        while True:
            h = raw.find("Content-Length:", i)
            if h < 0:
                break
            start = raw.find("\r\n\r\n", h) + 4
            length = int(raw[h + len("Content-Length:"):raw.find("\r\n", h)].strip())
            body = raw[start:start + length]
            i = start + length
            out.append(json.loads(body))
        return out

    def _apply(self, text, edit):
        # 표준 LSP TextEdit 적용: (sl,sc)..(el,ec) 구간을 newText로 치환.
        lines = text.split("\n")
        r = edit["range"]
        sl, sc = r["start"]["line"], r["start"]["character"]
        el, ec = r["end"]["line"], r["end"]["character"]
        head = "".join(ln + "\n" for ln in lines[:sl]) + lines[sl][:sc]
        tail = lines[el][ec:] + "".join("\n" + ln for ln in lines[el + 1:])
        return head + edit["newText"] + tail

    def _get_actions(self):
        import io

        from ycfg import lsp

        msgs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": {
                "textDocument": {"uri": "file:///x.py", "text": self.SRC}}},
            {"jsonrpc": "2.0", "id": 2, "method": "textDocument/codeAction", "params": {
                "textDocument": {"uri": "file:///x.py"},
                "range": {"start": {"line": 4, "character": 0},
                          "end": {"line": 4, "character": 20}},
                "context": {"diagnostics": []}}},
        ]

        def frame(o):
            import json

            d = json.dumps(o).encode("utf-8")
            return b"Content-Length: %d\r\n\r\n" % len(d) + d

        inp = io.BytesIO(b"".join(frame(m) for m in msgs))
        out = io.BytesIO()
        lsp._Server(inp, out).serve()
        replies = self._replies(out.getvalue().decode("utf-8"))
        return next(r["result"] for r in replies if r.get("id") == 2)

    def test_offers_both_actions(self):
        actions = self._get_actions()
        titles = [a["title"] for a in actions]
        self.assertEqual(len(actions), 2)
        self.assertTrue(any("Guard with" in t for t in titles), titles)
        self.assertTrue(any("Add `@cfg" in t and "`use`" in t for t in titles), titles)
        self.assertTrue(all(a["kind"] == "quickfix" for a in actions))

    def test_guard_edit_fixes_diagnostic(self):
        actions = self._get_actions()
        guard = next(a for a in actions if "Guard with" in a["title"])
        edit = guard["edit"]["changes"]["file:///x.py"][0]
        fixed = self._apply(self.SRC, edit)
        # 적용 후 더 이상 YCF 진단이 없어야 한다.
        self.assertEqual(ycfg.lint.lint_source(fixed, "x.py"), [], fixed)
        self.assertIn('if cfg("unix"):', fixed)

    def test_decorator_edit_fixes_diagnostic(self):
        actions = self._get_actions()
        deco = next(a for a in actions if "Add `@cfg" in a["title"])
        edit = deco["edit"]["changes"]["file:///x.py"][0]
        fixed = self._apply(self.SRC, edit)
        self.assertEqual(ycfg.lint.lint_source(fixed, "x.py"), [], fixed)


class TestLSPCoordinatesAndFixes(unittest.TestCase):
    """UTF-16 좌표, noqa, quickfix의 cfg import 삽입·탭·여러 줄 문자열."""

    HEAD = "from ycfg import cfg\n@cfg('unix')\ndef helper(): ...\n"

    @staticmethod
    def _apply_all(text, edits):
        # LSP 규약: 모든 range는 원문 기준. 뒤쪽 편집부터 적용한다.
        # (테스트 문서는 BMP 밖 문자가 편집 범위 줄에 없으므로 character=코드포인트)
        lines = text.split("\n")

        def offset(pos):
            return sum(len(ln) + 1 for ln in lines[:pos["line"]]) + pos["character"]

        for e in sorted(edits, key=lambda e: offset(e["range"]["start"]), reverse=True):
            a, b = offset(e["range"]["start"]), offset(e["range"]["end"])
            text = text[:a] + e["newText"] + text[b:]
        return text

    def _actions(self, src, line):
        import ast

        from ycfg import lsp

        tree, findings = lsp._lint(src, "x.py", [])
        out = []
        for f in findings:
            if f.lineno - 1 == line:
                out.extend(lsp._actions_for(f, tree, src, "file:///x.py"))
        return out

    def test_utf16_range_after_astral_char(self):
        from ycfg import lsp

        src = self.HEAD + 'def u():\n    s = "😀한"; return helper()\n'
        (d,) = lsp.diagnostics(src, "x.py", roots=[])
        line = src.splitlines()[4]
        start = len(line[: line.index("helper")].encode("utf-16-le")) // 2
        self.assertEqual(d["range"]["start"], {"line": 4, "character": start})
        self.assertEqual(d["range"]["end"], {"line": 4, "character": start + len("helper")})
        self.assertEqual(start, line.index("helper") + 1)  # 이모지 = UTF-16 2단위

    def test_syntax_error_column_utf16(self):
        from ycfg import lsp

        src = 'x = "😀" +$\n'
        (d,) = lsp.diagnostics(src, "x.py", roots=[])
        self.assertEqual(d["code"], "YCF999")
        self.assertEqual(d["range"]["start"]["character"], src.index("$") + 1)

    def test_noqa_suppresses_diagnostic(self):
        from ycfg import lsp

        src = self.HEAD + "def u(): return helper()  # noqa: YCF001\n"
        self.assertEqual(lsp.diagnostics(src, "x.py", roots=[]), [])

    def test_guard_inserts_cfg_import_when_missing(self):
        src = (
            '"""doc."""\n'
            "from __future__ import annotations\n"
            "from ycfg import cfg as _c\n"
            "@_c('unix')\n"          # 별칭 cfg는 스트리핑 대상이 아님 — 의도적으로 cfg 미바인딩
            "def helper(): ...\n"
            "import ycfg\n"
            "@ycfg.cfg('unix')\n"
            "def helper2(): ...\n"
            "def u():\n"
            "    return helper2()\n"
        )
        actions = self._actions(src, 9)
        guard = next(a for a in actions if "Guard with" in a["title"])
        edits = guard["edit"]["changes"]["file:///x.py"]
        self.assertEqual(len(edits), 2)
        self.assertIn('if cfg("unix")', edits[0]["newText"])  # 주 편집이 첫 번째
        fixed = self._apply_all(src, edits)
        self.assertIn("from __future__ import annotations\nfrom ycfg import cfg\n", fixed)
        self.assertEqual(ycfg.lint.lint_source(fixed, "x.py"), [], fixed)
        compile(fixed, "x.py", "exec")

    def test_guard_merges_import_at_same_position(self):
        # 감쌀 문장이 삽입 지점(파일 첫 줄)과 같으면 한 편집으로 합친다.
        src = "import os\n"
        import ast

        from ycfg import lsp

        tree = ast.parse(src)
        edits = lsp._with_import(lsp._wrap_edit(src, tree.body[0], "unix"), lsp._import_line(tree))
        self.assertEqual(len(edits), 1)
        self.assertEqual(self._apply_all(src, edits),
                         'from ycfg import cfg\nif cfg("unix"):\n    import os\n')

    def test_guard_keeps_tabs_and_multiline_strings(self):
        src = (self.HEAD + "def u():\n\tx = helper('''a\nb\n''')\n\treturn x\n")
        actions = self._actions(src, 4)
        guard = next(a for a in actions if "Guard with" in a["title"])
        fixed = self._apply_all(src, guard["edit"]["changes"]["file:///x.py"])
        self.assertIn("\tif cfg(\"unix\"):\n\t\tx = helper('''a\nb\n''')\n", fixed)
        compile(fixed, "x.py", "exec")


if __name__ == "__main__":
    unittest.main(verbosity=2)
