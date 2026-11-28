"""Windows MAX_PATH handling for extracted and staged Dota resources."""

from __future__ import annotations

import errno
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import disable_cosmetics as generator
from dota_disabler import paths
from dota_disabler.errors import GeneratorError
from dota_disabler.vpk import run


def extractor_path() -> Path:
    published_extractor = os.environ.get("DOTA2_COSMETIC_DISABLER_TEST_EXTRACTOR")
    if published_extractor:
        return Path(published_extractor).resolve()
    executable = "Dota2VpkExtractor.exe" if os.name == "nt" else "Dota2VpkExtractor"
    return (
        Path(__file__).resolve().parents[1]
        / "tools/VpkExtractor/bin/Release/net10.0"
        / executable
    )


class WindowsPathTextTests(unittest.TestCase):
    """Pure string rules, checked on every platform."""

    def test_drive_paths_gain_the_extended_length_prefix(self):
        self.assertEqual(
            paths.windows_extended_length_text("C:\\Tools\\DCD\\.work"),
            "\\\\?\\C:\\Tools\\DCD\\.work",
        )

    def test_prefixing_normalizes_separators_and_dot_segments(self):
        self.assertEqual(
            paths.windows_extended_length_text("C:/Tools/DCD/old/../.work"),
            "\\\\?\\C:\\Tools\\DCD\\.work",
        )

    def test_unc_paths_use_the_extended_unc_form(self):
        self.assertEqual(
            paths.windows_extended_length_text("\\\\server\\share\\DCD\\.work"),
            "\\\\?\\UNC\\server\\share\\DCD\\.work",
        )

    def test_prefixed_and_device_paths_are_left_unchanged(self):
        for value in ("\\\\?\\C:\\DCD\\.work", "\\\\.\\C:\\DCD\\.work"):
            with self.subTest(value=value):
                self.assertEqual(paths.windows_extended_length_text(value), value)

    def test_display_text_removes_the_prefix(self):
        for plain in ("C:\\DCD\\.work", "\\\\server\\share\\DCD\\.work"):
            with self.subTest(plain=plain):
                prefixed = paths.windows_extended_length_text(plain)
                self.assertEqual(paths.windows_display_text(prefixed), plain)
        self.assertEqual(paths.windows_display_text("C:\\DCD"), "C:\\DCD")


class PlatformPathTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "POSIX paths have no MAX_PATH prefix")
    def test_posix_paths_are_unchanged(self):
        path = Path("/tmp/dcd/.work")
        self.assertEqual(paths.extended_length_path(path), path)
        self.assertEqual(paths.display_path(path), path)

    @unittest.skipUnless(os.name == "nt", "Windows-only path form")
    def test_windows_paths_round_trip_through_the_prefix(self):
        path = Path("C:/Tools/DCD/.work")
        extended = paths.extended_length_path(path)
        self.assertEqual(str(extended), "\\\\?\\C:\\Tools\\DCD\\.work")
        self.assertEqual(paths.extended_length_path(extended), extended)
        self.assertEqual(paths.display_path(extended), Path("C:\\Tools\\DCD\\.work"))


class StagingErrorTests(unittest.TestCase):
    def test_copy_failure_names_both_paths_and_the_os_reason(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "extracted/models/heroes/test/default.vmdl_c"
            destination = root / "staging/dutch/models/items/test/cosmetic.vmdl_c"
            failure = OSError(
                errno.ENOENT,
                "The system cannot find the path specified",
                None,
                3,
            )
            with patch("dota_disabler.paths.shutil.copy2", side_effect=failure):
                with self.assertRaises(GeneratorError) as raised:
                    paths.copy_staged_file(source, destination)
        message = str(raised.exception)
        self.assertIn(str(source), message)
        self.assertIn(str(destination), message)
        self.assertIn("The system cannot find the path specified", message)
        if os.name == "nt":
            self.assertIn("[WinError 3]", message)

    @unittest.skipUnless(os.name == "nt", "MAX_PATH applies only on Windows")
    def test_copy_failure_on_a_long_windows_path_suggests_a_shorter_folder(self):
        destination = paths.extended_length_path(
            Path("C:/" + "d" * 120 + "/" + "e" * 120 + "/cosmetic.vmdl_c")
        )
        with patch(
            "dota_disabler.paths.shutil.copy2",
            side_effect=OSError(errno.ENOENT, "The system cannot find the path specified"),
        ), patch("pathlib.Path.mkdir"):
            with self.assertRaisesRegex(GeneratorError, "shorter folder such as C:\\\\DCD"):
                paths.copy_staged_file(Path("source.vmdl_c"), destination)

    def test_a_helper_that_cannot_start_is_named_in_the_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            helper = Path(temporary) / "missing-folder" / "Dota2VpkExtractor.exe"
            with self.assertRaisesRegex(
                GeneratorError,
                "Could not run the compiled-resource helper .*Dota2VpkExtractor",
            ):
                run([str(helper), "--version"], quiet=True)


class LongWorkDirectoryDeploymentTests(unittest.TestCase):
    """A release extracted into a deep folder must still stage and pack overrides."""

    def test_deploy_succeeds_when_staged_paths_exceed_max_path(self):
        extractor = extractor_path()
        if not extractor.is_file():
            self.skipTest("Build tools/VpkExtractor in Release mode to run the deployment test")
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, paths.extended_length_path(root), True)
        cache = root / "cache"
        output = root / "dota_dutch"
        work = root / ("w" * 60) / ("o" * 60) / ("r" * 60) / ".work"
        item_name = "cosmetic_" + "x" * 70
        target = f"models/items/test/{item_name}.vmdl"
        source = cache / "models/heroes/test/default.vmdl_c"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"compiled model")
        output.mkdir()
        staged_target = work / "staging/dutch" / f"models/items/test/{item_name}.vmdl_c"
        self.assertGreater(len(str(staged_target)), paths.WINDOWS_MAX_PATH)

        plan = generator.Plan(
            mappings=[
                generator.Mapping(
                    source="models/heroes/test/default.vmdl",
                    target=target,
                    reason="test",
                )
            ],
            unresolved=[],
            stats={},
        )
        staged_destinations: list[str] = []
        real_copy = paths.copy_staged_file

        def recording_copy(copy_source: Path, destination: Path) -> None:
            staged_destinations.append(str(destination))
            real_copy(copy_source, destination)

        with patch("dota_disabler.deployment.copy_staged_file", side_effect=recording_copy):
            copied, missing = generator.deploy_overrides(
                plan,
                cache,
                output,
                work,
                extractor=extractor,
                clean_first=True,
                allow_missing=False,
                language="dutch",
                progress=lambda _message: None,
            )

        self.assertEqual((copied, missing), (1, []))
        self.assertEqual(len(staged_destinations), 1)
        if os.name == "nt":
            # Machines without LongPathsEnabled only accept these copies in
            # extended-length form, so the prefix itself is the contract.
            self.assertTrue(staged_destinations[0].startswith("\\\\?\\"))
        marker_text = (output / generator.MARKER_FILENAME).read_text(encoding="utf-8")
        self.assertNotIn("\\\\?\\", marker_text)
        marker = json.loads(marker_text)
        self.assertEqual(marker["resources"], [f"{target}_c"])
        unpacked = root / "unpacked"
        generator.extract_vpk(
            extractor,
            output / marker["files"][0],
            marker["resources"],
            unpacked,
            progress=lambda _message: None,
        )
        self.assertEqual(
            (unpacked / f"{target}_c").read_bytes(),
            b"compiled model",
        )


if __name__ == "__main__":
    unittest.main()
