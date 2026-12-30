"""Interfaces supplied by a host to optional plugin web integrations."""

from collections.abc import Callable, Iterator
from datetime import datetime
from typing import Any, Protocol


class Host(Protocol):
    def public_domain_favicon(self, domain: str) -> tuple[bytes, str] | None: ...

    def domain_favicon_files(self, domain: str) -> Iterator[tuple[bytes, str]]: ...

    def domain_favicons(
        self,
        request: Any,
        domains: list[str],
        *,
        preferred: dict[str, str] | None = None,
        fallbacks: bool = False,
    ) -> dict[str, str] | dict[str, list[str]]: ...

    def download_reporters(
        self,
        request: Any,
        plugins: list[str],
    ) -> dict[str, Callable[[str], list[tuple[str, int]]]]: ...

    def process_log_tails(self, request: Any, ids: list[str]) -> dict[str, str]: ...

    def process_history_records(
        self,
        request: Any,
        *,
        before: str | None = None,
        since: datetime | None = None,
        limit: int = 128,
    ) -> dict[str, Any]: ...

    def process_artifact_history_records(
        self,
        request: Any,
        *,
        plugin: str,
        before: str | None = None,
        since: datetime | None = None,
        limit: int = 32,
    ) -> dict[str, Any]: ...

    def bandwidth_groups(
        self,
        request: Any,
        *,
        before: str | None = None,
        limit: int = 256,
    ) -> dict[str, Any]: ...

    def storage_domain(self, request: Any) -> str: ...

    def group_domains(self, request: Any, hosts: list[str]) -> dict[str, str]: ...

    def can_view_snapshots(self, request: Any) -> bool: ...

    def collection_matches(
        self,
        request: Any,
        *,
        query: str,
        ids: list[str],
        domains: list[str],
    ) -> list[str]: ...

    def outlink_records(
        self,
        request: Any,
        *,
        ids: list[str],
    ) -> list[dict[str, Any]]: ...

    def snapshot_output_files(
        self,
        request: Any,
        *,
        ids: list[str],
        paths: tuple[str, ...],
    ) -> dict[str, tuple[str, bytes]]: ...

    def collection_records(
        self,
        request: Any,
        *,
        after: str | None = None,
        limit: int = 1024,
        root: str | None = None,
        urls: tuple[str, ...] = (),
        domain: str | None = None,
        indexed: bool = False,
        url_plugins: tuple[str, ...] = (),
        outputs: tuple[str, ...] = (),
        connected: bool = False,
    ) -> dict[str, Any]: ...

    def domain_records(
        self,
        request: Any,
        *,
        exclude_url: Callable[[str], bool] | None = None,
    ) -> tuple[Iterator[tuple[str, str, int]], Iterator[tuple[str, str, str]]]: ...

    def group_snapshot_urls(
        self,
        request: Any,
        urls: list[str],
    ) -> dict[str, str]: ...

    def process_records(
        self,
        request: Any,
        *,
        after: str | None = None,
        ids: tuple[str, ...] = (),
        limit: int = 128,
    ) -> dict[str, Any]: ...

    def request_config(self, request: Any = None) -> dict[str, Any]: ...

    def admin_context(self, request: Any) -> dict[str, Any]: ...

    def route_urls(self, request: Any) -> dict[str, str]: ...

    def authenticate(self, request: Any, *, api: bool = False) -> Any: ...

    def capture_context(
        self,
        request: Any,
        *,
        snapshot_id: str | None = None,
        crawl_id: str | None = None,
    ) -> dict[str, Any]: ...

    def websocket_request(self, scope: dict[str, Any]) -> Any: ...

    def browser_sources(self) -> dict[str, Any]: ...

    def open_persona_browser(self, name: str) -> None: ...

    def save_plugin_config(
        self,
        request: Any,
        plugin: str,
        values: dict[str, Any],
    ) -> None: ...

    @staticmethod
    def recent_hook_starts(
        seconds: int,
        *,
        persona_setting: str | None = None,
    ) -> list[tuple[Any, ...]]: ...

    def browser_binding(
        self,
        *,
        persona_name: str | None = None,
        snapshot_id: str | None = None,
        crawl_id: str | None = None,
        browser_id: str | None = None,
        current: bool = False,
        create: bool = False,
    ) -> dict[str, Any]: ...

    def cli_command(self, plugin: str, command: str) -> list[str]: ...

    def collection_context(
        self,
        *,
        crawl_id: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]: ...
