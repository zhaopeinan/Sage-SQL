import threading

stop_event = threading.Event()


def should_stop() -> bool:
    return stop_event.is_set()
