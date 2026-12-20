#!/usr/bin/env python3
"""跨平台零激活引导入口（同时兼容 Windows `.venv/Lib/site-packages` 与 macOS/Linux `.venv/lib/python*/site-packages`）."""

from __future__ import annotations

import site
import sys
from pathlib import Path


def _bootstrap_paths() -> None:
    root = Path(__file__).resolve().parent
    venv_dir = root / ".venv"
    if venv_dir.exists():
        # Windows 虚拟环境路径
        win_site = venv_dir / "Lib" / "site-packages"
        if win_site.exists():
            site.addsitedir(str(win_site))
        # macOS / Linux POSIX 虚拟环境路径
        for posix_site in (venv_dir / "lib").glob("python*/site-packages"):
            if posix_site.exists():
                site.addsitedir(str(posix_site))

    src_dir = root / "src"
    if str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))


_bootstrap_paths()

from microcap_monitor.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
