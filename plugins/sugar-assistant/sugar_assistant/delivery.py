"""出站投递：重试、明确结果语义、幂等键。

四条硬规则：
  * 幂等键重试不变，重试只影响送达，不影响执行；
  * `UNKNOWN` **绝不重试**（先可选回读 `verify()`，仍未知就收手，绝不重复轰炸）；
  * `FAILED`（明确业务/权限/参数失败）**不重试**；
  * 仅 `RETRYABLE` / 兼容旧 `UNREACHABLE` 按退避重试至 `max_attempts`。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Iterable, Protocol

from .models import Delivery, SendOutcome, SendResult


class Sender(Protocol):
    def send(self, delivery: Delivery) -> SendResult: ...
    def verify(self, delivery: Delivery) -> SendResult: ...


@dataclass
class PumpReport:
    sent: int = 0
    retried: int = 0
    failed: int = 0
    unknown: int = 0
    unreachable: int = 0
    skipped: int = 0


class DeliveryQueue:
    def __init__(
        self,
        sender_for: Callable[[str], Sender],
        *,
        max_attempts: int = 3,
        backoff: Iterable[float] = (0.5, 2.0, 8.0),
        sleeper: Callable[[float], None] = time.sleep,
        readback: bool = True,
    ) -> None:
        self._sender_for = sender_for
        self.max_attempts = max(1, int(max_attempts))
        self.backoff = list(backoff) or [0.0]
        self._sleep = sleeper
        self.readback = readback
        self._queue: list[Delivery] = []
        self._acked: set[str] = set()

    # ------------------------------------------------------------------ 入队
    def enqueue(self, delivery: Delivery) -> Delivery:
        if delivery.idempotency_key and delivery.idempotency_key in self._acked:
            delivery.status = "acked"
            return delivery
        self._queue.append(delivery)
        return delivery

    @property
    def pending(self) -> list[Delivery]:
        return [d for d in self._queue if d.status == "queued"]

    # ------------------------------------------------------------------ 投递
    def pump(self, *, limit: int = 20) -> PumpReport:
        report = PumpReport()
        processed = 0
        while self._queue and processed < limit:
            delivery = self._queue.pop(0)
            processed += 1
            if delivery.status != "queued":
                continue
            if delivery.idempotency_key and delivery.idempotency_key in self._acked:
                delivery.status = "acked"
                report.skipped += 1
                continue
            channel_name = delivery.channel.channel if hasattr(delivery.channel, "channel") else str(delivery.channel)
            try:
                sender = self._sender_for(channel_name)
            except Exception as exc:
                delivery.attempts += 1
                delivery.last_error = str(exc) or f"没有注册通道适配器：{channel_name}"
                delivery.status = "failed"
                report.failed += 1
                continue
            self._attempt(sender, delivery, report)
        return report

    def _try_verify(self, sender: Sender, delivery: Delivery) -> bool:
        if not self.readback:
            return False
        try:
            verified = sender.verify(delivery)
        except Exception:
            return False
        if verified.outcome in {SendOutcome.ACKED, SendOutcome.READBACK}:
            delivery.status = "readback"
            delivery.via = verified.via or delivery.via
            delivery.message_id = verified.message_id or delivery.message_id
            if delivery.idempotency_key:
                self._acked.add(delivery.idempotency_key)
            return True
        return False

    def _attempt(self, sender: Sender, delivery: Delivery, report: PumpReport) -> None:
        while delivery.attempts < self.max_attempts:
            delivery.attempts += 1
            try:
                result = sender.send(delivery)
            except Exception as exc:
                delivery.last_error = f"{type(exc).__name__}: {exc}"
                result = SendResult(SendOutcome.UNREACHABLE, delivery.last_error)

            delivery.error_code = result.code or delivery.error_code
            delivery.via = result.via or delivery.via
            delivery.message_id = result.message_id or delivery.message_id

            if result.outcome in {SendOutcome.ACKED, SendOutcome.READBACK}:
                delivery.status = result.outcome.value
                if delivery.idempotency_key:
                    self._acked.add(delivery.idempotency_key)
                report.sent += 1
                return

            if result.outcome is SendOutcome.UNKNOWN:
                # 未知结果：先尝试回查，查不到绝不重试
                if self._try_verify(sender, delivery):
                    report.sent += 1
                    return
                delivery.last_error = result.detail or "结果未知，未重试"
                delivery.status = "unknown"
                report.unknown += 1
                return

            if result.outcome is SendOutcome.FAILED:
                delivery.last_error = result.detail or "发送失败"
                delivery.status = "failed"
                report.failed += 1
                return

            # RETRYABLE 或兼容旧 UNREACHABLE：先回读，未送达则退避重试
            if self._try_verify(sender, delivery):
                report.sent += 1
                return

            delivery.last_error = result.detail or "发送失败"
            if delivery.attempts >= self.max_attempts:
                break
            delay = self.backoff[min(delivery.attempts - 1, len(self.backoff) - 1)]
            report.retried += 1
            if delay:
                self._sleep(delay)

        delivery.status = "unreachable"
        report.unreachable += 1

    # ------------------------------------------------------------------ 状态
    def stats(self) -> dict[str, int]:
        result: dict[str, int] = {}
        for delivery in self._queue:
            result[delivery.status] = result.get(delivery.status, 0) + 1
        return result
