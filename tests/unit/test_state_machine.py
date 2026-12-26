import itertools

import pytest

from app.core.exceptions import Conflict, Forbidden
from app.core.security import Role
from app.modules.orders.state_machine import TRANSITIONS, OrderStatus, check_transition

ALL_PAIRS = list(itertools.product(OrderStatus, OrderStatus))
LEGAL = [(f, t, r) for (f, t), roles in TRANSITIONS.items() for r in roles]
WRONG_ACTOR = [(f, t, r) for (f, t), roles in TRANSITIONS.items() for r in Role if r not in roles]
ILLEGAL = [(f, t) for f, t in ALL_PAIRS if (f, t) not in TRANSITIONS and f != t]


def test_happy_path_is_legal():
    path = ["PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED"]
    for a, b in itertools.pairwise(path):
        assert (OrderStatus(a), OrderStatus(b)) in TRANSITIONS


@pytest.mark.parametrize(("current", "target", "role"), LEGAL)
def test_every_legal_transition_passes(current, target, role):
    check_transition(current, target, role)


@pytest.mark.parametrize(("current", "target", "role"), WRONG_ACTOR)
def test_wrong_actor_is_forbidden(current, target, role):
    with pytest.raises(Forbidden) as exc:
        check_transition(current, target, role)
    assert exc.value.code == "TRANSITION_FORBIDDEN"


@pytest.mark.parametrize(("current", "target"), ILLEGAL)
def test_every_illegal_transition_conflicts(current, target):
    with pytest.raises(Conflict) as exc:
        check_transition(current, target, Role.ADMIN)
    assert exc.value.code == "INVALID_TRANSITION"


@pytest.mark.parametrize("terminal", [OrderStatus.DELIVERED, OrderStatus.CANCELLED])
def test_terminal_states_have_no_exits(terminal):
    assert not [t for (f, t) in TRANSITIONS if f == terminal]


def test_customer_can_only_cancel_before_acceptance():
    customer_moves = [(f, t) for (f, t), roles in TRANSITIONS.items() if Role.CUSTOMER in roles]
    assert customer_moves == [(OrderStatus.PLACED, OrderStatus.CANCELLED)]
