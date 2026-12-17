"""The coding-agent hook script (integrations/*/hooks/memory-layer-hook.sh), run with a
fake curl that prints what it was given: the project it works out from git, and the key
kept off curl's command line."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "integrations" / "claude-code" / "hooks" / "memory-layer-hook.sh"
KEY = "mr_abc123_s3cr3tvalue"

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

FAKE_CURL = """#!/bin/sh
for arg in "$@"; do printf 'ARG %s\\n' "$arg"; done
while IFS= read -r line; do printf 'CONFIG %s\\n' "$line"; done
"""


@pytest.fixture
def fake_bin(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text(FAKE_CURL)
    curl.chmod(0o755)
    return bin_dir


def repo(tmp_path, name="myrepo", remote=None):
    path = tmp_path / name
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    if remote:
        subprocess.run(["git", "-C", str(path), "remote", "add", "origin", remote], check=True)
    return path


def run(fake_bin, project_dir, **extra):
    env = {
        "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(project_dir),
        "CLAUDE_PLUGIN_OPTION_API_URL": "http://localhost:8000",
        "CLAUDE_PLUGIN_OPTION_API_KEY": KEY,
        "CLAUDE_PLUGIN_OPTION_USER_ID": "ani",
        "CLAUDE_PROJECT_DIR": str(project_dir),
        **extra,
    }
    done = subprocess.run(
        ["sh", str(SCRIPT), "session-start"],
        input="{}",
        capture_output=True,
        text=True,
        env=env,
        cwd=project_dir,
        check=True,
    )
    args = [line[4:] for line in done.stdout.splitlines() if line.startswith("ARG ")]
    config = [line[7:] for line in done.stdout.splitlines() if line.startswith("CONFIG ")]
    return args, config


def project_sent(args):
    [header] = [a for a in args if a.startswith("X-Memory-Layer-Project:")]
    return header.removeprefix("X-Memory-Layer-Project:").strip()


@pytest.mark.parametrize(
    ("remote", "project"),
    [
        ("https://github.com/anish891/memory-layer.git", "github.com/anish891/memory-layer"),
        ("https://github.com/anish891/memory-layer", "github.com/anish891/memory-layer"),
        ("git@github.com:anish891/memory-layer.git", "github.com/anish891/memory-layer"),
        ("ssh://git@gitlab.example.com:2222/team/api.git", "gitlab.example.com/team/api"),
        ("https://ci-bot:ghp_T0KEN@github.com/team/api.git", "github.com/team/api"),
    ],
)
def test_the_project_is_the_normalised_origin_remote(tmp_path, fake_bin, remote, project):
    args, _ = run(fake_bin, repo(tmp_path, remote=remote))

    assert project_sent(args) == project
    assert not any("T0KEN" in a for a in args), "a token in the remote URL was sent"


def test_without_a_remote_the_project_is_the_folder_name(tmp_path, fake_bin):
    args, _ = run(fake_bin, repo(tmp_path, name="scratch-app"))

    assert project_sent(args) == "scratch-app"


def test_from_a_subfolder_the_repository_is_still_found(tmp_path, fake_bin):
    sub = repo(tmp_path, remote="git@github.com:team/api.git") / "src" / "deep"
    sub.mkdir(parents=True)

    args, _ = run(fake_bin, sub)

    assert project_sent(args) == "github.com/team/api"


def test_outside_a_repository_no_project_is_sent(tmp_path, fake_bin):
    plain = tmp_path / "plain"
    plain.mkdir()

    args, _ = run(fake_bin, plain, GIT_CEILING_DIRECTORIES=str(tmp_path))

    assert project_sent(args) == ""


def test_memory_layer_project_overrides_git(tmp_path, fake_bin):
    args, _ = run(
        fake_bin,
        repo(tmp_path, remote="git@github.com:team/api.git"),
        MEMORY_LAYER_PROJECT="shared-notes",
    )

    assert project_sent(args) == "shared-notes"


def test_the_key_goes_to_curl_on_stdin_not_its_command_line(tmp_path, fake_bin):
    args, config = run(fake_bin, repo(tmp_path))

    assert not any(KEY in a for a in args)
    assert config == [f'header = "Authorization: Bearer {KEY}"']
    assert "http://localhost:8000/hooks/session-start" in args
