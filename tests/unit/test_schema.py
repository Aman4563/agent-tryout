import hashlib
from collections.abc import Callable

import pytest
from pydantic import BaseModel, ValidationError

from tests.unit import factories as f
from tryout.schema import Event, clip

BUILDERS: list[Callable[[], BaseModel]] = [
    f.labels,
    f.task,
    f.mutant,
    f.validation,
    f.agent_config,
    f.campaign,
    f.event,
    f.usage,
    f.run_record,
    f.process,
    f.grading,
    f.manifest,
]

PERSISTED: list[Callable[[], BaseModel]] = [
    f.task,
    f.validation,
    f.campaign,
    f.run_record,
    f.grading,
    f.manifest,
]


def _name(builder: Callable[[], BaseModel]) -> str:
    return builder.__name__


@pytest.mark.parametrize("builder", BUILDERS, ids=_name)
def test_round_trips_through_json(builder: Callable[[], BaseModel]) -> None:
    model = builder()
    again = type(model).model_validate_json(model.model_dump_json())
    assert again == model


@pytest.mark.parametrize("builder", BUILDERS, ids=_name)
def test_unknown_field_rejected(builder: Callable[[], BaseModel]) -> None:
    model = builder()
    data = model.model_dump(mode="json")
    data["surprise"] = 1
    with pytest.raises(ValidationError):
        type(model).model_validate(data)


@pytest.mark.parametrize("builder", PERSISTED, ids=_name)
def test_missing_schema_version_rejected(builder: Callable[[], BaseModel]) -> None:
    model = builder()
    data = model.model_dump(mode="json")
    del data["schema_version"]
    with pytest.raises(ValidationError):
        type(model).model_validate(data)


@pytest.mark.parametrize("builder", PERSISTED, ids=_name)
def test_wrong_schema_version_rejected(builder: Callable[[], BaseModel]) -> None:
    model = builder()
    data = model.model_dump(mode="json")
    data["schema_version"] = 2
    with pytest.raises(ValidationError):
        type(model).model_validate(data)


def test_event_input_longer_than_4096_rejected() -> None:
    data = f.event().model_dump()
    data["input"] = "x" * 4097
    with pytest.raises(ValidationError):
        Event.model_validate(data)
    data["input"] = "x" * 4096
    assert Event.model_validate(data).input == "x" * 4096


def test_event_output_longer_than_4096_rejected() -> None:
    data = f.event().model_dump()
    data["output"] = "y" * 4097
    with pytest.raises(ValidationError):
        Event.model_validate(data)


def test_clip_truncates_and_hashes_full_text() -> None:
    text = "a" * 5000
    clipped, digest = clip(text)
    assert clipped == "a" * 4096
    assert digest == hashlib.sha256(text.encode()).hexdigest()


def test_clip_short_text_unchanged() -> None:
    clipped, digest = clip("hello", limit=10)
    assert clipped == "hello"
    assert digest == hashlib.sha256(b"hello").hexdigest()
