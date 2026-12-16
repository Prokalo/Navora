"""Presentation and routing for a committed Core notification."""

from enum import StrEnum
from typing import Literal
from uuid import UUID

from navora.config import NonEmptyString
from navora.contracts.state import Record


class Category(StrEnum):
    INFORMATIONAL = "informational"
    WARNING = "warning"
    ACTION_REQUIRED = "action_required"


def categorize(kind: str) -> Category:
    if kind.startswith("human.") or kind in {
        "run.halted",
        "run.held",
        "execution.quarantined",
    }:
        return Category.ACTION_REQUIRED
    return Category.INFORMATIONAL if kind.startswith("run.") else Category.WARNING


class Notification(Record):
    dedup_key: NonEmptyString
    kind: NonEmptyString
    category: Category = Category.WARNING
    run_id: UUID
    spec_id: UUID
    message: NonEmptyString
    decision_id: UUID | None = None
    destinations: tuple[Literal["telegram"]] = ("telegram",)
