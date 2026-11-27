import logging

import bot


def _reset_root():
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    root.setLevel(logging.WARNING)


def _file_handlers():
    return [h for h in logging.getLogger().handlers if isinstance(h, logging.FileHandler)]


def test_file_logging_disabled_by_default(monkeypatch, tmp_path):
    monkeypatch.delenv("LOG_FILE_ENABLED", raising=False)
    monkeypatch.setenv("LOG_FILE", str(tmp_path / "bot.log"))
    _reset_root()
    try:
        bot.setup_logging()
        assert _file_handlers() == []
        assert not (tmp_path / "bot.log").exists()
    finally:
        _reset_root()


def test_file_logging_enabled_with_level(monkeypatch, tmp_path):
    log_path = tmp_path / "bot.log"
    monkeypatch.setenv("LOG_FILE_ENABLED", "true")
    monkeypatch.setenv("LOG_FILE", str(log_path))
    monkeypatch.setenv("LOG_LEVEL", "WARNING")
    _reset_root()
    try:
        bot.setup_logging()
        fhs = _file_handlers()
        assert len(fhs) == 1
        assert fhs[0].level == logging.WARNING
        log = logging.getLogger("test_logger")
        log.warning("warn-msg")
        log.info("info-msg")
        fhs[0].flush()
        content = log_path.read_text(encoding="utf-8")
        assert "warn-msg" in content
        assert "info-msg" not in content
    finally:
        _reset_root()


def test_file_logging_debug_level(monkeypatch, tmp_path):
    log_path = tmp_path / "bot.log"
    monkeypatch.setenv("LOG_FILE_ENABLED", "true")
    monkeypatch.setenv("LOG_FILE", str(log_path))
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    _reset_root()
    try:
        bot.setup_logging()
        assert logging.getLogger().level == logging.DEBUG
        logging.getLogger("test_logger").debug("debug-msg")
        _file_handlers()[0].flush()
        assert "debug-msg" in log_path.read_text(encoding="utf-8")
    finally:
        _reset_root()


def test_unknown_level_falls_back_to_info(monkeypatch, tmp_path):
    monkeypatch.setenv("LOG_FILE_ENABLED", "true")
    monkeypatch.setenv("LOG_FILE", str(tmp_path / "bot.log"))
    monkeypatch.setenv("LOG_LEVEL", "VERBOSE")
    _reset_root()
    try:
        bot.setup_logging()
        fhs = _file_handlers()
        assert len(fhs) == 1
        assert fhs[0].level == logging.INFO
    finally:
        _reset_root()