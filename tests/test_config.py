import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("env_var", ["USE_TF", "USE_TORCH", "USE_JAX"])
def test_invalid_backend_environment_value_fails_import(env_var):
    env = os.environ.copy()
    env.update(USE_TF="AUTO", USE_TORCH="AUTO", USE_JAX="AUTO")
    env[env_var] = "maybe"

    result = subprocess.run(
        [sys.executable, "-c", "import datasets.config"],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert f"Invalid value for {env_var}" in result.stderr
