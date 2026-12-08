"""将一次会话执行与临时的 SSE 连接分离；最终结果仍由 SessionStore 提交。"""
import asyncio

from fastapi.responses import StreamingResponse


class ReplyStream(StreamingResponse):
    def __init__(self, events, jobs):
        self.events = events
        self.jobs = jobs
        self.queue = asyncio.Queue(maxsize=128)
        self.attached = True
        super().__init__(self.subscribe(), media_type='text/event-stream',
                         headers={'X-Accel-Buffering': 'no', 'Cache-Control': 'no-store'})

    async def subscribe(self):
        while (frame := await self.queue.get()) is not None:
            yield frame

    def publish(self, frame):
        if not self.attached:
            return
        if self.queue.full():
            # 慢客户端转为读取已存会话，避免网络阻塞模型或无限缓冲 token。
            self.attached = False
            while not self.queue.empty():
                self.queue.get_nowait()
            self.queue.put_nowait(None)
        else:
            self.queue.put_nowait(frame)

    async def produce(self):
        try:
            async for frame in self.events:
                self.publish(frame)
        finally:
            self.publish(None)

    async def __call__(self, scope, receive, send):
        task = asyncio.create_task(self.produce())
        self.jobs.add(task)
        task.add_done_callback(self.jobs.discard)
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.attached = False
