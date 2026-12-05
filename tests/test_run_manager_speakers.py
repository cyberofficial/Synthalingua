import tempfile
import unittest
from pathlib import Path
from unittest import mock

from modules import run_manager


class SpeakerRunManagerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.audio = self.root / "recording.wav"
        self.audio.write_bytes(b"fixture")
        self.output = self.root / "output"
        self.output.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def settings(self):
        settings = run_manager.default_settings()
        settings.update({
            "mode": "speakers",
            "speaker_input": str(self.audio),
            "speaker_output_dir": str(self.output),
            "speaker_output_name": "preview-stem",
            "model_dir": "models",
            "speaker_model": "base",
            "speaker_device": "cpu",
            "speaker_language": "ja",
        })
        return settings

    def test_speaker_argv_uses_only_speaker_settings_and_absolute_paths(self):
        settings = self.settings()
        settings.update({
            "ram": "invalid",
            "silent_threshold": "invalid",
            "model_source": "invalid",
            "speaker_offline": True,
        })

        self.assertIsNone(run_manager.validate_settings(settings))
        argv = run_manager.build_argv(settings)
        expected = [
            "--speaker_pipeline",
            "--caption_format", "srt",
            "--file_input", str(self.audio.resolve()),
            "--file_output", str(self.output.resolve()),
            "--file_output_name", "preview-stem",
            "--model_dir", str((Path(run_manager._base_cwd()) / "models").resolve()),
            "--speaker_model", "base",
            "--device", "cpu",
            "--language", "ja",
            "--speaker_offline",
        ]
        self.assertEqual(argv, expected)
        self.assertNotIn("--ram", argv)
        self.assertNotIn("--silent_threshold", argv)
        self.assertNotIn("--model_source", argv)

        namespace = run_manager.build_namespace(settings, argv)
        self.assertTrue(namespace["speaker_pipeline"])
        self.assertTrue(namespace["speaker_offline"])
        self.assertEqual(namespace["speaker_model"], "base")
        self.assertEqual(namespace["device"], "cpu")

    def test_cli_defaults_output_folder_and_name_from_input(self):
        settings = self.settings()
        settings["speaker_output_dir"] = None
        settings["speaker_output_name"] = None
        settings["speaker_device"] = None
        argv = run_manager.build_argv(settings)

        self.assertIsNone(run_manager.validate_settings(settings))
        self.assertNotIn("--file_output", argv)
        self.assertNotIn("--file_output_name", argv)
        self.assertEqual(argv[argv.index("--file_input") + 1], str(self.audio.resolve()))
        self.assertEqual(argv[argv.index("--caption_format") + 1], "srt")
        self.assertEqual(argv[argv.index("--device") + 1], "auto")

    def test_speaker_validation_ignores_other_mode_fields(self):
        settings = self.settings()
        settings.update({"ram": "invalid", "model_source": "invalid", "device": "invalid"})
        self.assertIsNone(run_manager.validate_settings(settings))

    def test_speaker_validation_rejects_bad_paths_and_choices(self):
        settings = self.settings()
        settings["speaker_output_dir"] = str(self.root / "missing")
        self.assertIn("output folder not found", run_manager.validate_settings(settings))

        settings = self.settings()
        settings["speaker_output_name"] = "folder/name"
        self.assertIn("without folder paths", run_manager.validate_settings(settings))

        settings = self.settings()
        settings["speaker_model"] = "unknown"
        self.assertIn("unknown speaker_model", run_manager.validate_settings(settings))

        settings = self.settings()
        settings["speaker_device"] = "intel-npu"
        self.assertIn("supports device auto, cpu, or cuda", run_manager.validate_settings(settings))

        settings = self.settings()
        settings["speaker_input"] = str(self.root / "missing.wav")
        self.assertIn("input audio file not found", run_manager.validate_settings(settings))

    def test_captions_argv_keeps_existing_block_order(self):
        settings = run_manager.default_settings()
        settings.update({"mode": "captions", "file_input": str(self.audio)})
        argv = run_manager.build_argv(settings)

        self.assertEqual(argv[0], "--ram")
        self.assertNotIn("--speaker_pipeline", argv)

    def test_captions_speaker_option_uses_caption_contract_only(self):
        settings = run_manager.default_settings()
        settings.update({
            "mode": "captions",
            "speaker_pipeline": True,
            "file_input": str(self.audio),
            "file_output": str(self.output),
            "file_output_name": "caption-stem",
            "model_dir": "models",
            "speaker_model": "medium",
            "speaker_device": "cpu",
            "caption_format": "all",
            "device": "intel-npu",
            "language": "ja",
            "speaker_offline": True,
            "print_srt_to_console": True,
            "makecaptions": "compare",
            "subtype": "burn",
            "substyle": "Arial,24,yellow",
            "silent_detect": True,
            "word_timestamps": True,
            "translate": True,
            "transcribe": True,
            "target_language": "fr",
            "ram": "invalid",
            "model_source": "invalid",
        })

        self.assertEqual(run_manager.resolve_mode(settings), "captions")
        self.assertIsNone(run_manager.validate_settings(settings))
        argv = run_manager.build_argv(settings)
        self.assertEqual(argv, [
            "--makecaptions", "--speaker_pipeline", "--caption_format", "all",
            "--file_input", str(self.audio.resolve()),
            "--file_output", str(self.output.resolve()),
            "--file_output_name", "caption-stem",
            "--model_dir", str((Path(run_manager._base_cwd()) / "models").resolve()),
            "--speaker_model", "medium", "--device", "cpu", "--language", "ja",
            "--print_srt_to_console", "--speaker_offline",
        ])
        for unsupported in ("--ram", "compare", "--subtype", "burn", "--silent_detect",
                            "--word_timestamps", "--translate", "--transcribe", "--target_language"):
            self.assertNotIn(unsupported, argv)
        namespace = run_manager.build_namespace(settings, argv)
        self.assertTrue(namespace["speaker_pipeline"])
        self.assertEqual(namespace["caption_format"], "all")
        self.assertEqual(namespace["device"], "cpu")

    def test_caption_speaker_validation_checks_format_and_shared_device(self):
        settings = run_manager.default_settings()
        settings.update({"mode": "captions", "speaker_pipeline": True, "file_input": str(self.audio)})
        settings["caption_format"] = "unknown"
        self.assertIn("unknown caption_format", run_manager.validate_settings(settings))

        settings["caption_format"] = "srt"
        settings["speaker_device"] = "intel-npu"
        self.assertIn("supports device auto, cpu, or cuda", run_manager.validate_settings(settings))

    def test_caption_speaker_settings_round_trip_and_preview_stay_in_captions(self):
        settings = run_manager.default_settings()
        settings.update({
            "mode": "captions",
            "ui_last_tab": "captions",
            "speaker_pipeline": True,
            "file_input": str(self.audio),
            "file_output": str(self.output),
            "file_output_name": "round-trip",
            "model_dir": "models",
            "speaker_model": "small",
            "speaker_device": None,
            "speaker_offline": False,
            "caption_format": "ass",
            "language": "ja",
            "device": "intel-npu",
            "makecaptions": "compare",
            "subtype": "burn",
            "substyle": "Arial,24,yellow",
            "print_srt_to_console": True,
            "word_timestamps": True,
        })
        path = self.root / "settings.json"
        with mock.patch.object(run_manager, "settings_path", return_value=str(path)):
            run_manager.save_settings(settings)
            loaded = run_manager.load_settings()
            preview = run_manager.preview()

        self.assertTrue(loaded["speaker_pipeline"])
        self.assertIsNone(loaded["speaker_device"])
        self.assertEqual(loaded["makecaptions"], "compare")
        self.assertEqual(loaded["subtype"], "burn")
        self.assertEqual(preview["mode"], "captions")
        self.assertIsNone(run_manager.validate_settings(loaded))
        self.assertEqual(preview["argv"], [
            "--makecaptions", "--speaker_pipeline", "--caption_format", "ass",
            "--file_input", str(self.audio.resolve()),
            "--file_output", str(self.output.resolve()),
            "--file_output_name", "round-trip",
            "--model_dir", str((Path(run_manager._base_cwd()) / "models").resolve()),
            "--speaker_model", "small", "--device", "auto", "--language", "ja",
        ])
        self.assertNotIn("--print_srt_to_console", preview["argv"])
        self.assertNotIn("--word_timestamps", preview["argv"])


if __name__ == "__main__":
    unittest.main()
