"""Tests for error, fail-open/fail-closed and algorithm-selection paths.

Covers branches the happy-path middleware tests do not reach: storage
failures, private-IP bypasses, exempt routes and per-algorithm builders.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from penguin_limiter.algorithms.sliding_window import SlidingWindow
from penguin_limiter.algorithms.token_bucket import TokenBucket
from penguin_limiter.config import Algorithm, RateLimitConfig
from penguin_limiter.storage.memory import MemoryStorage

PUBLIC_IP = "8.8.8.8"
PRIVATE_IP = "10.0.0.5"


class _BrokenStorage(MemoryStorage):
    """Storage whose every operation raises, to exercise failure handling."""

    def increment(self, key: str, window: int) -> int:
        raise RuntimeError("down")

    def add_timestamp(self, key: str, ts: float, window: int) -> int:
        raise RuntimeError("down")

    def get_token_state(self, key: str) -> tuple[float, float]:
        raise RuntimeError("down")


class _NoTimestampsStorage(MemoryStorage):
    """Storage whose timestamp read fails after a successful add."""

    def get_timestamps(self, key: str) -> list[float]:
        raise RuntimeError("down")


class _EmptyTimestampsStorage(MemoryStorage):
    """Storage that reports no timestamps after a successful add."""

    def get_timestamps(self, key: str) -> list[float]:
        return []


class _NoPersistStorage(MemoryStorage):
    """Storage whose token-state write fails."""

    def set_token_state(self, key: str, tokens: float, ts: float, ttl: int) -> None:
        raise RuntimeError("down")


def _cfg(spec: str = "1/minute", **kw: Any) -> RateLimitConfig:
    return RateLimitConfig.from_string(spec, **kw)


class TestAlgorithmFailurePaths:
    def test_sliding_window_reset_falls_back_on_read_error(self) -> None:
        r = SlidingWindow(_NoTimestampsStorage(), 5, 30).is_allowed("k")
        assert r.allowed and r.reset_after == 30.0

    def test_sliding_window_reset_with_no_timestamps(self) -> None:
        r = SlidingWindow(_EmptyTimestampsStorage(), 5, 30).is_allowed("k")
        assert r.reset_after == 30.0

    def test_token_bucket_persist_failure_fails_open(self) -> None:
        r = TokenBucket(_NoPersistStorage(), 5, 60).is_allowed("k")
        assert r.allowed


ALGOS = [Algorithm.FIXED_WINDOW, Algorithm.TOKEN_BUCKET, Algorithm.SLIDING_WINDOW]


class TestFlaskPaths:
    flask = pytest.importorskip("flask")

    def _app(self, limiter: Any, route_spec: str | None = None, **lim_kw: Any) -> Any:
        from flask import Flask

        app = Flask(__name__)
        limiter.init_app(app)

        if route_spec:

            @app.route("/r")
            @limiter.limit(route_spec, **lim_kw)
            def r() -> str:
                return "ok"

        else:

            @app.route("/r")
            def r() -> str:
                return "ok"

        return app

    @pytest.mark.parametrize("algo", ALGOS)
    def test_global_limit_each_algorithm(self, algo: Algorithm) -> None:
        from penguin_limiter.middleware.flask import FlaskRateLimiter

        lim = FlaskRateLimiter(_cfg(algorithm=algo, skip_private_ips=False))
        c = self._app(lim).test_client()
        assert c.get("/r", environ_base={"REMOTE_ADDR": PUBLIC_IP}).status_code == 200
        assert c.get("/r", environ_base={"REMOTE_ADDR": PUBLIC_IP}).status_code == 429

    def test_global_private_ip_bypass(self) -> None:
        from penguin_limiter.middleware.flask import FlaskRateLimiter

        c = self._app(FlaskRateLimiter(_cfg())).test_client()
        for _ in range(3):
            assert c.get("/r", environ_base={"REMOTE_ADDR": PRIVATE_IP}).status_code == 200

    def test_global_public_ip_limited(self) -> None:
        from penguin_limiter.middleware.flask import FlaskRateLimiter

        c = self._app(FlaskRateLimiter(_cfg())).test_client()
        c.get("/r", environ_base={"REMOTE_ADDR": PUBLIC_IP})
        assert c.get("/r", environ_base={"REMOTE_ADDR": PUBLIC_IP}).status_code == 429

    @pytest.mark.parametrize("fail_open,status", [(True, 200), (False, 503)])
    def test_global_storage_failure(self, fail_open: bool, status: int) -> None:
        from penguin_limiter.middleware.flask import FlaskRateLimiter

        lim = FlaskRateLimiter(
            _cfg(algorithm=Algorithm.FIXED_WINDOW, fail_open=fail_open), storage=_BrokenStorage()
        )
        c = self._app(lim).test_client()
        assert c.get("/r", environ_base={"REMOTE_ADDR": PUBLIC_IP}).status_code == status

    def test_custom_key_func(self) -> None:
        from penguin_limiter.middleware.flask import FlaskRateLimiter

        lim = FlaskRateLimiter(
            _cfg(skip_private_ips=False), key_func=lambda req: req.headers.get("X-Key", "x")
        )
        c = self._app(lim).test_client()
        assert c.get("/r", headers={"X-Key": "a"}).status_code == 200
        assert c.get("/r", headers={"X-Key": "b"}).status_code == 200
        assert c.get("/r", headers={"X-Key": "a"}).status_code == 429

    def test_route_private_ip_bypass(self) -> None:
        from penguin_limiter.middleware.flask import FlaskRateLimiter

        lim = FlaskRateLimiter(_cfg("1000/minute"))
        c = self._app(lim, "1/minute").test_client()
        for _ in range(3):
            assert c.get("/r", environ_base={"REMOTE_ADDR": PRIVATE_IP}).status_code == 200

    def test_route_public_ip_limited(self) -> None:
        from penguin_limiter.middleware.flask import FlaskRateLimiter

        lim = FlaskRateLimiter(_cfg("1000/minute"))
        c = self._app(lim, "1/minute").test_client()
        assert c.get("/r", environ_base={"REMOTE_ADDR": PUBLIC_IP}).status_code == 200
        assert c.get("/r", environ_base={"REMOTE_ADDR": PUBLIC_IP}).status_code == 429

    @pytest.mark.parametrize("fail_open,status", [(True, 200), (False, 503)])
    def test_route_storage_failure(self, fail_open: bool, status: int) -> None:
        from penguin_limiter.middleware.flask import FlaskRateLimiter

        lim = FlaskRateLimiter(
            _cfg("1000/minute", fail_open=fail_open, skip_private_ips=False),
            storage=_BrokenStorage(),
        )
        lim._before_request = lambda: None  # type: ignore[method-assign]
        c = self._app(lim, "1/minute").test_client()
        assert c.get("/r", environ_base={"REMOTE_ADDR": PUBLIC_IP}).status_code == status

    def test_exempt_marks_function(self) -> None:
        from penguin_limiter.middleware.flask import FlaskRateLimiter

        def view() -> str:
            return "ok"

        assert FlaskRateLimiter(_cfg()).exempt(view)._rate_limit_exempt is True  # type: ignore[attr-defined]


class TestGrpcPaths:
    grpc = pytest.importorskip("grpc")

    def _ctx(self, peer: str = f"ipv4:{PUBLIC_IP}:1") -> MagicMock:
        ctx = MagicMock()
        ctx.peer.return_value = peer
        ctx.invocation_metadata.return_value = []
        return ctx

    def _handler(self) -> MagicMock:
        h = MagicMock()
        h.unary_unary = MagicMock(return_value="resp")
        return h

    def test_peer_to_ip_unmatched_returns_input(self) -> None:
        from penguin_limiter.middleware.grpc import _peer_to_ip

        assert _peer_to_ip("") == ""

    def test_none_handler_returned_unchanged(self) -> None:
        from penguin_limiter.middleware.grpc import GrpcRateLimitInterceptor

        icp = GrpcRateLimitInterceptor(_cfg())
        assert icp.intercept_service(lambda _: None, MagicMock()) is None

    @pytest.mark.parametrize("algo", ALGOS)
    def test_each_algorithm_limits(self, algo: Algorithm) -> None:
        from penguin_limiter.middleware.grpc import GrpcRateLimitInterceptor

        icp = GrpcRateLimitInterceptor(_cfg(algorithm=algo, skip_private_ips=False))
        h = self._handler()
        wrapped = icp.intercept_service(lambda _: h, MagicMock())
        ctx = self._ctx()
        assert wrapped.unary_unary(None, ctx) == "resp"
        assert wrapped.unary_unary(None, ctx) is None
        ctx.abort.assert_called_once()
        assert ctx.abort.call_args[0][0] == self.grpc.StatusCode.RESOURCE_EXHAUSTED

    @pytest.mark.parametrize("fail_open", [True, False])
    def test_storage_failure(self, fail_open: bool) -> None:
        from penguin_limiter.middleware.grpc import GrpcRateLimitInterceptor

        icp = GrpcRateLimitInterceptor(
            _cfg(algorithm=Algorithm.FIXED_WINDOW, fail_open=fail_open), storage=_BrokenStorage()
        )
        h = self._handler()
        ctx = self._ctx()
        out = icp.intercept_service(lambda _: h, MagicMock()).unary_unary(None, ctx)
        if fail_open:
            assert out == "resp"
            ctx.abort.assert_not_called()
        else:
            assert out is None
            assert ctx.abort.call_args[0][0] == self.grpc.StatusCode.UNAVAILABLE


class TestH3Paths:
    @staticmethod
    async def _app(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})

    async def _run(self, mw: Any, scope: dict[str, Any]) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            return {}

        async def send(e: dict[str, Any]) -> None:
            events.append(e)

        await mw(scope, receive, send)
        return events

    def _scope(self, ip: str = PUBLIC_IP) -> dict[str, Any]:
        return {"type": "http", "client": [ip, 1], "headers": [("X-Real-IP", ip)]}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("algo", ALGOS)
    async def test_each_algorithm_limits(self, algo: Algorithm) -> None:
        from penguin_limiter.middleware.h3 import H3RateLimitMiddleware

        mw = H3RateLimitMiddleware(self._app, _cfg(algorithm=algo))
        assert (await self._run(mw, self._scope()))[0]["status"] == 200
        assert (await self._run(mw, self._scope()))[0]["status"] == 429

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fail_open,status", [(True, 200), (False, 429)])
    async def test_storage_failure(self, fail_open: bool, status: int) -> None:
        from penguin_limiter.middleware.h3 import H3RateLimitMiddleware

        mw = H3RateLimitMiddleware(
            self._app,
            _cfg(algorithm=Algorithm.FIXED_WINDOW, fail_open=fail_open),
            storage=_BrokenStorage(),
        )
        assert (await self._run(mw, self._scope()))[0]["status"] == status
