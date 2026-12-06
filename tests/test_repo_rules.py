"""Repository rules from the spec: no Chinese in code, secrets never tracked."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Han ideographs and CJK/full-width punctuation. Japanese kana and Hangul in test data are allowed.
CHINESE_RE = re.compile(r"[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]")


def code_files():
    for pattern in ("autosub/*.py", "tests/*.py", "scripts/*", "*.yaml", ".env.example", "requirements.txt", ".gitignore"):
        for path in ROOT.glob(pattern):
            if path.is_file() and path.name != "config.yaml":
                yield path


def test_no_chinese_in_code():
    offenders = []
    for path in code_files():
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if CHINESE_RE.search(line):
                offenders.append(f"{path.relative_to(ROOT)}:{n}: {line.strip()[:60]}")
    assert offenders == []


def test_gitignore_covers_secrets():
    lines = {ln.strip() for ln in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()}
    assert ".env" in lines
    assert "config.yaml" in lines


def test_create_share_uses_language_independent_group():
    script = (ROOT / "scripts" / "create_share.ps1").read_text(encoding="utf-8")
    assert "@FirewallAPI.dll,-28502" in script
    assert "File and Printer Sharing\" -Enable" not in script


def test_env_example_has_only_placeholders():
    values = {}
    for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    assert values["DEEPSEEK_API_KEY"] == "sk-xxxxxxxxxxxxxxxx"
    assert values["AUTOSUB_TOKEN"] == "change-me-to-a-long-random-string"


def test_create_share_hotspot_rules_are_scoped():
    script = (ROOT / "scripts" / "create_share.ps1").read_text(encoding="utf-8")
    assert "[switch]$AllowHotspot" in script
    assert "$HotspotSubnet = '192.168.137.0/24'" in script
    # Hotspot rules must always be limited to the hotspot subnet.
    assert "-RemoteAddress $HotspotSubnet" in script
