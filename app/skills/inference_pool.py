"""Bounded exclusive leases for expensive inference model instances.

A pool can run independent model instances concurrently. A leased instance is never
shared with another caller until its lease exits successfully. Initialization is
serialized process-wide, while inference runs without a pool lock.
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any


_MAX_CAPACITY = 8
_POLL_SECONDS = 0.05
_REGISTRY_LOCK = threading.Lock()
_INITIALIZATION_LOCK = threading.Lock()
_POOLS: dict[tuple[Any, ...], "ModelPool"] = {}


class InferenceCancelled(RuntimeError):
    """A model lease was cancelled before an instance became available."""


def _dispose(model: Any) -> None:
    close = getattr(model, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            # Disposal errors must not mask the inference error or block pool release.
            pass


class ModelPool:
    """A fixed-capacity pool with lazy creation and exclusive model leases."""

    def __init__(self, factory: Callable[[], Any], capacity: int = 8) -> None:
        if not callable(factory):
            raise ValueError("factory must be callable")
        if isinstance(capacity, bool) or not isinstance(capacity, int) or not 1 <= capacity <= _MAX_CAPACITY:
            raise ValueError(f"capacity must be an integer between 1 and {_MAX_CAPACITY}")
        self.factory = factory
        self.capacity = capacity
        self._condition = threading.Condition()
        self._idle: list[Any] = []
        self._identities: set[int] = set()
        self._creating = 0
        self._active = 0
        self._peak_active = 0
        self._closed = False

    @contextmanager
    def lease(self, cancel: Callable[[], bool] | None = None) -> Iterator[Any]:
        model = self._acquire(cancel)
        healthy = False
        try:
            yield model
            healthy = True
        finally:
            self._release(model, healthy)

    def _acquire(self, cancel: Callable[[], bool] | None) -> Any:
        while True:
            with self._condition:
                if self._closed:
                    raise RuntimeError("model pool is closed")
                if cancel is not None and cancel():
                    raise InferenceCancelled("cancelled while waiting for model lease")
                if self._idle:
                    model = self._idle.pop()
                    self._active += 1
                    self._peak_active = max(self._peak_active, self._active)
                    return model
                if len(self._identities) + self._creating < self.capacity:
                    self._creating += 1
                    break
                self._condition.wait(timeout=_POLL_SECONDS)

        reserved = True
        model = None
        try:
            # Paddle/ONNX runtimes may download or initialize shared runtime state.
            with _INITIALIZATION_LOCK:
                model = self.factory()
            if model is None:
                raise RuntimeError("model factory returned None")
            identity = id(model)
            dispose = False
            with self._condition:
                self._creating -= 1
                reserved = False
                if identity in self._identities:
                    self._condition.notify_all()
                    raise ValueError("model factory returned an instance already owned by this pool")
                self._identities.add(identity)
                if self._closed:
                    self._identities.remove(identity)
                    dispose = True
                elif cancel is not None and cancel():
                    self._identities.remove(identity)
                    dispose = True
                else:
                    self._active += 1
                    self._peak_active = max(self._peak_active, self._active)
                    self._condition.notify_all()
                    return model
                self._condition.notify_all()
            if dispose:
                _dispose(model)
            if self._closed:
                raise RuntimeError("model pool closed during model initialization")
            raise InferenceCancelled("cancelled during model initialization")
        except BaseException:
            if reserved:
                with self._condition:
                    self._creating -= 1
                    self._condition.notify_all()
            raise

    def _release(self, model: Any, healthy: bool) -> None:
        dispose = False
        with self._condition:
            self._active -= 1
            if not healthy or self._closed:
                self._identities.discard(id(model))
                dispose = True
            else:
                self._idle.append(model)
            self._condition.notify_all()
        if dispose:
            _dispose(model)

    def snapshot(self) -> dict[str, int | bool]:
        with self._condition:
            created = len(self._identities)
            return {"capacity": self.capacity, "created": created, "active": self._active,
                    "idle": len(self._idle), "creating": self._creating,
                    "peak_active": self._peak_active, "closed": self._closed}

    def close(self) -> None:
        with self._condition:
            if self._closed:
                return
            self._closed = True
            idle = self._idle
            self._idle = []
            for model in idle:
                self._identities.discard(id(model))
            self._condition.notify_all()
        for model in idle:
            _dispose(model)


def get_model_pool(key: tuple[Any, ...], factory: Callable[[], Any], capacity: int = 8) -> ModelPool:
    """Return the process-global pool for an explicit model configuration key.

    Include model kind, device, language, model name and CPU-thread settings in
    `key`. The first factory registered for a key owns that pool. Tests that need
    isolation should use a distinct key or instantiate ``ModelPool`` directly.
    """
    if not isinstance(key, tuple):
        raise ValueError("key must be a tuple")
    if not callable(factory):
        raise ValueError("factory must be callable")
    if isinstance(capacity, bool) or not isinstance(capacity, int) or not 1 <= capacity <= _MAX_CAPACITY:
        raise ValueError(f"capacity must be an integer between 1 and {_MAX_CAPACITY}")
    try:
        hash(key)
    except TypeError as exc:
        raise ValueError("all model pool key entries must be hashable") from exc
    registry_key = (*key, ("capacity", capacity))
    with _REGISTRY_LOCK:
        pool = _POOLS.get(registry_key)
        if pool is None or pool.snapshot()["closed"]:
            pool = ModelPool(factory=factory, capacity=capacity)
            _POOLS[registry_key] = pool
        return pool


def close_model_pools() -> None:
    """Close and remove all process-global model pools at controlled shutdown."""
    with _REGISTRY_LOCK:
        pools = list(_POOLS.values())
        _POOLS.clear()
    for pool in pools:
        pool.close()


def clear_model_pools() -> None:
    """Compatibility alias used by tests and controlled application shutdown."""
    close_model_pools()
