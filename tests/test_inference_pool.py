from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.skills.inference_pool import InferenceCancelled, ModelPool, close_model_pools, get_model_pool


class Model:
    def __init__(self, serial: int):
        self.serial = serial
        self.closed = False

    def close(self):
        self.closed = True


def test_pool_creates_distinct_exclusive_instances_up_to_capacity():
    barrier = threading.Barrier(8)
    lock = threading.Lock()
    active_ids: set[int] = set()
    peak = 0
    serial = 0

    def factory():
        nonlocal serial
        with lock:
            serial += 1
            return Model(serial)

    pool = ModelPool(factory, capacity=8)

    def infer(_):
        nonlocal peak
        with pool.lease() as model:
            with lock:
                assert id(model) not in active_ids
                active_ids.add(id(model))
                peak = max(peak, len(active_ids))
            barrier.wait(timeout=3)
            time.sleep(.015)
            with lock:
                active_ids.remove(id(model))
            return model.serial

    with ThreadPoolExecutor(max_workers=8) as executor:
        values = list(executor.map(infer, range(8)))
    assert peak == 8
    assert len(set(values)) == 8
    assert pool.snapshot() == {"capacity": 8, "created": 8, "active": 0, "idle": 8, "creating": 0, "peak_active": 8, "closed": False}


def test_instance_is_reused_only_after_lease_is_released():
    count = 0
    def factory():
        nonlocal count
        count += 1
        return Model(count)
    pool = ModelPool(factory, capacity=1)
    with pool.lease() as first:
        first_id = id(first)
        assert pool.snapshot()["active"] == 1
    with pool.lease() as second:
        assert id(second) == first_id
    assert count == 1
    assert pool.snapshot()["peak_active"] == 1


def test_creation_failure_releases_reserved_capacity_and_retries():
    calls = 0
    def factory():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise LookupError("model initialization failed")
        return Model(calls)
    pool = ModelPool(factory, capacity=1)
    with pytest.raises(LookupError, match="initialization"):
        with pool.lease():
            pass
    assert pool.snapshot()["creating"] == 0
    with pool.lease() as model:
        assert model.serial == 2
    assert pool.snapshot()["created"] == 1


def test_inference_exception_discards_poisoned_instance():
    count = 0
    def factory():
        nonlocal count
        count += 1
        return Model(count)
    pool = ModelPool(factory, capacity=1)
    with pytest.raises(ValueError, match="inference"):
        with pool.lease():
            raise ValueError("inference failed")
    assert pool.snapshot()["created"] == 0
    with pool.lease() as model:
        assert model.serial == 2
    assert count == 2


def test_waiter_observes_cancellation_within_poll_interval():
    pool = ModelPool(lambda: Model(1), capacity=1)
    entered = threading.Event()
    release = threading.Event()
    acquired = []
    def owner():
        with pool.lease():
            entered.set()
            release.wait(timeout=3)
    thread = threading.Thread(target=owner)
    thread.start()
    assert entered.wait(timeout=2)
    with pytest.raises(InferenceCancelled):
        with pool.lease(cancel=lambda: True):
            pytest.fail("cancelled waiter must not acquire")
    release.set()
    thread.join(timeout=2)
    assert not thread.is_alive()
    assert pool.snapshot()["active"] == 0


def test_close_disposes_idle_and_active_instances_after_release():
    pool = ModelPool(lambda: Model(1), capacity=2)
    with pool.lease() as active:
        pass
    with pool.lease() as active:
        pool.close()
        assert not active.closed
        with pytest.raises(RuntimeError, match="closed"):
            with pool.lease():
                pass
    assert active.closed
    assert pool.snapshot()["closed"] is True
    assert pool.snapshot()["created"] == 0


def test_shared_registry_uses_only_explicit_configuration_key():
    close_model_pools()
    first = get_model_pool(("ocr", "cpu", "ch", "recognizer", 2), lambda: Model(1), capacity=1)
    second = get_model_pool(("ocr", "cpu", "ch", "recognizer", 2), lambda: Model(99), capacity=1)
    separate = get_model_pool(("ocr", "cpu", "en", "recognizer", 2), lambda: Model(2), capacity=1)
    assert first is second
    assert first is not separate
    with first.lease() as model:
        assert model.serial == 1  # The first factory owns the model config key.
    with separate.lease() as model:
        assert model.serial == 2
    close_model_pools()
    assert first.snapshot()["closed"] is True
    assert separate.snapshot()["closed"] is True


def test_capacity_validation_and_duplicate_instance_factory():
    for invalid in (0, 9, True, 1.5):
        with pytest.raises(ValueError):
            ModelPool(lambda: Model(0), capacity=invalid)
    shared = Model(1)
    pool = ModelPool(lambda: shared, capacity=2)
    with pool.lease():
        with pytest.raises(ValueError, match="already owned"):
            with pool.lease():
                pass
    assert pool.snapshot()["creating"] == 0
    assert pool.snapshot()["created"] == 1


def test_close_while_initializing_disposes_new_model():
    started, release = threading.Event(), threading.Event()
    model = Model(1)
    def factory():
        started.set()
        assert release.wait(timeout=3)
        return model
    pool = ModelPool(factory, capacity=1)
    errors = []
    def acquire():
        try:
            with pool.lease():
                pass
        except RuntimeError as exc:
            errors.append(str(exc))
    thread = threading.Thread(target=acquire)
    thread.start()
    assert started.wait(timeout=2)
    pool.close()
    release.set()
    thread.join(timeout=2)
    assert not thread.is_alive()
    assert errors == ["model pool closed during model initialization"]
    assert model.closed
    assert pool.snapshot()["creating"] == 0
    assert pool.snapshot()["created"] == 0
