"""Fixed codes only. Never put page content, credentials or history in Actions."""
from contextvars import ContextVar
from urllib.error import HTTPError, URLError

STAGES = {
    "CHECK": "云端保护检查", "SCAN": "本轮空场筛选", "EVIDENCE": "场馆编号核对",
    "STATUS": "云端时段状态", "HISTORY": "读取个人预约", "SEARCH": "官网查询",
    "FORM": "预约页面核对", "DESKTOP": "电脑日历核对", "FINAL": "提交前复核",
    "BEGIN": "取得时段锁", "LOCKED": "锁后复核", "SUBMIT": "官网提交",
    "VERIFY": "提交后核对个人预约", "CONFIRM": "确认云端记录", "DISCORD": "发送成功通知",
}
_current = ContextVar("booking_stage", default="CHECK")
_error = ContextVar("booking_error", default=None)
_sent = ContextVar("booking_post_sent", default=False)


def start():
    _error.set(None)
    _sent.set(False)
    mark("CHECK")


def mark(stage):
    if stage not in STAGES:
        raise ValueError("Unknown diagnostic stage")
    _current.set(stage)


def dispatched():
    _sent.set(True)


def remember(exc):
    # Keep the first failure, including errors caught inside the submit controller.
    if _error.get() is not None:
        return
    if isinstance(exc, HTTPError):
        kind = "HTTP_" + str(int(exc.code))
    elif isinstance(exc, URLError):
        kind = "NETWORK"
    elif isinstance(exc, TimeoutError) or type(exc).__name__ == "TimeoutError":
        kind = "TIMEOUT"
    else:
        known = {"No desktop vacancy":"DESKTOP_NOT_AVAILABLE",
                 "Crosscheck mismatch":"CROSSCHECK_MISMATCH",
                 "Target unavailable or ambiguous; no booking.":"TARGET_NOT_UNIQUE",
                 "Unexpected quantity controls":"UNVERIFIED_QUANTITY",
                 "Initial count changed":"PRECHECK_HISTORY_CHANGED",
                 "Confirmation mismatch; no booking.":"FORM_CHANGED",
                 "Expired or unexpected form":"FORM_CHANGED",
                 "Changed confirmation":"FORM_CHANGED"}
        code = known.get(str(exc),str(exc).split(": ")[-1])
        safe = {"INVALID_RESERVATION_ROW","INVALID_RESERVATION_DATE","INVALID_RESERVATION_TIME",
                "UNKNOWN_RESERVATION_STATUS","PAGINATION_MALFORMED_ROW","PAGINATION_SEQUENCE_INCOMPLETE",
                "PAGINATION_EMPTY_OR_UNRECOGNIZED","UNRELATED_HISTORY_CHANGED","AMBIGUOUS_HISTORY",
                "REMOTE_LOCK_REJECTED","HISTORY_CHANGED_AFTER_LOCK","REMOTE_CONFIRM_REJECTED",
                "HISTORY_MISMATCH","UNKNOWN_RESULT","PRECHECK_HISTORY_CHANGED","TIMEOUT","DNS",
                "CONNECTION","TLS","HISTORY_CHANGED","STOP_UNVERIFIED","CAP","DISCORD_NO_RECEIPT",
                "GUARD_NOT_READY","GUARD_STATUS_INVALID","EVIDENCE_CHANGED","EVIDENCE_UNAVAILABLE","NO_UNIQUE_EVIDENCE"}
        kind = code if code in safe or code in known.values() or (len(code)==8 and code.startswith("HTTP_")
                                        and code[5:].isascii() and code[5:].isdigit()) else "CHECK_FAILED"
    _error.set((_current.get(), kind))


def failure(exc):
    remember(exc)
    stage, kind = _error.get()
    # A Playwright callback can run in its own context. Treat every
    # submit-or-later exception as uncertain even without a dispatch flag.
    return stage, kind, _sent.get() or stage in {"SUBMIT","VERIFY","CONFIRM"}
