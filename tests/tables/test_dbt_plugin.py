"""Tests for the dbt-duckdb plugin's defensive `load_source` wrapping."""

from importlib import metadata
from types import SimpleNamespace

import duckdb
import pytest
from dbt.adapters.duckdb.environments.local import LocalEnvironment

from covenant import dbt_plugin


class _FakeEnv:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def load_source(self, plugin_name: str, source_config: SimpleNamespace) -> None:
        self.calls.append((plugin_name, source_config.table_name()))


class _SlottedEnv:
    __slots__ = ()

    def load_source(self, plugin_name: str, source_config: object) -> None:
        pass


class _PropertyEnv:
    @property
    def load_source(self):
        return lambda plugin_name, source_config: None


def test_wrap_load_source_loads_each_table_once_and_is_idempotent() -> None:
    env = _FakeEnv()
    dbt_plugin.wrap_load_source(env)
    wrapped = env.__dict__["load_source"]
    assert isinstance(env.load_source, dbt_plugin._Once)
    dbt_plugin.wrap_load_source(env)
    assert env.__dict__["load_source"] is wrapped

    orders = SimpleNamespace(table_name=lambda: "raw.orders")
    items = SimpleNamespace(table_name=lambda: "raw.items")
    env.load_source("covenant_raw", orders)
    env.load_source("covenant_raw", orders)
    env.load_source("covenant_raw", items)
    assert env.calls == [("covenant_raw", "raw.orders"), ("covenant_raw", "raw.items")]


def test_wrap_load_source_wraps_instance_bound_callable() -> None:
    calls: list[tuple[str, str]] = []
    env = SimpleNamespace(
        load_source=lambda plugin_name, source_config: calls.append(
            (plugin_name, source_config.table_name())
        )
    )
    dbt_plugin.wrap_load_source(env)
    assert isinstance(env.load_source, dbt_plugin._Once)

    orders = SimpleNamespace(table_name=lambda: "raw.orders")
    env.load_source("covenant_raw", orders)
    env.load_source("covenant_raw", orders)
    assert calls == [("covenant_raw", "raw.orders")]


def test_installed_dbt_duckdb_local_environment_matches_contract() -> None:
    """Canary: the installed dbt-duckdb LocalEnvironment still exposes a 2-arg load_source."""
    env = object.__new__(LocalEnvironment)
    env.conn = None
    dbt_plugin.wrap_load_source(env)
    assert isinstance(env.load_source, dbt_plugin._Once)


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        (SimpleNamespace(), "no callable env.load_source"),
        (SimpleNamespace(load_source="not-a-callable"), "no callable env.load_source"),
        (_SlottedEnv(), "does not expose __dict__"),
        (_PropertyEnv(), "could not be wrapped via __dict__"),
        (SimpleNamespace(load_source=lambda only_one: None), "changed env.load_source signature"),
        (
            SimpleNamespace(load_source=lambda a, b, c=None: None),
            "changed env.load_source signature",
        ),
        (
            SimpleNamespace(load_source=lambda a, *, b: None),
            "changed env.load_source signature",
        ),
    ],
    ids=[
        "missing",
        "not-callable",
        "slotted",
        "data-descriptor",
        "too-few-args",
        "extra-arg",
        "kwonly-arg",
    ],
)
def test_wrap_load_source_fails_loudly_naming_dbt_duckdb_version(env, expected) -> None:
    version = metadata.version("dbt-duckdb")
    for _ in range(2):  # a refusal holds on the next connection too
        with pytest.raises(RuntimeError, match=expected) as exc:
            dbt_plugin.wrap_load_source(env)
        assert f"dbt-duckdb {version}" in str(exc.value)


def test_configure_connection_fails_loudly_when_env_hook_is_missing(monkeypatch) -> None:
    version = metadata.version("dbt-duckdb")
    monkeypatch.setattr(dbt_plugin.DuckDBConnectionManager, "env", None)
    plugin = object.__new__(dbt_plugin.Plugin)
    with duckdb.connect(":memory:") as con, pytest.raises(RuntimeError) as exc:
        plugin.configure_connection(con)
    assert f"dbt-duckdb {version}" in str(exc.value)
    assert "DuckDBConnectionManager.env()" in str(exc.value)
