import json
import os
import subprocess
import sys

from click.testing import CliRunner

from shipr.cli import cli


def test_init_detects_vite_and_validates(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "package.json").write_text(json.dumps(
        {"scripts": {"build": "vite build"}, "devDependencies": {"vite": "5"}}))
    r = CliRunner().invoke(cli, ["init"])
    assert r.exit_code == 0, r.output
    text = (tmp_path / "shipr.yml").read_text()
    assert "npm run build" in text and "output: dist" in text
    assert CliRunner().invoke(cli, ["init"]).exit_code != 0  # no silent overwrite
    r = CliRunner().invoke(cli, ["validate"])
    assert r.exit_code == 0 and "production: ok" in r.output


def test_deploy_dry_run_and_history_via_cli(project, monkeypatch):
    monkeypatch.chdir(project.repo)
    project.write("a.txt", "a")
    project.commit()
    runner = CliRunner()
    r = runner.invoke(cli, ["deploy", "--dry-run"])
    assert r.exit_code == 0 and "upload  a.txt" in r.output, r.output
    r = runner.invoke(cli, ["deploy"])
    assert r.exit_code == 0 and "success" in r.output, r.output
    r = runner.invoke(cli, ["history"])
    assert "success" in r.output
    r = runner.invoke(cli, ["status"])
    assert "no drift" in r.output and "(up to date)" in r.output


def test_noninteractive_deletion_is_not_guessed(project, monkeypatch):
    monkeypatch.chdir(project.repo)
    project.write("a.txt", "a")
    project.commit()
    CliRunner().invoke(cli, ["deploy"])
    (project.repo / "a.txt").unlink()
    project.write("b.txt", "b")
    project.commit()
    r = CliRunner().invoke(cli, ["deploy"])  # stdin is not a TTY
    assert "pass --yes" in r.output and (project.site / "a.txt").exists()


def test_errors_are_clean_messages_with_exit_codes(project, monkeypatch):
    monkeypatch.chdir(project.repo)
    r = CliRunner().invoke(cli, ["deploy", "-e", "nope"])
    assert r.exit_code == 1 and "unknown environment 'nope'" in r.output
    assert "Traceback" not in r.output


def test_validate_reports_state_overlaps(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "shipr.yml").write_text(
        "version: 1\nenvironments:\n"
        "  prod: {remote_path: /var/www/html, sftp: {host: a.example.com, username: u}}\n"
        "  staging: {remote_path: /var/www/html, sftp: {host: b.example.com, username: u}}\n")
    r = CliRunner().invoke(cli, ["validate"])
    assert r.exit_code == 0 and r.output.count("can't tell whether") == 1, r.output
    (tmp_path / "shipr.yml").write_text(
        "version: 1\nenvironments:\n"
        "  prod: {remote_path: /var/www/html, sftp: {host: a.example.com, username: u}}\n"
        "  staging: {remote_path: /var/www/html/staging, sftp: {host: a.example.com, "
        "username: u}}\n")
    for args in (["validate"], ["status", "-e", "prod"], ["deploy", "-e", "staging"]):
        r = CliRunner().invoke(cli, args)
        assert r.exit_code == 1 and "same server" in r.output, (args, r.output)


def test_host_key_trust_is_never_assumed_without_a_terminal():
    from shipr.cli import make_ui

    ui = make_ui()  # CliRunner/pytest stdin is not a TTY
    assert ui.trust_host("h", "ssh-ed25519 SHA256:x") is False


def test_validate_warns_about_build_credentials_and_default_excludes(project, monkeypatch):
    monkeypatch.chdir(project.repo)
    project.write_config("build:\n  commands: [make]\nfiles:\n  default_excludes: false\n")
    project.write(".env", "DB_PASSWORD=hunter2-cli\n")
    project.write("index.php", "x")
    project.commit()
    r = CliRunner().invoke(cli, ["validate"])
    assert r.exit_code == 0, r.output
    assert "build.env" in r.output and "next major" in r.output
    assert "default_excludes is false" in r.output and ".env, shipr.yml" in r.output
    assert "hunter2-cli" not in r.output
    (project.repo / ".git").rename(project.repo / "git-off")  # git can't list the files
    r = CliRunner().invoke(cli, ["validate"])
    assert r.exit_code == 0 and "default_excludes is false" in r.output, r.output
    assert "--dry-run" in r.output and "hunter2-cli" not in r.output


def test_validate_catches_provider_settings_and_duplicate_keys(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHIPR_T_PW", "hunter2-cli")
    cfg = tmp_path / "shipr.yml"
    cfg.write_text("version: 1\nenvironments:\n  prod:\n    remote_path: /w\n"
                   "    sftp: {hots: h, username: u, password: '${SHIPR_T_PW}'}\n")
    r = CliRunner().invoke(cli, ["validate"])
    assert r.exit_code == 1 and "hots" in r.output and "Traceback" not in r.output, r.output
    assert "hunter2-cli" not in r.output
    cfg.write_text("version: 1\nenvironments:\n  prod:\n    remote_path: /w\n"
                   "    sftp: {host: h, username: u, password: x, password: y}\n")
    r = CliRunner().invoke(cli, ["validate"])
    assert r.exit_code == 1 and "duplicate key 'password'" in r.output and "line 5" in r.output


def test_unlock_cli_never_removes_a_lock_unseen(project, monkeypatch):
    import json as j

    monkeypatch.chdir(project.repo)
    project.state.mkdir(parents=True)
    lock = project.state / "lock"
    lock.write_text(j.dumps({"by": "b@ci", "since": "2026-11-21T10:00:00Z",
                             "deploy_id": "deploy-B"}))
    r = CliRunner().invoke(cli, ["status"])
    assert "locked: deploy deploy-B by b@ci" in r.output, r.output
    for args in (["unlock", "--yes"], ["unlock"]):  # --yes can't confirm what nobody saw
        r = CliRunner().invoke(cli, args)
        assert r.exit_code == 3 and "deploy deploy-B by b@ci" in r.output, (args, r.output)
        assert "shipr unlock -e prod --id deploy-B" in r.output and lock.exists()
    r = CliRunner().invoke(cli, ["unlock", "--id", "deploy-A"])
    assert r.exit_code == 1 and "not by deploy deploy-A" in r.output and lock.exists()
    r = CliRunner().invoke(cli, ["unlock", "--id", "deploy-B"])
    assert r.exit_code == 0 and "removed" in r.output and not lock.exists()
    r = CliRunner().invoke(cli, ["unlock"])
    assert r.exit_code == 0 and "no lock" in r.output


def test_status_does_not_print_a_missing_branch(project, monkeypatch):
    monkeypatch.chdir(project.repo)
    project.write("a.txt", "a")
    sha = project.commit()
    assert CliRunner().invoke(cli, ["deploy", "--ref", sha]).exit_code == 0
    r = CliRunner().invoke(cli, ["status"])
    assert "None" not in r.output and sha[:7] in r.output, r.output


def test_ctrl_c_hidden_behind_a_runtime_error_is_still_an_interrupt(project, monkeypatch):
    from shipr import engine

    def interrupted_twice(*args, **kwargs):  # what paramiko does on a second Ctrl-C
        try:
            raise KeyboardInterrupt
        finally:
            raise RuntimeError("release unlocked lock")

    monkeypatch.chdir(project.repo)
    monkeypatch.setattr(engine, "deploy", interrupted_twice)
    r = CliRunner().invoke(cli, ["deploy"])
    assert r.exit_code == 130 and "interrupted" in r.output, r.output


def test_dry_run_json_is_the_only_thing_on_stdout(project):
    def shipr(*args):  # a real process: CliRunner can't see what build commands write
        # UTF-8: text output has arrows, which a Windows pipe (cp1252) can't encode
        return subprocess.run([sys.executable, "-m", "shipr.cli", "deploy", *args],
                              cwd=project.repo, capture_output=True, encoding="utf-8",
                              env={**os.environ, "PYTHONUTF8": "1"})

    project.write_config("build:\n  commands: [echo building]\n")
    project.write("keep.txt", "1")
    project.write("old.txt", "1")
    project.commit()
    assert shipr().returncode == 0
    (project.repo / "old.txt").unlink()
    project.write("keep.txt", "22")
    project.write("new.txt", "1")
    sha = project.commit()

    r = shipr("--dry-run", "--format", "json")
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == {"commit": sha, "environment": "prod", "added": ["new.txt"],
                                    "replaced": ["keep.txt"], "deleted": ["old.txt"]}
    assert "building" in r.stderr and "upload  new.txt" in r.stderr
    assert project.remote_files() == {"keep.txt", "old.txt"}
    kept = shipr("--dry-run", "--format", "json", "--no-delete")
    assert json.loads(kept.stdout)["deleted"] == []

    r = shipr("--format", "json")  # without --dry-run: refused, nothing deployed
    assert r.returncode == 2 and "needs --dry-run" in r.stderr and not r.stdout
    assert project.remote_files() == {"keep.txt", "old.txt"}
