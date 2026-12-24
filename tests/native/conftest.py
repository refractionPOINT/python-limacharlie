import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[2]))

# No test here reaches the network or downloads a tool either.
from tests.unit.conftest import _no_real_network, _no_toolchain_download  # noqa: E402, F401
