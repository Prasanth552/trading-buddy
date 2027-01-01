import io
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from src.utils.logging import _ResilientFileHandler


class TestLoggingFallback(TestCase):
    def test_denied_file_does_not_interrupt_quotes_and_recovers(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "daily.log"
            output = io.StringIO()
            console = logging.StreamHandler(output)
            handler = _ResilientFileHandler(path, console)
            logger = logging.Logger("test.upstox")
            logger.addHandler(console)
            logger.addHandler(handler)
            try:
                with patch.object(handler, "_open", side_effect=PermissionError("denied")):
                    logger.info("loaded instruments")
                    logger.info("quote received")
                self.assertEqual(output.getvalue().count("File logging unavailable"), 1)
                self.assertIn("loaded instruments", output.getvalue())
                self.assertIn("quote received", output.getvalue())
                logger.info("recovered")
                self.assertEqual(path.read_text().strip(), "recovered")
            finally:
                handler.close()
