"""Копия на NAS перед выкладкой: сбой любой проверки останавливает выкладку.

Скрипт запускается с подставными командами, настоящие NAS и сервер не нужны.
"""

import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
GATE = REPO / "infra" / "nas_backup_gate.sh"
WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"

READY = """#!/usr/bin/env bash
echo ready >> "$LOG"
[ "$(grep -c ready "$LOG")" != "${READY_FAILS_AT:-0}" ]
"""

RUNNER = """#!/usr/bin/env bash
set -eu
project=$1
echo "run $project" >> "$LOG"
bad=""
[ "${BAD_PROJECT:-}" != "$project" ] || bad=$BAD
[ "$bad" != fail ] || exit 1
[ "$bad" != skip ] || { echo "SKIP project=$project already verified"; exit 0; }
sha=$(printf '%064d' 1)
path="$NAS_ROOT/$project/contabo-20270101T000000Z-abc123"
mkdir -p "$path"
status=not_required; [ "$project" != sim ] || status=verified
[ "$bad" != archive ] || status=pending_acl
marked=$sha; [ "$bad" != marker ] || marked=$(printf '%064d' 2)
receipt="$path/COMPLETE"
printf 'project=%s\\nsha256=%s\\narchive_status=%s\\n' "$project" "$marked" "$status" > "$receipt"
listed=$sha; [ "$bad" != sums ] || listed=$(printf '%064d' 3)
printf '%s  %s.dump\\n' "$listed" "$project" > "$path/SHA256SUMS"
[ "$bad" != path ] || path="/var/backups/$project/contabo-20270101T000000Z-abc123"
line="COMPLETE project=$project path=$path size=10 sha256=$sha"
echo "$line"
[ "$bad" != twice ] || echo "$line"
"""


def run_gate(tmp_path: Path, **env: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    for name, body in (("ready", READY), ("runner", RUNNER)):
        tool = tmp_path / name
        tool.write_text(body)
        tool.chmod(0o755)
    log = tmp_path / "log"
    with GATE.open() as script:  # as in the workflow: the script arrives through stdin
        result = subprocess.run(
            ["/bin/bash", "-s"],
            stdin=script,
            capture_output=True,
            text=True,
            timeout=30,
            env={
                "PATH": os.environ["PATH"],
                "LOG": str(log),
                "NAS_READY": str(tmp_path / "ready"),
                "NAS_RUNNER": str(tmp_path / "runner"),
                "NAS_ROOT": str(tmp_path / "nas"),
                **env,
            },
        )
    return result, log.read_text().splitlines()


def test_both_fresh_copies_are_confirmed_in_order(tmp_path):
    result, log = run_gate(tmp_path)
    assert result.returncode == 0, result.stderr
    assert log == ["ready", "run sim", "ready", "ready", "run evolution", "ready"]
    assert result.stdout.count("COMPLETE project=") == 2


@pytest.mark.parametrize("project", ["sim", "evolution"])
@pytest.mark.parametrize("bad", ["fail", "skip", "marker", "sums", "path", "twice"])
def test_unconfirmed_copy_stops_the_rollout(tmp_path, project, bad):
    result, log = run_gate(tmp_path, BAD_PROJECT=project, BAD=bad)
    assert result.returncode != 0
    assert log[-1] != "run evolution" or project == "evolution"


def test_sim_settings_archive_must_be_verified(tmp_path):
    result, _ = run_gate(tmp_path, BAD_PROJECT="sim", BAD="archive")
    assert result.returncode != 0


@pytest.mark.parametrize("call", ["1", "2", "3", "4"])
def test_unavailable_nas_stops_the_rollout(tmp_path, call):
    result, _ = run_gate(tmp_path, READY_FAILS_AT=call)
    assert result.returncode != 0


def test_workflow_takes_the_copy_before_changing_production():
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "sim-backup.sh" not in text
    gate = text.index("'bash -s' < infra/nas_backup_gate.sh")
    assert gate < text.index("- name: Sync committed tree and built admin")
