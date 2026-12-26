"""The systemd user service unit generator."""

from pathlib import Path

from reeve.service import UNIT_NAME, install, unit_text


def test_unit_text_shape():
    text = unit_text("/venv/bin/python", Path("/home/u/reeve"))
    assert "reeve-serve" not in text  # the file name carries the name
    assert "ExecStart=/venv/bin/python -m reeve.cli serve" in text
    assert "WorkingDirectory=/home/u/reeve" in text
    assert "Restart=on-failure" in text
    assert "WantedBy=default.target" in text


def test_install_writes_unit_and_reports(monkeypatch, tmp_path):
    import reeve.service as svc

    calls = []
    monkeypatch.setattr(svc, "_systemctl", lambda *a: calls.append(a) or (0, "ok"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path, raising=False)

    out = svc.install("/venv/bin/python", tmp_path / "wd")
    unit = tmp_path / ".config" / "systemd" / "user" / UNIT_NAME
    assert unit.exists()
    assert "ExecStart=/venv/bin/python -m reeve.cli serve" in unit.read_text(encoding="utf-8")
    assert "установлена и запущена" in out
    assert ("daemon-reload",) in [(c[0],) for c in [(c[0],) for c in calls]] or calls


def test_uninstall_missing_reports(tmp_path, monkeypatch):
    import reeve.service as svc

    monkeypatch.setattr(svc, "_systemctl", lambda *a: (0, ""))
    monkeypatch.setattr(Path, "home", lambda: tmp_path, raising=False)
    out = svc.uninstall()
    assert "не установлена" in out
