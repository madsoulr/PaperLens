#!/usr/bin/env python3
"""
PaperLens: 监控 macOS 剪贴板，对图片进行 OCR 识别后翻译为学术中文
翻译结果显示在置顶半透明悬浮窗中
"""

import hashlib
import io
import objc
import os
import threading
import time

from openai import OpenAI
import easyocr
import numpy as np
from PIL import Image
from AppKit import (
    NSBackingStoreBuffered,
    NSBezierPath,
    NSBorderlessWindowMask,
    NSStatusWindowLevel,
    NSFont,
    NSPanel,
    NSPasteboard,
    NSPasteboardTypePNG,
    NSPasteboardTypeTIFF,
    NSColor,
    NSScreen,
    NSTextView,
    NSView,
    NSWindowCollectionBehaviorCanJoinAllSpaces,
    NSWindowCollectionBehaviorFullScreenAuxiliary,
)
from Foundation import NSMakeRect, NSObject
from PyObjCTools import AppHelper

# 配置（可通过环境变量 DEEPSEEK_API_KEY 覆盖）
DEEPSEEK_API_KEY = os.environ.get(
    "DEEPSEEK_API_KEY",
    "sk-062926b2b08e4542b47a5b9846519fbb",
)
DEEPSEEK_BASE_URL = "https://api.deepseek.com"
CHECK_INTERVAL = 1  # 秒

# 窗口配置
OVERLAY_WIDTH = 380
OVERLAY_HEIGHT = 280
OVERLAY_ALPHA = 0.88
OVERLAY_CORNER_RADIUS = 12

# 全局：避免重复处理同一张图片
_last_image_hash = None
_overlay_controller = None


def get_clipboard_image():
    """从 macOS 剪贴板获取图片，返回 numpy 数组，若无图片则返回 None"""
    pb = NSPasteboard.generalPasteboard()
    available_types = [NSPasteboardTypePNG, NSPasteboardTypeTIFF]

    for pasteboard_type in available_types:
        if pasteboard_type in pb.types():
            data = pb.dataForType_(pasteboard_type)
            if data and data.length() > 0:
                img = Image.open(io.BytesIO(bytes(data)))
                return np.array(img.convert("RGB"))
    return None


def ocr_image(image, reader):
    """使用 EasyOCR 从图片中提取文字"""
    result = reader.readtext(image)
    text_parts = [item[1] for item in result]
    return "\n".join(text_parts).strip() if text_parts else ""


def translate_to_academic_chinese(text):
    """调用 DeepSeek API 将英文翻译为学术中文"""
    if not text.strip():
        return ""

    client = OpenAI(
        api_key=DEEPSEEK_API_KEY,
        base_url=DEEPSEEK_BASE_URL,
    )
    response = client.chat.completions.create(
        model="deepseek-chat",
        messages=[
            {
                "role": "system",
                "content": "你是一位学术翻译专家。请将用户提供的英文文本翻译成规范、严谨的学术中文，保持专业术语准确，句式符合中文学术写作习惯。",
            },
            {"role": "user", "content": text},
        ],
        temperature=0.3,
    )
    return response.choices[0].message.content or ""


class DragHandleView(NSView):
    """顶部拖拽区域"""

    def mouseDown_(self, event):
        win = self.window()
        if win:
            loc = win.convertBaseToScreen_(event.locationInWindow())
            frame = win.frame()
            self._drag_offset = (loc.x - frame.origin.x, loc.y - frame.origin.y)

    def mouseDragged_(self, event):
        if hasattr(self, "_drag_offset"):
            win = self.window()
            if win:
                loc = win.convertBaseToScreen_(event.locationInWindow())
                win.setFrameOrigin_((loc.x - self._drag_offset[0], loc.y - self._drag_offset[1]))


class OverlayView(NSView):
    """半透明圆角背景的 View"""

    def drawRect_(self, rect):
        bg_color = NSColor.colorWithCalibratedRed_green_blue_alpha_(0.12, 0.12, 0.14, OVERLAY_ALPHA)
        bg_color.set()
        bounds = self.bounds()
        path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            bounds, OVERLAY_CORNER_RADIUS, OVERLAY_CORNER_RADIUS
        )
        path.fill()


class OverlayController(NSObject):
    """悬浮窗控制器：创建置顶半透明窗口并更新翻译文本"""

    panel = objc.ivar()
    text_view = objc.ivar()
    reader = objc.ivar()

    def init(self):
        self = objc.super(OverlayController, self).init()
        if self is None:
            return None
        self.panel = None
        self.text_view = None
        self.reader = None
        return self

    def setupOverlay(self):
        """创建悬浮窗"""
        screen = NSScreen.mainScreen()
        frame = screen.visibleFrame()
        x = frame.origin.x + frame.size.width - OVERLAY_WIDTH - 24
        y = frame.origin.y + frame.size.height - OVERLAY_HEIGHT - 24

        content_rect = NSMakeRect(x, y, OVERLAY_WIDTH, OVERLAY_HEIGHT)

        self.panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            content_rect,
            NSBorderlessWindowMask,
            NSBackingStoreBuffered,
            False,
        )
        self.panel.setLevel_(NSStatusWindowLevel)
        self.panel.setAlphaValue_(OVERLAY_ALPHA)
        self.panel.setOpaque_(False)
        self.panel.setBackgroundColor_(NSColor.clearColor())
        self.panel.setHasShadow_(True)
        self.panel.setIgnoresMouseEvents_(False)
        self.panel.setCollectionBehavior_(
            NSWindowCollectionBehaviorCanJoinAllSpaces | NSWindowCollectionBehaviorFullScreenAuxiliary
        )
        self.panel.setHidesOnDeactivate_(False)

        content_view = OverlayView.alloc().initWithFrame_(content_rect)
        content_view.setAutoresizingMask_(18)
        self.panel.setContentView_(content_view)

        # 顶部拖拽条（24pt）
        drag_rect = NSMakeRect(0, OVERLAY_HEIGHT - 32, OVERLAY_WIDTH, 32)
        drag_view = DragHandleView.alloc().initWithFrame_(drag_rect)
        drag_view.setAutoresizingMask_(2 | 16)
        content_view.addSubview_(drag_view)

        # NSTextView 显示翻译
        text_rect = NSMakeRect(16, 16, OVERLAY_WIDTH - 32, OVERLAY_HEIGHT - 48)
        self.text_view = NSTextView.alloc().initWithFrame_(text_rect)
        self.text_view.setBackgroundColor_(NSColor.clearColor())
        self.text_view.setDrawsBackground_(False)
        self.text_view.setEditable_(False)
        self.text_view.setSelectable_(True)
        self.text_view.setRichText_(False)
        self.text_view.setFont_(NSFont.systemFontOfSize_(14))
        self.text_view.setTextColor_(NSColor.whiteColor())
        self.text_view.setAutoresizingMask_(18)
        self.text_view.setString_("等待剪贴板图片...")
        content_view.addSubview_(self.text_view)

        self.panel.orderFrontRegardless()
        return self.panel

    def updateTranslation_(self, text):
        """在主线程中更新翻译文本"""
        if self.text_view and text:
            self.text_view.setString_(str(text))
            self.text_view.setSelectedRange_((0, 0))
            if self.panel:
                self.panel.orderFrontRegardless()


def clipboard_loop(controller):
    """后台线程：监控剪贴板、OCR、翻译，完成后通知主线程更新窗口"""
    global _last_image_hash

    reader = easyocr.Reader(["en"], gpu=False)
    controller.reader = reader

    while True:
        try:
            image = get_clipboard_image()

            if image is not None:
                image_hash = hashlib.md5(image.tobytes()).hexdigest()

                if image_hash != _last_image_hash:
                    _last_image_hash = image_hash

                    controller.performSelectorOnMainThread_withObject_waitUntilDone_(
                        "updateTranslation:", "OCR 识别中...", False
                    )
                    ocr_text = ocr_image(image, reader)
                    if ocr_text:
                        controller.performSelectorOnMainThread_withObject_waitUntilDone_(
                            "updateTranslation:", "翻译中...", False
                        )
                        translated = translate_to_academic_chinese(ocr_text)
                        controller.performSelectorOnMainThread_withObject_waitUntilDone_(
                            "updateTranslation:",
                            translated if translated else "未获取到翻译",
                            False,
                        )
                    else:
                        controller.performSelectorOnMainThread_withObject_waitUntilDone_(
                            "updateTranslation:", "未识别到文字", False
                        )

        except Exception as e:
            controller.performSelectorOnMainThread_withObject_waitUntilDone_(
                "updateTranslation:",
                f"错误: {e}",
                False,
            )

        time.sleep(CHECK_INTERVAL)


def main():
    global _overlay_controller

    print("PaperLens 已启动，正在加载 OCR 模型...")

    _overlay_controller = OverlayController.alloc().init()
    _overlay_controller.setupOverlay()
    print("悬浮窗已显示，正在监控剪贴板... (Cmd+Q 退出)")

    t = threading.Thread(target=clipboard_loop, args=(_overlay_controller,), daemon=True)
    t.start()

    AppHelper.runEventLoop()


if __name__ == "__main__":
    main()
