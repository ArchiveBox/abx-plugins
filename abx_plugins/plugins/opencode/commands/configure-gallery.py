#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
import json
import os
import sys
from pathlib import Path

from abx_plugins.plugins.opencode.runtime import (
    _ensure_opencode,
    _server_auth,
    _settings,
)


def _configure_gallery(model, config, data_dir):
    """Use the collection's real OpenCode server and its protected credential store."""
    import requests

    collection = Path(data_dir).resolve()
    if not config.get("OPENCODE_ENABLED"):
        return False
    settings = _settings(config, collection)
    if settings["host"] not in {"127.0.0.1", "localhost", "::1"} or any(
        not settings[key].resolve().is_relative_to(collection)
        for key in ("opencode_dir", "workdir")
    ):
        raise ValueError(
            "AI gallery authentication requires a local OpenCode server scoped to its screenshot collection.",
        )
    ok, error = _ensure_opencode(settings)
    if not ok:
        raise RuntimeError(error)
    auth = _server_auth(settings)
    if api_key := os.environ.get("OPENAI_API_KEY"):
        response = requests.put(
            f"{settings['origin']}/auth/openai",
            json={"type": "api", "key": api_key},
            auth=auth,
            timeout=30,
        )
        response.raise_for_status()
        credential_store = settings["data_home"] / "opencode" / "auth.json"
        if credential_store.exists():
            credential_store.chmod(0o600)
    response = requests.get(f"{settings['origin']}/provider", auth=auth, timeout=30)
    response.raise_for_status()
    providers = response.json()
    provider = next(
        (
            provider
            for provider in providers.get("all", [])
            if provider.get("id") == "openai"
        ),
        {},
    )
    if "openai" not in providers.get("connected", []) or model.removeprefix(
        "openai/",
    ) not in provider.get("models", {}):
        raise RuntimeError(
            "The requested OpenAI model is unavailable. Configure OpenAI in this collection or supply OPENAI_API_KEY.",
        )

    return True


if __name__ == "__main__":
    from contextlib import redirect_stdout

    from requests import RequestException

    try:
        request = json.load(sys.stdin)
        with redirect_stdout(sys.stderr):
            configured = _configure_gallery(
                request["model"],
                request["config"],
                request["data_dir"],
            )
        print(json.dumps({"configured": configured}))
    except (
        ValueError,
        KeyError,
        RuntimeError,
        OSError,
        RequestException,
    ) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
