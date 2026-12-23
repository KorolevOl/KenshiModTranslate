"""Тесты scratch-зоны (kmt_paths.scratch_dir): рабочее место без жёстких дисков.

Прогон: python -m unittest tests.test_scratch_paths -v  (из корня проекта)
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import kmt_paths as kp  # noqa: E402


def _norm(p):
    return os.path.normcase(os.path.normpath(p))


class TestScratchDir(unittest.TestCase):
    def setUp(self):
        self._saved_env = os.environ.pop("KMT_TMPDIR", None)

    def tearDown(self):
        os.environ.pop("KMT_TMPDIR", None)
        if self._saved_env is not None:
            os.environ["KMT_TMPDIR"] = self._saved_env

    # --- приоритет источников ---

    def test_default_is_project_state_tmp(self):
        want = _norm(os.path.join(kp._HERE, "state", "tmp"))
        self.assertEqual(_norm(kp.scratch_dir()), want)
        self.assertEqual(_norm(kp.scratch_dir({})), want)
        self.assertEqual(_norm(kp.scratch_dir({"paths": {}})), want)
        self.assertEqual(_norm(kp.scratch_dir({"paths": {"scratch": ""}})), want)

    def test_relative_config_resolves_from_project(self):
        got = kp.scratch_dir({"paths": {"scratch": "custom/scratch"}})
        self.assertEqual(_norm(got), _norm(os.path.join(kp._HERE, "custom", "scratch")))
        self.assertTrue(os.path.isabs(got))

    def test_absolute_config_used_as_is(self):
        self.assertEqual(
            _norm(kp.scratch_dir({"paths": {"scratch": "C:/kmt_scratch"}})),
            _norm("C:\\kmt_scratch"),
        )

    def test_env_overrides_config(self):
        os.environ["KMT_TMPDIR"] = "D:\\scratch_env"
        self.assertEqual(
            _norm(kp.scratch_dir({"paths": {"scratch": "state/tmp"}})),
            _norm("D:\\scratch_env"),
        )

    def test_empty_env_falls_back_to_config(self):
        os.environ["KMT_TMPDIR"] = ""
        self.assertEqual(_norm(kp.scratch_dir({})), _norm(os.path.join(kp._HERE, "state", "tmp")))

    def test_no_config_file_does_not_crash(self):
        # cfg=None читает config.json; при битом/отсутствующем файле — дефолт, без падения
        saved = kp.load_config
        try:
            def boom():
                raise FileNotFoundError("no config")
            kp.load_config = boom
            self.assertEqual(_norm(kp.scratch_dir()), _norm(os.path.join(kp._HERE, "state", "tmp")))
        finally:
            kp.load_config = saved

    # --- pathological/Windows-specific пути ---

    def test_bare_drive_never_produces_drive_relative_join(self):
        # os.path.join("T:", ".overlay_x") == "T:.overlay_x" — drive-relative,
        # на машине без T: это WinError 3. scratch_dir обязан возвращать корень диска.
        base = kp.scratch_dir({"paths": {"scratch": "T:"}})
        self.assertTrue(base.endswith(os.sep), base)
        self.assertEqual(os.path.join(base, ".overlay_x"), "T:" + os.sep + ".overlay_x")
        os.environ["KMT_TMPDIR"] = "T:"
        self.assertEqual(kp.scratch_dir({}), "T:" + os.sep)

    def test_relative_env_is_absolute(self):
        os.environ["KMT_TMPDIR"] = "rel_scratch"
        got = kp.scratch_dir({})
        self.assertTrue(os.path.isabs(got))
        self.assertTrue(got.endswith("rel_scratch"))

    def test_unc_path_preserved(self):
        unc = "\\\\srv\\share\\scratch"
        self.assertEqual(_norm(kp.scratch_dir({"paths": {"scratch": unc}})), _norm(unc))

    def test_result_has_no_trailing_separator_for_normal_paths(self):
        got = kp.scratch_dir({"paths": {"scratch": "C:/kmt_scratch/"}})
        self.assertEqual(_norm(got), _norm("C:\\kmt_scratch"))
        self.assertFalse(got.endswith(os.sep))


class TestConsumers(unittest.TestCase):
    """Потребители scratch обязаны использовать kmt_paths, без литералов диска T:."""

    def setUp(self):
        self._saved_env = os.environ.pop("KMT_TMPDIR", None)

    def tearDown(self):
        os.environ.pop("KMT_TMPDIR", None)
        if self._saved_env is not None:
            os.environ["KMT_TMPDIR"] = self._saved_env

    def test_overlay_tscratch_uses_scratch_dir(self):
        import overlay
        self.assertEqual(_norm(overlay.TSCRATCH), _norm(kp.scratch_dir(overlay.CFG)))

    def test_no_hardcoded_drive_letters_in_runtime_sources(self):
        # Литерал диска T: в коде запрещён целиком (исторический RAM-диск сборки).
        import glob
        import re
        pattern = re.compile(r"""["'][Tt]:""")
        offenders = []
        for path in sorted(glob.glob(os.path.join(kp._HERE, "*.py"))):
            with open(path, encoding="utf-8") as f:
                for i, line in enumerate(f, 1):
                    code = line.split("#", 1)[0]
                    if pattern.search(code):
                        offenders.append("%s:%d %s" % (os.path.basename(path), i, line.strip()))
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
