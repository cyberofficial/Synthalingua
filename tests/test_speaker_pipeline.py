import unittest
from types import ModuleType
from unittest.mock import patch, mock_open

from modules.speaker_pipeline import activity_groups, local_model, normalize_segments, srt_time, transcribe_tracks


class PipelineTests(unittest.TestCase):
    def test_clips_and_labels_by_first_arrival(self):
        segments, labels = normalize_segments([(0.5, 3.0, "b"), (-1.0, 1.0, "a"),
                                                (3.0, 4.0, "x")], 32000)
        self.assertEqual(segments, [(0.0, 1.0, "a"), (0.5, 2.0, "b")])
        self.assertEqual(labels, {"a": "Speaker 1", "b": "Speaker 2"})

    def test_rejects_third_speaker(self):
        with self.assertRaisesRegex(ValueError, "at most two"):
            normalize_segments([(0, 1, "a"), (0, 1, "b"), (0, 1, "c")], 16000)

    def test_srt_time_rounds_across_minute(self):
        self.assertEqual(srt_time(59.9996), "00:01:00,000")

    def test_missing_local_model_fails_without_lookup(self):
        with patch("pathlib.Path.is_file", return_value=False):
            with self.assertRaisesRegex(FileNotFoundError, "Missing local model reference"):
                local_model("models", "tiny")

    def test_long_gap_groups_keep_offsets_and_detected_language(self):
        import numpy as np
        from pathlib import Path
        from types import SimpleNamespace

        calls = []
        class Engine:
            def transcribe(self, audio, **kwargs):
                calls.append((len(audio), kwargs["task"], kwargs["language"]))
                return iter([SimpleNamespace(start=0.25, end=0.75, text="speech")]), SimpleNamespace(language="ja")

        spans = [(0, 1, "a"), (1.5, 2, "a"), (20, 21, "a")]
        self.assertEqual(activity_groups(spans, "a", 22 * 16000), [(0, 32000), (320000, 336000)])
        self.assertEqual(activity_groups([(0, 65, "a")], "a", 65 * 16000),
                         [(0, 480000), (480000, 960000), (960000, 1040000)])
        with patch("modules.FasterWhisper.FasterWhisperModel", return_value=SimpleNamespace(audio_model=Engine())):
            original, translated = transcribe_tracks({"a": np.zeros(22 * 16000)}, {"a": "Speaker 1"},
                                                    Path("model"), "cpu", None, spans)
        self.assertEqual([(x[0], x[1]) for x in original], [(0.25, 0.75), (20.25, 20.75)])
        self.assertEqual(original, translated)
        self.assertEqual(calls, [(32000, "transcribe", None), (32000, "translate", "ja"),
                                 (16000, "transcribe", None), (16000, "translate", "ja")])

    def test_separation_recovers_gain_and_polarity_without_changing_solo(self):
        import numpy as np
        from pathlib import Path
        from modules import speaker_separation as sep

        t = np.arange(48000, dtype=np.float32) / 16000
        a = (0.5 * np.sin(2 * np.pi * 211 * t)).astype(np.float32)
        b = (0.25 * np.sin(2 * np.pi * 307 * t)).astype(np.float32)
        a[32000:] = 0
        b[:16000] = 0
        mixture = a + b
        estimates = np.column_stack((-4 * a, 5 * b))
        window = sep._Window(16000, 32000, 0, 48000, estimates)
        with patch.object(sep, "_load_separator", return_value=object()), \
             patch.object(sep, "_separate_window", return_value=window):
            tracks = sep.build_speaker_tracks(mixture, [(0, 2, "a"), (1, 3, "b")], Path("models"), device="cpu")
        np.testing.assert_allclose(tracks["a"], a, atol=1e-5)
        np.testing.assert_allclose(tracks["b"], b, atol=1e-5)
        self.assertLessEqual(max(np.max(np.abs(x)) for x in tracks.values()), 0.999)

    def test_each_track_runs_both_tasks_and_keeps_overlap(self):
        import numpy as np
        from types import SimpleNamespace

        class Engine:
            def transcribe(self, audio, **kwargs):
                calls.append(kwargs["task"])
                return iter([SimpleNamespace(start=0.25, end=0.75, text="hello")]), None

        calls = []
        with patch("modules.FasterWhisper.FasterWhisperModel", return_value=SimpleNamespace(audio_model=Engine())):
            original, translated = transcribe_tracks({"a": np.zeros(16000), "b": np.zeros(16000)},
                                                      {"a": "Speaker 1", "b": "Speaker 2"},
                                                      __import__("pathlib").Path("model"), "cpu", "en")
        self.assertEqual(calls, ["transcribe", "translate", "transcribe", "translate"])
        self.assertEqual([cue[:3] for cue in original], [(0.25, 0.75, "Speaker 1"), (0.25, 0.75, "Speaker 2")])
        self.assertEqual(original, translated)

    def test_run_orchestrates_aligned_tracks_and_outputs(self):
        import numpy as np
        from pathlib import Path
        from modules.speaker_pipeline import run
        diarizer = ModuleType("modules.speaker_diarization")
        separator = ModuleType("modules.speaker_separation")
        diarizer.diarize = lambda *a, **kw: [(0, 0.75, "a"), (0.5, 1, "b")]
        separator.build_speaker_tracks = lambda audio, *a, **kw: {"a": audio, "b": audio}
        cues = [(0.25, 0.7, "Speaker 1", "one"), (0.6, 0.9, "Speaker 2", "two")]
        with patch.dict("sys.modules", {diarizer.__name__: diarizer, separator.__name__: separator}), \
             patch("pathlib.Path.is_file", return_value=True), patch("pathlib.Path.is_dir", return_value=True), \
             patch("pathlib.Path.exists", return_value=False), patch("pathlib.Path.open", mock_open()), \
             patch("modules.speaker_pipeline.local_model", return_value=Path("snapshot")), \
             patch("modules.speaker_pipeline.subprocess.run") as ffmpeg, \
             patch("modules.speaker_pipeline.sf.read", return_value=(np.zeros(16000), 16000)), \
             patch("modules.speaker_pipeline.sf.write"), \
             patch("modules.speaker_pipeline.transcribe_tracks", return_value=(cues, cues)), \
             patch("modules.speaker_pipeline.write_srt") as write:
            outputs = run("input.wav", "out/job", "models")
        self.assertEqual(len(outputs), 5)
        self.assertIn("-protocol_whitelist", ffmpeg.call_args.args[0])
        self.assertEqual(write.call_count, 2)
        self.assertEqual(write.call_args_list[0].args[1], cues)


if __name__ == "__main__":
    unittest.main()
