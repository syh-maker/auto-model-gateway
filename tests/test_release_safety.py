from pathlib import Path

from scripts.check_release import scan_release


def test_release_scan_accepts_blank_public_template(tmp_path: Path):
    (tmp_path / ".env.example").write_text("PRIMARY_API_KEY=\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("Use REPLACE_WITH_MODEL_ID\n", encoding="utf-8")
    assert scan_release(tmp_path) == []


def test_release_scan_rejects_private_artifacts_and_live_tokens(tmp_path: Path):
    (tmp_path / ".env").write_text("PRIMARY_API_KEY=secret\n", encoding="utf-8")
    (tmp_path / "notes.md").write_text("token=sk-" + "A" * 32, encoding="utf-8")
    (tmp_path / "state.sqlite3").write_bytes(b"sqlite")

    findings = scan_release(tmp_path)
    messages = "\n".join(finding.message for finding in findings)
    assert ".env" in messages
    assert "credential-like token" in messages
    assert "runtime database" in messages


def test_release_scan_rejects_user_specific_windows_paths(tmp_path: Path):
    private_path = "C:" + "/Users/" + "Alice/Desktop/private"
    (tmp_path / "debug.txt").write_text(private_path, encoding="utf-8")
    findings = scan_release(tmp_path)
    assert any("user-specific path" in finding.message for finding in findings)
