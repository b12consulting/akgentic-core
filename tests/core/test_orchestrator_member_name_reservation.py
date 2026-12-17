"""Behaviour tests for the orchestrator's member-name reservation.

``Orchestrator.reserve_member_name`` / ``release_member_name`` let a hire check
a name and claim it in one orchestrator interaction, so two concurrent hires of
one name can never both create a member with it, and a hire can never take the
orchestrator's own name. The hire brackets ``createActor`` with them: reserve,
create, release in ``finally``.

Everything is driven through the public proxy API (``ActorSystem.proxy_ask``)
against real actors — no mocks, no sleeps, no polling loops, and no test
reaches through actor internals. Assertions are behavioural only.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Generator

import pykka
import pytest

from akgentic.core.actor_address import ActorAddress
from akgentic.core.actor_system_impl import ActorSystem
from akgentic.core.agent import Akgent
from akgentic.core.agent_config import BaseConfig
from akgentic.core.agent_state import BaseState
from akgentic.core.messages.message import Message
from akgentic.core.messages.orchestrator import StopMessage
from akgentic.core.orchestrator import Orchestrator

_ORCHESTRATOR_NAME = "@Orchestrator"


@pytest.fixture(autouse=True)
def cleanup_actors() -> Generator[None, None, None]:
    """Stop any leaked actors after each test so failures don't cascade."""
    yield
    pykka.ActorRegistry.stop_all()


class _Worker(Akgent[BaseConfig, BaseState]):
    """Ordinary team member, created under a reserved name."""


class _Hirer(Akgent[BaseConfig, BaseState]):
    """Hires the way akgentic-tool's team hire does: from its own thread."""

    def hire(self, name: str) -> bool:
        """Reserve ``name``, create a member with it, release the reservation."""
        if not self.orchestrator_proxy_ask.reserve_member_name(name):
            return False
        try:
            self.createActor(_Worker, config=BaseConfig(name=name, role="Worker"))
        finally:
            self.orchestrator_proxy_ask.release_member_name(name)
        return True


class RecordingSubscriber:
    """Captures the orchestrator's subscriber fan-out."""

    def __init__(self) -> None:
        self.messages: list[Message] = []

    def on_message(self, msg: Message) -> None:
        self.messages.append(msg)

    # Lifecycle hooks — no-ops, present to satisfy the EventSubscriber protocol.
    def set_restoring(self, team_id: uuid.UUID, restoring: bool) -> None:  # noqa: FBT001
        ...

    def on_stop_request(self, team_id: uuid.UUID) -> None: ...

    def on_stop(self, team_id: uuid.UUID) -> None: ...


class _StopWatcher(RecordingSubscriber):
    """Sets an event once the orchestrator has processed one agent's StopMessage."""

    def __init__(self, agent_id: uuid.UUID) -> None:
        super().__init__()
        self._agent_id = agent_id
        self.stopped = threading.Event()

    def on_message(self, msg: Message) -> None:
        if (
            isinstance(msg, StopMessage)
            and msg.sender is not None
            and msg.sender.agent_id == self._agent_id
        ):
            self.stopped.set()


def _start_orchestrator(system: ActorSystem) -> ActorAddress:
    """Start a bare orchestrator and return its address."""
    return system.createActor(
        Orchestrator,
        config=BaseConfig(name=_ORCHESTRATOR_NAME, role="Orchestrator"),
    )


def _create_member(system: ActorSystem, orch: ActorAddress, name: str) -> ActorAddress:
    """Create a member through the orchestrator.

    The orchestrator builds the member in its own thread, and the member's
    ``StartMessage`` is queued in the orchestrator's inbox before this ask
    returns — so any later ask sees the member as current.
    """
    return system.proxy_ask(orch, Orchestrator).createActor(
        _Worker, config=BaseConfig(name=name, role="Worker")
    )


def test_concurrent_reservations_of_one_name_get_exactly_one_true() -> None:
    """AC4: of several threads reserving one name at once, exactly one wins."""
    system = ActorSystem()
    orch = _start_orchestrator(system)
    thread_count = 8
    barrier = threading.Barrier(thread_count, timeout=5)
    results: list[bool] = []
    results_lock = threading.Lock()

    def reserve() -> None:
        proxy = system.proxy_ask(orch, Orchestrator)
        barrier.wait()
        result = proxy.reserve_member_name("@Dev")
        with results_lock:
            results.append(result)

    threads = [threading.Thread(target=reserve) for _ in range(thread_count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert len(results) == thread_count
    assert results.count(True) == 1

    system.shutdown()


def test_released_name_can_be_reserved_again() -> None:
    """AC5: reserve, refuse the second reserve, release, reserve again."""
    system = ActorSystem()
    orch = _start_orchestrator(system)
    proxy = system.proxy_ask(orch, Orchestrator)

    assert proxy.reserve_member_name("@Dev") is True
    assert proxy.reserve_member_name("@Dev") is False
    proxy.release_member_name("@Dev")
    assert proxy.reserve_member_name("@Dev") is True

    system.shutdown()


def test_member_holds_its_name_after_the_reservation_is_released() -> None:
    """AC6: once a hire has released its reservation, the member holds the name.

    This is the ordering guarantee the whole reservation rests on, exercised
    the way the team hire uses it — from the hiring agent's thread, not the
    orchestrator's. It relies on two Pykka facts (verified on 4.4.2, see
    akgentic-tool ADR-061 Decision 7): ``start()`` runs ``Akgent.__init__`` in
    the caller's thread, and that ``__init__`` tells the orchestrator the new
    member's ``StartMessage``; and a ``tell`` and a proxy call share one actor
    inbox. So the ``StartMessage`` is queued ahead of the release. If a Pykka
    upgrade builds actors elsewhere or splits tells and asks across queues,
    this test goes red.
    """
    system = ActorSystem()
    orch = _start_orchestrator(system)
    orch_proxy = system.proxy_ask(orch, Orchestrator)
    hirer = orch_proxy.createActor(_Hirer, config=BaseConfig(name="@Hirer", role="Hirer"))

    assert system.proxy_ask(hirer, _Hirer).hire("@Dev") is True

    # Immediately — no sleep, no poll.
    assert orch_proxy.reserve_member_name("@Dev") is False
    member = orch_proxy.get_team_member("@Dev")
    assert member is not None
    assert member.name == "@Dev"

    system.shutdown()


def test_orchestrator_own_name_is_refused() -> None:
    """AC7: the orchestrator's own name is taken, though get_team() omits it."""
    system = ActorSystem()
    orch = _start_orchestrator(system)
    proxy = system.proxy_ask(orch, Orchestrator)

    # get_team() excludes the orchestrator, so the current-member rule alone
    # would let a hire take its name — hence the separate rule.
    assert _ORCHESTRATOR_NAME not in {member.name for member in proxy.get_team()}
    assert proxy.reserve_member_name(_ORCHESTRATOR_NAME) is False

    system.shutdown()


def test_stopped_member_frees_its_name() -> None:
    """AC8: a member's name is taken while it is current and free once it stopped."""
    system = ActorSystem()
    orch = _start_orchestrator(system)
    proxy = system.proxy_ask(orch, Orchestrator)
    member = _create_member(system, orch, "@Dev")

    assert proxy.reserve_member_name("@Dev") is False

    watcher = _StopWatcher(member.agent_id)
    proxy.subscribe(watcher)
    system.proxy_ask(member, Akgent).stop()
    # The member's on_stop tells the StopMessage after stop() returns; wait
    # until the orchestrator has processed it, so the next ask runs after it.
    assert watcher.stopped.wait(timeout=5) is True

    assert proxy.reserve_member_name("@Dev") is True

    system.shutdown()


def test_name_differing_only_in_case_is_a_different_name() -> None:
    """AC9: matching is exact and case-sensitive, for members and reservations."""
    system = ActorSystem()
    orch = _start_orchestrator(system)
    proxy = system.proxy_ask(orch, Orchestrator)
    _create_member(system, orch, "@Dev")
    assert proxy.reserve_member_name("@Writer") is True
    # Control: the exact-case names are taken, so only the case differs below.
    assert proxy.reserve_member_name("@Dev") is False
    assert proxy.reserve_member_name("@Writer") is False

    assert proxy.reserve_member_name("@dev") is True
    assert proxy.reserve_member_name("@writer") is True

    system.shutdown()


def test_release_of_unreserved_name_is_a_no_op() -> None:
    """AC3: releasing a name that is not reserved does nothing and raises nothing."""
    system = ActorSystem()
    orch = _start_orchestrator(system)
    proxy = system.proxy_ask(orch, Orchestrator)

    assert proxy.release_member_name("@Nobody") is None
    assert proxy.reserve_member_name("@Nobody") is True

    system.shutdown()


def test_reservation_emits_no_telemetry() -> None:
    """AC11: reserving and releasing record nothing and reach no subscriber."""
    system = ActorSystem()
    orch = _start_orchestrator(system)
    proxy = system.proxy_ask(orch, Orchestrator)
    subscriber = RecordingSubscriber()
    proxy.subscribe(subscriber)
    message_count = len(proxy.get_messages())
    states: dict[str, BaseState] = proxy.get_states()

    assert proxy.reserve_member_name("@Dev") is True
    proxy.release_member_name("@Dev")

    assert len(proxy.get_messages()) == message_count
    assert proxy.get_states() == states
    assert subscriber.messages == []

    system.shutdown()
