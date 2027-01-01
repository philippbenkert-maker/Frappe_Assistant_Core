"""Exercise the migration hooks without a running Frappe site."""

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.fixture
def hooks(monkeypatch):
    logger = Mock()
    registry = Mock(spec=["get_stats", "refresh_tools"])
    cache = Mock(spec=["get_cache_stats"])
    monkeypatch.setitem(sys.modules, "frappe", SimpleNamespace(logger=lambda name: logger, _=str))
    monkeypatch.setitem(
        sys.modules,
        "frappe_assistant_core.core.tool_registry",
        SimpleNamespace(get_tool_registry=lambda: registry),
    )
    monkeypatch.setitem(
        sys.modules,
        "frappe_assistant_core.utils.tool_cache",
        SimpleNamespace(get_tool_cache=lambda: cache),
    )
    source = Path(__file__).resolve().parents[1] / "frappe_assistant_core" / "utils" / "migration_hooks.py"
    spec = importlib.util.spec_from_file_location("isolated_migration_hooks", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for step in (
        "_install_system_prompt_categories",
        "_install_system_prompt_templates",
        "_install_system_skills",
        "_install_app_skills",
        "_sync_plugin_configurations",
        "_sync_tool_configurations",
        "_set_settings_defaults",
    ):
        monkeypatch.setattr(module, step, Mock())
    return module, registry, cache, logger


@pytest.mark.parametrize("success", [True, False])
def test_install_refreshes_tools_and_continues_with_setup(hooks, success):
    module, registry, _, logger = hooks
    registry.refresh_tools.return_value = success

    module.after_install()

    registry.refresh_tools.assert_called_once_with()
    logger.error.assert_not_called()
    if success:
        logger.warning.assert_not_called()
    else:
        logger.warning.assert_called_once()
    module._set_settings_defaults.assert_called_once_with()


def test_install_survives_discovery_error(hooks):
    module, registry, _, logger = hooks
    registry.refresh_tools.side_effect = RuntimeError("discovery failed")

    module.after_install()

    registry.refresh_tools.assert_called_once_with()
    logger.error.assert_called_once()
    module._set_settings_defaults.assert_called_once_with()


def test_status_uses_current_registry_and_preserves_cache_stats(hooks):
    module, registry, cache, _ = hooks
    registry.get_stats.return_value = {"total_tools": 4}
    cache.get_cache_stats.return_value = {"cache_enabled": True}

    assert module.get_migration_status() == {
        "registry_stats": {"total_tools": 4},
        "cache_stats": {"cache_enabled": True},
        "migration_hooks_active": True,
    }
    registry.refresh_tools.assert_not_called()


def test_status_reports_registry_failure(hooks):
    module, registry, _, _ = hooks
    registry.get_stats.side_effect = RuntimeError("registry unavailable")

    assert module.get_migration_status() == {
        "error": "registry unavailable",
        "migration_hooks_active": False,
    }
