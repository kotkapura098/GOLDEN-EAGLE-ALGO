from __future__ import annotations

from terminal.config import resolve_data_dir
from terminal.store import Store


def test_saved_strategies_survive_store_reopen(tmp_path):
    db_path = tmp_path / "terminal.db"
    first = Store(db_path)
    spec = {"underlying": "NIFTY", "legs": [{"side": "BUY", "option": "CE", "lots": 1}]}
    strategy_id = first.save_strategy(None, "Persistence check", spec)

    # A second Store instance simulates opening the same SQLite database after restart.
    reopened = Store(db_path)
    saved = reopened.get_strategy(strategy_id)
    assert saved is not None
    assert saved["name"] == "Persistence check"
    assert saved["spec"] == spec


def test_render_data_dir_uses_persistent_disk_override(tmp_path):
    target = tmp_path / "render-disk"
    path = resolve_data_dir("data", {"RENDER": "true", "DATA_DIR": str(target)})
    assert path == target.resolve()
    assert path.is_dir()

