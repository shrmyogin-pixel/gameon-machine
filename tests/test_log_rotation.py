import logging
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from clipper.log import SafeRotatingFileHandler


class RolloverFailure(unittest.TestCase):
    def test_a_log_another_process_holds_keeps_taking_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.log"
            handler = SafeRotatingFileHandler(path, maxBytes=200, backupCount=2, encoding="utf-8")
            log = logging.getLogger("rotation-test")
            log.setLevel(logging.INFO)
            log.addHandler(handler)
            with mock.patch("logging.handlers.RotatingFileHandler.doRollover", side_effect=PermissionError("in use")):
                for i in range(30):
                    log.info("line %d %s", i, "x" * 30)
            log.removeHandler(handler)
            handler.close()                                        # Windows cannot delete an open file
            text = path.read_text(encoding="utf-8")
            self.assertIn("line 29", text)                         # nothing after the 200-byte mark was lost
            self.assertIn("line 0", text)


if __name__ == "__main__":
    unittest.main()
