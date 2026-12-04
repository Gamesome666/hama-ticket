"""事件总线抽象：进程内 MemoryBus（开发/单机）与 KafkaBus（生产容器）双实现。

消费端只依赖 `subscribe/publish` 语义，换实现不改业务代码 —— 这正是
「Agent 之间不直接调用，全靠 Topic 传递」的落点。
"""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from common.config import settings

log = logging.getLogger("hm.bus")

Handler = Callable[[Dict[str, Any]], Awaitable[None]]


class BaseBus:
    async def start(self) -> None:  # pragma: no cover - 抽象
        raise NotImplementedError

    async def stop(self) -> None:  # pragma: no cover
        raise NotImplementedError

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """把事件循环交给总线。

        MemoryBus 必须拿到它才能 call_soon_threadsafe；KafkaBus 自己起线程，
        只需要记下来（消费线程用 run_coroutine_threadsafe 回投）。默认实现留空，
        这样任何新总线实现不实现它都不会让 app 启动失败。
        """
        return None

    def subscribe(self, topic: str, handler: Handler, group: str = "default") -> None:
        raise NotImplementedError

    async def publish(self, topic: str, message: Dict[str, Any]) -> None:
        raise NotImplementedError

    def publish_threadsafe(self, topic: str, message: Dict[str, Any]) -> None:
        """同步端点（FastAPI threadpool）里投递消息。"""
        raise NotImplementedError

    def depth(self, topic: str) -> int:
        return 0

    def stats(self) -> Dict[str, Any]:
        return {}


class MemoryBus(BaseBus):
    """按 (topic, group) 建队列；同组多 worker 竞争消费，模拟 Kafka 消费组。"""

    def __init__(self, workers_per_topic: int = 4, maxsize: int = 20000):
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._handlers: Dict[Tuple[str, str], Handler] = {}
        self._queues: Dict[Tuple[str, str], asyncio.Queue] = {}
        self._workers: List[asyncio.Task] = []
        self._workers_per_topic = max(1, workers_per_topic)
        self._maxsize = maxsize
        self.processed = 0
        self.failed = 0
        self.published = 0
        self._started = False

    # ---------------- 生命周期 ----------------
    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self, topic: str, handler: Handler, group: str = "default") -> None:
        key = (topic, group)
        if key in self._handlers:
            log.warning("topic %s group %s 已订阅，覆盖旧 handler", topic, group)
        self._handlers[key] = handler
        self._queues[key] = asyncio.Queue(maxsize=self._maxsize)

    async def start(self) -> None:
        if self._started:
            return
        if self._loop is None:
            self._loop = asyncio.get_running_loop()
        for (topic, group), handler in self._handlers.items():
            for i in range(self._workers_per_topic):
                task = asyncio.create_task(
                    self._worker(topic, group, handler), name=f"bus:{topic}:{group}:{i}"
                )
                self._workers.append(task)
        self._started = True
        log.info("MemoryBus started: %d topics, %d workers", len(self._handlers), len(self._workers))

    async def _worker(self, topic: str, group: str, handler: Handler) -> None:
        q = self._queues[(topic, group)]
        while True:
            msg = await q.get()
            try:
                await handler(msg)
                self.processed += 1
            except asyncio.CancelledError:  # pragma: no cover
                q.task_done()
                raise
            except Exception:  # 单条失败不拖垮消费组
                self.failed += 1
                log.exception("事件处理失败 topic=%s group=%s", topic, group)
            finally:
                q.task_done()

    async def stop(self) -> None:
        for t in self._workers:
            t.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        self._started = False

    # ---------------- 收发 ----------------
    async def publish(self, topic: str, message: Dict[str, Any]) -> None:
        self.published += 1
        for (t, _g), q in self._queues.items():
            if t == topic:
                await q.put(message)

    def publish_threadsafe(self, topic: str, message: Dict[str, Any]) -> None:
        if self._loop is None or self._loop.is_closed():
            raise RuntimeError("MemoryBus 未绑定事件循环（app 未启动？）")
        self.published += 1
        for (t, _g), q in self._queues.items():
            if t == topic:
                self._loop.call_soon_threadsafe(q.put_nowait, message)

    def depth(self, topic: str) -> int:
        return sum(q.qsize() for (t, _g), q in self._queues.items() if t == topic)

    def stats(self) -> Dict[str, Any]:
        return {
            "backend": "memory",
            "published": self.published,
            "processed": self.processed,
            "failed": self.failed,
            "workers": len(self._workers),
            "depths": {t: self.depth(t) for (t, _g) in self._queues},
        }


class KafkaBus(BaseBus):
    """生产路径：confluent-kafka 生产者 + 每订阅一个消费线程。

    与 MemoryBus 的接口对齐点（曾经踩过）：
      1. `bind_loop()` 必须存在，否则 app 启动第一行就 AttributeError；
      2. `subscribe()` 可能在 `start()` 之前被调用，线程要延到 start 才起，
         否则消费线程看到 `_running=False` 立刻退出、消息永远没人消费；
      3. `stats()` 要带 processed/failed/workers，否则大屏与 /api/agent/status 读不到。
    """

    def __init__(self, bootstrap: str, group_prefix: str = "hm-ticket"):
        try:
            from confluent_kafka import Consumer, KafkaError, Producer  # noqa: F401
        except Exception as exc:  # pragma: no cover
            raise RuntimeError(
                "KafkaBus 需要 confluent-kafka：pip install confluent-kafka"
            ) from exc
        self._kafka = __import__("confluent_kafka", fromlist=["Producer"])
        self.bootstrap = bootstrap
        self.group_prefix = group_prefix
        self._producer = self._kafka.Producer(
            {"bootstrap.servers": bootstrap, "linger.ms": 20, "enable.idempotence": True}
        )
        self._consumers: List[Any] = []
        self._threads: List[Any] = []
        self._subs: List[Tuple[str, str, Handler]] = []
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._running = False
        self.published = 0
        self.processed = 0
        self.failed = 0

    # ---------------- 生命周期 ----------------
    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    async def start(self) -> None:
        if self._loop is None:
            self._loop = asyncio.get_running_loop()
        if self._running:
            return
        self._running = True
        for topic, group, handler in list(self._subs):
            if not any(t.name == f"kafka:{topic}:{group}" for t in self._threads):
                self._spawn(topic, group, handler)
        log.info("KafkaBus started: %s, %d consumers", self.bootstrap, len(self._threads))

    async def stop(self) -> None:
        self._running = False
        for c in self._consumers:
            try:
                c.close()
            except Exception:
                pass
        self._consumers.clear()
        for t in self._threads:
            t.join(timeout=2)
        self._threads.clear()
        try:
            self._producer.flush(5)
        except Exception:
            pass

    def subscribe(self, topic: str, handler: Handler, group: str = "default") -> None:
        if any(t == topic and g == group for t, g, _h in self._subs):
            log.warning("kafka topic %s group %s 已订阅，忽略重复订阅", topic, group)
            return
        self._subs.append((topic, group, handler))
        if self._running:
            self._spawn(topic, group, handler)

    def _spawn(self, topic: str, group: str, handler: Handler) -> None:
        import json
        import threading

        consumer = self._kafka.Consumer(
            {
                "bootstrap.servers": self.bootstrap,
                "group.id": f"{self.group_prefix}.{group}",
                "auto.offset.reset": "earliest",
                "enable.auto.commit": True,
            }
        )
        consumer.subscribe([topic])
        self._consumers.append(consumer)

        def _run() -> None:
            while self._running:
                msg = consumer.poll(0.5)
                if msg is None or msg.error():
                    continue
                try:
                    payload = json.loads(msg.value().decode("utf-8"))
                    loop = self._loop
                    if loop is None or loop.is_closed():
                        raise RuntimeError("KafkaBus 未绑定事件循环")
                    fut = asyncio.run_coroutine_threadsafe(handler(payload), loop)
                    fut.result(timeout=settings.agent_timeout_seconds + 30)
                    self.processed += 1
                except Exception:
                    self.failed += 1
                    log.exception("kafka 消费失败 topic=%s", topic)

        th = threading.Thread(target=_run, name=f"kafka:{topic}:{group}", daemon=True)
        th.start()
        self._threads.append(th)

    async def publish(self, topic: str, message: Dict[str, Any]) -> None:
        import json

        self._producer.produce(topic, json.dumps(message, ensure_ascii=False).encode("utf-8"))
        self._producer.poll(0)
        self.published += 1

    def publish_threadsafe(self, topic: str, message: Dict[str, Any]) -> None:
        import json

        self._producer.produce(topic, json.dumps(message, ensure_ascii=False).encode("utf-8"))
        self._producer.poll(0)
        self.published += 1

    def stats(self) -> Dict[str, Any]:
        return {
            "backend": "kafka",
            "bootstrap": self.bootstrap,
            "published": self.published,
            "processed": self.processed,
            "failed": self.failed,
            "workers": len(self._threads),
            "topics": sorted({t for t, _g, _h in self._subs}),
        }


_bus: Optional[BaseBus] = None


def build_bus() -> BaseBus:
    if settings.kafka_bootstrap:
        return KafkaBus(settings.kafka_bootstrap, settings.kafka_group_prefix)
    return MemoryBus(workers_per_topic=settings.agent_concurrency)


def get_bus() -> BaseBus:
    global _bus
    if _bus is None:
        _bus = build_bus()
    return _bus


def set_bus(bus: BaseBus) -> None:
    """测试替换用。"""
    global _bus
    _bus = bus
