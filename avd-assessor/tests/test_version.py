import version


def test_archive_version_file_gives_the_tag_commit_and_date(tmp_path, monkeypatch):
    monkeypatch.setattr(version, "HERE", tmp_path)
    (tmp_path / "VERSION.txt").write_text("$Format:%h %cI %D$\n")
    assert version._from_archive() is None  # not expanded: plain checkout
    (tmp_path / "VERSION.txt").write_text("1df7b96 2026-12-12T08:27:01+01:00 HEAD -> main, tag: v1.1.0, origin/main\n")
    info = version._from_archive()
    assert (info["version"], info["commit"], info["buildDate"]) == ("v1.1.0", "1df7b96", "2026-12-12T08:27:01+01:00")


def test_without_git_or_archive_the_build_date_is_the_latest_file(tmp_path, monkeypatch):
    monkeypatch.setattr(version, "HERE", tmp_path)
    monkeypatch.setattr(version, "_git", lambda *a: "")
    (tmp_path / "app.py").write_text("")
    info = version.detect()
    assert info["version"] == "unknown" and info["source"] == "files" and info["buildDate"]
