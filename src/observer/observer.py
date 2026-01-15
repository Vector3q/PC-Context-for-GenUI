from __future__ import annotations

import sys
import time
from typing import List, Optional, Dict, Any, Tuple

import win32api
import win32con
import win32gui
import config
import os
from shapely.geometry import box

def _get_global_bounds() -> tuple[float, float, float, float]:
    if sys.platform == "win32":  
        
        min_x = min_y = float("inf")
        max_x = max_y = -float("inf")

        monitor_info = win32api.EnumDisplayMonitors()

        for monitor in monitor_info:
            rect = monitor[2]
            left, top, right, bottom = rect
            
            min_x = min(min_x, left)
            min_y = min(min_y, top)
            max_x = max(max_x, right)
            max_y = max(max_y, bottom)
            
        return min_x, min_y, max_x, max_y

def _get_visible_windows() -> List[tuple[dict, float]]:
    _, _, _, gmax_y = _get_global_bounds()

    def _enum_windows_callback(hwnd, windows):
        if not win32gui.IsWindowVisible(hwnd):
            return True 
        class_name = win32gui.GetClassName(hwnd)
        window_title = win32gui.GetWindowText(hwnd)

        if class_name in ("Progman", "WorkerW") or not window_title:
            return True
        rect = win32gui.GetWindowRect(hwnd)
        left, top, right, bottom = rect
        width = right - left
        height = bottom - top

        if width <= 0 or height <= 0:
            return True 

        info = {
            "WindowName": window_title,
            "WindowBounds": {
                "X": left,
                "Y": top,
                "Width": width,
                "Height": height
            }
        }

        inv_y = gmax_y - top - height
        poly = box(left, inv_y, right, inv_y + height)

        if not poly.is_empty:
            # 在Windows中，窗口可见性计算更复杂，这里简化处理
            # 实际应用中可能需要考虑Z-order和遮挡关系
            ratio = 1.0  # 假设窗口完全可见
            windows.append((info, ratio))

        return True

    visible_windows = []
    win32gui.EnumWindows(_enum_windows_callback, visible_windows)
    return visible_windows

def _is_app_visible(names: Iterable[str]) -> bool:
    target_names = {n.lower() for n in names}
    visible_found = [False]

    def callback(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
            return True

        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            proc_name = psutil.Process(pid).name().lower()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return True

        if proc_name in target_names:
            rect = win32gui.GetWindowRect(hwnd)
            if rect[2] > rect[0] and rect[3] > rect[1]:
                visible_found[0] = True
                return False

        return True

    win32gui.EnumWindows(callback, None)
    return visible_found[0]

class ScreenCaptureActor: 
    _CAPTURE_FPS: int = 10
    _DEBOUNCE_SEC: int = 2
    _MON_START: int = 1

    def __init__(
        self,
        model_name: str = config.model_name,
        screenshots_dir: str = config.cache_screenshots_dir,
        skip_when_visible: Optional[str | list[str]] = None,
        transcription_prompt: Optional[str] = None,
        summary_prompt: Optional[str] = None,
        history_k: int = 10,
        debug: bool = False,
        api_key: str | None = None,
        api_base: str | None = None,
    ) -> None:
        self.screens_dir = os.path.abspath(os.path.expanduser(screenshots_dir))
        os.makedirs(self.screens_dir, exist_ok=True)

        self._guard = {skip_when_visible} if isinstance(skip_when_visible, str) else set(skip_when_visible or [])
        self.transcription_prompt = transcription_prompt or TRANSCRIPTION_PROMPT
        self.summary_prompt = summary_prompt or SUMMARY_PROMPT
        self.model_name = model_name

        self.debug = debug

        self._frames: Dict[int, Any] = {}
        self._frame_lock = asyncio.Lock()

        self._history: deque[str] = deque(maxlen=max(0, history_k))
        self._pending_event: Optional[dict] = None
        self._debounce_handle: Optional[asyncio.TimerHandle] = None
        self.client = AsyncOpenAI(
            # try the class, then the env for screen, then the env for gum
            base_url=api_base or os.getenv("SCREEN_LM_API_BASE") or os.getenv("GUM_LM_API_BASE"), 

            # try the class, then the env for screen, then the env for GUM, then none
            api_key=api_key or os.getenv("SCREEN_LM_API_KEY") or os.getenv("GUM_LM_API_KEY") or os.getenv("OPENAI_API_KEY") or "None"
        )
        pass