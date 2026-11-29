"""Pydantic v2 schemas for the GPUshare wire contract."""

from __future__ import annotations

from enum import Enum
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

from .constants import PROTOCOL_VERSION


class JobState(str, Enum):
    DRAFT = "draft"
    PREPARING = "preparing"
    UPLOADING = "uploading"
    QUEUED = "queued"
    TRAINING = "training"
    PAUSED = "paused"
    TESTING = "testing"
    PACKAGING = "packaging"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_STATES = {JobState.COMPLETED, JobState.FAILED, JobState.CANCELLED}

# Allowed transitions; anything else is a programming error.
TRANSITIONS: dict[JobState, set[JobState]] = {
    JobState.DRAFT: {JobState.PREPARING, JobState.CANCELLED},
    JobState.PREPARING: {JobState.UPLOADING, JobState.FAILED, JobState.CANCELLED},
    JobState.UPLOADING: {JobState.QUEUED, JobState.FAILED, JobState.CANCELLED},
    JobState.QUEUED: {JobState.TRAINING, JobState.CANCELLED, JobState.FAILED},
    JobState.TRAINING: {JobState.PAUSED, JobState.TESTING, JobState.FAILED, JobState.CANCELLED},
    JobState.PAUSED: {JobState.TRAINING, JobState.CANCELLED, JobState.FAILED},
    JobState.TESTING: {JobState.PACKAGING, JobState.FAILED, JobState.CANCELLED},
    JobState.PACKAGING: {JobState.COMPLETED, JobState.FAILED},
    JobState.COMPLETED: set(),
    JobState.FAILED: set(),
    JobState.CANCELLED: set(),
}


def can_transition(src: JobState, dst: JobState) -> bool:
    return dst in TRANSITIONS[src]


class ManifestEntry(BaseModel):
    path: str = Field(description="relative POSIX path inside the dataset")
    size: int = Field(ge=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    label: Optional[str] = None

    @field_validator("path")
    @classmethod
    def _safe_path(cls, v: str) -> str:
        if v.startswith(("/", "\\")) or ".." in v.replace("\\", "/").split("/") or ":" in v:
            raise ValueError("unsafe path")
        return v.replace("\\", "/")


class Manifest(BaseModel):
    version: Literal["1.0"] = "1.0"
    name: str = Field(min_length=1, max_length=120)
    entries: list[ManifestEntry]

    @property
    def total_bytes(self) -> int:
        return sum(e.size for e in self.entries)

    @property
    def classes(self) -> list[str]:
        return sorted({e.label for e in self.entries if e.label})

    @property
    def mode(self) -> str:
        """'labeled' when most files sit inside class folders, else 'unlabeled'."""
        if not self.entries:
            return "unlabeled"
        labeled = sum(1 for e in self.entries if e.label)
        return "labeled" if labeled / len(self.entries) >= 0.8 else "unlabeled"


class JobConfig(BaseModel):
    dataset_id: str
    job_name: str = Field("cnn-job", min_length=1, max_length=80)
    model: Literal["mobilenet_v3_s", "resnet18", "efficientnet_b0", "resnet50", "vit_tiny"] = "resnet18"
    epochs: int = Field(5, ge=1, le=200)
    batch_size: int | Literal["auto"] = "auto"
    optimizer: Literal["adamw", "sgd"] = "adamw"
    lr: float = Field(3e-4, gt=0, le=1.0)
    weight_decay: float = Field(1e-4, ge=0, le=1.0)
    img_size: int = Field(224, ge=32, le=512)
    amp: bool = True
    num_workers: int = Field(4, ge=0, le=16)
    seed: int = Field(1337, ge=0)
    device: Literal["gpu", "cpu"] = "gpu"
    split_train: float = Field(0.8, gt=0.1, lt=0.95)
    split_val: float = Field(0.1, gt=0.0, lt=0.5)
    split_test: float = Field(0.1, gt=0.0, lt=0.5)

    @field_validator("batch_size")
    @classmethod
    def _valid_batch(cls, v: int | str) -> int | str:
        if isinstance(v, int) and not (1 <= v <= 1024):
            raise ValueError("batch_size must be between 1 and 1024")
        return v


class PairRequest(BaseModel):
    code: str = Field(min_length=6, max_length=6)
    client_id: str = Field(min_length=1, max_length=64)


class PairResponse(BaseModel):
    token: str
    expires_at: str
    server_id: str
    gpu_name: str
    vram_mb: int
    cuda: bool


class BatchPlan(BaseModel):
    batch_index: int
    paths: list[str]
    total_bytes: int
    uploaded_chunks: list[int] = Field(default_factory=list)
    committed: bool = False


class TransferPlan(BaseModel):
    dataset_id: str
    already_ready: bool = False
    accepted_count: int
    rejected: list[dict[str, str]] = Field(default_factory=list)
    batches: list[BatchPlan] = Field(default_factory=list)


class ServerAnnouncement(BaseModel):
    protocol: str = PROTOCOL_VERSION
    server_id: str
    hostname: str
    ip: str
    api_port: int
    spki_sha256: str = ""
    gpu_name: str = ""
    vram_mb: int = 0
    cuda: bool = False


class RetrievalMatch(BaseModel):
    path: str
    score: float
    tier: Literal["exact", "near_duplicate", "same_class_strong", "same_class_weak"]


class RetrievalResult(BaseModel):
    total_indexed: int
    total_matched: int
    counts: dict[str, int]
    matches: list[RetrievalMatch]
    query_ms: float
