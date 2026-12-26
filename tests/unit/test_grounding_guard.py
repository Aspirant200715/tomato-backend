from types import SimpleNamespace

import pytest

from app.modules.support.agent import contradiction


def facts(status="READY", rider=None, eta=None):
    return SimpleNamespace(
        order=SimpleNamespace(status=status),
        snapshot={"rider": rider, "eta": {"eta_minutes": eta}},
    )


RIDER = {"id": "r", "name": "Asha", "location": None}


@pytest.mark.parametrize(
    ("answer", "f"),
    [
        ("Good news, your order has been delivered!", facts("READY")),
        ("It was delivered a minute ago.", facts("PICKED_UP", RIDER, 5)),
        ("Your order was cancelled.", facts("READY")),
        ("Your rider is on the way.", facts("READY")),  # no rider at all
        ("It has been picked up.", facts("READY", RIDER, 9)),
        ("It will arrive in 30 minutes.", facts("PICKED_UP", RIDER, 8)),
        ("It will arrive in 10 minutes.", facts("READY")),  # no ETA exists
    ],
)
def test_contradictions_are_caught(answer, f):
    assert contradiction(answer, f) is not None


@pytest.mark.parametrize(
    ("answer", "f"),
    [
        ("Your order is ready. No rider has been assigned yet.", facts("READY")),
        ("It has not been delivered yet; it is ready at the restaurant.", facts("READY")),
        ("Your order isn't on its way yet because no rider is assigned.", facts("READY")),
        ("It hasn't been picked up yet.", facts("READY")),
        ("It isn\u2019t on its way yet.", facts("READY")),
        ("It's not cancelled, it is being prepared.", facts("ACCEPTED")),
        ("Asha has picked up your order and it is on its way.", facts("PICKED_UP", RIDER, 8)),
        ("It should arrive in about 8 minutes.", facts("PICKED_UP", RIDER, 8)),
        ("About 9 minutes away.", facts("PICKED_UP", RIDER, 8)),
        ("Your order has been delivered. Enjoy!", facts("DELIVERED", RIDER, 0)),
    ],
)
def test_consistent_answers_pass(answer, f):
    assert contradiction(answer, f) is None
