"""Entry point for the isolated, offline RVC Python environment."""

import os
from pathlib import Path
import sys


def main() -> int:
    # The controller selects the installed upstream checkout as this process's cwd.
    sys.path.insert(0, str(Path.cwd()))
    import torch
    from infer.cli import main as upstream_main

    torch.manual_seed(int(os.environ["ANGELA_RVC_SEED"]))
    return upstream_main()


if __name__ == "__main__":
    raise SystemExit(main())
