"""Make the pip-installed NVIDIA DLLs (cuBLAS, cuDNN) visible on Windows.

CTranslate2 loads cublas64_12.dll / cudnn*.dll at runtime. The `nvidia-*-cu12`
wheels put them under site-packages/nvidia/<lib>/bin, which is not on the DLL
search path by default.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def register() -> list[str]:
    added: list[str] = []
    if sys.platform != "win32":
        return added
    for entry in sys.path:
        nvidia_root = Path(entry) / "nvidia"
        if not nvidia_root.is_dir():
            continue
        for bin_dir in nvidia_root.glob("*/bin"):
            path = str(bin_dir)
            try:
                os.add_dll_directory(path)
            except OSError:
                continue
            # Some loaders still look at PATH instead of the DLL directories.
            os.environ["PATH"] = path + os.pathsep + os.environ.get("PATH", "")
            added.append(path)
    return added
