#!/usr/bin/python3
"""PandaDive for KDE/X11. Keep screen access opt-in and all input behind review."""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

import engine
import x11
from PyQt6.QtCore import QBuffer, QIODevice, QProcess, QProcessEnvironment, Qt, QTimer
from PyQt6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PyQt6.QtNetwork import QLocalServer, QLocalSocket
from PyQt6.QtWidgets import (
    QApplication,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSystemTrayIcon,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

ICON = Path(__file__).resolve().parents[1] / "docs/panda-hero.png"
RECORDER = ["parec", "--client-name=PandaDive", "--raw", "--format=s16le",
            "--rate=16000", "--channels=1", "--latency-msec=50"]
VOICE_ENV = Path.home() / ".local/share/pandadive-linux/voice-env/bin/python"
TRANSCRIBER = [os.getenv("PANDADIVE_VOICE_PYTHON") or str(VOICE_ENV if VOICE_ENV.is_file()
               else Path(sys.executable)), "-I", "-B", str(Path(__file__).resolve().with_name("transcribe.py"))]
STYLE = """
QWidget { background: #f9faf6; color: #1d3029; font: 14px 'DejaVu Sans'; }
#panel { border: 1px solid #ccd7cf; border-radius: 19px; }
#title { font-size: 20px; font-weight: bold; }
#hint, #info { color: #536b61; font-size: 12px; }
QPushButton, QComboBox { background: #eaf0e9; padding: 8px 12px; border: none; border-radius: 9px; }
QComboBox { padding-right: 22px; }
QComboBox::drop-down { border: none; width: 20px; }

QComboBox QAbstractItemView { background: white; selection-background-color: #d7efe2; selection-color: #19382b; }
QPushButton:hover, QComboBox:hover { background: #d9e7dc; }
QPushButton:focus { color: #006544; }
QPushButton:disabled, QComboBox:disabled { color: #71847b; }
#primary { background: #11664e; color: white; font-weight: bold; padding: 13px 19px; }
#primary:hover { background: #0b503c; }
#voice { padding: 13px 12px; }
QProgressBar { border: none; border-radius: 3px; background: #dfeae3; }
QProgressBar::chunk { border-radius: 3px; background: #198361; }
#stop { background: #fbe4db; color: #a9311b; }
QLineEdit, QTextEdit { background: white; padding: 11px; border: 1px solid #c9d7cd; border-radius: 11px; }
QLineEdit { font-size: 16px; }
QLineEdit:focus { border-color: #269271; }
"""


def label(text, name):
    item = QLabel(text)
    item.setTextFormat(Qt.TextFormat.PlainText)
    item.setObjectName(name)
    return item


def button(text, slot, name=""):
    item = QPushButton(text)
    item.setObjectName(name)
    item.clicked.connect(slot)
    item.setAutoDefault(False)
    return item


def microphone_icon():
    pixmap = QPixmap(36, 36)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(QPen(QColor("#194637"), 3))
    painter.drawRoundedRect(13, 3, 10, 18, 5, 5)
    painter.drawArc(7, 5, 22, 22, 180 * 16, 180 * 16)
    painter.drawLine(18, 27, 18, 33)
    painter.drawLine(12, 33, 24, 33)
    painter.end()
    return QIcon(pixmap)


def row(layout, *widgets):
    line = QHBoxLayout()
    for widget in widgets:
        if widget is None:
            line.addStretch()
        else:
            line.addWidget(widget)
    layout.addLayout(line)


def capture(screen):
    pix = screen.grabWindow(0)
    if pix.isNull() or pix.size() != screen.size() or screen.devicePixelRatio() != 1:
        raise ValueError("Desktop mode needs a single, unscaled X11 monitor capture.")
    return pix


def marked(pix, action):
    result = pix.scaledToWidth(580, Qt.TransformationMode.SmoothTransformation)
    if "x" in action:
        x, y = int(action["x"] * result.width()), int(action["y"] * result.height())
        painter = QPainter(result)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        for color, width in (("white", 5), ("#db3223", 3)):
            painter.setPen(QPen(QColor(color), width))
            painter.drawEllipse(x - 11, y - 11, 22, 22)
        painter.end()
    return result


def describe(action):
    kind = action["kind"]
    if kind == "type":
        return "Type exactly “" + action["text"] + "”"
    if kind == "key":
        return "Press " + " + ".join(action["keys"])
    if kind == "scroll":
        direction = "up" if action["dy"] < 0 else "down"
        return f"Scroll {direction} at the marked point ({abs(action['dy'])} px requested)"
    return kind.replace("_", " ").capitalize() + " at the marked point"


class Picker(QComboBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor("#466856"), 2))
        x, y = self.width() - 15, self.height() // 2
        painter.drawLine(x - 4, y - 2, x, y + 2)
        painter.drawLine(x, y + 2, x + 4, y - 2)


class Panel(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("PandaDive")
        self.setWindowFlags(Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.FramelessWindowHint)
        self.setObjectName("panel")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setFixedWidth(630)
        self.busy = False
        self.voice = ""
        self.recorder: QProcess | None = None
        self.process: QProcess | None = None
        self.work = None
        self.shot = None
        self.bounds = (0, 0, 0, 0)
        self.window = 0
        self.records = engine.load_history()
        self.shortcuts = x11.Shortcuts(self.toggle, self.stop)
        self.tray = QSystemTrayIcon(QIcon(str(ICON)), self)
        self.tray.setToolTip("PandaDive · " + (self.shortcuts.shortcut or "Click to toggle"))
        self.tray.activated.connect(lambda reason: self.toggle()
                                    if reason == QSystemTrayIcon.ActivationReason.Trigger else None)
        if self.tray.isSystemTrayAvailable():
            self.tray.show()
        self.delay = QTimer(self)
        self.delay.setSingleShot(True)
        self.delay.timeout.connect(self.advance)
        self.deadline = QTimer(self)
        self.deadline.setSingleShot(True)
        self.deadline.timeout.connect(lambda: self.finish("Timed out. Task stopped."))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(23, 18, 23, 18)
        layout.setSpacing(13)
        logo = QLabel()
        logo.setPixmap(QPixmap(str(ICON)).scaledToWidth(54, Qt.TransformationMode.SmoothTransformation))
        self.history = button("History", self.show_history)
        self.clear = button("Clear history", self.clear_history)
        self.clear.hide()
        self.hide_button = button("Hide", self.hide)
        self.hide_button.setVisible(self.shortcuts.available or self.tray.isVisible())
        row(layout, logo, label("PandaDive", "title"), None, self.history, self.clear,
            self.hide_button, button("Quit", self.close))
        self.provider = Picker()
        self.provider.addItems(engine.PROVIDERS)
        self.mode = Picker()
        self.mode.addItems(["Chat", "Desktop"])
        self.monitor = Picker()
        self.monitor.setMinimumWidth(264)
        self.refresh()
        row(layout, self.provider, self.mode, self.monitor, None)
        self.preview = QLabel()
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.hide()
        layout.addWidget(self.preview)
        self.output = QTextEdit()
        self.output.setReadOnly(True)
        self.output.setFixedHeight(186)
        self.output.hide()
        layout.addWidget(self.output)
        self.prompt = QLineEdit()
        self.prompt.setMaxLength(4000)
        self.prompt.setPlaceholderText("What can I help you with?")
        self.prompt.returnPressed.connect(self.start)
        self.mic = button("Voice", self.dictate, "voice")
        self.mic.setIcon(microphone_icon())
        self.mic.setToolTip("Speak in English. Sends automatically after a 1.5 second pause.")
        self.send = button("Ask", self.start, "primary")
        self.approve = button("Allow once", self.allow, "primary")
        self.cancel = button("Stop", self.stop, "stop")
        self.approve.hide()
        self.cancel.hide()
        row(layout, self.prompt, self.mic, self.send, self.cancel, self.approve)
        self.level = QProgressBar()
        self.level.setFixedHeight(6)
        self.level.setTextVisible(False)
        self.level.hide()
        layout.addWidget(self.level)
        self.info = label("", "info")
        self.info.setWordWrap(True)
        layout.addWidget(self.info)
        credit = QLabel('<a style="color:#536b61" href="https://github.com/aicodeking/PandaDive">'
                        'PandaDive by AICodeKing</a>')
        credit.setOpenExternalLinks(True)
        credit.setStyleSheet("font-size: 11px;")
        shortcut = self.shortcuts.shortcut or "Shortcuts in use"
        row(layout, label(shortcut, "hint"), None, credit)
        self.mode.currentIndexChanged.connect(self.update_mode)
        self.provider.currentIndexChanged.connect(self.update_mode)
        self.monitor.currentIndexChanged.connect(self.update_mode)
        self.update_mode()
        QApplication.instance().screenAdded.connect(self.refresh)
        QApplication.instance().screenRemoved.connect(self.refresh)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.windowHandle().startSystemMove()

    def closeEvent(self, event):
        self.stop()
        self.shortcuts.close()
        self.tray.hide()
        event.accept()
        QApplication.quit()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            if self.busy:
                self.stop()
            elif self.hide_button.isVisible():
                self.hide()
        else:
            super().keyPressEvent(event)

    def refresh(self):
        if self.busy:
            self.stop()
        self.monitor.clear()
        for screen in QApplication.screens():
            self.monitor.addItem(f"{screen.name()}  ·  {screen.size().width()} × {screen.size().height()}",
                                 screen.name())

    def update_mode(self):
        desktop = self.mode.currentText() == "Desktop"
        self.monitor.setVisible(desktop)
        self.send.setText("Start task" if desktop else "Ask")
        if desktop:
            self.info.setText(f"Shares visible text from {self.monitor.currentData()} with "
                              f"{self.provider.currentText()}. Navigation runs automatically. "
                              "Esc stops the task.")
        else:
            self.info.setText("Chat shares your request and up to six recent chats with this provider.")
        self.fit()

    def fit(self):
        self.layout().activate()
        self.adjustSize()
        bounds = self.screen().availableGeometry()
        self.move(max(bounds.left(), min(self.x(), bounds.right() - self.width())),
                  max(bounds.top(), min(self.y(), bounds.bottom() - self.height())))

    def reveal(self):
        self.show()
        self.fit()
        self.raise_()
        self.activateWindow()
        if not self.busy:
            self.prompt.setFocus()

    def toggle(self):
        if self.busy:
            self.stop()
        elif self.isVisible():
            self.hide()
        else:
            self.reveal()

    def show_history(self):
        show = self.clear.isHidden()
        self.clear.setVisible(show)
        self.history.setText("Back" if show else "History")
        self.output.setVisible(show)
        if show:
            self.output.setPlainText("\n\n".join(
                f"{r['provider']} · {r['mode']}\n{r['goal']}\n{r['reply']}"
                for r in reversed(self.records)) or "No conversations yet.")
        self.fit()

    def clear_history(self):
        if QMessageBox.question(self, "PandaDive", "Delete saved conversations on this device?") == QMessageBox.StandardButton.Yes:
            try:
                engine.save_history([])
                self.records.clear()
                self.output.setPlainText("History cleared.")
            except OSError:
                self.output.setPlainText("Could not delete history.")

    def start(self):
        if self.busy or not self.prompt.text().strip():
            return
        self.goal = self.prompt.text().strip()
        self.service = self.provider.currentText()
        self.desktop = self.mode.currentText() == "Desktop"
        self.command = engine.PROVIDERS[self.service].copy()
        if not shutil.which(self.command[0]):
            self.info.setText(f"{self.service} is missing from PATH.")
            return
        if self.desktop:
            if not all(shutil.which(name) for name in ("tesseract", "xdotool")):
                self.info.setText("Desktop mode needs Tesseract and xdotool.")
                return
            screen = self.monitor.currentData()
            self.apps = engine.launchers(self.goal)
        if not self.begin():
            return
        self.steps = []
        self.stage = "observe"
        self.tray.setToolTip("PandaDive is working · Esc to stop")
        self.output.hide()
        self.clear.hide()
        self.history.setText("History")
        self.mic.hide()
        self.info.setText(f"Waiting for {self.service}…   Esc to stop")
        if self.desktop:
            self.target = screen
            self.hide()
            self.delay.start(450)
        else:
            self.fit()
            self.ask(engine.chat_prompt(self.goal, self.records, self.service))

    def begin(self):
        if not self.shortcuts.grab(self.shortcuts.escape, 0):
            self.info.setText("Cannot reserve Esc for emergency stop. Check X11 shortcuts.")
            return False
        self.busy = True
        for item in (self.provider, self.mode, self.monitor, self.history, self.clear, self.prompt):
            item.setEnabled(False)
        self.send.hide()
        self.hide_button.hide()
        self.cancel.show()
        return True

    def dictate(self):
        if self.busy or not self.begin():
            return
        self.voice = "listening"
        self.original = self.prompt.text()
        self.final_words = ""
        self.mic.hide()
        self.cancel.setText("Cancel")
        self.prompt.setEnabled(True)
        self.prompt.setReadOnly(True)
        self.prompt.setPlaceholderText("Listening…")
        self.level.setValue(0)
        self.level.show()
        self.info.setText("Listening · Pause for 1.5 seconds to send · Esc cancels")
        self.fit()
        self.run(TRANSCRIBER, b"", self.transcribed, 65)
        if not self.voice:
            return
        recorder = QProcess(self)
        self.recorder = recorder

        def forward():
            if self.recorder is None or self.recorder is not recorder or self.process is None:
                return
            raw = bytes(recorder.readAllStandardOutput())
            self.process.write(raw)
            samples = memoryview(raw)[:len(raw) // 2 * 2].cast("h")
            peak = max(map(abs, samples), default=0)
            self.level.setValue(min(100, int(100 * (peak / 16000) ** 0.5)))

        def failed(*_):
            if self.recorder is recorder:
                self.finish("Microphone unavailable. Check parec and the default input device.")

        recorder.readyReadStandardOutput.connect(forward)
        recorder.finished.connect(failed)
        recorder.errorOccurred.connect(failed)
        recorder.start(RECORDER[0], RECORDER[1:])

    def stop_recorder(self):
        if self.recorder is not None:
            recorder, self.recorder = self.recorder, None
            recorder.kill()
            recorder.waitForFinished(1000)
            recorder.deleteLater()
        self.level.hide()

    def voice_updates(self, proc):
        while self.process is not None and self.process is proc and proc.canReadLine():
            try:
                data = json.loads(bytes(proc.readLine()))
                event, words = data["event"], " ".join(data["text"].split())
            except (ValueError, AttributeError, KeyError, TypeError):
                self.finish("Invalid response from local transcription.")
                return
            if event == "partial" and self.voice == "listening":
                self.prompt.setText((self.original.rstrip() + " " + words).lstrip())
            elif event == "end" and self.voice == "listening":
                self.voice = "finalizing"
                self.stop_recorder()
                self.info.setText("Finishing your request…   Esc cancels")
                self.deadline.start(25_000)
            elif event == "final" and self.voice == "finalizing":
                self.final_words = words
                self.voice = "ready"
            elif event == "limit":
                self.finish("One-minute limit reached. Nothing sent. Try a shorter request.")
            elif event == "silence":
                self.finish("No speech detected. Check the default microphone and try again.")
            else:
                self.finish("Unexpected response from local transcription.")

    def transcribed(self, _):
        if self.voice != "ready" or not self.final_words:
            self.finish("No complete speech detected. Nothing sent.")
            return
        draft = (self.original.rstrip() + " " + self.final_words).lstrip()
        if len(draft.encode("utf-16-le")) // 2 > self.prompt.maxLength():
            self.finish("Dictation exceeds the prompt limit. Copy the transcript below.")
            self.output.setPlainText(self.final_words)
            self.output.show()
            self.fit()
            return
        self.finish("Transcribed locally.")
        self.prompt.setText(draft)
        self.start()

    def run(self, args, data, callback, seconds):
        proc = QProcess(self)
        self.process = proc
        proc.setWorkingDirectory(self.work.name if self.work else "/tmp")
        env = QProcessEnvironment.systemEnvironment()
        for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "CODEX_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
            env.remove(key)
        env.insert("OMP_THREAD_LIMIT", "2")
        proc.setProcessEnvironment(env)

        def done(code, status):
            if self.process is None or self.process is not proc:
                return
            if self.voice:
                self.voice_updates(proc)
                if self.process is not proc:
                    return
            proc.deleteLater()
            raw = bytes(proc.readAllStandardOutput())
            self.process = None
            self.deadline.stop()
            if code or status != QProcess.ExitStatus.NormalExit:
                if self.voice:
                    self.finish("Local transcription failed. Check faster-whisper and the cached small.en model.")
                else:
                    self.finish(f"{Path(args[0]).name} exited with status {code}. Check installation and sign-in.")
            else:
                callback(raw.decode("utf-8", "replace"))

        proc.finished.connect(done)
        proc.errorOccurred.connect(lambda error: self.finish(f"Could not start {args[0]}.")
                                   if self.process is proc and error == QProcess.ProcessError.FailedToStart else None)
        streaming = bool(self.voice)
        if streaming:
            proc.readyReadStandardOutput.connect(lambda: self.voice_updates(proc))
        self.deadline.start(seconds * 1000)
        proc.start(args[0], args[1:])
        if not streaming:
            if data:
                proc.write(data)
            proc.closeWriteChannel()

    def ask(self, prompt):
        try:
            self.work = tempfile.TemporaryDirectory(prefix="pandadive-")
        except OSError:
            self.finish("Cannot create private working directory.")
            return
        self.run(self.command, prompt.encode(), self.reply, 120)

    def reply(self, text):
        assert self.work is not None
        self.work.cleanup()
        self.work = None
        text = text.strip()
        if not text or len(text) > 65536:
            self.finish("The provider returned an empty or oversized reply.")
        elif not self.desktop:
            self.finish(text, True)
        else:
            try:
                self.action = engine.parse_action(text)
            except (ValueError, TypeError, RecursionError):
                self.finish("Invalid desktop action. No further input sent.")
                return
            if self.action["kind"] == "answer":
                self.finish(self.action["text"], True)
                return
            kind = self.action["kind"]
            label = ""
            if kind == "open_app" and self.action["name"] not in self.apps:
                self.finish("The requested launcher is unavailable or already opened.")
                return
            if kind in engine.BUTTONS:
                label = engine.click_label(self.action, self.words)
                if not label:
                    self.finish("Could not match that click to visible text. No input sent.")
                    return
                if self.steps and all(self.steps[-1].get(k) == self.action[k] for k in ("kind", "x", "y")):
                    self.finish(f"Stopped before repeating a click on “{label}”.")
                    return
            if not engine.needs_review(self.action, label):
                self.stage = "apply"
                self.delay.start(100)
                return
            self.preview.setPixmap(marked(self.shot, self.action))
            self.preview.show()
            detail = describe(self.action)
            if label:
                detail = detail.replace("at the marked point", f"“{label}”")
                if self.action.get("reason"):
                    detail += "\n" + self.action["reason"]
            self.output.setPlainText(detail)
            self.output.setFixedHeight(108)
            self.output.show()
            self.approve.show()
            self.info.setText(f"Step {len(self.steps) + 1} of {engine.MAX_STEPS} on {self.target} · Esc stops this task")
            # Do not steal keyboard focus from the target just to review an action.
            self.setWindowFlag(Qt.WindowType.WindowDoesNotAcceptFocus, True)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            self.show()
            self.fit()
            self.raise_()

    def allow(self):
        if not self.busy or not self.approve.isVisible():
            return
        self.approve.hide()
        self.hide()
        self.stage = "apply"
        self.delay.start(450)

    def advance(self):
        if not self.busy:
            return
        screen = next((s for s in QApplication.screens() if s.name() == self.target), None)
        if screen is None:
            self.finish("Display disconnected.")
            return
        try:
            shot = capture(screen)
        except ValueError as exc:
            self.finish(str(exc))
            return
        bounds = screen.geometry().getRect()
        if self.stage == "apply":
            if bounds != self.bounds or not self.unchanged(shot):
                self.finish("Screen changed. Input cancelled.")
                return
            if self.shortcuts.held():
                self.finish("A modifier or mouse button is down. Input cancelled.")
                return
            if x11.focus() != self.window:
                self.finish("Window focus changed. Input cancelled.")
                return
            if self.action["kind"] == "open_app":
                path = self.apps.pop(self.action["name"])
                self.run(["gio", "launch", path], b"", self.applied, 6)
            else:
                args, data = engine.input_command(self.action, bounds)
                self.run(args, data, self.applied, 6)
            return
        self.window = x11.focus()
        self.bounds = bounds
        self.shot = shot
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        if not shot.save(buf, "PNG"):
            self.finish("Could not encode display.")
            return
        def plan(tsv):
            self.words = engine.screen_words(tsv, shot.width(), shot.height())
            self.ask(engine.desktop_prompt(self.goal, self.steps, self.words, self.apps))

        self.run(["tesseract", "stdin", "stdout", "--psm", "11", "tsv"], bytes(buf.data()), plan, 25)

    def unchanged(self, shot):
        assert self.shot is not None
        if self.action["kind"] == "open_app":
            return True
        if "x" in self.action:
            x = int(self.action["x"] * shot.width())
            y = int(self.action["y"] * shot.height())
            return self.shot.copy(x - 16, y - 16, 32, 32).toImage() == shot.copy(x - 16, y - 16, 32, 32).toImage()
        return x11.on_screen(self.window, self.bounds)

    def applied(self, _):
        self.steps.append(self.action)
        if len(self.steps) == engine.MAX_STEPS:
            self.finish("Step limit reached. Check the result before continuing.")
            return
        self.stage = "observe"
        self.delay.start(1800 if self.action["kind"] == "open_app" else 650)

    def stop(self):
        if self.busy:
            self.finish("Dictation cancelled." if self.voice else "Stopped. Completed actions remain in place.")

    def finish(self, text, success=False):
        self.busy = False
        self.tray.setToolTip("PandaDive · " + (self.shortcuts.shortcut or "Click to toggle"))
        self.delay.stop()
        self.deadline.stop()
        self.shortcuts.release(self.shortcuts.escape)
        self.stop_recorder()
        if self.process is not None:
            proc, self.process = self.process, None
            proc.kill()
            proc.waitForFinished(1000)
            proc.deleteLater()
        if self.work:
            self.work.cleanup()
            self.work = None
        self.shot = None
        self.setWindowFlag(Qt.WindowType.WindowDoesNotAcceptFocus, False)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, False)
        self.preview.clear()
        self.preview.hide()
        self.approve.hide()
        self.cancel.hide()
        self.send.show()
        self.hide_button.setVisible(self.shortcuts.available or self.tray.isVisible())
        for item in (self.provider, self.mode, self.monitor, self.history, self.clear, self.prompt, self.mic):
            item.setEnabled(True)
        self.mic.show()
        if self.voice:
            self.voice = ""
            self.prompt.setReadOnly(False)
            self.prompt.setPlaceholderText("What can I help you with?")
            self.prompt.setText(self.original)
            self.cancel.setText("Stop")
            self.info.setText(text)
            self.reveal()
            return
        self.output.setFixedHeight(186)
        self.output.show()
        self.output.setPlainText(text)
        self.update_mode()
        if success:
            self.prompt.clear()
            self.records.append({"provider": self.service, "mode": self.mode.currentText(),
                                 "goal": self.goal, "reply": text})
            self.records = self.records[-40:]
            try:
                engine.save_history(self.records)
            except OSError:
                self.info.setText("Could not save conversation history.")
        self.reveal()


def main():
    os.environ["PATH"] = os.pathsep.join([str(Path.home() / ".local/bin"),
                                          str(Path.home() / ".npm-global/bin"), os.environ["PATH"]])
    app = QApplication(sys.argv)
    if app.platformName() != "xcb" or os.environ.get("XDG_SESSION_TYPE") == "wayland":
        sys.exit("PandaDive Linux requires an X11 session.")
    app.setWindowIcon(QIcon(str(ICON)))
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    app.setQuitOnLastWindowClosed(False)
    # A second launch reveals the existing panel instead of competing for hotkeys.
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime:
        sys.exit("Start from your desktop session with XDG_RUNTIME_DIR set.")
    socket = str(Path(runtime) / "pandadive-linux.sock")
    client = QLocalSocket()
    client.connectToServer(socket)
    if client.waitForConnected(500):
        return 0
    server = QLocalServer()
    if not server.listen(socket) and not (QLocalServer.removeServer(socket) and server.listen(socket)):
        sys.exit("Could not start the PandaDive session.")
    panel = Panel()
    print("PandaDive shortcut", panel.shortcuts.shortcut or "unavailable", flush=True)

    def activate():
        server.nextPendingConnection().deleteLater()
        if not panel.busy:
            panel.reveal()

    server.newConnection.connect(activate)
    panel.move(panel.screen().availableGeometry().center() - panel.rect().center())
    if "--hidden" not in sys.argv or not panel.shortcuts.available:
        panel.reveal()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
