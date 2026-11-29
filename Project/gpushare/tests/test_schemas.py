import pytest
from pydantic import ValidationError

from shared.schemas import JobState, Manifest, ManifestEntry, can_transition, TERMINAL_STATES

H = "a" * 64


def test_state_machine_happy_path():
    path = [JobState.DRAFT, JobState.PREPARING, JobState.UPLOADING, JobState.QUEUED,
            JobState.TRAINING, JobState.TESTING, JobState.PACKAGING, JobState.COMPLETED]
    assert all(can_transition(a, b) for a, b in zip(path, path[1:]))


def test_pause_resume_and_terminal_locked():
    assert can_transition(JobState.TRAINING, JobState.PAUSED)
    assert can_transition(JobState.PAUSED, JobState.TRAINING)
    for t in TERMINAL_STATES:
        assert not any(can_transition(t, s) for s in JobState)


def test_illegal_transition():
    assert not can_transition(JobState.QUEUED, JobState.COMPLETED)


@pytest.mark.parametrize("bad", ["../etc/passwd", "/abs", "a/../b", "C:/x", "\\\\srv\\x"])
def test_unsafe_paths_rejected(bad):
    with pytest.raises(ValidationError):
        ManifestEntry(path=bad, size=1, sha256=H)


def test_manifest_mode_detection():
    labeled = Manifest(name="d", entries=[ManifestEntry(path=f"c/{i}.png", size=1, sha256=H, label="c") for i in range(10)])
    flat = Manifest(name="d", entries=[ManifestEntry(path=f"{i}.png", size=1, sha256=H) for i in range(10)])
    assert labeled.mode == "labeled" and labeled.classes == ["c"]
    assert flat.mode == "unlabeled"
