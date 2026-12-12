from pathlib import Path

import pytest

from abxpkg.binprovider_pnpm import PnpmProvider


@pytest.fixture(scope="session")
def pnpm_binary() -> Path:
    pnpm = PnpmProvider().INSTALLER_BINARY(install=True)
    assert pnpm is not None and pnpm.loaded_abspath is not None, (
        "abxpkg did not resolve pnpm"
    )
    return pnpm.loaded_abspath
