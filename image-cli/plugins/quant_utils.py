"""Shared helpers for local-engine weight quantization.

The bitsandbytes state helpers live here: both quantized CUDA loaders
(qwen21, flux3) need them verbatim, and getting them wrong only shows up
as "Cannot copy out of meta tensor" at the first offload hook, thousands
of lines away from the cause.
"""

from __future__ import annotations

from typing import Any


def repair_bnb_meta_state(module: Any) -> tuple[int, int]:
    """Reset poisoned bnb flags on CPU-resident floating-point params.

    Standalone component loads propagate the ``init_empty_weights``
    quant_state (meta tensors, ``bnb_quantized=True``) onto params whose
    data is real fp on CPU. The offload hook's ``.to("cuda")`` then tries
    to move the meta state and dies ("Cannot copy out of meta tensor").
    Clearing the flag/state makes the bnb param take its other branch —
    quantize the block on the GPU on the fly — which is what streaming
    offload needs.

    Only touches floating-point, non-meta data (real weights); already
    quantized (uint8) or meta-data params are left alone.

    Returns ``(repaired, skipped)``.
    """
    import torch

    try:
        import bitsandbytes as bnb
    except ImportError:
        return (0, 0)

    repaired = 0
    skipped = 0
    for param in module.parameters():
        if not isinstance(param, bnb.nn.Params4bit):
            continue
        state = param.__dict__.get("quant_state")
        state_tensors = []
        if state is not None:
            for attr in ("absmax", "code", "state2"):
                tensor = getattr(state, attr, None)
                if isinstance(tensor, torch.Tensor):
                    state_tensors.append(tensor)
                elif attr == "state2" and tensor is not None:
                    for sub in ("absmax", "code"):
                        sub_tensor = getattr(tensor, sub, None)
                        if isinstance(sub_tensor, torch.Tensor):
                            state_tensors.append(sub_tensor)
        has_meta_state = any(t.is_meta for t in state_tensors)
        if (
            param.data is not None
            and not param.data.is_meta
            and param.data.is_floating_point()
            and (param.__dict__.get("bnb_quantized") or has_meta_state)
        ):
            param.__dict__["bnb_quantized"] = False
            param.__dict__["quant_state"] = None
            repaired += 1
        else:
            skipped += 1
    return repaired, skipped


_BNB_META_OFFLOAD_INSTALLED = False


def install_bnb_meta_offload_fix() -> None:
    """Keep bnb 4-bit quant stats off the meta device during sequential offload.

    ``Params4bit.to`` moves ``quant_state`` in place and the returned
    parameter shares that object. Accelerate's sequential offload stashes
    ``param.to("cpu")`` and then parks the live weight on meta, so the
    shared ``code`` / ``absmax`` become meta tensors. The next forward
    tries to copy them back to the GPU and dies with "Cannot copy out of
    meta tensor". Parking the stats on CPU instead leaves the stash
    restorable. Idempotent.
    """
    global _BNB_META_OFFLOAD_INSTALLED
    if _BNB_META_OFFLOAD_INSTALLED:
        return

    try:
        import torch
        from bitsandbytes.nn.modules import Params4bit
    except ImportError:
        return

    original_to = Params4bit.to

    def to(self, *args, **kwargs):
        device, _dtype, _non_blocking, _memory_format = torch._C._nn._parse_to(
            *args, **kwargs
        )
        quant_state = getattr(self, "quant_state", None)
        if (
            device is not None
            and getattr(device, "type", None) == "meta"
            and getattr(self, "bnb_quantized", False)
            and quant_state is not None
        ):
            code = getattr(quant_state, "code", None)
            # Already poisoned: moving it would raise, and there is nothing
            # left to restore. Still avoid a second in-place trip to meta.
            if not (isinstance(code, torch.Tensor) and code.is_meta):
                quant_state.to("cpu")
            data = torch.nn.Parameter.to(self, device="meta")
            return Params4bit(
                data,
                requires_grad=self.requires_grad,
                quant_state=quant_state,
                blocksize=self.blocksize,
                compress_statistics=self.compress_statistics,
                quant_type=self.quant_type,
                quant_storage=self.quant_storage,
                bnb_quantized=self.bnb_quantized,
            )
        return original_to(self, *args, **kwargs)

    Params4bit.to = to
    _BNB_META_OFFLOAD_INSTALLED = True
