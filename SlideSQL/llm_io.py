import json
import os
import threading
from datetime import datetime

LLM_IO_DIR = os.path.join(os.path.dirname(__file__), "LLM_IO")
os.makedirs(LLM_IO_DIR, exist_ok=True)

_write_lock = threading.Lock()
_current_file_handle = None
_current_filepath = None


def record_llm_io(records: list, step: str, input_text: str, output_text: str, metadata: dict | None = None):
    entry = {
        "step": step,
        "timestamp": datetime.now().isoformat(),
        "input": input_text,
        "output": output_text,
    }
    if metadata:
        entry["metadata"] = metadata
    records.append(entry)


def open_jsonl(filename: str) -> str:
    global _current_file_handle, _current_filepath
    filepath = os.path.join(LLM_IO_DIR, filename)
    with _write_lock:
        if _current_file_handle is not None:
            _current_file_handle.close()
        _current_file_handle = open(filepath, "a", encoding="utf-8")
        _current_filepath = filepath
    return filepath


def write_jsonl_record(record: dict):
    with _write_lock:
        if _current_file_handle is None:
            return
        line = json.dumps(record, ensure_ascii=False)
        _current_file_handle.write(line + "\n")
        _current_file_handle.flush()


def close_jsonl() -> str | None:
    global _current_file_handle, _current_filepath
    with _write_lock:
        closed_path = _current_filepath
        if _current_file_handle is not None:
            _current_file_handle.close()
            _current_file_handle = None
        _current_filepath = None
    return closed_path


def make_filename(dataset_name: str = "bird_dev", limit: int | None = None, db_id: str | None = None) -> str:
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    parts = [dataset_name, ts]
    if db_id:
        parts.append(db_id)
    if limit:
        parts.append(f"{limit}q")
    return "_".join(parts) + ".jsonl"
