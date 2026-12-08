"""Run a proxy connectivity check off the GUI thread.

Both proxy dialogs used to call ``requests.get(...)`` directly from the
click handler. ``QApplication.processEvents()`` beforehand does not help:
the request itself blocks the GUI thread, so the window froze for up to the
10 s timeout every time "Test Proxy" was pressed.

The worker keeps a module-level reference to itself while running. A
QThread that is garbage-collected (or QObject-deleted) while ``run()`` is
still executing aborts the process, and the dialog that started the test
may be closed before the request finishes.
"""

import threading

from PyQt6.QtCore import QThread, pyqtSignal

# Probe target: small, fast and reachable from anywhere.
TEST_URL = "https://www.google.com"
TEST_TIMEOUT = 10

# Workers in flight, so the dialog closing mid-test cannot drop the last
# reference to a running QThread.
_active = set()
_active_lock = threading.Lock()


class ProxyTestWorker(QThread):
    """Perform one proxy test and emit a single user-facing result."""

    # (status, message) where status is one of "ok", "warn", "error".
    result = pyqtSignal(str, str)

    def __init__(self, proxy_url: str, timeout: int = TEST_TIMEOUT):
        super().__init__()
        self._proxy_url = proxy_url
        self._timeout = timeout

    def run(self):
        self.result.emit(*self._probe())

    def _probe(self):
        try:
            import requests
        except ImportError:
            return "error", "requests is not installed"

        proxies = {"http": self._proxy_url, "https": self._proxy_url}
        try:
            response = requests.get(TEST_URL, proxies=proxies, timeout=self._timeout)
        except requests.exceptions.Timeout:
            return "error", "Connection timeout - proxy is not responding"
        except requests.exceptions.ProxyError as e:
            return "error", f"Proxy error: {str(e)[:60]}"
        except requests.exceptions.SSLError:
            return "error", "SSL error - try an HTTP proxy or disable SSL verification"
        except requests.exceptions.ConnectionError as e:
            return "error", f"Connection failed: {str(e)[:60]}"
        except Exception as e:
            return "error", f"Error: {str(e)[:60]}"

        if response.status_code == 200:
            return "ok", "Proxy is working! Connection successful."
        return "warn", f"Proxy returned status: {response.status_code}"


def start_test(proxy_url: str, on_result) -> ProxyTestWorker:
    """Start a test; call ``on_result(status, message)`` on the GUI thread.

    The caller is expected to disable its button until the result arrives.
    """
    worker = ProxyTestWorker(proxy_url)
    with _active_lock:
        _active.add(worker)

    worker.result.connect(on_result)

    def _release():
        with _active_lock:
            _active.discard(worker)

    worker.finished.connect(_release)
    worker.start()
    return worker