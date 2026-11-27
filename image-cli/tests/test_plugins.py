from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Fully initialize native modules at collection time, before any test
# patches sys.modules with fakes: a first real import that lands inside a
# mocked context leaves torch/bitsandbytes half-initialized and later
# imports explode (duplicate torch.library registration).
import torch  # noqa: F401,E402

try:
    import bitsandbytes  # noqa: F401,E402
except ImportError:
    bitsandbytes = None  # noqa: E402


class TestPluginSystem:
    """Test plugin discovery and registration."""

    def test_discover_plugins(self):
        """Test that plugins are discoverable."""
        from common.core.registry import discover_plugins
        from core.config import get_default_config

        config = get_default_config()
        tool_root = Path(__file__).resolve().parents[1]

        manifests = discover_plugins(config, tool_root=tool_root)
        assert "flux2" in manifests
        assert "qwen21" in manifests

    def test_flux2_plugin_manifest(self):
        """Test flux2 plugin manifest structure."""
        from plugins.flux2.register import register

        manifest = register({})
        assert manifest.name == "flux2"
        assert manifest.engine_class is not None
        assert hasattr(manifest, "cli_options")

    def test_plugin_base_class(self):
        """Test ImageEnginePlugin abstract base class."""
        from plugins.base import ImageEnginePlugin

        assert hasattr(ImageEnginePlugin, "generate")
        assert hasattr(ImageEnginePlugin, "supports_img2img")
        assert hasattr(ImageEnginePlugin, "supports_seeds")
        assert hasattr(ImageEnginePlugin, "get_default_size")
        assert hasattr(ImageEnginePlugin, "get_default_steps")
        assert hasattr(ImageEnginePlugin, "get_default_guidance_scale")


class TestFlux2Plugin:
    """Test FLUX.2 plugin implementation."""

    def test_plugin_instantiation(self):
        """Test that flux2 plugin can be instantiated."""
        from plugins.flux2.plugin import Flux2EnginePlugin
        from core.models import EngineConfig

        config = EngineConfig(model_path="/nonexistent/path")
        plugin = Flux2EnginePlugin(config)

        assert plugin.name == "flux2"
        assert plugin.supports_img2img() is True
        assert plugin.supports_seeds() is True

    def test_plugin_defaults(self):
        """Test plugin default values."""
        from plugins.flux2.plugin import Flux2EnginePlugin

        plugin = Flux2EnginePlugin({})
        width, height = plugin.get_default_size()
        assert width == 1024
        assert height == 1024
        assert plugin.get_default_steps() == 4
        assert plugin.get_default_guidance_scale() == 1.0

    def test_validate_model_path_nonexistent(self):
        """Test model path validation with nonexistent path."""
        from plugins.flux2.plugin import Flux2EnginePlugin

        plugin = Flux2EnginePlugin({"model_path": "/nonexistent/path"})
        assert plugin.validate_model_path() is False

    def test_validate_model_path_empty_string(self):
        """Test model path validation with empty string."""
        from plugins.flux2.plugin import Flux2EnginePlugin

        plugin = Flux2EnginePlugin({"model_path": ""})
        assert plugin.validate_model_path() is False

    def test_resolve_prefers_configured_directory(self, tmp_path: Path):
        from plugins.flux2.plugin import resolve_flux2_weights

        model = tmp_path / "klein"
        model.mkdir()
        (model / "model_index.json").write_text("{}")
        path, local_only = resolve_flux2_weights(
            str(model), hf_hub=tmp_path / "empty-hub", extra_dirs=[]
        )
        assert path == str(model.resolve())
        assert local_only is True

    def test_resolve_falls_back_to_local_klein_cache(self, tmp_path: Path):
        """A hub id that is not cached uses the local Klein 4B snapshot."""
        from plugins.flux2.plugin import CANONICAL_KLEIN_REPO, resolve_flux2_weights

        snap = (
            tmp_path
            / "hub"
            / ("models--" + CANONICAL_KLEIN_REPO.replace("/", "--"))
            / "snapshots"
            / "abc"
        )
        snap.mkdir(parents=True)
        (snap / "model_index.json").write_text("{}")
        path, local_only = resolve_flux2_weights(
            "black-forest-labs/FLUX.2-12B", hf_hub=tmp_path / "hub", extra_dirs=[]
        )
        assert path == str(snap)
        assert local_only is True

    def test_resolve_keeps_unknown_id_when_nothing_local(self, tmp_path: Path):
        from plugins.flux2.plugin import resolve_flux2_weights

        path, local_only = resolve_flux2_weights(
            "org/not-downloaded", hf_hub=tmp_path / "hub", extra_dirs=[]
        )
        assert path == "org/not-downloaded"
        assert local_only is False


class TestFlux2CloudCredentials:
    def test_blank_config_uses_env(self, monkeypatch: pytest.MonkeyPatch):
        from core.models import EngineConfig
        from plugins.flux2cloud.plugin import apply_cloudflare_credentials

        monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acct-from-env")
        monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "tok-from-env")
        config = EngineConfig(account_id="", api_token="")
        apply_cloudflare_credentials(config)
        assert config.account_id == "acct-from-env"
        assert config.api_token == "tok-from-env"

    def test_config_wins_over_env(self, monkeypatch: pytest.MonkeyPatch):
        from core.models import EngineConfig
        from plugins.flux2cloud.plugin import apply_cloudflare_credentials

        monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acct-from-env")
        monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "tok-from-env")
        config = EngineConfig(account_id="acct-from-cfg", api_token="tok-from-cfg")
        apply_cloudflare_credentials(config)
        assert config.account_id == "acct-from-cfg"
        assert config.api_token == "tok-from-cfg"

    def test_missing_credentials_name_the_engine(self, monkeypatch: pytest.MonkeyPatch):
        from PIL import Image

        from core.models import ImageGenRequest
        from plugins.flux29bcloud.plugin import Flux29bCloudEnginePlugin
        from plugins.flux2cloud.plugin import Flux2CloudEnginePlugin

        monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID", raising=False)
        monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
        request = ImageGenRequest(
            prompt="a scene",
            reference_images=[Image.new("RGB", (8, 8), "red")],
        )
        with pytest.raises(ValueError, match=r"engines\.flux29bcloud"):
            Flux29bCloudEnginePlugin({"account_id": "", "api_token": ""}).generate(request)
        with pytest.raises(ValueError, match=r"engines\.flux2cloud"):
            Flux2CloudEnginePlugin({"account_id": "", "api_token": ""}).generate(request)


class TestFlux3CloudPlugin:
    """FLUX.3 Klein goes through the Cloudflare Unified AI catalog (JSON API)."""

    def _plugin(self, **overrides):
        from plugins.flux3cloud.plugin import Flux3CloudEnginePlugin

        config = {"account_id": "acct", "api_token": "tok",
                  "cf_model": "black-forest-labs/flux-3-image-klein"}
        config.update(overrides)
        return Flux3CloudEnginePlugin(config)

    def test_model_id_has_no_cf_prefix(self):
        from plugins.flux3cloud.plugin import CF_MODEL

        assert CF_MODEL == "black-forest-labs/flux-3-image-klein"
        plugin = self._plugin()
        assert plugin.config.cf_model == CF_MODEL

    def test_model_is_pinned_even_when_config_has_a_workers_ai_default(self):
        """No flux3cloud block => EngineConfig's @cf/flux-2 default must not leak."""
        from core.models import EngineConfig

        from plugins.flux3cloud.plugin import Flux3CloudEnginePlugin

        plugin = Flux3CloudEnginePlugin(EngineConfig(account_id="acct", api_token="tok"))
        assert plugin.config.cf_model == "black-forest-labs/flux-3-image-klein"

    def test_resolution_bucket_tracks_the_long_edge(self):
        from plugins.flux3cloud.plugin import resolution_for

        assert resolution_for(1024, 1024) == "1k"
        assert resolution_for(576, 768) == "768sq"
        assert resolution_for(1280, 720) == "1.5k"
        assert resolution_for(1920, 1080) == "2k"
        assert resolution_for(3840, 2160) == "4k"

    def test_aspect_ratio_is_the_closest_allowed_ratio(self):
        from plugins.flux3cloud.plugin import aspect_ratio_for

        assert aspect_ratio_for(1280, 720) == "16:9"
        assert aspect_ratio_for(1024, 1024) == "1:1"
        assert aspect_ratio_for(576, 1024) == "9:16"
        assert aspect_ratio_for(1080, 1350) == "4:5"

    def test_input_payload_uses_resolution_not_width(self):
        from core.models import ImageGenRequest

        plugin = self._plugin()
        payload = plugin._input_payload(
            ImageGenRequest(prompt="a duck", width=1280, height=720), seed=42
        )
        assert payload == {
            "prompt": "a duck",
            "resolution": "1.5k",
            "aspect_ratio": "16:9",
            "seed": 42,
        }

    def test_references_become_data_uris(self):
        from PIL import Image

        from core.models import ImageGenRequest

        plugin = self._plugin()
        request = ImageGenRequest(
            prompt="keep the subject",
            width=1024,
            height=1024,
            reference_images=[Image.new("RGB", (8, 8), "red")],
        )
        payload = plugin._input_payload(request, seed=1)
        assert payload["images"][0].startswith("data:image/png;base64,")

    def test_response_image_and_sample_keys(self):
        from plugins.flux3cloud.plugin import Flux3CloudEnginePlugin

        assert Flux3CloudEnginePlugin._image_source(
            {"result": {"image": "https://x/1.png"}}
        ) == "https://x/1.png"
        assert Flux3CloudEnginePlugin._image_source(
            {"status": "Ready", "result": {"sample": "https://x/2.png"}}
        ) == "https://x/2.png"

    def test_missing_credentials_name_the_engine(self, monkeypatch: pytest.MonkeyPatch):
        from core.models import ImageGenRequest

        monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID", raising=False)
        monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
        plugin = self._plugin(account_id="", api_token="")
        with pytest.raises(ValueError, match=r"engines\.flux3cloud"):
            plugin.generate(ImageGenRequest(prompt="a scene"))

    def test_payment_required_explains_unified_billing(self, monkeypatch: pytest.MonkeyPatch):
        """402 from AI Gateway must say why, not just dump the JSON."""
        import io
        import urllib.error

        from core.models import ImageGenRequest

        body = (
            b'{"errors":[{"message":"Insufficient balance; add money to your '
            b'gateway or use BYOK","code":2021}],"success":false}'
        )

        def fake_urlopen(request, timeout=None):
            raise urllib.error.HTTPError(
                request.full_url, 402, "Payment Required", None, io.BytesIO(body)
            )

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        plugin = self._plugin()
        with pytest.raises(RuntimeError, match=r"third-party") as excinfo:
            plugin.generate(ImageGenRequest(prompt="a duck", width=1280, height=720))
        assert "BYOK" in str(excinfo.value)
        assert "flux29bcloud" in str(excinfo.value)


class TestQwen21Plugin:
    """Test Qwen-Image-2.1 plugin implementation."""

    def test_plugin_manifest(self):
        """Test qwen21 plugin manifest structure."""
        from plugins.qwen21.register import register

        manifest = register({})
        assert manifest.name == "qwen21"
        assert manifest.engine_class is not None
        assert hasattr(manifest, "cli_options")

    def test_plugin_instantiation(self):
        """Test that qwen21 plugin can be instantiated."""
        from plugins.qwen21.plugin import Qwen21EnginePlugin
        from core.models import EngineConfig

        config = EngineConfig(
            model_path="Qwen/Qwen-Image-2.1", local_files_only=False
        )
        plugin = Qwen21EnginePlugin(config)

        assert plugin.name == "qwen21"
        assert plugin.supports_img2img() is True
        assert plugin.supports_reference_image() is True
        assert plugin.supports_seeds() is True

    def test_plugin_defaults(self):
        """Test plugin default values (repo-consistent size, model steps)."""
        from plugins.qwen21.plugin import Qwen21EnginePlugin

        plugin = Qwen21EnginePlugin({})
        width, height = plugin.get_default_size()
        assert width == 1024
        assert height == 1024
        assert plugin.get_default_steps() == 40
        assert plugin.get_default_guidance_scale() == 4.0

    def test_validate_hub_id(self):
        """Test Hub ID is valid when downloads are allowed."""
        from plugins.qwen21.plugin import Qwen21EnginePlugin

        plugin = Qwen21EnginePlugin(
            {"model_path": "Qwen/Qwen-Image-2.1", "local_files_only": False}
        )
        assert plugin.validate_model_path() is True
        assert plugin.validate_model_path("Qwen/Qwen-Image-2.1") is True

    def test_validate_model_path_empty_string(self):
        """Test empty model_path falls back to the Hub checkpoint (valid)."""
        from plugins.qwen21.plugin import Qwen21EnginePlugin

        plugin = Qwen21EnginePlugin({"model_path": ""})
        assert plugin.config.model_path == "Qwen/Qwen-Image-2.1"
        assert plugin.validate_model_path() is True

    def test_generate_maps_guidance_to_true_cfg_scale(self):
        """Test generate() maps guidance_scale onto true_cfg_scale."""
        from unittest.mock import MagicMock, patch

        from PIL import Image

        from core.models import ImageGenRequest
        from plugins.qwen21.plugin import Qwen21EnginePlugin

        plugin = Qwen21EnginePlugin(
            {"model_path": "Qwen/Qwen-Image-2.1", "local_files_only": False}
        )
        fake_image = Image.new("RGB", (64, 64))
        fake_pipe = MagicMock()
        fake_pipe.return_value = MagicMock(images=[fake_image])

        with (
            patch.object(plugin, "_load_pipeline", return_value=fake_pipe),
            patch.object(plugin, "_get_device", return_value="cpu"),
        ):
            result = plugin.generate(
                ImageGenRequest(
                    prompt="a test scene",
                    width=1024,
                    height=1024,
                    guidance_scale=4.0,
                    num_inference_steps=40,
                    seed=42,
                )
            )

        assert result is fake_image
        _, kwargs = fake_pipe.call_args
        assert kwargs["true_cfg_scale"] == 4.0
        assert kwargs["num_inference_steps"] == 40
        assert "image" not in kwargs

    def test_generate_passes_single_reference_image(self):
        """Test a single reference image is passed through as image=."""
        from unittest.mock import MagicMock, patch

        from PIL import Image

        from core.models import ImageGenRequest
        from plugins.qwen21.plugin import Qwen21EnginePlugin

        plugin = Qwen21EnginePlugin(
            {"model_path": "Qwen/Qwen-Image-2.1", "local_files_only": False}
        )
        fake_image = Image.new("RGB", (64, 64))
        ref = Image.new("RGB", (32, 32))
        fake_pipe = MagicMock()
        fake_pipe.return_value = MagicMock(images=[fake_image])

        with (
            patch.object(plugin, "_load_pipeline", return_value=fake_pipe),
            patch.object(plugin, "_get_device", return_value="cpu"),
        ):
            plugin.generate(
                ImageGenRequest(
                    prompt="edit the subject",
                    width=1024,
                    height=1024,
                    guidance_scale=4.0,
                    num_inference_steps=40,
                    seed=7,
                    reference_images=[ref],
                )
            )

        _, kwargs = fake_pipe.call_args
        assert kwargs["image"] is ref

    def test_generate_logs_progress_to_stderr(self, capsys):
        """Test generate() emits stage-by-stage progress on stderr."""
        from unittest.mock import MagicMock, patch

        from PIL import Image

        from core.models import ImageGenRequest
        from plugins.qwen21.plugin import Qwen21EnginePlugin

        plugin = Qwen21EnginePlugin(
            {"model_path": "Qwen/Qwen-Image-2.1", "local_files_only": False}
        )
        fake_image = Image.new("RGB", (64, 64))
        fake_pipe = MagicMock()
        fake_pipe.return_value = MagicMock(images=[fake_image])

        with (
            patch.object(plugin, "_load_pipeline", return_value=fake_pipe),
            patch.object(plugin, "_get_device", return_value="cpu"),
        ):
            plugin.generate(
                ImageGenRequest(
                    prompt="a test scene",
                    width=1024,
                    height=1024,
                    guidance_scale=4.0,
                    num_inference_steps=40,
                    seed=42,
                )
            )

        captured = capsys.readouterr()
        assert "qwen21: " in captured.err
        assert "text-to-image" in captured.err
        assert "denoising started" in captured.err
        assert "denoising finished" in captured.err
        # Progress must stay off stdout (JSON output safety).
        assert "qwen21: " not in captured.out

    def test_invalid_quantization_raises(self):
        """Test unsupported quantization values fail fast (no model load)."""
        import pytest

        from core.models import ImageGenRequest
        from plugins.qwen21.plugin import Qwen21EnginePlugin

        plugin = Qwen21EnginePlugin(
            {"model_path": "Qwen/Qwen-Image-2.1", "quantization": "int2"}
        )
        with pytest.raises(ValueError, match="unsupported quantization"):
            plugin.generate(ImageGenRequest(prompt="x", seed=1))

    def test_default_load_has_no_quantization_config(self):
        """Test full-precision mode passes quantization_config=None."""
        import sys
        from unittest.mock import MagicMock, patch

        from core.models import ImageGenRequest
        from plugins.qwen21.plugin import Qwen21EnginePlugin

        plugin = Qwen21EnginePlugin({"model_path": "Qwen/Qwen-Image-2.1"})
        fake_pipe_cls = MagicMock()
        fake_modules = {"diffusers": MagicMock(QwenImage21Pipeline=fake_pipe_cls)}

        with (
            patch.dict(sys.modules, fake_modules),
            patch.object(plugin, "_get_device", return_value="cpu"),
        ):
            plugin.generate(ImageGenRequest(prompt="x", seed=1))

        _, kwargs = fake_pipe_cls.from_pretrained.call_args
        assert kwargs["quantization_config"] is None

    def test_int8_builds_per_component_quant_mapping(self):
        """Test int8 on CPU uses quanto for transformer + text encoder."""
        import sys
        from unittest.mock import MagicMock, patch

        from core.models import ImageGenRequest
        from plugins.qwen21.plugin import Qwen21EnginePlugin

        plugin = Qwen21EnginePlugin(
            {"model_path": "Qwen/Qwen-Image-2.1", "quantization": "int8"}
        )
        fake_pipe_cls = MagicMock()
        fake_pipe_quant_cfg_cls = MagicMock()
        fake_diffusers_quanto_cfg_cls = MagicMock()
        fake_transformers_quanto_cfg_cls = MagicMock()
        fake_modules = {
            "diffusers": MagicMock(QwenImage21Pipeline=fake_pipe_cls),
            "diffusers.quantizers": MagicMock(
                PipelineQuantizationConfig=fake_pipe_quant_cfg_cls
            ),
            "diffusers.quantizers.quantization_config": MagicMock(
                QuantoConfig=fake_diffusers_quanto_cfg_cls
            ),
            "transformers": MagicMock(
                QuantoConfig=fake_transformers_quanto_cfg_cls
            ),
        }

        with (
            patch.dict(sys.modules, fake_modules),
            patch.object(plugin, "_get_device", return_value="cpu"),
        ):
            plugin.generate(ImageGenRequest(prompt="x", seed=1))

        fake_diffusers_quanto_cfg_cls.assert_called_once_with(weights_dtype="int8")
        fake_transformers_quanto_cfg_cls.assert_called_once_with(weights="int8")
        _, mapping_kwargs = fake_pipe_quant_cfg_cls.call_args
        assert set(mapping_kwargs["quant_mapping"]) == {
            "transformer",
            "text_encoder",
        }
        _, kwargs = fake_pipe_cls.from_pretrained.call_args
        assert kwargs["quantization_config"] is fake_pipe_quant_cfg_cls.return_value
        # CPU plain load: no static dispatch.
        assert "device_map" not in kwargs

    def test_int8_cuda_split_loads_components_then_offloads(self):
        """Test int8+CUDA split-loads bnb components plainly, then streams
        them with sequential CPU offload (no static accelerate dispatch —
        that OOMs 8GB cards with a single oversized allocation)."""
        import sys
        from unittest.mock import MagicMock, patch

        from core.models import ImageGenRequest
        from plugins.qwen21.plugin import Qwen21EnginePlugin

        plugin = Qwen21EnginePlugin(
            {"model_path": "Qwen/Qwen-Image-2.1", "quantization": "int8"}
        )
        fake_pipe = MagicMock()
        fake_pipe.hf_device_map = None

        with (
            patch.dict(sys.modules, {"diffusers": MagicMock()}),
            patch.object(
                plugin, "_load_bnb_split", return_value=fake_pipe
            ) as mock_split,
            patch.object(plugin, "_get_device", return_value="cuda"),
            patch("torch.Generator", return_value=MagicMock()),
            patch.object(
                plugin, "_apply_cuda_memory_savers"
            ) as mock_savers,
        ):
            plugin.generate(ImageGenRequest(prompt="x", seed=1))

        mock_split.assert_called_once()
        assert mock_split.call_args.args[2] == "int8"
        mock_savers.assert_called_once_with(fake_pipe)

    def test_load_bnb_split_cpu_loads_both_components_plainly(self):
        """Test split-load: bnb transformer + full-precision CPU encoder, no
        accelerate dispatch and no eager VAE move (offload hooks stream)."""
        import sys
        from unittest.mock import MagicMock, patch

        from plugins.qwen21.plugin import Qwen21EnginePlugin

        plugin = Qwen21EnginePlugin(
            {"model_path": "Qwen/Qwen-Image-2.1", "quantization": "int8"}
        )
        fake_transformer_cls = MagicMock()
        fake_encoder_cls = MagicMock()
        fake_pipe_cls = MagicMock()
        fake_modules = {
            "diffusers": MagicMock(
                QwenImage21Pipeline=fake_pipe_cls,
                QwenImage21Transformer2DModel=fake_transformer_cls,
            ),
            "transformers": MagicMock(
                Qwen3VLForConditionalGeneration=fake_encoder_cls
            ),
        }

        with (
            patch.dict(sys.modules, fake_modules),
            patch.object(
                plugin,
                "_build_bnb_configs",
                return_value=(MagicMock(), MagicMock()),
            ) as mock_bnb,
        ):
            import torch

            pipe = plugin._load_bnb_split("Qwen/Qwen-Image-2.1", torch.bfloat16, "int8")

        mock_bnb.assert_called_once_with("int8")
        # Plain CPU loads: transformer keeps its bnb config without any
        # device map; the encoder is full-precision, pinned to CPU, and
        # never quantized (transformers auto-maps + warmups gigabytes
        # otherwise).
        assert "device_map" not in fake_transformer_cls.from_pretrained.call_args.kwargs
        assert (
            fake_transformer_cls.from_pretrained.call_args.kwargs["quantization_config"]
            is mock_bnb.return_value[0]
        )
        assert fake_encoder_cls.from_pretrained.call_args.kwargs["subfolder"] == (
            "text_encoder"
        )
        assert fake_encoder_cls.from_pretrained.call_args.kwargs["device_map"] == "cpu"
        assert (
            "quantization_config"
            not in fake_encoder_cls.from_pretrained.call_args.kwargs
        )
        assert (
            fake_pipe_cls.from_pretrained.call_args.kwargs["transformer"]
            is fake_transformer_cls.from_pretrained.return_value
        )
        assert (
            fake_pipe_cls.from_pretrained.call_args.kwargs["text_encoder"]
            is fake_encoder_cls.from_pretrained.return_value
        )
        assert pipe is fake_pipe_cls.from_pretrained.return_value

    def test_int4_builds_nf4_mapping(self):
        """Test int4 configs use bnb NF4 for transformer + text encoder."""
        import sys
        from unittest.mock import MagicMock, patch

        from plugins.qwen21.plugin import Qwen21EnginePlugin

        fake_diffusers_bnb_cls = MagicMock()
        fake_transformers_bnb_cls = MagicMock()
        fake_modules = {
            "diffusers.quantizers.quantization_config": MagicMock(
                BitsAndBytesConfig=fake_diffusers_bnb_cls
            ),
            "transformers": MagicMock(
                BitsAndBytesConfig=fake_transformers_bnb_cls
            ),
        }

        with patch.dict(sys.modules, fake_modules):
            t_cfg, e_cfg = Qwen21EnginePlugin._build_bnb_configs("int4")

        assert fake_diffusers_bnb_cls.call_args.kwargs["load_in_4bit"] is True
        assert (
            fake_diffusers_bnb_cls.call_args.kwargs["bnb_4bit_quant_type"] == "nf4"
        )
        assert fake_transformers_bnb_cls.call_args.kwargs["load_in_4bit"] is True
        assert t_cfg is fake_diffusers_bnb_cls.return_value
        assert e_cfg is fake_transformers_bnb_cls.return_value

    def test_cuda_memory_savers_order(self):
        """Test low-VRAM stack: slicing, then sequential offload, then VAE tiling."""
        from unittest.mock import MagicMock, patch

        from plugins.qwen21.plugin import Qwen21EnginePlugin

        plugin = Qwen21EnginePlugin({"model_path": "Qwen/Qwen-Image-2.1"})
        fake_pipe = MagicMock()

        with patch.object(plugin, "_get_device", return_value="cuda"):
            plugin._apply_cuda_memory_savers(fake_pipe)

        names = [c[0] for c in fake_pipe.mock_calls]
        assert names.index("enable_attention_slicing") < names.index(
            "enable_sequential_cpu_offload"
        )
        assert "vae.enable_tiling" in names
        assert "vae.enable_slicing" in names
        # Sequential offload wins; model offload must not run.
        assert "enable_model_cpu_offload" not in names

    def test_cuda_memory_savers_fallback_to_model_offload(self):
        """Test fallback to model offload when sequential is unavailable."""
        from unittest.mock import MagicMock

        from plugins.qwen21.plugin import Qwen21EnginePlugin

        plugin = Qwen21EnginePlugin({"model_path": "Qwen/Qwen-Image-2.1"})
        fake_pipe = MagicMock(spec=["enable_model_cpu_offload", "vae"])
        fake_pipe.vae = MagicMock(spec=[])

        plugin._apply_cuda_memory_savers(fake_pipe)

        fake_pipe.enable_model_cpu_offload.assert_called_once_with()

    def test_generate_wraps_oom_with_hints(self):
        """Test CUDA OOM becomes an actionable RuntimeError."""
        import pytest
        import torch
        from unittest.mock import MagicMock, patch

        from core.models import ImageGenRequest
        from plugins.qwen21.plugin import Qwen21EnginePlugin

        plugin = Qwen21EnginePlugin({"model_path": "Qwen/Qwen-Image-2.1"})
        fake_pipe = MagicMock()
        fake_pipe.side_effect = torch.cuda.OutOfMemoryError("boom")

        with (
            patch.object(plugin, "_load_pipeline", return_value=fake_pipe),
            patch.object(plugin, "_get_device", return_value="cpu"),
            pytest.raises(RuntimeError, match="CUDA out of memory.*-w 768"),
        ):
            plugin.generate(ImageGenRequest(prompt="x", seed=1))


class TestRepairBnbMetaState:
    """Test the post-load repair of meta bnb quant_state (8GB-GPU path)."""

    @staticmethod
    def _poisoned_module():
        """A Linear4bit with real fp CPU data but meta quant_state, exactly
        like accelerate's generic branch leaves it after a standalone
        component load (meta state propagated via param kwargs)."""
        import torch
        from bitsandbytes.functional import QuantState
        from bitsandbytes import nn as bnb_nn

        lin = bnb_nn.Linear4bit(16, 16, bias=False)
        meta_state = QuantState(
            absmax=torch.zeros(1),
            code=torch.empty(0, device="meta"),
        )
        lin.weight.__dict__["quant_state"] = meta_state
        lin.weight.__dict__["bnb_quantized"] = True
        return lin

    def test_repairs_poisoned_fp_params(self):
        import torch

        from plugins.qwen21.plugin import Qwen21EnginePlugin

        lin = self._poisoned_module()
        assert lin.weight.data.is_floating_point()
        assert not lin.weight.data.is_meta

        repaired = Qwen21EnginePlugin._repair_bnb_meta_state(lin)

        assert repaired == 1
        assert lin.weight.__dict__["bnb_quantized"] is False
        assert lin.weight.__dict__["quant_state"] is None
        # Real weights are preserved for per-block GPU quantization.
        assert lin.weight.data.is_floating_point()
        assert not lin.weight.data.is_meta

    def test_leaves_healthy_quantized_params_alone(self):
        import torch
        from bitsandbytes.functional import QuantState
        from bitsandbytes import nn as bnb_nn

        from plugins.qwen21.plugin import Qwen21EnginePlugin

        lin = bnb_nn.Linear4bit(16, 16, bias=False)
        # A settled param: real (non-meta) state, not flagged for repair.
        lin.weight.__dict__["quant_state"] = QuantState(
            absmax=torch.zeros(1),
            code=torch.zeros(64),
        )
        lin.weight.__dict__["bnb_quantized"] = False

        repaired = Qwen21EnginePlugin._repair_bnb_meta_state(lin)

        assert repaired == 0
        assert lin.weight.__dict__["bnb_quantized"] is False
        assert lin.weight.__dict__["quant_state"] is not None

    def test_leaves_meta_data_and_plain_params_alone(self):
        import torch
        from bitsandbytes import nn as bnb_nn

        from plugins.qwen21.plugin import Qwen21EnginePlugin

        class Tiny(torch.nn.Module):
            def __init__(self):
                super().__init__()
                self.plain = torch.nn.Linear(4, 4)
                # Meta weights carry no data: nothing to re-derive, skip.
                self.meta = bnb_nn.Params4bit(torch.empty(4, 4, device="meta"))

        module = Tiny()
        repaired = Qwen21EnginePlugin._repair_bnb_meta_state(module)
        assert repaired == 0


class TestBnbMetaOffload:
    """Sequential offload must not park a shared bnb quant_state on meta."""

    def test_meta_park_keeps_shared_quant_state_on_cpu(self):
        import torch
        from bitsandbytes.nn import Linear4bit

        from plugins.quant_utils import install_bnb_meta_offload_fix

        if not torch.cuda.is_available():
            pytest.skip("CUDA required to quantize a Linear4bit")

        install_bnb_meta_offload_fix()
        layer = Linear4bit(
            64, 64, bias=False, quant_type="nf4", compute_dtype=torch.bfloat16
        ).cuda()
        # First CUDA forward quantizes the fp weight in place.
        layer(torch.randn(2, 64, device="cuda", dtype=torch.bfloat16))
        weight = layer.weight
        assert weight.bnb_quantized is True
        assert not weight.quant_state.code.is_meta

        # Same sharing accelerate's offload stash creates via param.to("cpu").
        stashed = weight.to("cpu")
        assert stashed.quant_state is weight.quant_state

        parked = weight.to("meta")
        assert parked.data.is_meta
        assert not stashed.quant_state.code.is_meta
        assert stashed.quant_state.code.device.type == "cpu"

        # The hook rebuilds the live param from the meta param's kwargs,
        # then moves that quant_state to the GPU. This is the call that
        # raised "Cannot copy out of meta tensor" before the fix.
        kwargs = parked.__dict__.copy()
        restored = type(parked)(
            stashed.data, requires_grad=False, **kwargs
        ).to("cuda")
        assert restored.bnb_quantized is True
        assert restored.quant_state.code.device.type == "cuda"
        assert not restored.quant_state.code.is_meta
