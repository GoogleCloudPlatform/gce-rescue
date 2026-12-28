"""Tests for the log file (utils/logger.py)."""

import logging

from gce_rescue_v2.utils.logger import setup_logging


def test_log_file_is_utf8(tmp_path):
    """The log holds serial console text, whatever the system code page is."""
    log_file = tmp_path / 'run.log'
    logger = setup_logging(log_file=str(log_file))
    [handler] = [h for h in logger.handlers
                 if isinstance(h, logging.FileHandler)]
    assert handler.encoding == 'utf-8'
    logger.debug('\u25cf data.mount - /data')
    logger.removeHandler(handler)
    handler.close()
    assert '\u25cf data.mount - /data' in log_file.read_text(encoding='utf-8')
