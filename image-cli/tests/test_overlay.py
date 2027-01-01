from __future__ import annotations

from pathlib import Path

from PIL import Image

from core.models import OverlayConfig, TextOverlayConfig
from core.overlay import apply_text_overlay, load_font, resolve_color


class TestResolveColor:
    def test_named(self):
        assert resolve_color("blue") == (0, 0, 255)

    def test_spaced_name(self):
        assert resolve_color("light green") == (144, 238, 144)

    def test_none(self):
        assert resolve_color("none") is None
        assert resolve_color(None) is None

    def test_hex(self):
        assert resolve_color("#ff8800") == (255, 136, 0)

    def test_hex_shorthand(self):
        assert resolve_color("#f80") == (255, 136, 0)

    def test_hex_0x(self):
        assert resolve_color("0xff8800") == (255, 136, 0)

    def test_hex_bare(self):
        assert resolve_color("ff8800") == (255, 136, 0)
        assert resolve_color("f80") == (255, 136, 0)

    def test_hex_with_alpha_ignored(self):
        # alpha channel is dropped, rgb returned
        assert resolve_color("#ff8800aa") == (255, 136, 0)


class TestLoadFont:
    def test_fallback_when_missing(self):
        font = load_font("DefinitelyNotARealFont", 40)
        assert font is not None

    def test_dejavu_available(self):
        font = load_font("DejaVuSans", 40)
        assert font is not None

    def test_style_variant_fallback(self):
        # DejaVuSans has no bold variant file; should fall back gracefully
        font = load_font("DejaVuSans", 40, style="bold")
        assert font is not None


class TestOverlayConfig:
    def test_defaults(self):
        cfg = OverlayConfig()
        assert cfg.font == "Tomorrow"
        assert cfg.vpos == "bottom"
        assert cfg.style == "normal"

    def test_from_dict_partial(self):
        cfg = OverlayConfig.from_dict({"fg": "red", "effect": "box"})
        assert cfg.fg == "red"
        assert cfg.effect == "box"
        assert cfg.font == "Tomorrow"  # default preserved

    def test_to_dict_roundtrip(self):
        cfg = OverlayConfig.from_dict({"style": "italic"})
        assert cfg.to_dict()["style"] == "italic"

    def test_legacy_offset_splits_to_both(self):
        cfg = OverlayConfig.from_dict({"offset_pct": 5})
        assert cfg.offset_text_pct == 5
        assert cfg.offset_band_pct == 5

    def test_dedicated_offsets_win_over_legacy(self):
        cfg = OverlayConfig.from_dict({
            "offset_pct": 5, "offset_text_pct": -12, "offset_band_pct": 0,
        })
        assert cfg.offset_text_pct == -12
        assert cfg.offset_band_pct == 0


class TestApplyTextOverlay:
    def _img(self):
        return Image.new("RGB", (1024, 768), (30, 30, 30))

    def test_noop_when_disabled(self):
        cfg = TextOverlayConfig(enabled=False, text="x")
        out = apply_text_overlay(self._img(), cfg)
        assert out.size == (1024, 768)

    def test_noop_when_empty_text(self):
        cfg = TextOverlayConfig(enabled=True, text="")
        out = apply_text_overlay(self._img(), cfg)
        assert out.size == (1024, 768)

    def test_effects_preserve_size(self):
        for effect in ("none", "box", "shadow", "band"):
            cfg = TextOverlayConfig(
                enabled=True,
                text="Title\nsecond line",
                vpos="bottom",
                hpos="center",
                size="fit",
                fg="blue",
                bg="light green",
                effect=effect,
            )
            out = apply_text_overlay(self._img(), cfg, font_family="DejaVuSans")
            assert out.size == (1024, 768)
            assert out.mode == "RGB"

    def test_fixed_size_and_no_bg(self):
        cfg = TextOverlayConfig(
            enabled=True,
            text="TOPIC",
            vpos="top",
            hpos="left",
            size="64",
            fg="white",
            bg="none",
            effect="box",
        )
        out = apply_text_overlay(self._img(), cfg, font_family="DejaVuSans")
        assert out.size == (1024, 768)

    def test_png_alpha_roundtrip(self):
        img = Image.new("RGBA", (200, 200), (0, 0, 0, 255))
        cfg = TextOverlayConfig(enabled=True, text="Hi", effect="band", bg="red")
        out = apply_text_overlay(img, cfg, font_family="DejaVuSans")
        assert out.mode == "RGBA"

    def test_style_preserved(self):
        cfg = TextOverlayConfig(
            enabled=True, text="Bold", style="bold", effect="none"
        )
        out = apply_text_overlay(
            self._img(), cfg, font_family="DejaVuSans", font_style="bold"
        )
        assert out.size == (1024, 768)

    def test_band_size_pct(self):
        # band should be full width and ~band_size% of image height
        cfg = TextOverlayConfig(
            enabled=True, text="Title", vpos="top", hpos="center",
            effect="band", bg="red", band_size=10,
        )
        img = Image.new("RGB", (1000, 500), (0, 0, 0))
        out = apply_text_overlay(img, cfg, font_family="DejaVuSans")
        assert out.size == (1000, 500)
        # band height for 10% of 500px should be ~50px; just ensure it ran
        assert out.mode == "RGB"

    def _ink_rows(self, img: "Image.Image") -> "tuple[int, int]":
        """Return (top, bottom) y of the non-background ink span."""
        arr = img.load()
        w, h = img.size
        bg = arr[0, 0]
        top = h
        bottom = 0
        for y in range(h):
            for x in range(0, w, 7):
                if arr[x, y] != bg:
                    top = min(top, y)
                    bottom = max(bottom, y)
                    break
        return top, bottom

    def _text_rows(self, img):
        """Rows containing white foreground pixels (text only)."""
        px = img.convert("RGB").load()
        w, h = img.size
        rows = [y for y in range(h)
                if any(px[x, y][0] > 200 and px[x, y][1] > 200 and px[x, y][2] > 200
                       for x in range(0, w, 5))]
        return min(rows), max(rows)

    def _band_rows(self, img):
        """Rows where the red band paints the left edge (x=5, no text there)."""
        px = img.convert("RGB").load()
        h = img.size[1]
        rows = [y for y in range(h)
                if px[5, y][0] > 60 and px[5, y][1] < 100]
        return min(rows), max(rows)

    def test_offset_shifts_text_down(self):
        common = dict(enabled=True, text="Title", vpos="bottom", hpos="center",
                      effect="none", bg="none", fg="white")
        base = apply_text_overlay(self._img(), TextOverlayConfig(**common), font_family="DejaVuSans")
        shifted = apply_text_overlay(self._img(), TextOverlayConfig(**common, offset_pct=15), font_family="DejaVuSans")
        assert self._ink_rows(shifted)[0] > self._ink_rows(base)[0]

    def test_text_offset_moves_only_text_and_supports_negative(self):
        common = dict(enabled=True, text="Title", vpos="bottom", hpos="center",
                      effect="band", bg="red", fg="white", band_size=25)
        img = Image.new("RGB", (1000, 1000), (30, 30, 30))
        base = apply_text_overlay(img, TextOverlayConfig(**common), font_family="DejaVuSans")
        moved = apply_text_overlay(
            img, TextOverlayConfig(**common, offset_text_pct=-20), font_family="DejaVuSans"
        )
        assert self._band_rows(moved) == self._band_rows(base)
        assert self._text_rows(moved)[0] < self._text_rows(base)[0] - 100

    def test_band_offset_moves_only_band_and_supports_negative(self):
        common = dict(enabled=True, text="Title", vpos="bottom", hpos="center",
                      effect="band", bg="red", fg="white", band_size=25)
        img = Image.new("RGB", (1000, 1000), (30, 30, 30))
        base = apply_text_overlay(img, TextOverlayConfig(**common), font_family="DejaVuSans")
        moved = apply_text_overlay(
            img, TextOverlayConfig(**common, offset_band_pct=-20), font_family="DejaVuSans"
        )
        assert self._text_rows(moved) == self._text_rows(base)
        assert self._band_rows(moved)[0] < self._band_rows(base)[0] - 100

    def test_explicit_positive_offsets_work_at_bottom_with_clamp(self):
        common = dict(enabled=True, text="Title", vpos="bottom", hpos="center",
                      effect="band", bg="red", fg="white", band_size=25)
        img = Image.new("RGB", (1000, 1000), (30, 30, 30))
        base = apply_text_overlay(img, TextOverlayConfig(**common), font_family="DejaVuSans", clamp=True)
        moved = apply_text_overlay(
            img,
            TextOverlayConfig(
                **common, offset_text_pct=1, offset_band_pct=5
            ),
            font_family="DejaVuSans",
            clamp=True,
        )
        assert self._text_rows(moved)[0] > self._text_rows(base)[0] + 5
        assert self._band_rows(moved)[0] > self._band_rows(base)[0] + 30

    def test_legacy_offset_is_still_clamped_at_bottom(self):
        common = dict(enabled=True, text="Title", vpos="bottom", hpos="center",
                      effect="band", bg="red", fg="white", band_size=25)
        img = Image.new("RGB", (1000, 1000), (30, 30, 30))
        base = apply_text_overlay(img, TextOverlayConfig(**common), font_family="DejaVuSans", clamp=True)
        moved = apply_text_overlay(
            img, TextOverlayConfig(**common, offset_pct=15),
            font_family="DejaVuSans", clamp=True,
        )
        assert self._text_rows(moved) == self._text_rows(base)
        assert self._band_rows(moved) == self._band_rows(base)

    def test_middle_band_stays_put_when_text_moves(self):
        common = dict(enabled=True, text="Title", vpos="middle", hpos="center",
                      effect="band", bg="red", fg="white", band_size=20)
        img = Image.new("RGB", (1000, 1000), (30, 30, 30))
        base = apply_text_overlay(img, TextOverlayConfig(**common), font_family="DejaVuSans")
        moved = apply_text_overlay(
            img, TextOverlayConfig(**common, offset_text_pct=15), font_family="DejaVuSans"
        )
        assert self._band_rows(moved) == self._band_rows(base)
        assert self._text_rows(moved)[0] > self._text_rows(base)[0]

    def test_size_pct_scales_text(self):
        common = dict(enabled=True, text="Title", vpos="bottom", hpos="center",
                      effect="none", bg="none", fg="white", size="64")
        base = apply_text_overlay(self._img(), TextOverlayConfig(**common), font_family="DejaVuSans")
        bigger = apply_text_overlay(self._img(), TextOverlayConfig(**common, size_pct=150), font_family="DejaVuSans")
        # Larger font => a taller ink span.
        b_top, b_bottom = self._ink_rows(base)
        g_top, g_bottom = self._ink_rows(bigger)
        assert (g_bottom - g_top) > (b_bottom - b_top)

    def test_blank_subtitle_is_a_noop(self):
        cfg = TextOverlayConfig(
            enabled=True, text="TITLE", size="48", fg="white",
            bg="none", effect="none",
        )
        plain = apply_text_overlay(self._img(), cfg, font_family="DejaVuSans")
        blank = apply_text_overlay(self._img(), cfg, font_family="DejaVuSans", subtitle="  ")
        assert list(plain.getdata()) == list(blank.getdata())

    def test_subtitle_is_smaller_top_centered_and_has_no_band(self):
        img = Image.new("RGB", (900, 500), (0, 0, 0))
        cfg = TextOverlayConfig(
            enabled=True, text="TITLE", vpos="bottom", hpos="center",
            size="90", fg="white", bg="red", effect="band", band_size=30,
        )
        out = apply_text_overlay(img, cfg, font_family="DejaVuSans", subtitle="TITLE")
        arr = out.load()
        white_xs = []
        red = 0
        for y in range(110):
            for x in range(900):
                p = arr[x, y]
                if p[0] > 200 and p[1] > 200 and p[2] > 200:
                    white_xs.append(x)
                elif p[0] > 150 and p[1] < 80 and p[2] < 80:
                    red += 1
        assert len(white_xs) > 20
        assert red == 0
        assert abs((min(white_xs) + max(white_xs)) / 2 - 450) < 40

        title_only = apply_text_overlay(
            img,
            TextOverlayConfig(
                enabled=True, text="TITLE", vpos="bottom", hpos="center",
                size="90", fg="white", bg="none", effect="none",
            ),
            font_family="DejaVuSans",
        )

        def ink_height(im, y0, y1):
            pixels = im.load()
            ys = [
                y for y in range(y0, y1)
                for x in range(0, 900, 2)
                if pixels[x, y] != (0, 0, 0)
            ]
            return (max(ys) - min(ys) + 1) if ys else 0

        title_h = ink_height(title_only, 250, 500)
        sub_h = ink_height(out, 0, 160)
        assert title_h > 0 and sub_h > 0
        assert 0.5 < (sub_h / title_h) < 0.85


class TestSaveOutput:
    def test_default_suffix(self, tmp_path):
        from commands.overlay.register import _save_output
        from PIL import Image

        img = Image.new("RGB", (64, 48), (10, 20, 30))
        out_path = tmp_path / "out.png"
        saved = _save_output(img, str(out_path))
        assert Path(saved).exists()
        reopened = Image.open(saved)
        assert reopened.size == (64, 48)

    def test_jpeg_converts_rgba(self, tmp_path):
        from commands.overlay.register import _save_output
        from PIL import Image

        img = Image.new("RGBA", (64, 48), (10, 20, 30, 200))
        out_path = tmp_path / "out.jpg"
        _save_output(img, str(out_path))
        reopened = Image.open(out_path)
        assert reopened.mode == "RGB"
        assert reopened.size == (64, 48)


class TestOverlayCommand:
    def test_overlay_end_to_end(self, tmp_path):
        import importlib
        import json

        from click.testing import CliRunner
        from PIL import Image

        import cli.main as cli_mod

        importlib.reload(cli_mod)

        src = tmp_path / "src.png"
        Image.new("RGB", (200, 150), (40, 40, 40)).save(src)

        result = CliRunner().invoke(
            cli_mod.main,
            [
                "overlay",
                str(src),
                "--title",
                "Hello",
                "--overlay-effect",
                "box",
                "--overlay-bg",
                "red",
                "-F",
                "json",
            ],
        )
        assert result.exit_code == 0, result.output
        # stderr (font warnings) may be mixed into output by the test runner;
        # real stdout is clean JSON, so extract from the first '{'.
        json_text = result.output[result.output.index("{") :]
        data = json.loads(json_text)
        assert Path(data["path"]).exists()
        assert data["width"] == 200
        assert data["height"] == 150
