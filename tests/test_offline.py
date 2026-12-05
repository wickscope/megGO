"""Run with:  .venv/bin/python -m pytest -q   (or just: consolidate selftest)"""
from rich.console import Console

from wallet_consolidator.selftest import run_selftest


def test_selftest_passes():
    assert run_selftest(Console(quiet=True)) == 0
