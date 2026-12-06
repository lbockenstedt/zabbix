"""Regression test for the CacheSize guard in install_zbxproxy.sh.

The installer sets CacheSize=128M only when the proxy config has no active
CacheSize line, and keeps an explicit value. The test runs the real setkey
section of the installer, so the guard is never copied into the test.
"""

import subprocess
from pathlib import Path

import pytest

INSTALLER = Path(__file__).resolve().parents[1] / "install_zbxproxy.sh"


@pytest.mark.parametrize(
    "initial_config,expected_cache",
    [
        ("# CacheSize=8M\n", "128M"),
        ("", "128M"),
        ("CacheSize=256M\n", "256M"),
        ("CacheSize=32M\n", "32M"),
    ],
    ids=["commented-default", "empty", "explicit-256M", "explicit-32M"],
)
def test_cache_size_guard_sets_default_only_when_absent(tmp_path, initial_config, expected_cache):
    """Run the installer's setkey section twice and check CacheSize each time.

    A missing active CacheSize gets the 128M default, an explicit value is
    kept, and a second run must leave the whole config text unchanged.
    """
    script = INSTALLER.read_text()
    helper = next(line for line in script.splitlines() if line.startswith("setkey() {"))
    section = helper + script.split('setkey Hostname "$PROXY_NAME"', 1)[1].split(
        '# The proxy DB lives in RAM', 1)[0]
    prefix = 'set -e\nCONF="$1"\nSERVER=example.invalid\nPROXY_NAME=test-proxy\n'
    conf = tmp_path / "zabbix_proxy.conf"
    conf.write_text(initial_config)
    cmd = ['bash', '-c', prefix + section, 'proxy-installer-test', str(conf)]

    subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=10)
    first_run = conf.read_text()
    active = [line for line in first_run.splitlines() if line.startswith('CacheSize=')]
    assert active == [f'CacheSize={expected_cache}']

    subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=10)
    assert conf.read_text() == first_run
