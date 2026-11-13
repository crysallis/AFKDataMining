"""One background worker that runs OCR and parsing of captured frames in submission
order, so a scan can read frame N while it swipes toward frame N+1. Frames are
immutable arrays, so reading one while the screen moves is safe; a single worker
keeps parse calls strictly ordered and means only one thread ever uses the OCR
engines at a time."""
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Callable


class OcrPipeline:
    def __init__(self, work_fn: Callable[[object], list[dict]]):
        self._work_fn = work_fn
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ocr")

    def submit(self, img) -> Future:
        return self._executor.submit(self._work_fn, img)

    def close(self) -> None:
        self._executor.shutdown(wait=True, cancel_futures=True)
