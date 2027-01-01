from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from webux.yt_thumbnail import register as yt_thumb  # noqa: E402


@pytest.fixture
def video_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Fake video source dir with one video, pointed at via youtube config."""
    src = tmp_path / "video.mp4"
    src.write_bytes(b"fake-video")
    monkeypatch.setattr(
        yt_thumb, "_source_dir", lambda: tmp_path.resolve()
    )
    monkeypatch.setattr(
        yt_thumb, "_publish_cfg",
        lambda profile=None: {"video_source_path": str(tmp_path), "video_extensions": "mp4,mkv,webm"},
    )
    return tmp_path


async def _await_job(job_id: str, timeout: float = 10.0):
    """Wait for a background job worker to finish (test helper)."""
    import asyncio

    await asyncio.wait_for(yt_thumb._jobs[job_id]["done"].wait(), timeout=timeout)
    return await yt_thumb.job_status(job_id)


class TestManifest:
    def test_tab_registration(self):
        manifest = yt_thumb.register({})
        assert manifest.name == "yt_thumbnail"
        assert manifest.tab_label == "YT Thumbnail"
        assert manifest.group == "Publish"
        assert manifest.order == 47
        assert manifest.lazy is True
        paths = {r.path for r in manifest.api_router.routes}
        assert {
            "/compose", "/edit", "/overlay", "/list-videos", "/history",
            "/upload-sources", "/upload-thumbnail", "/adopt-thumbnail",
            "/push-thumbnail", "/download", "/config",
            "/list-engines", "/job/{job_id}",
        } <= paths


class TestHelpers:
    def test_next_version_empty(self, tmp_path: Path):
        assert yt_thumb._next_version(tmp_path, "video") == 1

    def test_next_version_increments(self, tmp_path: Path):
        # Only base files (``<stem>_thumb_<N>``) drive the counter —
        # overlay sidecars (``<stem>_thumb_overlay_<N>``) do not, same as
        # long_publish.
        (tmp_path / "video_thumb_1.png").touch()
        (tmp_path / "video_thumb_overlay_2.png").touch()
        assert yt_thumb._next_version(tmp_path, "video") == 2

    def test_place_thumb_renames(self, tmp_path: Path):
        overlay = tmp_path / "flux2cloud_42.png"
        base = tmp_path / "flux2cloud_42_base.png"
        overlay.touch()
        base.touch()
        new_overlay, new_base = yt_thumb._place_thumb(
            tmp_path, "video", str(overlay), str(base), 2
        )
        assert new_overlay == str((tmp_path / "video_thumb_overlay_2.png").resolve())
        assert new_base == str((tmp_path / "video_thumb_2.png").resolve())
        assert not overlay.exists() and not base.exists()

    def test_overlay_opts_skips_empties(self):
        cmd = yt_thumb._overlay_opts(["image"], fg="white", effect="band", size_pct=120)
        assert cmd == [
            "image",
            "--overlay-fg", "white",
            "--overlay-effect", "band",
            "--overlay-size-pct", "120",
        ]

    def test_overlay_opts_text_and_band_offsets_allow_negative(self):
        cmd = yt_thumb._overlay_opts(
            ["image"], offset_text=-12, offset_band=0
        )
        assert cmd == [
            "image", "--overlay-offset-text", "-12", "--overlay-offset-band", "0",
        ]

    def test_overlay_defaults_legacy_single_offset_splits(self, monkeypatch):
        monkeypatch.setattr(yt_thumb, "_publish_cfg", lambda: {
            "thumbnail_overlay_offset": 5,
        })
        monkeypatch.setattr(yt_thumb, "_image_overlay_defaults", lambda: {})
        d = yt_thumb._overlay_defaults()
        assert d["offset_text"] == 5
        assert d["offset_band"] == 5

    def test_overlay_defaults_dedicated_zero_beats_legacy(self, monkeypatch):
        monkeypatch.setattr(yt_thumb, "_publish_cfg", lambda: {
            "thumbnail_overlay_offset": 5,
            "thumbnail_overlay_offset_text": -10,
            "thumbnail_overlay_offset_band": 0,
        })
        monkeypatch.setattr(yt_thumb, "_image_overlay_defaults", lambda: {})
        d = yt_thumb._overlay_defaults()
        assert d["offset_text"] == -10
        assert d["offset_band"] == 0

    def test_overlay_defaults_fall_back_to_image_config_offsets(self, monkeypatch):
        monkeypatch.setattr(yt_thumb, "_publish_cfg", lambda: {})
        monkeypatch.setattr(yt_thumb, "_image_overlay_defaults", lambda: {
            "offset_text_pct": -4, "offset_band_pct": 8,
        })
        d = yt_thumb._overlay_defaults()
        assert d["offset_text"] == -4
        assert d["offset_band"] == 8

    def test_extract_video_id(self):
        assert (
            yt_thumb._extract_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
            == "dQw4w9WgXcQ"
        )
        assert yt_thumb._extract_video_id("https://youtu.be/dQw4w9WgXcQ") == "dQw4w9WgXcQ"
        assert yt_thumb._extract_video_id("") == ""
        assert yt_thumb._extract_video_id("not a url") == ""

    def test_parse_generate_output(self):
        out, base = yt_thumb._parse_generate_output('noise {"path": "/a.png", "base_path": "/b.png"} tail')
        assert (out, base) == ("/a.png", "/b.png")
        assert yt_thumb._parse_generate_output("no json here") == ("", "")

    def test_assert_inside_rejects_escape(self, tmp_path: Path):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            yt_thumb._assert_inside(Path("/etc/passwd"), tmp_path.resolve())
        assert exc.value.status_code == 403


class TestConfigEndpoint:
    def test_config_shape(self, video_dir: Path):
        import asyncio

        body = asyncio.run(yt_thumb.get_config())
        assert body["video_source_path"] == str(video_dir)
        assert body["video_extensions"] == "mp4,mkv,webm"
        assert "overlay_defaults" in body

    def test_list_videos(self, video_dir: Path):
        import asyncio

        body = asyncio.run(yt_thumb.list_videos(path="", extensions=""))
        assert len(body["videos"]) == 1
        assert body["videos"][0]["name"] == "video.mp4"
        assert body["videos"][0]["has_thumbnail"] is False

    def test_list_videos_missing_dir(self, tmp_path: Path):
        import asyncio

        body = asyncio.run(
            yt_thumb.list_videos(path=str(tmp_path / "nope"), extensions="mp4")
        )
        assert body["videos"] == [] and "error" in body

    def test_compose_requires_prompt(self, video_dir: Path):
        import asyncio
        from fastapi import HTTPException

        src = str((video_dir / "video.mp4").resolve())
        with pytest.raises(HTTPException):
            asyncio.run(
                yt_thumb.compose(
                    yt_thumb.ComposeRequest(source=src, prompt="  ", sources=[src])
                )
            )

    async def _run_job_to_end(self, job_id: str, timeout: float = 10.0):
        """Wait for a background job worker to finish (test helper)."""
        import asyncio

        await asyncio.wait_for(yt_thumb._jobs[job_id]["done"].wait(), timeout=timeout)
        return await yt_thumb.job_status(job_id)

    def test_compose_without_sources_is_text_to_image(
        self, video_dir: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Compose with no source images runs plain text-to-image (no -R)."""
        import asyncio

        captured: dict = {}
        fake_out = video_dir / "gen_raw.png"
        fake_out.write_bytes(b"fake-png")

        async def fake_run(job_id: str, cmd: list[str]):
            captured["cmd"] = cmd
            return json.dumps({"path": str(fake_out.resolve())})

        monkeypatch.setattr(yt_thumb, "_run_and_log", fake_run)
        src = str((video_dir / "video.mp4").resolve())

        async def _go():
            body = await yt_thumb.compose(
                yt_thumb.ComposeRequest(source=src, prompt="a scene", sources=[])
            )
            return await self._run_job_to_end(body["job_id"])

        status = asyncio.run(_go())
        assert status["status"] == "done"
        assert status["result"]["thumbnail"].endswith("video_thumb_overlay_1.png")
        assert "-R" not in captured["cmd"]
        assert "--size" in captured["cmd"]

    def test_compose_with_sources_passes_refs(
        self, video_dir: Path, monkeypatch: pytest.MonkeyPatch
    ):
        import asyncio

        ref = video_dir / "face.png"
        ref.write_bytes(b"fake-png")
        captured: dict = {}
        fake_out = video_dir / "gen_raw.png"
        fake_out.write_bytes(b"fake-png")

        async def fake_run(job_id: str, cmd: list[str]):
            captured["cmd"] = cmd
            return json.dumps({"path": str(fake_out.resolve())})

        monkeypatch.setattr(yt_thumb, "_run_and_log", fake_run)
        src = str((video_dir / "video.mp4").resolve())

        async def _go():
            body = await yt_thumb.compose(
                yt_thumb.ComposeRequest(
                    source=src, prompt="use image 0", sources=[str(ref.resolve())]
                )
            )
            return await self._run_job_to_end(body["job_id"])

        status = asyncio.run(_go())
        assert status["status"] == "done"
        assert captured["cmd"].count("-R") == 1
        assert str(ref.resolve()) in captured["cmd"]

    def test_compose_without_video_uses_draft(
        self, video_dir: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Compose does not need a selected video. Output lands in the draft workspace."""
        import asyncio

        fake_out = video_dir / "gen_raw.png"
        fake_out.write_bytes(b"fake-png")

        async def fake_run(job_id: str, cmd: list[str]):
            return json.dumps({"path": str(fake_out.resolve())})

        monkeypatch.setattr(yt_thumb, "_run_and_log", fake_run)

        async def _go():
            body = await yt_thumb.compose(
                yt_thumb.ComposeRequest(source="", prompt="a scene", sources=[])
            )
            return await self._run_job_to_end(body["job_id"])

        status = asyncio.run(_go())
        assert status["status"] == "done"
        assert status["result"]["thumbnail"].endswith("thumbnail_draft_thumb_overlay_1.png")
        assert (video_dir / "thumbnail_draft-long-meta.json").exists()

    def test_compose_applies_config_overlay_when_form_is_blank(
        self, video_dir: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """A closed config panel still supplies red text on a tall black band."""
        import asyncio

        captured: dict = {}
        fake_out = video_dir / "gen_raw.png"
        fake_out.write_bytes(b"fake-png")

        async def fake_run(job_id: str, cmd: list[str]):
            captured["cmd"] = cmd
            return json.dumps({"path": str(fake_out.resolve())})

        monkeypatch.setattr(yt_thumb, "_run_and_log", fake_run)
        monkeypatch.setattr(yt_thumb, "_publish_cfg", lambda: {
            "video_source_path": str(video_dir),
            "thumbnail_overlay_fg": "red",
            "thumbnail_overlay_bg": "black",
            "thumbnail_overlay_effect": "band",
            "thumbnail_overlay_band_size": 33,
        })

        async def _go():
            body = await yt_thumb.compose(
                yt_thumb.ComposeRequest(source="", prompt="a scene", sources=[])
            )
            return await self._run_job_to_end(body["job_id"])

        status = asyncio.run(_go())
        assert status["status"] == "done"
        cmd = captured["cmd"]
        assert cmd[cmd.index("--overlay-fg") + 1] == "red"
        assert cmd[cmd.index("--overlay-bg") + 1] == "black"
        assert cmd[cmd.index("--overlay-effect") + 1] == "band"
        assert cmd[cmd.index("--overlay-band-size") + 1] == "33"

    def test_push_requires_video(self, video_dir: Path):
        import asyncio
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            asyncio.run(yt_thumb.push_thumbnail(yt_thumb.PushRequest(source="")))
        assert exc.value.status_code == 400

    def test_edit_requires_prompt(self, video_dir: Path):
        import asyncio
        from fastapi import HTTPException

        src = str((video_dir / "video.mp4").resolve())
        with pytest.raises(HTTPException):
            asyncio.run(yt_thumb.edit(yt_thumb.EditRequest(source=src, prompt="")))

    def test_overlay_requires_title(self, video_dir: Path):
        import asyncio
        from fastapi import HTTPException

        src = str((video_dir / "video.mp4").resolve())
        with pytest.raises(HTTPException):
            asyncio.run(yt_thumb.overlay(yt_thumb.OverlayRequest(source=src, title=" ")))

    def test_download_escapes_root(self, video_dir: Path):
        import asyncio
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            asyncio.run(yt_thumb.download_file(file="/etc/passwd"))
        assert exc.value.status_code == 403

    def test_meta_roundtrip_shares_long_publish_keys(self, video_dir: Path):
        src = video_dir / "video.mp4"
        yt_thumb._save_meta(src, {"title": "hello"})
        meta = yt_thumb._update_meta_after(
            src, "/t/v_thumb_overlay_1.png", "/t/v_thumb_1.png", 1,
            prompt="a scene", overlay_title="SALE", overlay_subtitle="detail",
        )
        assert meta["title"] == "hello"  # other keys preserved
        assert meta["files"]["thumbnail"] == "/t/v_thumb_overlay_1.png"
        assert meta["files"]["thumbnail_base"] == "/t/v_thumb_1.png"
        assert meta["thumbnail_prompt"] == "a scene"
        assert meta["thumbnail_overlay_title"] == "SALE"
        assert meta["thumbnail_overlay_subtitle"] == "detail"
        stored = json.loads((video_dir / "video-long-meta.json").read_text())
        assert stored["thumbnail_version"] == 1


class TestJobs:
    def test_run_and_log_streams_stderr(self):
        """A real subprocess: stderr lines land in the job log live."""
        import asyncio

        async def _go():
            job_id = yt_thumb._new_job("test", "src")
            cmd = [
                sys.executable, "-c",
                "import sys; print('stage-one', file=sys.stderr); "
                "print('stage-two', file=sys.stderr); "
                "print('{\"path\": \"/x.png\"}')",
            ]
            stdout = await yt_thumb._run_and_log(job_id, cmd)
            log = "\n".join(yt_thumb._jobs[job_id]["log"])
            return stdout, log

        stdout, log = asyncio.run(_go())
        assert '{"path": "/x.png"}' in stdout
        assert "stage-one" in log and "stage-two" in log
        assert "exited code=0" in log

    def test_run_and_log_failure_raises_with_tail(self):
        import asyncio

        async def _go():
            job_id = yt_thumb._new_job("test", "src")
            cmd = [
                sys.executable, "-c",
                "import sys; print('boom-detail', file=sys.stderr); "
                "raise SystemExit(3)",
            ]
            with pytest.raises(RuntimeError, match="boom-detail"):
                await yt_thumb._run_and_log(job_id, cmd)

        asyncio.run(_go())

    def test_job_status_unknown_404(self):
        import asyncio
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            asyncio.run(yt_thumb.job_status("nope"))
        assert exc.value.status_code == 404

    def test_job_log_caps(self):
        job_id = yt_thumb._new_job("test", "src")
        for i in range(yt_thumb._JOB_LOG_MAX_LINES + 50):
            yt_thumb._job_log(job_id, f"line {i}")
        assert len(yt_thumb._jobs[job_id]["log"]) == yt_thumb._JOB_LOG_MAX_LINES
        yt_thumb._job_log(job_id, "x" * (yt_thumb._JOB_LOG_MAX_LINE + 100))
        assert len(yt_thumb._jobs[job_id]["log"][-1]) <= yt_thumb._JOB_LOG_MAX_LINE + 1

    def test_worker_error_marks_job(self, video_dir: Path):
        """A failing generate marks the job error (no exception escapes)."""
        import asyncio

        async def boom(job_id: str, cmd: list[str]):
            raise RuntimeError("synthetic failure")

        # Patch the seam indirectly: run a compose worker with a stub runner.
        orig = yt_thumb._run_and_log
        yt_thumb._run_and_log = boom
        try:
            async def _go():
                job_id = yt_thumb._new_job("compose", "src")
                src = str((video_dir / "video.mp4").resolve())
                req = yt_thumb.ComposeRequest(source=src, prompt="x", sources=[])
                await yt_thumb._compose_worker(job_id, req, video_dir / "video.mp4", [])
                return await yt_thumb.job_status(job_id)

            status = asyncio.run(_go())
        finally:
            yt_thumb._run_and_log = orig
        assert status["status"] == "error"
        assert "synthetic failure" in status["error"]


class TestSuggestions:
    def test_history_exposes_suggestions_and_flags(self, video_dir: Path):
        import asyncio

        src = video_dir / "video.mp4"
        (video_dir / "video_transcript.txt").write_text("bonjour", encoding="utf-8")
        yt_thumb._save_meta(src, {
            "thumbnail_prompt": "scene idea",
            "thumbnail_overlay_title": "TITRE",
            "video_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "files": {},
        })
        body = asyncio.run(yt_thumb.history(source=str(src)))
        assert body["scene_suggestion"] == "scene idea"
        assert body["overlay_title"] == "TITRE"
        assert body["has_transcript"] is True
        assert body["transcript_path"].endswith("video_transcript.txt")
        assert body["published"] is True
        assert body["video_url"].endswith("dQw4w9WgXcQ")

    def test_history_draft_has_no_transcript(self, video_dir: Path):
        import asyncio

        body = asyncio.run(yt_thumb.history(source=""))
        assert body["has_transcript"] is False
        assert body["published"] is False
        assert body["scene_suggestion"] == ""

    def test_suggest_scene_reuses_transcript(
        self, video_dir: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """A transcript on disk means no Whisper pass — only ``prompt apply``."""
        import asyncio

        calls: list[list[str]] = []

        async def fake_run(job_id: str, cmd: list[str], env=None):
            calls.append(list(cmd))
            return "A DRAMATIC SCENE"

        monkeypatch.setattr(yt_thumb, "_run_and_log", fake_run)
        monkeypatch.setattr(yt_thumb, "_publish_cfg", lambda profile=None: {
            "video_source_path": str(video_dir),
            "default_thumbnail_prompt": "youtube-thumbnail",
        })
        (video_dir / "video_transcript.txt").write_text("bonjour", encoding="utf-8")
        src = str((video_dir / "video.mp4").resolve())

        async def _go():
            body = await yt_thumb.suggest_scene(yt_thumb.SuggestRequest(source=src))
            return await _await_job(body["job_id"])

        status = asyncio.run(_go())
        assert status["status"] == "done", status
        assert status["result"]["scene"] == "A DRAMATIC SCENE"
        assert len(calls) == 1
        assert calls[0][1:3] == ["apply", "youtube-thumbnail"]
        assert not any("extract-transcript" in c for c in calls)
        meta = json.loads((video_dir / "video-long-meta.json").read_text())
        assert meta["thumbnail_prompt"] == "A DRAMATIC SCENE"
        assert meta["files"]["transcript_txt"].endswith("video_transcript.txt")

    def test_suggest_scene_passes_guideline_argument(
        self, video_dir: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """A prompt template declaring {guideline} gets the brief as an arg."""
        import asyncio

        calls: list[list[str]] = []
        seen: dict[str, str] = {}

        async def fake_run(job_id: str, cmd: list[str], env=None):
            calls.append(list(cmd))
            if "get" in cmd:
                return json.dumps({"parameters": ["transcript", "guideline"]})
            arg = next(a for a in cmd if a.startswith("guideline=@"))
            seen["path"] = arg.split("=", 1)[1][1:]
            seen["text"] = Path(seen["path"]).read_text(encoding="utf-8")
            return "A GUIDED SCENE"

        monkeypatch.setattr(yt_thumb, "_run_and_log", fake_run)
        monkeypatch.setattr(yt_thumb, "_publish_cfg", lambda profile=None: {
            "video_source_path": str(video_dir),
            "default_thumbnail_prompt": "youtube-thumbnail",
        })
        (video_dir / "video_transcript.txt").write_text("bonjour", encoding="utf-8")
        src = str((video_dir / "video.mp4").resolve())

        async def _go():
            body = await yt_thumb.suggest_scene(yt_thumb.SuggestRequest(
                source=src, guideline="un homme en costume, fond noir",
            ))
            return await _await_job(body["job_id"])

        status = asyncio.run(_go())
        assert status["status"] == "done", status
        assert status["result"]["scene"] == "A GUIDED SCENE"
        assert calls[0][1:4] == ["get", "youtube-thumbnail", "--format"]
        assert calls[1][1:3] == ["apply", "youtube-thumbnail"]
        assert any(a.startswith("transcript=@") for a in calls[1])
        assert seen["text"] == "un homme en costume, fond noir"
        # The temp guideline file is removed once the prompt has run.
        assert not Path(seen["path"]).exists()

    def test_suggest_scene_merges_guideline_when_template_lacks_placeholder(
        self, video_dir: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """An older/custom template without {guideline} gets a merged input."""
        import asyncio

        calls: list[list[str]] = []
        seen: dict[str, str] = {}

        async def fake_run(job_id: str, cmd: list[str], env=None):
            calls.append(list(cmd))
            if "get" in cmd:
                return json.dumps({"parameters": ["transcript"]})
            arg = next(a for a in cmd if a.startswith("transcript=@"))
            seen["path"] = arg.split("=", 1)[1][1:]
            seen["input"] = Path(seen["path"]).read_text(encoding="utf-8")
            return "MERGED SCENE"

        monkeypatch.setattr(yt_thumb, "_run_and_log", fake_run)
        monkeypatch.setattr(yt_thumb, "_publish_cfg", lambda profile=None: {
            "video_source_path": str(video_dir),
            "default_thumbnail_prompt": "old-thumbnail-prompt",
        })
        (video_dir / "video_transcript.txt").write_text(
            "bonjour le monde", encoding="utf-8"
        )
        src = str((video_dir / "video.mp4").resolve())

        async def _go():
            body = await yt_thumb.suggest_scene(yt_thumb.SuggestRequest(
                source=src, guideline="une scène dans le noir",
            ))
            return await _await_job(body["job_id"])

        status = asyncio.run(_go())
        assert status["status"] == "done", status
        assert status["result"]["scene"] == "MERGED SCENE"
        assert calls[1][1:3] == ["apply", "old-thumbnail-prompt"]
        assert not any(a.startswith("guideline=@") for a in calls[1])
        assert "guideline=" in calls[1]
        assert "une scène dans le noir" in seen["input"]
        assert "bonjour le monde" in seen["input"]
        assert not Path(seen["path"]).exists()

    def test_suggest_title_transcribes_when_missing(
        self, video_dir: Path, monkeypatch: pytest.MonkeyPatch
    ):
        import asyncio

        calls: list[list[str]] = []

        async def fake_run(job_id: str, cmd: list[str], env=None):
            calls.append(list(cmd))
            if "extract-transcript" in cmd:
                out = Path(cmd[cmd.index("-o") + 1])
                out.write_text("bonjour le monde", encoding="utf-8")
            return "MON TITRE"

        monkeypatch.setattr(yt_thumb, "_run_and_log", fake_run)
        monkeypatch.setattr(yt_thumb, "_publish_cfg", lambda profile=None: {
            "video_source_path": str(video_dir),
            "default_thumbnail_overlay_prompt": "",
            "transcript_mode": "normal",
            "transcript_language": "fr",
            "transcript_model": "medium",
        })
        src = str((video_dir / "video.mp4").resolve())

        async def _go():
            body = await yt_thumb.suggest_overlay_title(
                yt_thumb.SuggestRequest(source=src)
            )
            return await _await_job(body["job_id"])

        status = asyncio.run(_go())
        assert status["status"] == "done", status
        assert status["result"]["title"] == "MON TITRE"
        assert calls[0][1] == "extract-transcript"
        assert calls[0][-1] != "--use-groq"
        assert calls[1][1:3] == ["apply", "youtube-thumbnail-title"]
        meta = json.loads((video_dir / "video-long-meta.json").read_text())
        assert meta["thumbnail_overlay_title"] == "MON TITRE"
        assert meta["files"]["transcript_txt"].endswith("video_transcript.txt")

    def test_suggest_refuses_when_transcript_mode_none(
        self, video_dir: Path, monkeypatch: pytest.MonkeyPatch
    ):
        import asyncio

        async def fake_run(job_id: str, cmd: list[str], env=None):  # pragma: no cover
            raise AssertionError("no subprocess expected")

        monkeypatch.setattr(yt_thumb, "_run_and_log", fake_run)
        monkeypatch.setattr(yt_thumb, "_publish_cfg", lambda profile=None: {
            "video_source_path": str(video_dir),
            "transcript_mode": "none",
        })
        src = str((video_dir / "video.mp4").resolve())

        async def _go():
            body = await yt_thumb.suggest_scene(yt_thumb.SuggestRequest(source=src))
            return await _await_job(body["job_id"])

        status = asyncio.run(_go())
        assert status["status"] == "error"
        assert "Transcript mode is disabled" in status["error"]

    def test_suggest_requires_video(self, video_dir: Path):
        import asyncio
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            asyncio.run(yt_thumb.suggest_scene(yt_thumb.SuggestRequest(source="")))
        assert exc.value.status_code == 400


def _png_bytes(width: int = 1280, height: int = 720) -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (width, height), "red").save(buf, format="PNG")
    return buf.getvalue()


def _upload(data: bytes, filename: str):
    import io

    from starlette.datastructures import UploadFile

    return UploadFile(file=io.BytesIO(data), filename=filename)


class TestExternalBase:
    def test_upload_base_copies_image_next_to_video(self, video_dir: Path):
        import asyncio

        src = (video_dir / "video.mp4").resolve()
        body = asyncio.run(
            yt_thumb.upload_base(source=str(src), file=_upload(_png_bytes(), "art.png"))
        )
        path = Path(body["path"])
        assert path.parent == video_dir.resolve()
        assert path.name.startswith("video_ext_") and path.suffix == ".png"
        assert path.read_bytes() == _png_bytes()
        assert (body["width"], body["height"]) == (1280, 720)

    def test_upload_base_rejects_non_image(self, video_dir: Path):
        import asyncio

        from fastapi import HTTPException

        src = (video_dir / "video.mp4").resolve()
        with pytest.raises(HTTPException) as exc:
            asyncio.run(
                yt_thumb.upload_base(
                    source=str(src), file=_upload(b"not an image", "art.png")
                )
            )
        assert exc.value.status_code == 400

    def test_upload_base_rejects_unsupported_extension(self, video_dir: Path):
        import asyncio

        from fastapi import HTTPException

        src = (video_dir / "video.mp4").resolve()
        with pytest.raises(HTTPException) as exc:
            asyncio.run(
                yt_thumb.upload_base(source=str(src), file=_upload(b"x", "art.gif"))
            )
        assert exc.value.status_code == 400

    def test_overlay_on_external_image_creates_new_version(
        self, video_dir: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """An imported base must not overwrite the current versioned thumbnail."""
        import asyncio

        src = (video_dir / "video.mp4").resolve()
        ext = video_dir / "video_ext_abcd.png"
        ext.write_bytes(_png_bytes())
        current_base = video_dir / "video_thumb_1.png"
        current_base.write_bytes(_png_bytes())
        yt_thumb._save_meta(src, {
            "thumbnail_version": 1,
            "files": {"thumbnail": str(current_base)},
        })

        async def fake_run(job_id: str, cmd: list[str], env=None):
            base = Path(cmd[2])
            out = base.with_name(base.stem + "_overlay" + base.suffix)
            out.write_bytes(_png_bytes())
            return f'{{"path": "{out}"}}'

        monkeypatch.setattr(yt_thumb, "_run_and_log", fake_run)
        job_id = yt_thumb._new_job("overlay", str(src))
        req = yt_thumb.OverlayRequest(source=str(src), base=str(ext), title="TITRE")
        asyncio.run(yt_thumb._overlay_worker(job_id, req, src, str(ext), "TITRE"))

        job = yt_thumb._jobs[job_id]
        assert job["status"] == "done", job["error"]
        assert Path(job["result"]["thumbnail"]).name == "video_thumb_overlay_2.png"
        assert Path(job["result"]["base"]).name == "video_thumb_2.png"
        # Version 1 is untouched.
        assert current_base.exists()
        meta = json.loads((video_dir / "video-long-meta.json").read_text())
        assert meta["thumbnail_version"] == 2


class TestAdoptThumbnail:
    """Clicking a history version must be enough to make it Current."""

    def test_adopt_existing_version_updates_meta_without_copying(
        self, video_dir: Path
    ):
        import asyncio

        src = (video_dir / "video.mp4").resolve()
        version = video_dir / "video_thumb_2.png"
        version.write_bytes(_png_bytes())
        yt_thumb._save_meta(src, {
            "thumbnail_version": 1,
            "files": {"thumbnail": str(video_dir / "video_thumb_1.png")},
        })

        body = asyncio.run(
            yt_thumb.adopt_thumbnail(
                yt_thumb.AdoptRequest(source=str(src), path=str(version))
            )
        )

        assert body["path"] == str(version.resolve())
        assert body["name"] == "video_thumb_2.png"
        assert body["version"] == 2
        assert (body["width"], body["height"]) == (1280, 720)
        # In place: no new version file was created.
        assert sorted(p.name for p in video_dir.glob("video_thumb_*.png")) == [
            "video_thumb_2.png"
        ]
        meta = json.loads((video_dir / "video-long-meta.json").read_text())
        assert meta["files"]["thumbnail"] == str(version.resolve())
        assert meta["thumbnail_version"] == 2

    def test_adopt_foreign_image_keeps_current_version(self, video_dir: Path):
        import asyncio

        src = (video_dir / "video.mp4").resolve()
        ext = video_dir / "video_ext_abcd.png"
        ext.write_bytes(_png_bytes())
        yt_thumb._save_meta(src, {"thumbnail_version": 4, "files": {}})

        body = asyncio.run(
            yt_thumb.adopt_thumbnail(
                yt_thumb.AdoptRequest(source=str(src), path=str(ext))
            )
        )

        assert body["version"] == 4
        meta = json.loads((video_dir / "video-long-meta.json").read_text())
        assert meta["thumbnail_version"] == 4

    def test_adopt_requires_path(self, video_dir: Path):
        import asyncio

        from fastapi import HTTPException

        src = (video_dir / "video.mp4").resolve()
        with pytest.raises(HTTPException) as exc:
            asyncio.run(
                yt_thumb.adopt_thumbnail(
                    yt_thumb.AdoptRequest(source=str(src), path="  ")
                )
            )
        assert exc.value.status_code == 400

    def test_adopt_requires_video(self, video_dir: Path):
        import asyncio

        from fastapi import HTTPException

        img = video_dir / "video_thumb_1.png"
        img.write_bytes(_png_bytes())
        with pytest.raises(HTTPException) as exc:
            asyncio.run(
                yt_thumb.adopt_thumbnail(
                    yt_thumb.AdoptRequest(source="", path=str(img))
                )
            )
        assert exc.value.status_code == 400

    def test_adopt_rejects_path_outside_source_dir(self, video_dir: Path, tmp_path: Path):
        import asyncio

        from fastapi import HTTPException

        src = (video_dir / "video.mp4").resolve()
        outside = tmp_path.parent / "outside.png"
        outside.write_bytes(_png_bytes())
        with pytest.raises(HTTPException) as exc:
            asyncio.run(
                yt_thumb.adopt_thumbnail(
                    yt_thumb.AdoptRequest(source=str(src), path=str(outside))
                )
            )
        assert exc.value.status_code == 403

    def test_adopt_rejects_unsupported_extension(self, video_dir: Path):
        import asyncio

        from fastapi import HTTPException

        src = (video_dir / "video.mp4").resolve()
        bad = video_dir / "video_thumb_1.gif"
        bad.write_bytes(b"GIF89a")
        with pytest.raises(HTTPException) as exc:
            asyncio.run(
                yt_thumb.adopt_thumbnail(
                    yt_thumb.AdoptRequest(source=str(src), path=str(bad))
                )
            )
        assert exc.value.status_code == 400
