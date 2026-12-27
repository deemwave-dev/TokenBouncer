import pytest
from pathlib import Path
from tokenbouncer.install import replace_or_append_rules, get_rules_content

def test_replace_or_append_rules_clean_replacement():
    old_content = """# Existing User Rules
Do something custom here.

# 🛡️ Global Instructions — TokenBouncer Execution Contract
Old contract details here...
"""
    new_rules = "# 🛡️ TokenBouncer Contract (v3.0 — Universal Cross-IDE)\nNew rules here..."
    res = replace_or_append_rules(old_content, new_rules)
    assert "# Existing User Rules" in res
    assert "Do something custom here." in res
    assert "Old contract details here" not in res
    assert "# 🛡️ TokenBouncer Contract (v3.0 — Universal Cross-IDE)" in res

def test_replace_or_append_rules_fresh_append():
    old_content = "# Existing User Rules\nDo something custom here."
    new_rules = "# 🛡️ TokenBouncer Contract (v3.0 — Universal Cross-IDE)\nNew rules here..."
    res = replace_or_append_rules(old_content, new_rules)
    assert "# Existing User Rules" in res
    assert "# 🛡️ TokenBouncer Contract (v3.0 — Universal Cross-IDE)" in res

def test_get_rules_content_v3():
    content = get_rules_content()
    assert "TokenBouncer v3 Guidelines" in content
    assert "bouncer_run" in content
    assert "bouncer_scout" in content
    assert "bouncer_peek" in content
    assert "STRICTLY PROHIBITED" not in content
    assert "+6,000" not in content
    assert "6,000" not in content
    assert len(content) // 4 < 250
