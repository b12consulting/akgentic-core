"""Behaviour tests for a member's own description.

``BaseConfig.description`` is what one member is for, set when it is hired. It
rides on the member's ``StartMessage.config``, so the event log, a resume and the
client all carry it once per member — never on ``ActorAddress``, which is
serialized into every event. ``Orchestrator.get_member_descriptions()`` exposes
the current members' descriptions keyed by ``agent_id``, under exactly the
current-member rule of ``get_team()``.

Everything actor-side is driven through the public proxy API
(``ActorSystem.proxy_ask``) against real actors — no mocks, no sleeps, no polling
loops, and no test reaches through actor internals. Assertions are behavioural.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Generator

import pykka
import pytest

from akgentic.core.actor_address import ActorAddress
from akgentic.core.actor_address_impl import ActorAddressProxy
from akgentic.core.actor_system_impl import ActorSystem
from akgentic.core.agent import Akgent
from akgentic.core.agent_card import AgentCard
from akgentic.core.agent_config import BaseConfig
from akgentic.core.agent_state import BaseState
from akgentic.core.messages.message import Message
from akgentic.core.messages.orchestrator import StartMessage, StopMessage
from akgentic.core.orchestrator import Orchestrator
from akgentic.core.utils.deserializer import ActorAddressDict, deserialize_object
from akgentic.core.utils.serializer import serialize

_ORCHESTRATOR_NAME = "@Orchestrator"


@pytest.fixture(autouse=True)
def cleanup_actors() -> Generator[None, None, None]:
    """Stop any leaked actors after each test so failures don't cascade."""
    yield
    pykka.ActorRegistry.stop_all()


class _ConfigWithExtraField(BaseConfig):
    """A config subclass carrying a field core does not know about.

    Module scope on purpose: ``serialize()`` records the import path under
    ``__model__`` and ``deserialize_object`` imports it back.
    """

    extra_field: str = "sentinel"


class _Worker(Akgent[BaseConfig, BaseState]):
    """Ordinary team member."""


class _StopWatcher:
    """Sets an event once the orchestrator has processed one agent's StopMessage."""

    def __init__(self, agent_id: uuid.UUID) -> None:
        self._agent_id = agent_id
        self.stopped = threading.Event()

    def on_message(self, msg: Message) -> None:
        if (
            isinstance(msg, StopMessage)
            and msg.sender is not None
            and msg.sender.agent_id == self._agent_id
        ):
            self.stopped.set()

    # Lifecycle hooks — no-ops, present to satisfy the EventSubscriber protocol.
    def set_restoring(self, team_id: uuid.UUID, restoring: bool) -> None:  # noqa: FBT001
        ...

    def on_stop_request(self, team_id: uuid.UUID) -> None: ...

    def on_stop(self, team_id: uuid.UUID) -> None: ...


def _start_orchestrator(system: ActorSystem, description: str = "") -> ActorAddress:
    """Start a bare orchestrator and return its address."""
    return system.createActor(
        Orchestrator,
        config=BaseConfig(name=_ORCHESTRATOR_NAME, role="Orchestrator", description=description),
    )


def _create_member(
    system: ActorSystem, orch: ActorAddress, name: str, description: str = ""
) -> ActorAddress:
    """Create a member through the orchestrator.

    The member's ``StartMessage`` is queued in the orchestrator's inbox before
    this ask returns — so any later ask sees the member as current.
    """
    return system.proxy_ask(orch, Orchestrator).createActor(
        _Worker, config=BaseConfig(name=name, role="Worker", description=description)
    )


def _stop_member(system: ActorSystem, orch_proxy: Orchestrator, member: ActorAddress) -> None:
    """Stop ``member`` and wait until the orchestrator has processed its StopMessage."""
    watcher = _StopWatcher(member.agent_id)
    orch_proxy.subscribe(watcher)
    system.proxy_ask(member, Akgent).stop()
    assert watcher.stopped.wait(timeout=5) is True


def _proxy_address(name: str, team_id: uuid.UUID) -> ActorAddress:
    """A snapshot address, the only kind a replayed log ever carries."""
    address: ActorAddressDict = {
        "__actor_address__": True,
        "__actor_type__": "akgentic.core.actor_address_impl.ActorAddressProxy",
        "agent_id": str(uuid.uuid4()),
        "name": name,
        "role": "Worker",
        "team_id": str(team_id),
        "squad_id": "",
        "is_user_proxy": False,
    }
    return ActorAddressProxy(address)


def _replayed_start(sender: ActorAddress, team_id: uuid.UUID, description: str) -> StartMessage:
    """A persisted StartMessage as a resume hands it back to ``restore_message``."""
    start = StartMessage(
        config=BaseConfig(name=sender.name, role="Worker", description=description)
    )
    start.init(sender, team_id)
    return start


def _replayed_stop(sender: ActorAddress, team_id: uuid.UUID) -> StopMessage:
    """A persisted StopMessage as a resume hands it back to ``restore_message``."""
    stop = StopMessage()
    stop.init(sender, team_id)
    return stop


class TestBaseConfigDescription:
    """The field itself, its persistence and its copies."""

    def test_described_config_survives_start_message_round_trip(self) -> None:
        """AC2: a described config comes back from a StartMessage round-trip."""
        start = StartMessage(config=BaseConfig(name="@A", role="Worker", description="X"))

        restored = deserialize_object(serialize(start))

        assert isinstance(restored, StartMessage)
        assert restored.config.description == "X"

    def test_subclass_config_keeps_extra_field_and_description_through_round_trip(
        self,
    ) -> None:
        """AC2, Rule 12: a subclass config keeps its class, extra field and description."""
        start = StartMessage(config=_ConfigWithExtraField(name="@A", role="W", description="X"))

        restored = deserialize_object(serialize(start))

        assert isinstance(restored, StartMessage)
        assert isinstance(restored.config, _ConfigWithExtraField)
        assert restored.config.extra_field == "sentinel"
        assert restored.config.description == "X"

    def test_config_without_description_key_loads_empty(self) -> None:
        """AC3: a config persisted before the field existed loads with ``""``."""
        payload = serialize(StartMessage(config=BaseConfig(name="@A", role="Worker")))
        assert isinstance(payload, dict)
        del payload["config"]["description"]

        restored = deserialize_object(payload)

        assert isinstance(restored, StartMessage)
        assert restored.config.description == ""

    def test_get_config_copy_keeps_subclass_extra_field_and_description(self) -> None:
        """AC13: copying a card's config keeps the subclass, its field and the description."""
        card = AgentCard(
            agent_class=_Worker,
            description="the role",
            config=_ConfigWithExtraField(name="@A", role="Worker", description="X"),
        )

        copied = card.get_config_copy()

        assert isinstance(copied, _ConfigWithExtraField)
        assert copied.extra_field == "sentinel"
        assert copied.description == "X"


class TestGetMemberDescriptions:
    """``Orchestrator.get_member_descriptions()`` through the proxy API."""

    def test_returns_only_described_current_members(self) -> None:
        """AC4, AC7: a described member is mapped; an undescribed one is absent."""
        system = ActorSystem()
        orch = _start_orchestrator(system)
        a = _create_member(system, orch, "@A", "alpha")
        _create_member(system, orch, "@B")

        result = system.proxy_ask(orch, Orchestrator).get_member_descriptions()

        assert result == {a.agent_id: "alpha"}

        system.shutdown()

    def test_fired_member_leaves_both_answers_in_the_same_state(self) -> None:
        """AC5, AC6: after a stop, the member is gone from both answers alike."""
        system = ActorSystem()
        orch = _start_orchestrator(system)
        proxy = system.proxy_ask(orch, Orchestrator)
        fired = _create_member(system, orch, "@Fired", "fired one")
        kept = _create_member(system, orch, "@Kept", "kept one")

        _stop_member(system, proxy, fired)

        team_ids = {member.agent_id for member in proxy.get_team()}
        descriptions = proxy.get_member_descriptions()
        assert fired.agent_id not in team_ids
        assert fired.agent_id not in descriptions
        assert kept.agent_id in team_ids
        assert descriptions == {kept.agent_id: "kept one"}
        assert set(descriptions) <= team_ids

        system.shutdown()

    def test_orchestrator_description_is_never_returned(self) -> None:
        """AC8: the orchestrator's own description is never in the result."""
        system = ActorSystem()
        orch = _start_orchestrator(system, description="the boss")

        assert system.proxy_ask(orch, Orchestrator).get_member_descriptions() == {}

        system.shutdown()

    def test_team_without_descriptions_gets_empty_dict(self) -> None:
        """AC9: a team not using the feature gets ``{}``."""
        system = ActorSystem()
        orch = _start_orchestrator(system)
        _create_member(system, orch, "@A")
        _create_member(system, orch, "@B")

        assert system.proxy_ask(orch, Orchestrator).get_member_descriptions() == {}

        system.shutdown()

    def test_replayed_starts_are_described_and_replayed_stop_removes(self) -> None:
        """AC10: replayed starts count, and a replayed stop removes the member."""
        system = ActorSystem()
        orch = _start_orchestrator(system)
        proxy = system.proxy_ask(orch, Orchestrator)
        team_id: uuid.UUID = proxy.team_id
        first = _proxy_address("@First", team_id)
        second = _proxy_address("@Second", team_id)

        proxy.restore_message(_replayed_start(first, team_id, "first one"))
        proxy.restore_message(_replayed_start(second, team_id, "second one"))

        assert proxy.get_member_descriptions() == {
            first.agent_id: "first one",
            second.agent_id: "second one",
        }

        proxy.restore_message(_replayed_stop(first, team_id))

        assert proxy.get_member_descriptions() == {second.agent_id: "second one"}

        # A replayed member has no live actor to stop; replay its stop so the
        # roster empties and shutdown need not wait for the backstop.
        proxy.restore_message(_replayed_stop(second, team_id))
        system.shutdown()

    def test_last_start_of_a_member_gives_its_description(self) -> None:
        """An agent with two StartMessages is one member, described by the last.

        A resume yields two per member: the re-created actor's own and the
        replayed one, under the same ``agent_id``. ``get_team()`` keeps the last.
        """
        system = ActorSystem()
        orch = _start_orchestrator(system)
        proxy = system.proxy_ask(orch, Orchestrator)
        team_id: uuid.UUID = proxy.team_id
        member = _proxy_address("@Member", team_id)

        proxy.restore_message(_replayed_start(member, team_id, "old job"))
        proxy.restore_message(_replayed_start(member, team_id, "new job"))

        assert [m.agent_id for m in proxy.get_team()] == [member.agent_id]
        assert proxy.get_member_descriptions() == {member.agent_id: "new job"}

        # A replayed member has no live actor to stop; see the test above.
        proxy.restore_message(_replayed_stop(member, team_id))
        system.shutdown()

    def test_hire_after_first_call_is_seen(self) -> None:
        """AC11: a hire, a fire and a replayed start after a cached answer are seen."""
        system = ActorSystem()
        orch = _start_orchestrator(system)
        proxy = system.proxy_ask(orch, Orchestrator)
        kept = _create_member(system, orch, "@Kept", "kept one")
        # Warm the roster cache.
        assert proxy.get_member_descriptions() == {kept.agent_id: "kept one"}
        assert [member.agent_id for member in proxy.get_team()] == [kept.agent_id]

        hired = _create_member(system, orch, "@Hired", "hired one")

        assert proxy.get_member_descriptions() == {
            kept.agent_id: "kept one",
            hired.agent_id: "hired one",
        }

        _stop_member(system, proxy, hired)

        assert proxy.get_member_descriptions() == {kept.agent_id: "kept one"}

        team_id: uuid.UUID = proxy.team_id
        replayed = _proxy_address("@Replayed", team_id)
        proxy.restore_message(_replayed_start(replayed, team_id, "replayed one"))

        assert proxy.get_member_descriptions() == {
            kept.agent_id: "kept one",
            replayed.agent_id: "replayed one",
        }

        # A replayed member has no live actor to stop; see the test above.
        proxy.restore_message(_replayed_stop(replayed, team_id))
        system.shutdown()
