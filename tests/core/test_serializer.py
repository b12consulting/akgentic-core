"""Tests for serialization utilities.

Tests serialize functions, SerializableBaseModel, and deserialize_object.
"""

import base64
import binascii
import importlib
import logging
import sys
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pydantic
import pydantic.dataclasses
import pytest
from pydantic import BaseModel, Field

from akgentic.core.actor_address import ActorAddress
from akgentic.core.messages.message import Message, UserMessage
from akgentic.core.utils.deserializer import (
    ActorAddressDict,
    DeserializeContext,
    UnresolvableClassError,
    deserialize_object,
    import_class,
    is_uuid_canonical,
)
from akgentic.core.utils.serializer import (
    SerializableBaseModel,
    get_field_serializers_map,
    hydrate_addresses,
    serialize,
    serialize_base_model,
    serialize_type,
    snapshot_addresses,
)


# Module-level test fixtures for pydantic dataclass tests.
# These must be at module level so serialize_type/import_class can find them.
@pydantic.dataclasses.dataclass
class FakeBinaryContent:
    """Test fixture mimicking pydantic-ai's BinaryContent."""

    data: bytes
    media_type: str


@pydantic.dataclasses.dataclass
class FakeMultimodalPart:
    """Pydantic dataclass with nested bytes for realistic round-trip testing."""

    content: bytes
    mime_type: str
    label: str


@dataclass
class PlainEvent:
    """Plain stdlib dataclass for regression testing."""

    name: str
    count: int


@dataclass
class PlainEventWithBinary:
    """Plain dataclass containing a pydantic dataclass with bytes (realistic nesting)."""

    event_name: str
    payload: FakeBinaryContent


class _StaleCollection(SerializableBaseModel):
    """Stands in for a class a later release deletes (a collection config)."""

    backend: str = "inmemory"


class _ToolCardStub(SerializableBaseModel):
    """A tool card whose class survives; ``collection`` may hold one that does not."""

    name: str
    collection: _StaleCollection | None = None


class _DeletedToolCard(_ToolCardStub):
    """A tool card whose own class a later release deletes."""


class _ConfigWithTools(SerializableBaseModel):
    """The ``StartMessage.config`` shape: a list of tool cards."""

    name: str
    tools: list[_ToolCardStub] = Field(default_factory=list)


class _ConfigNeedingATool(SerializableBaseModel):
    """A list field that must not be empty."""

    tools: list[_ToolCardStub] = Field(min_length=1)


class _ConfigWithDirectField(SerializableBaseModel):
    """The ``PlanConfig`` shape: the stale class is a direct field, and it has a default."""

    name: str
    collection: _StaleCollection | None = None


def _deserializer_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """WARNING records of the deserializer's own logger, matched by name and level."""
    return [
        record
        for record in caplog.records
        if record.name == "akgentic.core.utils.deserializer" and record.levelno == logging.WARNING
    ]


def _load(entry: str, model: type[SerializableBaseModel], data: object) -> object:
    """Rehydrate *data* through one of the two entry points a persisted read uses."""
    if entry == "model_validate":
        return model.model_validate(data)
    return deserialize_object(data)


def _card_whose_class_is_deleted(monkeypatch: pytest.MonkeyPatch) -> tuple[object, str]:
    """Stale element row: the module still imports, but the card's class is gone from it."""
    element = serialize(_DeletedToolCard(name="gone"))
    stale_path = serialize_type(_DeletedToolCard)
    assert isinstance(element, dict)
    assert element["__model__"] == stale_path  # a subclass keeps its own tag in the list
    monkeypatch.delattr(sys.modules[_DeletedToolCard.__module__], "_DeletedToolCard")
    return element, stale_path


def _card_whose_module_is_missing(monkeypatch: pytest.MonkeyPatch) -> tuple[object, str]:
    """Stale element row: the card's module itself no longer exists."""
    element = serialize(_DeletedToolCard(name="gone"))
    assert isinstance(element, dict)
    element["__model__"] = "akgentic.core.no_such_module.Gone"
    return element, "akgentic.core.no_such_module.Gone"


def _card_whose_package_is_missing(monkeypatch: pytest.MonkeyPatch) -> tuple[object, str]:
    """Stale element row: a parent package of the card's module no longer exists."""
    element = serialize(_DeletedToolCard(name="gone"))
    assert isinstance(element, dict)
    element["__model__"] = "akgentic.core.no_such_package.card.Gone"
    return element, "akgentic.core.no_such_package.card.Gone"


def _type_whose_class_is_deleted(monkeypatch: pytest.MonkeyPatch) -> tuple[object, str]:
    """Stale element row: a ``__type__`` reference to a deleted class."""
    stale_path = serialize_type(_DeletedToolCard)
    monkeypatch.delattr(sys.modules[_DeletedToolCard.__module__], "_DeletedToolCard")
    return {"__type__": stale_path}, stale_path


def _write_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, body: str) -> str:
    """Put a real module named *name* on ``sys.path``; return its import path."""
    (tmp_path / f"{name}.py").write_text(body)
    monkeypatch.syspath_prepend(str(tmp_path))
    return name


_NEEDS_A_MISSING_CLIENT = "import _akgentic_absent_client_lib\n\n\nclass Card:\n    pass\n"


def _delete_plain_event(monkeypatch: pytest.MonkeyPatch, class_path: str) -> str:
    """Stale-tag row 1: the module still imports, but the class is gone from it."""
    monkeypatch.delattr(sys.modules[PlainEvent.__module__], "PlainEvent")
    return class_path


def _point_at_missing_module(monkeypatch: pytest.MonkeyPatch, class_path: str) -> str:
    """Stale-tag row 2: the module itself no longer exists."""
    return "akgentic.core.no_such_module.Gone"


_UNRESOLVABLE_TAG_ROWS = [
    pytest.param(_delete_plain_event, AttributeError, id="attribute-deleted"),
    pytest.param(_point_at_missing_module, ModuleNotFoundError, id="module-missing"),
]


# What each stand-in below records when it is called or built. A refused tag leaves it empty.
_CALLS: list[str] = []


def _recording_function(**kwargs: object) -> None:
    """A callable that is not a class."""
    _CALLS.append("function")


class _RecordingPlainClass:
    """A class that is neither a model nor a dataclass."""

    def __init__(self, **kwargs: object) -> None:
        _CALLS.append("plain class")


@dataclass
class _RecordingDataclass:
    """A valid tag target whose construction is recorded, callable once built."""

    name: str = "x"

    def __post_init__(self) -> None:
        _CALLS.append("dataclass")

    def __call__(self, **kwargs: object) -> None:
        _CALLS.append("dataclass instance")


class _UndecoratedSubclass(_RecordingDataclass):
    """A dataclass by inheritance only."""


_DATACLASS_INSTANCE = _RecordingDataclass()


@pytest.fixture
def calls() -> list[str]:
    """The stand-ins' record, empty at the start of each test."""
    _CALLS.clear()
    return _CALLS


def _path(name: str) -> str:
    """The dotted path of a stand-in defined in this module."""
    return f"{__name__}.{name}"


class TestSerializeType:
    """Tests for serialize_type function."""

    def test_serializes_class(self) -> None:
        """Should serialize class to module.ClassName."""
        result = serialize_type(Message)
        assert result == "akgentic.core.messages.message.Message"

    def test_serializes_instance(self) -> None:
        """Should serialize instance to module.ClassName."""
        msg = Message()
        result = serialize_type(msg)
        assert result == "akgentic.core.messages.message.Message"

    def test_serializes_builtin_type(self) -> None:
        """Should serialize builtin types."""
        result = serialize_type(str)
        assert result == "builtins.str"


class TestSerialize:
    """Tests for serialize function."""

    def test_serialize_none(self) -> None:
        """Should return None for None."""
        assert serialize(None) is None

    def test_serialize_uuid(self) -> None:
        """Should serialize UUID to string."""
        uid = uuid.uuid4()
        result = serialize(uid)
        assert result == str(uid)

    def test_serialize_datetime(self) -> None:
        """Should serialize datetime to ISO format."""
        dt = datetime.now(UTC)
        result = serialize(dt)
        assert result == dt.isoformat()

    def test_serialize_type(self) -> None:
        """Should serialize type to dict with __type__."""
        result = serialize(str)
        assert result == {"__type__": "builtins.str"}

    def test_serialize_list(self) -> None:
        """Should serialize list recursively."""
        uid = uuid.uuid4()
        result = serialize([uid, None, "test"])
        assert result == [str(uid), None, "test"]

    def test_serialize_set(self) -> None:
        """Should serialize set as list."""
        result = serialize({1, 2, 3})
        assert isinstance(result, list)
        assert sorted(result) == [1, 2, 3]  # type: ignore[arg-type]

    def test_serialize_tuple(self) -> None:
        """Should serialize tuple as list."""
        result = serialize((1, 2, 3))
        assert result == [1, 2, 3]

    def test_serialize_dict(self) -> None:
        """Should serialize dict recursively."""
        uid = uuid.uuid4()
        result = serialize({"id": uid, "name": "test"})
        assert result == {"id": str(uid), "name": "test"}

    def test_serialize_pydantic_model(self) -> None:
        """Should serialize Pydantic model via model_dump."""
        msg = Message()
        result = serialize(msg)
        assert isinstance(result, dict)
        assert "__model__" in result

    def test_serialize_primitive(self) -> None:
        """Should serialize primitives via to_jsonable_python."""
        assert serialize("test") == "test"
        assert serialize(42) == 42
        assert serialize(3.14) == 3.14
        assert serialize(True) is True


class TestGetFieldSerializersMap:
    """Tests for get_field_serializers_map function."""

    def test_returns_empty_for_no_serializers(self) -> None:
        """Should return empty dict when no field serializers."""

        class NoSerializers(BaseModel):
            value: int

        result = get_field_serializers_map(NoSerializers)
        assert result == {}

    def test_returns_serializers(self) -> None:
        """Should extract field serializers from decorators."""
        # Message class has model_serializer but no field_serializers
        result = get_field_serializers_map(Message)
        # Message doesn't use field_serializer decorator, only model_serializer
        assert isinstance(result, dict)


class TestSerializeBaseModel:
    """Tests for serialize_base_model function."""

    def test_includes_model_marker(self) -> None:
        """Should include __model__ in output."""
        msg = Message()
        result = serialize_base_model(msg)
        assert "__model__" in result
        assert "Message" in result["__model__"]

    def test_serializes_all_fields(self) -> None:
        """Should serialize all non-excluded fields."""
        msg = UserMessage(content="Hello")
        result = serialize_base_model(msg)
        assert "content" in result
        assert "id" in result
        assert "display_type" in result

    def test_serializes_uuid_as_string(self) -> None:
        """Should serialize UUID fields as strings."""
        msg = Message()
        result = serialize_base_model(msg)
        assert isinstance(result["id"], str)


class TestSerializableBaseModel:
    """Tests for SerializableBaseModel class."""

    def test_inherits_from_basemodel(self) -> None:
        """Should inherit from Pydantic BaseModel."""
        assert issubclass(SerializableBaseModel, BaseModel)

    def test_allows_arbitrary_types(self) -> None:
        """Should have arbitrary_types_allowed config."""
        assert SerializableBaseModel.model_config.get("arbitrary_types_allowed") is True

    def test_model_dump_includes_marker(self) -> None:
        """model_dump() should include __model__ marker."""

        class TestModel(SerializableBaseModel):
            value: int

        model = TestModel(value=42)
        result = model.model_dump()
        assert "__model__" in result

    def test_deserialization_from_dict(self) -> None:
        """Should deserialize from dict with __model__."""
        msg = Message()
        data = msg.model_dump()
        # Remove __model__ to test regular dict handling
        data_without_model = {k: v for k, v in data.items() if k != "__model__"}
        reconstructed = Message(**data_without_model)
        assert reconstructed.display_type == msg.display_type


class TestImportClass:
    """Tests for import_class function."""

    def test_imports_known_class(self) -> None:
        """Should import class from module path."""
        cls = import_class("akgentic.core.messages.message.Message")
        assert cls is Message

    def test_raises_on_invalid_module(self) -> None:
        """Should raise ImportError for invalid module."""
        with pytest.raises(ModuleNotFoundError):
            import_class("nonexistent.module.Class")

    def test_raises_on_invalid_class(self) -> None:
        """Should raise AttributeError for invalid class."""
        with pytest.raises(AttributeError):
            import_class("akgentic.core.messages.message.NonexistentClass")


class TestIsUuidCanonical:
    """Tests for is_uuid_canonical function."""

    def test_valid_uuid(self) -> None:
        """Should return True for valid canonical UUID."""
        uid = uuid.uuid4()
        assert is_uuid_canonical(str(uid)) is True

    def test_invalid_string(self) -> None:
        """Should return False for non-UUID string."""
        assert is_uuid_canonical("not-a-uuid") is False

    def test_wrong_length(self) -> None:
        """Should return False for wrong length string."""
        assert is_uuid_canonical("12345") is False

    def test_non_string(self) -> None:
        """Should return False for non-string."""
        assert is_uuid_canonical(12345) is False
        assert is_uuid_canonical(None) is False


class TestDeserializeObject:
    """Tests for deserialize_object function."""

    def test_deserialize_primitive(self) -> None:
        """Should pass through primitives unchanged."""
        assert deserialize_object("test") == "test"
        assert deserialize_object(42) == 42
        assert deserialize_object(None) is None

    def test_deserialize_list(self) -> None:
        """Should recursively deserialize list."""
        result = deserialize_object([1, 2, {"key": "value"}])
        assert result == [1, 2, {"key": "value"}]

    def test_deserialize_dict(self) -> None:
        """Should recursively deserialize dict."""
        result = deserialize_object({"key": "value", "nested": {"a": 1}})
        assert result == {"key": "value", "nested": {"a": 1}}

    def test_deserialize_type(self) -> None:
        """Should deserialize __type__ dict to actual type."""
        result = deserialize_object({"__type__": "akgentic.core.messages.message.Message"})
        assert result is Message

    def test_deserialize_model(self) -> None:
        """Should deserialize __model__ dict to model instance."""
        msg = Message()
        data = msg.model_dump()
        result = deserialize_object(data)
        assert isinstance(result, Message)

    def test_deserialize_actor_address_without_context(self) -> None:
        """Should return ActorAddressProxy when no context for ActorAddress."""
        from akgentic.core.actor_address_impl import ActorAddressProxy

        addr_dict: ActorAddressDict = {
            "__actor_address__": True,
            "__actor_type__": "test.MockAgent",
            "agent_id": str(uuid.uuid4()),
            "name": "test-agent",
            "role": "assistant",
            "team_id": str(uuid.uuid4()),
            "squad_id": str(uuid.uuid4()),
            "is_user_proxy": False,
        }
        result = deserialize_object(addr_dict)
        # Without context, returns ActorAddressProxy (v1 behavior)
        assert isinstance(result, ActorAddressProxy)
        assert result.name == "test-agent"
        assert result.role == "assistant"

    def test_deserialize_with_canonical_uuid(self) -> None:
        """Should convert canonical UUIDs when flag is set."""
        uid = uuid.uuid4()
        result = deserialize_object(str(uid), canonical_uuid=True)
        assert result == uid
        assert isinstance(result, uuid.UUID)

    def test_deserialize_invalid_model_raises(self) -> None:
        """Should raise ValueError for invalid model data."""
        data = {
            "__model__": "akgentic.core.messages.message.UserMessage",
            # Missing required 'content' field
        }
        with pytest.raises(ValueError, match="Error deserializing model"):
            deserialize_object(data)

    @pytest.mark.parametrize(("break_path", "expected_cause"), _UNRESOLVABLE_TAG_ROWS)
    def test_unresolvable_model_tag_raises_value_error(
        self,
        monkeypatch: pytest.MonkeyPatch,
        break_path: Callable[[pytest.MonkeyPatch, str], str],
        expected_cause: type[Exception],
    ) -> None:
        """A __model__ tag whose class cannot be imported is a ValueError naming the path."""
        data = serialize(PlainEvent(name="x", count=1))
        assert isinstance(data, dict)
        data["__model__"] = break_path(monkeypatch, data["__model__"])

        with pytest.raises(ValueError) as exc_info:
            deserialize_object(data)

        message = str(exc_info.value)
        assert "__model__" in message
        assert data["__model__"] in message
        assert str(exc_info.value.__cause__) in message
        assert isinstance(exc_info.value.__cause__, expected_cause)

    @pytest.mark.parametrize(("break_path", "expected_cause"), _UNRESOLVABLE_TAG_ROWS)
    def test_unresolvable_type_tag_raises_value_error(
        self,
        monkeypatch: pytest.MonkeyPatch,
        break_path: Callable[[pytest.MonkeyPatch, str], str],
        expected_cause: type[Exception],
    ) -> None:
        """A __type__ tag whose class cannot be imported is a ValueError naming the path."""
        class_path = break_path(monkeypatch, serialize_type(PlainEvent))

        with pytest.raises(ValueError) as exc_info:
            deserialize_object({"__type__": class_path})

        message = str(exc_info.value)
        assert "__type__" in message
        assert class_path in message
        assert str(exc_info.value.__cause__) in message
        assert isinstance(exc_info.value.__cause__, expected_cause)

    @pytest.mark.parametrize("marker", ["__model__", "__type__"])
    def test_a_module_that_fails_its_own_import_is_not_wrapped(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, marker: str
    ) -> None:
        """Only ImportError/AttributeError are wrapped; any other import failure escapes raw."""
        (tmp_path / "_akgentic_boom_on_import.py").write_text('raise RuntimeError("boom")\n')
        monkeypatch.syspath_prepend(str(tmp_path))

        with pytest.raises(RuntimeError, match="boom"):
            deserialize_object({marker: "_akgentic_boom_on_import.Anything"})

    def test_deserialize_set(self) -> None:
        """Should recursively deserialize set."""
        result = deserialize_object({1, 2, 3})
        assert result == {1, 2, 3}

    def test_deserialize_tuple(self) -> None:
        """Should recursively deserialize tuple."""
        result = deserialize_object((1, 2, 3))
        assert result == (1, 2, 3)


class TestATagResolvesToAType:
    """A tag names a data type or a class; anything else is refused before it is called."""

    @pytest.mark.parametrize(
        "name", ["_recording_function", "_RecordingPlainClass", "_DATACLASS_INSTANCE"]
    )
    def test_a_model_tag_that_is_not_a_data_type_is_refused(
        self, calls: list[str], name: str
    ) -> None:
        """Only a BaseModel subclass or a dataclass, as a class, may be called."""
        with pytest.raises(ValueError, match="__model__") as exc_info:
            deserialize_object({"__model__": _path(name), "arg": 1})

        assert _path(name) in str(exc_info.value)
        # A list drops an element on that error, which would hide the refusal.
        assert not isinstance(exc_info.value, UnresolvableClassError)
        assert calls == []

    @pytest.mark.parametrize("name", ["_recording_function", "_DATACLASS_INSTANCE", "_CALLS"])
    def test_a_type_tag_that_is_not_a_class_is_refused(self, calls: list[str], name: str) -> None:
        """A function or a module-level value is not a type."""
        with pytest.raises(ValueError, match="__type__") as exc_info:
            deserialize_object({"__type__": _path(name)})

        assert _path(name) in str(exc_info.value)
        assert not isinstance(exc_info.value, UnresolvableClassError)
        assert calls == []

    def test_an_undecorated_subclass_of_a_dataclass_round_trips(self, calls: list[str]) -> None:
        """``serialize`` tags it as it tags its parent, so its tag must load."""
        original = _UndecoratedSubclass(name="n")
        calls.clear()

        result = deserialize_object(serialize(original))

        assert type(result) is _UndecoratedSubclass
        assert result == original

    def test_a_type_tag_accepts_any_class(self, calls: list[str]) -> None:
        """The data-type rule is for ``__model__`` only: a ``__type__`` is returned, not built."""
        result = deserialize_object({"__type__": _path("_RecordingPlainClass")})

        assert result is _RecordingPlainClass
        assert calls == []

    @pytest.mark.parametrize(
        "wrap",
        [
            pytest.param(lambda bad: {"key": bad}, id="dict"),
            pytest.param(lambda bad: ["kept", bad], id="list"),
            pytest.param(lambda bad: ("kept", bad), id="tuple"),
            pytest.param(
                lambda bad: {"__model__": _path("PlainEvent"), "name": bad, "count": 1},
                id="model-field",
            ),
        ],
    )
    def test_nesting_does_not_hide_a_refused_tag(
        self, calls: list[str], caplog: pytest.LogCaptureFixture, wrap: Callable[[object], object]
    ) -> None:
        """It raises wherever it sits; a list does not drop it as it drops a deleted class."""
        with pytest.raises(ValueError, match="_recording_function") as exc_info:
            deserialize_object(wrap({"__model__": _path("_recording_function")}))

        assert not isinstance(exc_info.value, UnresolvableClassError)
        assert _deserializer_warnings(caplog) == []
        assert calls == []

    @pytest.mark.parametrize(
        "data",
        [
            pytest.param({"__model__": _path("_recording_function")}, id="top-level"),
            pytest.param(
                {"name": "p", "collection": {"__model__": _path("_recording_function")}},
                id="field",
            ),
            pytest.param(
                {"name": "p", "unknown": [{"__model__": _path("_recording_function")}]},
                id="undeclared-field",
            ),
        ],
    )
    def test_a_refused_tag_fails_model_validation(
        self, calls: list[str], data: dict[str, object]
    ) -> None:
        """``SerializableBaseModel`` walks the raw payload, undeclared keys included."""
        with pytest.raises(pydantic.ValidationError, match="_recording_function"):
            _ConfigWithDirectField.model_validate(data)

        assert calls == []

    def test_the_children_of_a_refused_tag_are_not_built(self, calls: list[str]) -> None:
        """The refusal comes before the walk of the tagged dict's own values."""
        child = {"__model__": _path("_RecordingDataclass"), "name": "child"}
        deserialize_object(child)
        assert calls == ["dataclass"]  # the child is valid on its own, and recorded
        calls.clear()

        with pytest.raises(ValueError, match="_recording_function"):
            deserialize_object({"__model__": _path("_recording_function"), "arg": child})

        assert calls == []


class TestAStaleListElementIsDropped:
    """A list element whose class path is gone is dropped; every other failure still raises."""

    @pytest.mark.parametrize(
        "make_stale",
        [
            pytest.param(_card_whose_class_is_deleted, id="model-attribute-deleted"),
            pytest.param(_card_whose_module_is_missing, id="model-module-missing"),
            pytest.param(_card_whose_package_is_missing, id="model-package-missing"),
            pytest.param(_type_whose_class_is_deleted, id="type-tag"),
        ],
    )
    def test_a_stale_element_is_dropped_and_its_siblings_are_kept_in_order(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        make_stale: Callable[[pytest.MonkeyPatch], tuple[object, str]],
    ) -> None:
        """Only the stale element goes, with one WARNING naming its index and class path."""
        first = serialize(_ToolCardStub(name="a"))
        last = serialize(_ToolCardStub(name="b"))
        stale, stale_path = make_stale(monkeypatch)

        result = deserialize_object([first, stale, last])

        assert [card.name for card in result] == ["a", "b"]
        warnings = _deserializer_warnings(caplog)
        assert len(warnings) == 1
        # The element's own tag sits beside its index, for a __type__ element as for a __model__.
        assert f"list element 1 ({stale_path})" in warnings[0].getMessage()

    @pytest.mark.parametrize("entry", ["deserialize_object", "model_validate"])
    def test_an_element_carrying_a_stale_class_is_dropped_whole(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, entry: str
    ) -> None:
        """A resolvable card holding a deleted class in a field is dropped as a whole."""
        config = _ConfigWithTools(
            name="m",
            tools=[
                _ToolCardStub(name="search"),
                _ToolCardStub(name="plan", collection=_StaleCollection()),
            ],
        )
        data = serialize(config)
        stale_path = serialize_type(_StaleCollection)
        assert isinstance(data, dict)
        assert data["tools"][1]["collection"]["__model__"] == stale_path
        monkeypatch.delattr(sys.modules[_StaleCollection.__module__], "_StaleCollection")

        result = _load(entry, _ConfigWithTools, data)

        assert isinstance(result, _ConfigWithTools)
        assert [tool.name for tool in result.tools] == ["search"]
        warnings = _deserializer_warnings(caplog)
        assert len(warnings) == 1
        assert stale_path in warnings[0].getMessage()
        assert serialize_type(_ToolCardStub) in warnings[0].getMessage()

    def test_the_innermost_list_drops_the_element(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A stale element of an inner list costs that element, not the outer one."""
        first = serialize(_ToolCardStub(name="a"))
        other = serialize(_ToolCardStub(name="b"))
        stale, _ = _card_whose_class_is_deleted(monkeypatch)

        result = deserialize_object([[first, stale], [other]])

        assert [[card.name for card in inner] for inner in result] == [["a"], ["b"]]
        assert len(_deserializer_warnings(caplog)) == 1

    @pytest.mark.parametrize(
        ("bad", "expected"),
        [
            pytest.param(
                {"__model__": "akgentic.core.messages.message.UserMessage"},
                ValueError,
                id="construction-failure",
            ),
            pytest.param({"__bytes__": 123}, TypeError, id="type-error"),
            pytest.param(
                {"__bytes__": "not-valid-base64!!!"}, binascii.Error, id="foreign-value-error"
            ),
        ],
    )
    def test_any_other_failure_in_an_element_still_raises(
        self,
        caplog: pytest.LogCaptureFixture,
        bad: dict[str, object],
        expected: type[Exception],
    ) -> None:
        """Only an unresolvable class path is dropped; nothing else is swallowed or logged."""
        with pytest.raises(expected) as exc_info:
            deserialize_object([serialize(_ToolCardStub(name="a")), bad])

        assert not isinstance(exc_info.value, UnresolvableClassError)
        if expected is ValueError:
            assert "Error deserializing model" in str(exc_info.value)
        assert _deserializer_warnings(caplog) == []

    @pytest.mark.parametrize("entry", ["deserialize_object", "model_validate"])
    def test_a_stale_direct_field_still_raises(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, entry: str
    ) -> None:
        """No key is dropped and no default is substituted, even for a field with a default."""
        data = serialize(_ConfigWithDirectField(name="p", collection=_StaleCollection()))
        stale_path = serialize_type(_StaleCollection)
        assert isinstance(data, dict)
        assert data["collection"]["__model__"] == stale_path
        monkeypatch.delattr(sys.modules[_StaleCollection.__module__], "_StaleCollection")
        expected = pydantic.ValidationError if entry == "model_validate" else UnresolvableClassError

        with pytest.raises(expected) as exc_info:
            _load(entry, _ConfigWithDirectField, data)

        assert "Cannot resolve __model__" in str(exc_info.value)
        assert stale_path in str(exc_info.value)
        assert _deserializer_warnings(caplog) == []

    @pytest.mark.parametrize(
        "config",
        [
            pytest.param(
                _ConfigWithTools(
                    name="m", tools=[_DeletedToolCard(name="x"), _DeletedToolCard(name="y")]
                ),
                id="empty-accepted",
            ),
            pytest.param(
                _ConfigNeedingATool(tools=[_DeletedToolCard(name="x"), _DeletedToolCard(name="y")]),
                id="empty-rejected",
            ),
        ],
    )
    def test_a_list_of_only_stale_elements_is_empty(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        config: SerializableBaseModel,
    ) -> None:
        """Every element dropped leaves ``[]``; a field that rejects ``[]`` fails construction."""
        data = serialize(config)
        _, stale_path = _card_whose_class_is_deleted(monkeypatch)
        assert isinstance(data, dict)
        assert [tool["__model__"] for tool in data["tools"]] == [stale_path, stale_path]

        if isinstance(config, _ConfigNeedingATool):
            with pytest.raises(ValueError, match="Error deserializing model") as exc_info:
                deserialize_object(data)
            assert not isinstance(exc_info.value, UnresolvableClassError)
        else:
            result = deserialize_object(data)
            assert isinstance(result, _ConfigWithTools)
            assert result.tools == []
        assert len(_deserializer_warnings(caplog)) == 2

    @pytest.mark.parametrize(
        ("module_name", "body", "expected"),
        [
            pytest.param(
                "_akgentic_34_2_missing_dependency",
                _NEEDS_A_MISSING_CLIENT,
                ModuleNotFoundError,
                id="missing-dependency",
            ),
            pytest.param(
                # The missing package's name is a string prefix of the module path, so only the
                # dot boundary of the parent test tells it apart from a deleted parent package.
                "_akgentic_absent_client_lib_card",
                _NEEDS_A_MISSING_CLIENT,
                ModuleNotFoundError,
                id="missing-dependency-named-like-the-module",
            ),
            pytest.param(
                "_akgentic_34_2_broken_name_import",
                "from json import no_such_name\n",
                ImportError,
                id="broken-name-import",
            ),
            pytest.param(
                "_akgentic_34_2_attribute_error_in_body",
                "import json\n\n_ = json.no_such_attribute\n",
                AttributeError,
                id="attribute-error-in-body",
            ),
        ],
    )
    def test_a_module_whose_own_import_fails_is_not_dropped(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        tmp_path: Path,
        module_name: str,
        body: str,
        expected: type[Exception],
    ) -> None:
        """A module that exists but cannot import is a broken environment: raw, never dropped."""
        module = _write_module(tmp_path, monkeypatch, module_name, body)

        with pytest.raises(expected) as exc_info:
            deserialize_object(
                [serialize(_ToolCardStub(name="a")), {"__model__": f"{module}.Card"}]
            )

        assert not isinstance(exc_info.value, ValueError)
        if isinstance(exc_info.value, ModuleNotFoundError):
            assert exc_info.value.name == "_akgentic_absent_client_lib"
        assert _deserializer_warnings(caplog) == []

    def test_a_missing_dependency_fails_the_whole_load(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: Path
    ) -> None:
        """Through ``model_validate`` the raw error escapes, so a loader cannot skip it quietly."""
        module = _write_module(
            tmp_path, monkeypatch, "_akgentic_34_2_loader_dependency", _NEEDS_A_MISSING_CLIENT
        )
        data = {
            "__model__": serialize_type(_ConfigWithTools),
            "name": "m",
            "tools": [serialize(_ToolCardStub(name="a")), {"__model__": f"{module}.Card"}],
        }

        with pytest.raises(ModuleNotFoundError) as exc_info:
            _ConfigWithTools.model_validate(data)

        assert exc_info.value.name == "_akgentic_absent_client_lib"
        assert _deserializer_warnings(caplog) == []

    def test_the_same_module_path_deleted_is_dropped(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: Path
    ) -> None:
        """The module that failed loudly above is dropped once its file is gone."""
        module = _write_module(
            tmp_path, monkeypatch, "_akgentic_34_2_deleted_module", _NEEDS_A_MISSING_CLIENT
        )
        items = [serialize(_ToolCardStub(name="a")), {"__model__": f"{module}.Card"}]
        with pytest.raises(ModuleNotFoundError):
            deserialize_object(items)
        assert _deserializer_warnings(caplog) == []

        (tmp_path / f"{module}.py").unlink()
        importlib.invalidate_caches()
        result = deserialize_object(items)

        assert [card.name for card in result] == ["a"]
        warnings = _deserializer_warnings(caplog)
        assert len(warnings) == 1
        assert f"{module}.Card" in warnings[0].getMessage()


class TestDeserializeContext:
    """Tests for DeserializeContext abstract class."""

    def test_is_abstract(self) -> None:
        """Should be an abstract class."""
        with pytest.raises(TypeError):
            DeserializeContext()  # type: ignore[abstract]

    def test_can_implement(self) -> None:
        """Should be implementable."""

        class TestContext(DeserializeContext):
            def resolve_address(self, address_dict: ActorAddressDict) -> object:
                return {"resolved": True, **address_dict}

        ctx = TestContext()
        result = ctx.resolve_address(
            {
                "__actor_address__": True,
                "__actor_type__": "test.MockAgent",
                "agent_id": "12345678-1234-5678-1234-567812345678",
                "name": "test-agent",
                "role": "assistant",
                "team_id": "12345678-4321-8765-4321-876543218765",
                "squad_id": "11111111-2222-3333-4444-555555555555",
                "is_user_proxy": False,
            }
        )
        assert result["resolved"] is True  # type: ignore[index]


class TestMessageSerialization:
    """Integration tests for message serialization round-trip."""

    def test_message_round_trip(self) -> None:
        """Should serialize and deserialize Message."""
        original = Message()
        data = original.model_dump()
        reconstructed = deserialize_object(data)
        assert isinstance(reconstructed, Message)
        assert reconstructed.display_type == original.display_type

    def test_user_message_round_trip(self) -> None:
        """Should serialize and deserialize UserMessage."""
        original = UserMessage(content="Hello world")
        data = original.model_dump()
        reconstructed = deserialize_object(data)
        assert isinstance(reconstructed, UserMessage)
        assert reconstructed.content == "Hello world"
        assert reconstructed.display_type == "human"

    def test_received_message_serialization(self) -> None:
        """Should serialize ReceivedMessage with message_id."""
        from akgentic.core.messages.orchestrator import ReceivedMessage

        msg_id = uuid.uuid4()
        received = ReceivedMessage(message_id=msg_id)
        data = received.model_dump()
        assert "message_id" in data
        assert data["message_id"] == str(msg_id)
        assert "message" not in data


class TestPydanticDataclassSerialization:
    """Tests for pydantic dataclass serialization/deserialization (AC 1-6)."""

    def test_pydantic_dataclass_serialization_produces_base64(self) -> None:
        """AC-1: Pydantic dataclass with bytes serializes with __bytes__ tagged dict."""
        binary_data = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"  # PNG header bytes
        obj = FakeBinaryContent(data=binary_data, media_type="image/png")
        result = serialize(obj)

        assert isinstance(result, dict)
        # Dataclass gets a __model__ tag for deserialization
        assert "__model__" in result
        # Binary data should be a __bytes__ tagged dict with base64 content
        assert "data" in result
        assert isinstance(result["data"], dict)
        assert "__bytes__" in result["data"]
        decoded = base64.b64decode(result["data"]["__bytes__"])
        assert decoded == binary_data
        assert result["media_type"] == "image/png"

    def test_plain_dataclass_still_produces_model_tag(self) -> None:
        """AC-2: Plain dataclass serialization still produces __model__ tag (regression guard)."""
        obj = PlainEvent(name="test", count=42)
        result = serialize(obj)

        assert isinstance(result, dict)
        # Plain dataclass MUST have __model__ tag
        assert "__model__" in result
        assert "PlainEvent" in result["__model__"]
        assert result["name"] == "test"
        assert result["count"] == 42

    def test_pydantic_dataclass_round_trip_preserves_binary(self) -> None:
        """AC-5: Round-trip serialize then deserialize preserves binary data."""
        binary_data = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
        original = FakeBinaryContent(data=binary_data, media_type="image/png")

        # Serialize (no __model__ tag, so wrap with __model__ for deserialization)
        serialized = serialize(original)
        assert isinstance(serialized, dict)

        # For round-trip, we need to add __model__ tag since pydantic dataclasses
        # are typically nested inside parent models that carry the tag
        serialized["__model__"] = serialize_type(original)
        reconstructed = deserialize_object(serialized)

        assert isinstance(reconstructed, FakeBinaryContent)
        assert reconstructed.data == binary_data
        assert reconstructed.media_type == "image/png"

    def test_plain_dataclass_round_trip_still_works(self) -> None:
        """AC-4: Plain dataclass round-trip still works (regression guard)."""
        original = PlainEvent(name="hello", count=99)
        serialized = serialize(original)
        assert isinstance(serialized, dict)
        assert "__model__" in serialized

        reconstructed = deserialize_object(serialized)
        assert isinstance(reconstructed, PlainEvent)
        assert reconstructed.name == "hello"
        assert reconstructed.count == 99

    def test_deserialize_pydantic_dataclass_with_bytes_tag(self) -> None:
        """AC-3: deserialize_object decodes __bytes__ tags and reconstructs pydantic dataclass."""
        binary_data = b"\xff\xd8\xff\xe0"  # JPEG header
        b64_data = base64.b64encode(binary_data).decode("ascii")

        serialized = {
            "__model__": serialize_type(FakeBinaryContent),
            "data": {"__bytes__": b64_data},
            "media_type": "image/jpeg",
        }

        result = deserialize_object(serialized)
        assert isinstance(result, FakeBinaryContent)
        assert result.data == binary_data
        assert result.media_type == "image/jpeg"

    def test_deserialize_basemodel_unchanged(self) -> None:
        """AC-4: BaseModel deserialization still uses model_class(**data)."""
        msg = Message()
        data = msg.model_dump()
        result = deserialize_object(data)
        assert isinstance(result, Message)
        assert result.display_type == msg.display_type

    def test_serialize_raw_bytes_produces_tagged_dict(self) -> None:
        """Raw bytes values serialize to {"__bytes__": "<base64>"}."""
        binary_data = b"\x89PNG\r\n"
        result = serialize(binary_data)
        assert isinstance(result, dict)
        assert "__bytes__" in result
        assert base64.b64decode(result["__bytes__"]) == binary_data

    def test_deserialize_bytes_tag_restores_bytes(self) -> None:
        """__bytes__ tagged dicts deserialize back to raw bytes."""
        binary_data = b"\xff\xd8\xff\xe0"
        tagged = {"__bytes__": base64.b64encode(binary_data).decode("ascii")}
        result = deserialize_object(tagged)
        assert isinstance(result, bytes)
        assert result == binary_data

    def test_bytes_round_trip_in_nested_dict(self) -> None:
        """Bytes inside a dict survive serialize/deserialize round-trip."""
        binary_data = b"\x89PNG\r\n\x1a\n"
        original = {"image": binary_data, "name": "test.png"}
        serialized = serialize(original)
        assert serialized["image"]["__bytes__"] is not None  # type: ignore[index]
        reconstructed = deserialize_object(serialized)
        assert reconstructed["image"] == binary_data
        assert reconstructed["name"] == "test.png"

    def test_malformed_bytes_tag_raises(self) -> None:
        """Malformed base64 in __bytes__ tag should raise binascii.Error."""
        import binascii

        tagged = {"__bytes__": "not-valid-base64!!!"}
        with pytest.raises(binascii.Error):
            deserialize_object(tagged)

    def test_plain_dataclass_containing_pydantic_dataclass_round_trip(self) -> None:
        """Realistic scenario: plain dataclass with nested pydantic dataclass containing bytes."""
        binary_data = b"\xff\xd8\xff\xe0\x00\x10JFIF"  # JPEG header
        original = PlainEventWithBinary(
            event_name="image_received",
            payload=FakeBinaryContent(data=binary_data, media_type="image/jpeg"),
        )

        serialized = serialize(original)
        assert isinstance(serialized, dict)
        assert "__model__" in serialized

        # Nested pydantic dataclass is properly reconstructed (not flattened to dict)
        reconstructed = deserialize_object(serialized)
        assert isinstance(reconstructed, PlainEventWithBinary)
        assert reconstructed.event_name == "image_received"
        assert isinstance(reconstructed.payload, FakeBinaryContent)
        assert reconstructed.payload.data == binary_data
        assert reconstructed.payload.media_type == "image/jpeg"

    def test_empty_bytes_round_trip(self) -> None:
        """Empty bytes should round-trip correctly."""
        result = serialize(b"")
        assert result == {"__bytes__": ""}
        assert deserialize_object(result) == b""


# ---------------------------------------------------------------------------
# snapshot_addresses tests
# ---------------------------------------------------------------------------


def _make_mock_impl(
    name: str = "agent", role: str = "Agent",
) -> ActorAddress:
    """Create a mock ActorAddressImpl without a real actor system."""
    from unittest.mock import MagicMock

    from akgentic.core.actor_address_impl import ActorAddressImpl

    config = MagicMock()
    config.name = name
    config.role = role
    config.squad_id = None

    actor = MagicMock()
    actor.agent_id = uuid.uuid4()
    actor.config = config
    actor.team_id = uuid.uuid4()
    actor.__class__ = type(
        "MockAgent", (), {"__module__": "test.agents", "__name__": "MockAgent"},
    )

    actor_ref = MagicMock()
    actor_ref._actor_weakref = lambda: actor
    actor_ref.is_alive.return_value = True
    actor_ref.actor_urn = f"urn:mock:{name}"

    return ActorAddressImpl(actor_ref)


class _ListModel(BaseModel):
    """Test model with a list of ActorAddress."""

    model_config = pydantic.ConfigDict(arbitrary_types_allowed=True)
    addresses: list[ActorAddress]


class _DictModel(BaseModel):
    """Test model with a dict containing ActorAddress values."""

    model_config = pydantic.ConfigDict(arbitrary_types_allowed=True)
    mapping: dict[str, ActorAddress]


class _NestedListModel(BaseModel):
    """Test model with a list of Messages."""

    model_config = pydantic.ConfigDict(arbitrary_types_allowed=True)
    messages: list[Message]


class TestSnapshotAddresses:
    """Tests for snapshot_addresses utility."""

    def test_list_of_addresses(self) -> None:
        """ActorAddressImpl inside a list field are replaced."""
        from akgentic.core.actor_address_impl import ActorAddressImpl, ActorAddressProxy

        addr1 = _make_mock_impl("a1", "Role1")
        addr2 = _make_mock_impl("a2", "Role2")
        model = _ListModel(addresses=[addr1, addr2])

        result = snapshot_addresses(model)

        assert result is not model
        assert len(result.addresses) == 2
        for addr in result.addresses:
            assert isinstance(addr, ActorAddressProxy)
            assert not isinstance(addr, ActorAddressImpl)
        assert result.addresses[0].name == "a1"
        assert result.addresses[1].name == "a2"

    def test_dict_of_addresses(self) -> None:
        """ActorAddressImpl inside a dict field are replaced."""
        from akgentic.core.actor_address_impl import ActorAddressImpl, ActorAddressProxy

        addr = _make_mock_impl("mapped", "Mapper")
        model = _DictModel(mapping={"key": addr})

        result = snapshot_addresses(model)

        assert result is not model
        assert isinstance(result.mapping["key"], ActorAddressProxy)
        assert not isinstance(result.mapping["key"], ActorAddressImpl)
        assert result.mapping["key"].name == "mapped"

    def test_list_of_messages(self) -> None:
        """Messages nested inside a list have their addresses replaced."""
        from akgentic.core.actor_address_impl import ActorAddressImpl, ActorAddressProxy

        addr = _make_mock_impl("inner", "Inner")
        inner_msg = UserMessage(content="hello")
        inner_msg.sender = addr

        model = _NestedListModel(messages=[inner_msg])

        result = snapshot_addresses(model)

        assert result is not model
        assert isinstance(result.messages[0].sender, ActorAddressProxy)
        assert not isinstance(result.messages[0].sender, ActorAddressImpl)
        assert result.messages[0].sender.name == "inner"

    def test_no_copy_when_no_impl(self) -> None:
        """Original model returned unchanged when no ActorAddressImpl present."""
        model = _ListModel(addresses=[])
        result = snapshot_addresses(model)
        assert result is model

    def test_mixed_list_only_impl_replaced(self) -> None:
        """In a mixed list, only ActorAddressImpl are replaced; Proxy kept as-is."""
        from akgentic.core.actor_address_impl import ActorAddressImpl, ActorAddressProxy

        impl = _make_mock_impl("live", "Live")
        proxy = ActorAddressProxy(impl.serialize())

        model = _ListModel(addresses=[impl, proxy])

        result = snapshot_addresses(model)

        assert result is not model
        assert isinstance(result.addresses[0], ActorAddressProxy)
        assert not isinstance(result.addresses[0], ActorAddressImpl)
        # The pre-existing proxy should be kept unchanged
        assert result.addresses[1] is proxy


# ---------------------------------------------------------------------------
# hydrate_addresses tests
# ---------------------------------------------------------------------------


class _TupleModel(BaseModel):
    """Test model with a tuple of ActorAddress (hydrate_addresses coverage)."""

    model_config = pydantic.ConfigDict(arbitrary_types_allowed=True)
    addresses: tuple[ActorAddress, ...]


class _SetModel(BaseModel):
    """Test model with a set of ActorAddress (hydrate_addresses coverage)."""

    model_config = pydantic.ConfigDict(arbitrary_types_allowed=True)
    addresses: set[ActorAddress]


def _make_proxy(name: str, role: str = "Role") -> "ActorAddress":
    """Create an ActorAddressProxy from a raw ActorAddressDict literal.

    Uses fresh UUIDs so each proxy is distinct by agent_id (required for set
    membership and identity assertions).
    """
    from akgentic.core.actor_address_impl import ActorAddressProxy

    return ActorAddressProxy(
        {
            "__actor_address__": True,
            "__actor_type__": "test.agents.MockAgent",
            "agent_id": str(uuid.uuid4()),
            "name": name,
            "role": role,
            "team_id": str(uuid.uuid4()),
            "squad_id": "",
            "is_user_proxy": False,
        }
    )


def _resolver(proxy: "ActorAddress") -> "ActorAddress":
    """Stub resolver returning a mock ActorAddressImpl distinguishable from the proxy."""
    return _make_mock_impl(proxy.name, proxy.role)


def _raising_resolver(proxy: "ActorAddress") -> "ActorAddress":
    """Stub resolver that always raises — used for exception-propagation tests."""
    raise ValueError("unknown proxy")


class TestHydrateAddresses:
    """Tests for hydrate_addresses utility."""

    # --- identity preservation & flat Message hydration ---------------------

    def test_flat_message_hydrated_via_model_copy(self) -> None:
        """A Message with proxy sender/recipient returns a new model_copy with live addresses."""
        from akgentic.core.actor_address_impl import ActorAddressImpl, ActorAddressProxy

        sender_proxy = _make_proxy("sender", "Sender")
        recipient_proxy = _make_proxy("recipient", "Recipient")
        msg = UserMessage(content="hello")
        msg.sender = sender_proxy
        msg.recipient = recipient_proxy

        result = hydrate_addresses(msg, _resolver)

        assert result is not msg
        assert isinstance(result, UserMessage)
        assert isinstance(result.sender, ActorAddressImpl)
        assert not isinstance(result.sender, ActorAddressProxy)
        assert isinstance(result.recipient, ActorAddressImpl)
        assert not isinstance(result.recipient, ActorAddressProxy)
        assert result.sender.name == "sender"
        assert result.recipient.name == "recipient"
        # Non-address fields preserved unchanged
        assert result.id == msg.id
        assert result.parent_id == msg.parent_id
        assert result.team_id == msg.team_id
        assert result.timestamp == msg.timestamp
        assert result.display_type == msg.display_type
        assert result.content == msg.content

    def test_identity_preserved_when_no_proxies(self) -> None:
        """Message with only live impl addresses returns the same instance; resolver untouched."""
        from unittest.mock import MagicMock

        sender_impl = _make_mock_impl("s", "S")
        recipient_impl = _make_mock_impl("r", "R")
        msg = UserMessage(content="hello")
        msg.sender = sender_impl
        msg.recipient = recipient_impl

        resolver_mock = MagicMock(side_effect=lambda _p: _make_mock_impl("x", "X"))
        result = hydrate_addresses(msg, resolver_mock)

        assert result is msg
        assert resolver_mock.call_count == 0

    def test_identity_preserved_when_model_has_no_address_fields(self) -> None:
        """Empty model (no proxies anywhere in the walk) is returned as-is."""
        model = _ListModel(addresses=[])
        result = hydrate_addresses(model, _resolver)
        assert result is model

    # --- nested BaseModel recursion -----------------------------------------

    def test_nested_basemodel_walked_recursively(self) -> None:
        """hydrate_addresses recurses into nested BaseModel fields."""
        from akgentic.core.actor_address_impl import ActorAddressImpl, ActorAddressProxy

        inner_proxy = _make_proxy("inner", "Inner")
        inner_msg = UserMessage(content="nested")
        inner_msg.sender = inner_proxy

        outer = _NestedListModel(messages=[inner_msg])

        result = hydrate_addresses(outer, _resolver)

        assert result is not outer
        assert result.messages[0] is not outer.messages[0]
        assert isinstance(result.messages[0].sender, ActorAddressImpl)
        assert not isinstance(result.messages[0].sender, ActorAddressProxy)
        assert result.messages[0].sender.name == "inner"

    # --- container types -----------------------------------------------------

    def test_list_of_proxies_replaced(self) -> None:
        """Proxies inside a list field are replaced, container stays a list."""
        from akgentic.core.actor_address_impl import ActorAddressImpl, ActorAddressProxy

        proxy_a = _make_proxy("a", "RoleA")
        proxy_b = _make_proxy("b", "RoleB")
        model = _ListModel(addresses=[proxy_a, proxy_b])

        result = hydrate_addresses(model, _resolver)

        assert result is not model
        assert type(result.addresses) is list
        assert len(result.addresses) == 2
        for addr in result.addresses:
            assert isinstance(addr, ActorAddressImpl)
            assert not isinstance(addr, ActorAddressProxy)
        assert result.addresses[0].name == "a"
        assert result.addresses[1].name == "b"

    def test_dict_of_proxies_replaced(self) -> None:
        """Proxies inside a dict field are replaced, container stays a dict."""
        from akgentic.core.actor_address_impl import ActorAddressImpl, ActorAddressProxy

        proxy = _make_proxy("mapped", "Mapper")
        model = _DictModel(mapping={"key": proxy})

        result = hydrate_addresses(model, _resolver)

        assert result is not model
        assert type(result.mapping) is dict
        assert isinstance(result.mapping["key"], ActorAddressImpl)
        assert not isinstance(result.mapping["key"], ActorAddressProxy)
        assert result.mapping["key"].name == "mapped"

    def test_tuple_of_proxies_replaced(self) -> None:
        """Proxies inside a tuple field are replaced, container stays a tuple."""
        from akgentic.core.actor_address_impl import ActorAddressImpl, ActorAddressProxy

        proxy_a = _make_proxy("ta", "RoleA")
        proxy_b = _make_proxy("tb", "RoleB")
        model = _TupleModel(addresses=(proxy_a, proxy_b))

        result = hydrate_addresses(model, _resolver)

        assert result is not model
        assert type(result.addresses) is tuple
        assert len(result.addresses) == 2
        for addr in result.addresses:
            assert isinstance(addr, ActorAddressImpl)
            assert not isinstance(addr, ActorAddressProxy)

    def test_set_of_proxies_replaced(self) -> None:
        """Proxies inside a set field are replaced, container stays a set."""
        from akgentic.core.actor_address_impl import ActorAddressImpl, ActorAddressProxy

        proxy_a = _make_proxy("sa", "RoleA")
        proxy_b = _make_proxy("sb", "RoleB")
        model = _SetModel(addresses={proxy_a, proxy_b})

        result = hydrate_addresses(model, _resolver)

        assert result is not model
        assert type(result.addresses) is set
        assert len(result.addresses) == 2
        for addr in result.addresses:
            assert isinstance(addr, ActorAddressImpl)
            assert not isinstance(addr, ActorAddressProxy)

    # --- mixed impl+proxy containers ----------------------------------------

    def test_mixed_impl_and_proxy_in_list_only_proxy_replaced(self) -> None:
        """In a list containing both an impl and a proxy, only the proxy is replaced."""
        from akgentic.core.actor_address_impl import ActorAddressImpl, ActorAddressProxy

        impl = _make_mock_impl("live", "Live")
        proxy = _make_proxy("ghost", "Ghost")

        model = _ListModel(addresses=[impl, proxy])

        result = hydrate_addresses(model, _resolver)

        assert result is not model
        # Live impl passes through unchanged by identity.
        assert result.addresses[0] is impl
        # Proxy is replaced with the resolver's return value (a new impl).
        assert isinstance(result.addresses[1], ActorAddressImpl)
        assert not isinstance(result.addresses[1], ActorAddressProxy)
        assert result.addresses[1] is not proxy
        assert result.addresses[1].name == "ghost"

    def test_pure_impl_list_identity_preserved(self) -> None:
        """A list containing only live impls is returned unchanged; resolver never called."""
        from unittest.mock import MagicMock

        impl_a = _make_mock_impl("a", "RoleA")
        impl_b = _make_mock_impl("b", "RoleB")
        model = _ListModel(addresses=[impl_a, impl_b])

        resolver_mock = MagicMock(side_effect=lambda _p: _make_mock_impl("x", "X"))
        result = hydrate_addresses(model, resolver_mock)

        assert result is model
        assert resolver_mock.call_count == 0

    def test_pure_impl_dict_identity_preserved(self) -> None:
        """A dict containing only live impls is returned unchanged; resolver never called."""
        from unittest.mock import MagicMock

        impl = _make_mock_impl("a", "RoleA")
        model = _DictModel(mapping={"k": impl})

        resolver_mock = MagicMock(side_effect=lambda _p: _make_mock_impl("x", "X"))
        result = hydrate_addresses(model, resolver_mock)

        assert result is model
        assert resolver_mock.call_count == 0

    # --- resolver exception propagation -------------------------------------

    def test_resolver_exception_propagates_unchanged(self) -> None:
        """Resolver exceptions propagate as-is — hydrate_addresses does not wrap."""
        proxy = _make_proxy("unknown", "Unknown")
        msg = UserMessage(content="boom")
        msg.sender = proxy

        with pytest.raises(ValueError, match="unknown proxy"):
            hydrate_addresses(msg, _raising_resolver)

    def test_original_model_not_mutated_on_resolver_failure(self) -> None:
        """A failing resolver must leave the original model object untouched."""
        proxy = _make_proxy("unknown", "Unknown")
        msg = UserMessage(content="boom")
        msg.sender = proxy
        original_sender = msg.sender
        original_id = msg.id

        with pytest.raises(ValueError, match="unknown proxy"):
            hydrate_addresses(msg, _raising_resolver)

        assert msg.sender is original_sender
        assert msg.id == original_id

    # --- public export -------------------------------------------------------

    def test_hydrate_addresses_exported_from_core_utils(self) -> None:
        """`from akgentic.core.utils import hydrate_addresses` works."""
        from akgentic.core.utils import hydrate_addresses as exported

        assert callable(exported)
        assert exported is hydrate_addresses

    def test_hydrate_addresses_in_all_list(self) -> None:
        """`hydrate_addresses` appears in `akgentic.core.utils.__all__`."""
        import akgentic.core.utils as utils_module

        assert "hydrate_addresses" in utils_module.__all__
