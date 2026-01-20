from __future__ import annotations

import base64
import logging
import sys
import time
from collections import deque
from typing import List, Optional, Dict, Any, Tuple

import asyncio

# — Third-party —
import mss
import win32api
import win32con
import win32gui
import config
import os
from shapely.geometry import box
from shapely.ops import unary_union
from PIL import Image

from openai import AsyncOpenAI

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

    @staticmethod
    def _mon_for(x: float, y: float, mons: list[dict]) -> Optional[int]:
        """Find which monitor contains the given coordinates.
        
        Args:
            x (float): X coordinate.
            y (float): Y coordinate.
            mons (list[dict]): List of monitor information dictionaries.
            
        Returns:
            Optional[int]: Monitor index if found, None otherwise.
        """
        for idx, m in enumerate(mons, 1):
            if m["left"] <= x < m["left"] + m["width"] and m["top"] <= y < m["top"] + m["height"]:
                return idx
        return None

    @staticmethod
    def _encode_image(img_path: str) -> str:
        """Encode an image file as base64.
        
        Args:
            img_path (str): Path to the image file.
            
        Returns:
            str: Base64 encoded image data.
        """
        with open(img_path, "rb") as fh:
            return base64.b64encode(fh.read()).decode()

    async def _call_gpt_vision(self, prompt: str, img_paths: list[str]) -> str:
        """Call GPT Vision API to analyze images.
        
        Args:
            prompt (str): Prompt to guide the analysis.
            img_paths (list[str]): List of image paths to analyze.
            
        Returns:
            str: GPT's analysis of the images.
        """
        content = [
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{encoded}"},
            }
            for encoded in (await asyncio.gather(
                *[asyncio.to_thread(self._encode_image, p) for p in img_paths]
            ))
        ]
        content.append({"type": "text", "text": prompt})

        rsp = await self.client.chat.completions.create(
            model=self.model_name,
            messages=[{"role": "user", "content": content}],
            response_format={"type": "text"},
        )
        return rsp.choices[0].message.content
    
    async def _save_frame(self, frame, tag: str) -> str:
        """Save a frame as a JPEG image.
        
        Args:
            frame: Frame data to save.
            tag (str): Tag to include in the filename.
            
        Returns:
            str: Path to the saved image.
        """
        ts   = f"{time.time():.5f}"
        path = os.path.join(self.screens_dir, f"{ts}_{tag}.jpg")
        await asyncio.to_thread(
            Image.frombytes("RGB", (frame.width, frame.height), frame.rgb).save,
            path,
            "JPEG",
            quality=70,
        )
        return path
    
    async def _process_and_emit(self, before_path: str, after_path: str) -> None:
        """Process screenshots and emit an update.
        
        Args:
            before_path (str): Path to the "before" screenshot.
            after_path (str | None): Path to the "after" screenshot, if any.
        """
        # chronology: append 'before' first (history order == real order)
        self._history.append(before_path)
        prev_paths = list(self._history)

        # async OpenAI calls
        try:
            transcription = await self._call_gpt_vision(self.transcription_prompt, [before_path, after_path])
        except Exception as exc:                                        # pragma: no cover
            transcription = f"[transcription failed: {exc}]"

        prev_paths.append(before_path)
        prev_paths.append(after_path)
        try:
            summary = await self._call_gpt_vision(self.summary_prompt, prev_paths)
        except Exception as exc:                                    # pragma: no cover
            summary = f"[summary failed: {exc}]"

        txt = (transcription + summary).strip()
        await self.update_queue.put(Update(content=txt, content_type="input_text"))
    
    def _skip(self) -> bool:
        """Check if capture should be skipped based on visible applications.
        
        Returns:
            bool: True if capture should be skipped, False otherwise.
        """
        return _is_app_visible(self._guard) if self._guard else False

    async def _worker(self) -> None:     
        log = logging.getLogger("Screen")
        if self.debug:
            logging.basicConfig(level=logging.INFO, format="%(asctime)s [Screen] %(message)s", datefmt="%H:%M:%S")
        else:
            log.addHandler(logging.NullHandler())
            log.propagate = False

        CAP_FPS  = self._CAPTURE_FPS
        DEBOUNCE = self._DEBOUNCE_SEC

        loop = asyncio.get_running_loop()

        with mss.mss() as sct:
            mons = sct.monitors[self._MON_START:]

            # ---- mouse callbacks (pynput is sync → schedule into loop) ----
            def schedule_event(x: float, y: float, typ: str):
                asyncio.run_coroutine_threadsafe(mouse_event(x, y, typ), loop)
        pass