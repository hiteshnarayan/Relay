"""Step queue boundary.

One message == one step to execute. The control plane enqueues step 0; each worker
that finishes a step enqueues the next. Two backends behind a tiny interface:

  * memory - in-process deque, zero infra. Default for tests and single-process dev.
  * sqs    - Amazon SQS or any SQS-compatible endpoint (ElasticMQ / LocalStack).

Delivery is at-least-once (SQS redelivers until a message is deleted). The worker is
written to tolerate that; see relay.worker.handle_message and executor.execute_step.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from functools import lru_cache

from .config import get_settings


@dataclass
class QueueMessage:
    """A received message. `receipt_handle` is what SQS needs to delete it."""

    body: str
    receipt_handle: str


class MemoryQueue:
    """In-process FIFO. `receive` removes immediately, so there is no redelivery.
    Fine for a single worker draining its own process (tests / inline dev)."""

    def __init__(self) -> None:
        self._q: deque[str] = deque()

    def send(self, body: str) -> None:
        self._q.append(body)

    def receive(self, max_messages: int = 1, wait_seconds: int = 0) -> list[QueueMessage]:
        out: list[QueueMessage] = []
        for _ in range(max_messages):
            if not self._q:
                break
            out.append(QueueMessage(body=self._q.popleft(), receipt_handle=""))
        return out

    def delete(self, receipt_handle: str) -> None:
        pass  # already removed on receive

    def purge(self) -> None:
        self._q.clear()

    def __len__(self) -> int:  # handy for tests / introspection
        return len(self._q)


class SqsQueue:
    """Amazon SQS backend. boto3 is imported lazily so memory mode needs no dependency."""

    def __init__(
        self,
        queue_url: str,
        region: str | None = None,
        endpoint_url: str | None = None,
    ) -> None:
        import boto3  # lazy: only required in sqs mode

        if not queue_url:
            raise ValueError("SQS_QUEUE_URL is required when QUEUE_MODE=sqs")
        self._url = queue_url
        self._client = boto3.client("sqs", region_name=region, endpoint_url=endpoint_url)

    def send(self, body: str) -> None:
        self._client.send_message(QueueUrl=self._url, MessageBody=body)

    def receive(self, max_messages: int = 1, wait_seconds: int = 20) -> list[QueueMessage]:
        resp = self._client.receive_message(
            QueueUrl=self._url,
            MaxNumberOfMessages=min(max_messages, 10),  # SQS hard cap
            WaitTimeSeconds=min(wait_seconds, 20),       # SQS hard cap
        )
        return [
            QueueMessage(body=m["Body"], receipt_handle=m["ReceiptHandle"])
            for m in resp.get("Messages", [])
        ]

    def delete(self, receipt_handle: str) -> None:
        self._client.delete_message(QueueUrl=self._url, ReceiptHandle=receipt_handle)

    def purge(self) -> None:
        self._client.purge_queue(QueueUrl=self._url)


@lru_cache
def get_queue():
    """Process-wide queue singleton selected by QUEUE_MODE.

    A singleton matters for memory mode: the API (sender) and the worker (receiver)
    must share the same deque when they live in one process.
    """
    s = get_settings()
    if s.queue_mode == "sqs":
        return SqsQueue(
            queue_url=s.sqs_queue_url,
            region=s.aws_region,
            endpoint_url=s.sqs_endpoint_url,
        )
    return MemoryQueue()
