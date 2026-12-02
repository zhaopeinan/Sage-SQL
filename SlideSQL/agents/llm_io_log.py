import logging
import time

_llm_io_logger = logging.getLogger("SlideSQL.llm_io_log")
_llm_io_logger.setLevel(logging.INFO)
_llm_io_logger.propagate = False


class _LlmIoHandler(logging.Handler):
    def emit(self, record: logging.LogRecord):
        try:
            from SlideSQL.stop_event import should_stop
            if should_stop():
                return
            from server import send_log, _thread_local
            msg = self.format(record)
            iid = getattr(_thread_local, "instance_id", None)
            send_log(record.levelname, msg, instance_id=iid)
        except Exception:
            pass


_llm_io_handler = _LlmIoHandler()
_llm_io_handler.setLevel(logging.INFO)
_llm_io_logger.addHandler(_llm_io_handler)


def log_llm_io(step: str, direction: str, content: str, summary: str = ""):
    from SlideSQL.config.settings import _get_current_model
    model = _get_current_model()
    tag = f"[{step}] LLM {direction}"
    if summary:
        tag += f" ({summary})"
    tag += f" [model={model}]"
    msg = f"{tag}\n{'=' * 60}\n{content}\n{'=' * 60}"
    _llm_io_logger.info(msg)
