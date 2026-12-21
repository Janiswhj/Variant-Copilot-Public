import unittest
from contextlib import redirect_stderr
from io import StringIO
from unittest.mock import patch

from variant_copilot_cli import main


class InstalledCommandTests(unittest.TestCase):
    def test_only_workflow_id_is_forwarded_to_replay(self):
        with patch("variant_copilot_cli.run_workflow", return_value=1) as run:
            self.assertEqual(main(["--database", "demo.db", "replay", "--workflow-id", "demo"]), 1)
        run.assert_called_once_with(["--database=demo.db", "replay", "--workflow-id=demo"])

    def test_unsupported_routes_stop_before_dispatch(self):
        with patch("variant_copilot_cli.run_workflow") as run, redirect_stderr(StringIO()):
            for args in (["rank"], ["report", "--run-id", "demo"],
                         ["run-prepared", "--request", "demo.json", "--reference-fasta", "ref.fa"]):
                with self.subTest(args=args), self.assertRaises(SystemExit) as stop:
                    main(["--database", "demo.db"] + args)
                self.assertEqual(stop.exception.code, 2)
        run.assert_not_called()
