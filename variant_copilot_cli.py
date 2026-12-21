"""Installed command for the offline prepared workflow."""
import argparse
from importlib.util import find_spec
import sys

from full_acmg_engine.cli import main as run_workflow


def main(argv=None):
    parser = argparse.ArgumentParser(prog="variant-copilot", allow_abbrev=False)
    parser.add_argument("--database", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init")
    commands.add_parser("run-prepared", allow_abbrev=False).add_argument("--request", required=True)
    for name in ("status", "report", "replay"):
        commands.add_parser(name, allow_abbrev=False).add_argument("--workflow-id", required=True)

    args = parser.parse_args(argv)
    invocation = ["--database=" + args.database, args.command]
    if args.command == "run-prepared":
        invocation.append("--request=" + args.request)
    elif args.command != "init":
        invocation.append("--workflow-id=" + args.workflow_id)
    status = run_workflow(invocation)
    if status and args.command == "run-prepared" and find_spec("vcf") is None:
        print("For VCF input, install the local wheel with its [vcf] extra.", file=sys.stderr)
    return status
