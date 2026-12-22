"""Windows desktop launcher for the local Streamlit service."""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import json
import logging
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
from threading import Event, Thread
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener


ROOT = Path(__file__).resolve().parent
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
APP = ROOT / "app.py"
LAUNCHER = Path(__file__).resolve()
ICON = ROOT / "assets" / "logo.ico"
TITLE = "AI Business Analyst"
PORT = 8501
URL = f"http://127.0.0.1:{PORT}/"
SYSTEM32 = Path(os.environ["SystemRoot"]) / "System32"
HIDDEN = subprocess.CREATE_NO_WINDOW
LOCAL_HTTP = build_opener(ProxyHandler({}))
LISTENER = re.compile(rf"^\s*TCP\s+(\S+):{PORT}\s+\S+\s+LISTENING\s+(\d+)\s*$")
STREAMLIT_APP = re.compile(r'(?i)\bstreamlit\s+run\s+"?(?:[^"]*[/\\])?app\.py(?=["\s]|$)')
LOG_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "AI Business Analyst" / "logs"
LOG_FILE = LOG_DIR / "launcher.log"
SERVER_LOG = LOG_DIR / "streamlit.log"


@contextmanager
def windows_mutex(name, timeout):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.ReleaseMutex.argtypes = kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.CreateMutexW(None, False, name)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        status = kernel.WaitForSingleObject(handle, timeout)
        if status == 258:  # wait timed out
            yield False
            return
        if status not in (0, 0x80):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield True
        finally:
            kernel.ReleaseMutex(handle)
    finally:
        kernel.CloseHandle(handle)


@contextmanager
def service_lock():
    with windows_mutex(r"Local\AI-Business-Analyst-8501", 45000) as acquired:
        if not acquired:
            raise RuntimeError("另一个启动或停止操作尚未完成，请稍后重试。")
        yield


def listeners():
    output = subprocess.check_output(
        [SYSTEM32 / "netstat.exe", "-ano", "-p", "tcp"],
        creationflags=HIDDEN, timeout=8,
    ).decode("ascii", errors="ignore")
    endpoints = []
    for line in output.splitlines():
        match = LISTENER.match(line)
        if match and match[1] in {"127.0.0.1", "0.0.0.0", "[::]"}:
            endpoints.append((match[1] != "127.0.0.1", int(match[2])))
    return list(dict.fromkeys(pid for _, pid in sorted(endpoints)))


def project_process(pid):
    script = (
        f"$p=Get-CimInstance Win32_Process -Filter 'ProcessId={pid}';"
        "if($p){$p | Select-Object ExecutablePath,CommandLine,ParentProcessId | ConvertTo-Json -Compress;"
        "Get-CimInstance Win32_Process -Filter ('ProcessId='+$p.ParentProcessId) | "
        "Select-Object ExecutablePath | ConvertTo-Json -Compress}"
    )
    result = subprocess.check_output(
        [SYSTEM32 / "WindowsPowerShell" / "v1.0" / "powershell.exe",
         "-NoProfile", "-NonInteractive", "-Command",
         "[Console]::OutputEncoding=[Text.Encoding]::UTF8;" + script],
        creationflags=HIDDEN, stderr=subprocess.STDOUT, timeout=8, encoding="utf-8-sig",
    )
    processes = [json.loads(line) for line in result.splitlines() if line.strip()]
    command = (processes[0].get("CommandLine") or "") if processes else ""
    managed = str(LAUNCHER).casefold() in command.casefold() and command.rstrip().endswith(" --serve")
    if not (managed or STREAMLIT_APP.search(command)):
        return False
    return any(os.path.normcase(p.get("ExecutablePath") or "") == os.path.normcase(PYTHON)
               for p in processes)


def healthy():
    try:
        with LOCAL_HTTP.open(URL + "_stcore/health", timeout=2) as response:
            return response.status == 200 and response.read().strip() == b"ok"
    except (URLError, TimeoutError):
        return False


def ensure_service(*, desktop=False, cancelled=None, owned=None):
    if not PYTHON.is_file() or not APP.is_file():
        raise RuntimeError("找不到项目的虚拟环境或 app.py，请核对项目安装。")
    owners = listeners()
    server = None
    if owners:
        if not project_process(owners[0]):
            raise RuntimeError("8501 端口已被其他程序占用，应用无法启动。")
    else:
        env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        command = ([PYTHON, str(LAUNCHER), "--serve"] if desktop else
                   [PYTHON, "-m", "streamlit", "run", str(APP),
                    "--server.address=127.0.0.1", f"--server.port={PORT}", "--server.headless=true"])
        with SERVER_LOG.open("ab") as output:
            server = subprocess.Popen(
                command, cwd=ROOT, env=env, stdin=subprocess.PIPE if desktop else subprocess.DEVNULL,
                stdout=output, stderr=subprocess.STDOUT,
                creationflags=HIDDEN,
            )
        if desktop:
            owned.append(server)

    deadline = time.monotonic() + 30
    while not healthy():
        if cancelled is not None and cancelled.is_set():
            return False
        if server is not None and server.poll() is not None:
            raise RuntimeError("Streamlit 启动失败，请查看运行日志。")
        if time.monotonic() >= deadline:
            raise RuntimeError("等待 8501 端口就绪超时，请查看运行日志。")
        time.sleep(0.4)
    ready = listeners()
    if not ready or not project_process(ready[0]):
        raise RuntimeError("8501 端口返回了其他服务，无法打开应用。")
    logging.info("%s Streamlit listener PID=%s", "Reused" if owners else "Started", ready[0])
    return cancelled is None or not cancelled.is_set()


def open_browser():
    with service_lock():
        ensure_service()
    try:
        os.startfile(URL)
    except OSError as exc:
        raise RuntimeError(f"服务已启动，但无法打开默认浏览器。请访问 {URL}") from exc
    logging.info("Opened browser at %s", URL)


def serve_desktop():
    """Run Streamlit until the desktop parent closes its private control pipe."""
    import asyncio
    # Initialize pandas and its native libraries before Streamlit starts a script thread.
    import pandas  # noqa: F401
    from streamlit.web import bootstrap, cli

    original_on_start = bootstrap._on_server_start

    def on_start(server):
        original_on_start(server)
        loop = asyncio.get_running_loop()

        def await_close():
            sys.stdin.buffer.read(1)
            loop.call_soon_threadsafe(server.stop)

        Thread(target=await_close, daemon=True).start()

    # Streamlit 1.66.1 provides a synchronous bootstrap with this server-ready hook.
    bootstrap._on_server_start = on_start
    cli.main(["run", str(APP), "--server.address=127.0.0.1", f"--server.port={PORT}",
              "--server.headless=true", "--server.fileWatcherType=none"], prog_name="streamlit")


def require_webview2():
    import winreg

    key_name = r"SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for registry_view in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
            try:
                with winreg.OpenKey(hive, key_name, 0, winreg.KEY_READ | registry_view) as key:
                    version, _ = winreg.QueryValueEx(key, "pv")
                    if any(int(part) for part in version.split(".")):
                        logging.info("WebView2 Runtime %s", version)
                        return
            except (OSError, ValueError, AttributeError):
                continue
    raise RuntimeError("找不到 Microsoft Edge WebView2 运行时。请安装 WebView2，或使用桌面上的浏览器备用快捷方式。")


def show_error(action, error):
    if logging.getLogger().handlers:
        logging.error("%s failed", action, exc_info=error)
    detail = str(error) if isinstance(error, RuntimeError) else f"无法{action}应用，请查看日志。"
    ctypes.windll.user32.MessageBoxW(
        None, f"{detail}\n\n启动日志：{LOG_FILE}\n服务日志：{SERVER_LOG}",
        f"{TITLE} · {action}失败", 0x10,
    )


def focus_existing_window():
    user = ctypes.windll.user32
    user.FindWindowW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR)
    user.FindWindowW.restype = wintypes.HWND
    user.IsIconic.argtypes = (wintypes.HWND,)
    user.ShowWindowAsync.argtypes = (wintypes.HWND, ctypes.c_int)
    user.SetForegroundWindow.argtypes = (wintypes.HWND,)
    for _ in range(24):
        handle = user.FindWindowW(None, TITLE)
        if handle:
            if user.IsIconic(handle):
                user.ShowWindowAsync(handle, 9)  # restore minimized window
            user.SetForegroundWindow(handle)
            logging.info("Focused existing desktop window")
            break
        time.sleep(0.25)


def open_desktop():
    with windows_mutex(r"Local\AI-Business-Analyst-Desktop", 0) as acquired:
        if not acquired:
            focus_existing_window()
            return
        _show_desktop()


def _show_desktop():
    try:
        import webview
    except ImportError as exc:
        raise RuntimeError("缺少 PyWebView。请安装 requirements.txt，或使用浏览器备用快捷方式。") from exc
    require_webview2()
    webview.settings["ALLOW_DOWNLOADS"] = True
    webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = False
    window = webview.create_window(
        TITLE, width=1440, height=900, resizable=True, min_size=(720, 520),
        html="""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>正在启动</title>
        <style>body{margin:0;background:#f4f7fb;color:#152746;font:16px "Microsoft YaHei",sans-serif;
        display:grid;place-items:center;min-height:100vh}main{text-align:center}
        h1{font-size:26px}p{color:#4b5d76}</style>
        <main><h1>AI Business Analyst</h1><p role="status">正在连接本地分析服务，请稍候…</p></main></html>""",
    )
    closed = Event()
    initialized = Event()
    owned = []
    window.events.closed += closed.set

    def initialize():
        try:
            with service_lock():
                ready = not closed.is_set() and ensure_service(desktop=True, cancelled=closed, owned=owned)
            if ready:
                window.load_url(URL)
                logging.info("Opened embedded WebView2 at %s", URL)
        except Exception as exc:
            if not closed.is_set():
                show_error("启动", exc)
                window.destroy()
        finally:
            initialized.set()

    try:
        webview.start(initialize, gui="edgechromium", icon=str(ICON))
    finally:
        closed.set()
        initialized.wait(58)
        if owned:
            server, = owned
            server.stdin.close()
            try:
                server.wait(timeout=15)
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError("已请求关闭本次启动的服务，但等待退出超时。可使用桌面停止快捷方式检查。") from exc
            logging.info("Owned Streamlit process exited with code %s", server.returncode)


def stop():
    owned = [pid for pid in listeners() if project_process(pid)]
    if not owned:
        logging.info("No project service to stop.")
        return
    for pid in owned:
        if pid in listeners() and project_process(pid):
            os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 8
    while set(owned).intersection(listeners()):
        if time.monotonic() >= deadline:
            raise RuntimeError("应用服务未在预期时间内停止，请查看运行日志。")
        time.sleep(0.25)
    logging.info("Stopped Streamlit listener(s): %s", owned)


def main():
    mode = sys.argv[1:]
    if mode == ["--serve"]:
        serve_desktop()
        return 0
    stopping = mode == ["--stop"]
    action = "停止" if stopping else "启动"
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(filename=LOG_FILE, encoding="utf-8", level=logging.INFO,
                            format="%(asctime)s %(levelname)s %(message)s")
        logging.info("Action=%s console_attached=%s", action, bool(ctypes.windll.kernel32.GetConsoleWindow()))
        if stopping:
            with service_lock():
                stop()
        elif mode == ["--browser"]:
            open_browser()
        else:
            open_desktop()
    except Exception as exc:
        show_error(action, exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
