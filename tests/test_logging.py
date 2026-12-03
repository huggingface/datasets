from datasets.utils.logging import _configure_library_root_logger, get_logger


def test_configure_library_root_logger_does_not_add_duplicate_handlers():
    logger = get_logger()
    original_handlers = list(logger.handlers)
    original_level = logger.level

    try:
        _configure_library_root_logger()

        assert logger.handlers == original_handlers
    finally:
        logger.handlers[:] = original_handlers
        logger.setLevel(original_level)
