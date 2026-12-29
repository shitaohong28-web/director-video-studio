"""Director Video Studio for macOS. Reuse the desktop RPC, history, permits and review files."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import tempfile
import threading

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import studio_agent as agent
import studio_agent_preview as permit
import studio_clients as clients
import studio_desktop as desk
import studio_mac_runtime as mac


def _result(value):
    if "error" in value:
        raise ValueError(value.get("message") or value["error"])
    return value


def demo(workspace):
    tools = clients.check_bridge(workspace)
    task = _result(desk.project(workspace, dict(action="sample", target=40, option="A")))
    proof = clients.verify_run(workspace, task["run_id"])
    if (task.get("status") != "PROPOSALS_READY" or len(task["options"]) != 2
            or proof["status"] != "RECEIPT_MATCH" or proof["summary_match"] is not True
            or task["media_rendered"] is not False or task["native_reviewer"] != "NOT_RUN"):
        raise ValueError("示例或回执未通过。")
    return dict(status="MAC_TEXT_READY", tools=tools, task=task, verification=proof["status"])


def environment(workspace, *, probe_media=False):
    """Installation plans describe choices. Only a verified local probe can report readiness."""
    site = workspace.parent
    config = site / "preview.json"
    registered = os.path.lexists(config)
    initial = "NOT_CHECKED" if registered else "NOT_CONFIGURED"
    features = {"text": "READY", "preview": initial, "speech": initial}
    result = {"tools": clients.check_bridge(workspace), "status": "TEXT_READY",
              "isolation": "NOT_RUN", "features": features}
    if probe_media and registered:
        manifest = mac.verify(config)
        proof = mac.verify_isolation(site, manifest)
        result["memory"] = proof.get("memory")
        result.update(status="MEDIA_READY", isolation="PASS")
        features["preview"] = "READY"
        features["speech"] = "READY" if "model_sha256" in manifest else "NOT_CONFIGURED"
    if not probe_media:
        result["install_options"] = {"preview": mac.inspect_setup(site),
                                     "speech": mac.inspect_setup(site, speech=True)}
    return result


def environment_message(result):
    flags = result["features"]
    intro = f"已连通 {len(result['tools'])} 个工具。文字选段已就绪。"
    if flags["preview"] != "READY":
        return intro + "要生成 MP4，请配置试剪。没有字幕可直接选「配置自动字幕」。"
    return intro + "试剪隔离自检通过。" + ("自动字幕已就绪。" if flags["speech"] == "READY"
                                          else "自动字幕尚未配置，可导入 SRT。")


def previous(task):
    if task.get("status") != "PROPOSALS_READY":
        raise ValueError("请先生成可用的 A / B 方案。")
    return {k: task[k] for k in ("source_name", "run_id")}


def open_output(workspace, result, key):
    """Re-read a verified local result. No network URLs or arbitrary shell commands."""
    auth = clients.verify_run(workspace, result["run_id"])
    if auth["status"] != "RECEIPT_MATCH" or auth["summary_match"] is not True:
        raise ValueError("任务回执未通过核对。")
    task = auth["summary"]
    if task["outputs"].get(key) != result["outputs"].get(key):
        raise ValueError("任务内容发生变化，请打开记录核对。")
    path = permit._local(workspace / task["outputs"][key])
    if not path.is_relative_to(workspace / "runs" / result["run_id"]):
        raise ValueError("输出位置已改变。")
    return path


def listen_file(site, speech):
    path = permit._local(speech["listen"])
    if (path.parent.parent != site / "transcripts" or path.name != "listen-" + permit._sha(path)[:12] + ".html"
            or path.parent / "transcript.srt" != Path(speech["archive"])):
        raise ValueError("核听页与当前字幕不一致，请保留旧稿并重新识别。")
    return path


def _open(path):
    if sys.platform != "darwin":
        raise ValueError("此入口仅在 Mac 上打开文件。")
    path = Path(path)
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("文件位置已改变。")
    if not path.is_dir() and path.suffix not in (".html", ".mp4", ".srt"):
        raise ValueError("请选择工作室的输出文件。")
    subprocess.run(["/usr/bin/open", str(path)], check=True, timeout=15)


def _task_summary(task):
    if task.get("status") == "TIMECODES_REQUIRED":
        return "原稿可分析。请导入带时间码的 SRT 或 JSON 再试剪。"
    if task.get("status") != "PROPOSALS_READY":
        return "当前稿件不足以生成两版，请核对时间码或增加素材。"
    return "     ".join(f"{opt['option']} 版   {opt['estimated_duration_sec']:.1f} 秒 · "
                       f"{opt['keep_count']} 段 · 复听 {opt['relisten_count']} 处" for opt in task["options"])


def _smoke():
    """Real synthetic trial on the Mac host. No model, download, GUI approval or FINAL."""
    mac._darwin()
    from studio_mac_guard import run
    # Every media operation shares the same heavy.lock, even in a temporary trial.
    parent = mac.sites_root()
    with tempfile.TemporaryDirectory(prefix="Director Mac ", dir=parent) as tmp:
        site = Path(tmp).resolve()
        workspace = mac.workspace(site)
        result = demo(workspace)
        plan = mac.inspect_setup(site)
        if plan["formulas"] or plan["intel_bytes"]:
            raise ValueError("请先配置试剪组件。自检不会安装软件。")
        setup = mac.install(site, plan, confirmed=True, offline=True)
        manifest = mac.verify(site / "preview.json")
        fixture = site / "synthetic"
        fixture.mkdir()
        proof = run(site, manifest, fixture, "fixture")
        if proof.get("status") != "PASS":
            raise ValueError(proof.get("worker_error", "MAC_FIXTURE_FAILED"))
        # Fixed, synthetic input in a temporary site. No user file and no model can enter this path.
        request = dict(action="preview", **previous(result["task"]), option="A",
                       media=str(fixture / "sample.mp4"), rights=True, timing=True)
        view = _result(desk.project(workspace, request))
        verify = clients.verify_run(workspace, view["run_id"])
        if (view.get("status") != "DRAFT_ONLY" or view["final"] is not False
                or view["technical_review"]["human_review_required"] is not True
                or view["human_approval"] is not False or view["acl_cleanup"] != "NO_GRANTS"
                or verify["status"] != "RECEIPT_MATCH"
                or not open_output(workspace, view, "review_html").is_file()):
            raise ValueError("MAC_PREVIEW_NOT_VERIFIED")
        from studio_mac_timeline import save
        timeline = save(workspace, view)
        if not all((timeline / name).is_file() for name in ("Interview.fcpxml", "Interview.srt")):
            raise ValueError("MAC_TIMELINE_NOT_VERIFIED")
        return {"status": "MAC_SMOKE_PASS", "text": result["status"], "setup": setup, "timeline": "FCPXML_SRT",
                "frames": view["frames"], "technical_review": view["technical_review"],
                "receipt": verify["status"], "synthetic_only": True, "final": False}


class Session:
    """Invalidate a stale plan before any operation can ask for a new preview."""
    def __init__(self, workspace):
        self.root = workspace
        self.site = workspace.parent
        self.task = self.view = self.speech = None
        self.source = self.movie = self.label = None
        self.sample = False

    def reset(self, *, source=False):
        self.task = self.view = None
        if source:
            self.speech = self.movie = self.source = self.label = None
            self.sample = False

    def accept(self, task, *, sample=False):
        _result(task)
        self.view = None
        self.task = task
        self.sample = sample
        if "source_name" in task:
            self.source = self.root / "inbox" / task["source_name"]
        if "speech" in task:
            self.speech = task["speech"]
            if self.movie:
                self.label = self.movie.name + "  ·  自动字幕"

    def preview_request(self, option, *, rights=False, timing=False):
        if not self.task or not self.movie or self.sample or option not in ("A", "B"):
            raise ValueError("请使用已授权的原片，并用对应字幕生成选段。虚构示例仅用于比较。")
        req = dict(action="preview", **previous(self.task), option=option,
                   media=str(self.movie), rights=rights is True, timing=timing is True)
        if self.speech:
            req["asr_source"] = self.speech["source_sha256"]
        return req


BG, CARD, INK, SUB, ACCENT, NIGHT = "#f5f4ef", "#ffffff", "#133936", "#486760", "#006454", "#103634"
FIELDS = ("环境配置", "访谈选段", "试剪与审片", "接入 Agent")


class Window:
    def __init__(self, root, site):
        import tkinter as tk
        from tkinter import ttk, filedialog, messagebox, simpledialog
        self.tk, self.ttk = tk, ttk
        self.dialog, self.msg, self.ask = filedialog, messagebox, simpledialog
        self.window = root
        self.state = Session(mac.workspace(site))
        self.bus = queue.Queue()
        self.busy = False
        self.page = 1
        self.duration = tk.StringVar(root, "180")
        self.topic = tk.StringVar(root)
        self.language = tk.StringVar(root, "auto")
        self.option = tk.StringVar(root, "A")
        self.receipt = tk.StringVar(root)
        self.note = tk.StringVar(root, "所有工作文件保留在本机。可以先试用 48 秒的《河边记录》。")
        self.font = "PingFang SC" if sys.platform == "darwin" else "Microsoft YaHei UI"
        self.duration.trace_add("write", self.invalidate)
        self.topic.trace_add("write", self.invalidate)
        root.title("Director Video Studio   ·   Mac")
        root.geometry("1030x718")
        root.minsize(780, 540)
        root.configure(bg=BG)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.columnconfigure(1, weight=1)
        root.rowconfigure(0, weight=1)
        side = tk.Frame(root, bg=NIGHT, width=194)
        side.grid(row=0, column=0, sticky="nsew")
        side.pack_propagate(False)
        self.label(side, "▶  Director", 21, "#edffd2", True, pad=(26, 1))
        self.label(side, "     VIDEO STUDIO", 10, "#b0d6c7", True, pad=(0, 32))
        self.nav = []
        for index, title in enumerate(FIELDS):
            item = tk.Label(side, text=f"0{index+1}    {title}", fg="#dcf2e8", bg=NIGHT,
                            font=(self.font, 13, "bold"), padx=20, pady=13,
                            anchor="w", takefocus=True, cursor="hand2")
            self.connect(item, lambda i=index: self.show(i))
            item.pack(fill="x", padx=10, pady=2)
            self.nav.append(item)
        self.brand = tk.Label(side, bg=NIGHT, fg="#c5ebd8", font=(self.font, 11),
                              justify="left", anchor="w", padx=22, pady=25)
        self.brand.pack(side="bottom", fill="x")
        self.right = tk.Frame(root, bg=BG)
        self.right.grid(row=0, column=1, sticky="nsew")
        self.status = tk.Label(self.right, textvariable=self.note, font=(self.font, 12),
                               fg=INK, bg="#e1eee6", justify="left", padx=22, pady=11, anchor="w")
        self.status.pack(side="bottom", fill="x")
        self.scroll = ttk.Scrollbar(self.right)
        self.scroll.pack(side="right", fill="y")
        self.canvas = tk.Canvas(self.right, bg=BG, highlightthickness=0, yscrollcommand=self.scroll.set)
        self.scroll.configure(command=self.canvas.yview)
        self.canvas.pack(fill="both", expand=True)
        self.body = tk.Frame(self.canvas, bg=BG)
        self.anchor = self.canvas.create_window((0, 0), window=self.body, anchor="nw")
        self.body.bind("<Configure>", lambda _: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", self.resize)
        root.bind("<MouseWheel>", self.wheel)
        root.bind("<Command-o>" if sys.platform == "darwin" else "<Control-o>", lambda _: self.pick_text())
        self.show(self.page)

    def wheel(self, event):
        if event.delta and self.body.winfo_reqheight() > self.canvas.winfo_height():
            self.canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")

    def resize(self, event):
        self.canvas.itemconfigure(self.anchor, width=event.width)
        self.status.configure(wraplength=max(260, event.width-45))
        for widget in self.body.winfo_children():
            for label in [widget, *widget.winfo_children()]:
                if getattr(label, "flex", False):
                    label.configure(wraplength=max(275, event.width-110))

    def close(self):
        if self.busy:
            self.note.set("请等当前操作结束后再退出，以便保存工作和回收媒体权限。")
            return
        self.window.destroy()

    def invalidate(self, *_):
        if self.state.task and not self.busy:
            self.state.reset()
            self.note.set("选段条件已改动，请重新生成。之前的版本仍在记录里。")
            if self.page == 1 and getattr(self, "summary", None) and self.summary.winfo_exists():
                self.summary.configure(text="条件已更新，等待重新选段。")
            for button in getattr(self, "result_buttons", []):
                if button.winfo_exists():
                    button.pack_forget()

    def connect(self, item, callback):
        def trigger(_):
            if not self.busy:
                try:
                    callback()
                except Exception as exc:
                    self.report(exc)
            return "break"
        for key in ("<Button-1>", "<Return>", "<space>"):
            item.bind(key, trigger)
        item.configure(highlightthickness=2, highlightbackground=item.cget("bg"), highlightcolor="#81b035")

    def label(self, parent, text, size=12, color=SUB, bold=False, pad=(4, 4)):
        label = self.tk.Label(parent, text=text, font=(self.font, size, "bold" if bold else "normal"),
                              fg=color, bg=parent.cget("bg"), anchor="w", justify="left",
                              padx=26 if parent is getattr(self, "body", None) else 22,
                              wraplength=max(430, self.canvas.winfo_width()-110) if hasattr(self, "canvas") else 156)
        label.flex = True
        label.pack(fill="x", pady=pad)
        return label

    def card(self, title, description=""):
        frame = self.tk.Frame(self.body, bg=CARD, padx=1, pady=12)
        frame.pack(fill="x", padx=26, pady=7)
        self.label(frame, title, 15, INK, True)
        if description:
            self.label(frame, description)
        return frame

    def row(self, parent):
        frame = self.tk.Frame(parent, bg=parent.cget("bg"))
        frame.pack(fill="x", padx=20, pady=5)
        return frame

    def button(self, row, text, fn, primary=False):
        bg = ACCENT if primary else "#e5f0eb"
        el = self.tk.Label(row, text=text, font=(self.font, 12, "bold"), bg=bg, takefocus=True,
                           fg="white" if primary else ACCENT, padx=13, pady=8, cursor="hand2")
        self.connect(el, fn)
        el.pack(side="left", padx=(0, 8))
        return el

    def entry(self, row, title, variable, width=10):
        self.tk.Label(row, text=title, font=(self.font, 12), bg=CARD, fg=SUB).pack(side="left", padx=(0, 8))
        field = self.ttk.Entry(row, textvariable=variable, width=width, font=(self.font, 13))
        field.pack(side="left", fill="x", expand=width > 20, ipady=3)
        self.edits.append(field)

    def show(self, number):
        if self.busy:
            return
        self.page, self.edits, self.result_buttons = number, [], []
        for i, nav in enumerate(self.nav):
            color = "#23534b" if i == number else NIGHT
            nav.configure(bg=color, highlightbackground=color, fg="#dcff74" if i == number else "#dcf2e8")
        for item in self.body.winfo_children():
            item.destroy()
        self.canvas.yview_moveto(0)
        space = shutil.disk_usage(self.state.site).free
        minutes = max(0, min(180, (space-64*1024**2)//(32000*60)))
        self.brand.configure(text=f"本机可用  {space/1024**3:.1f} GiB\n转录空间约 {minutes} 分钟\n\nmacOS   /   R22")
        titles = ["准备这台 Mac", "同一段访谈，两种剪法", "听清剪口前后发生了什么", "让助手调用本机工作室"]
        self.label(self.body, titles[number], 22, INK, True, (23, 2))
        (self.setup, self.editor, self.review, self.agents)[number]()

    def report(self, exc):
        if isinstance(exc, agent.Refused):
            message = exc.result.get("message", "输入未通过核对。")
        elif isinstance(exc, subprocess.SubprocessError):
            message = "本机工具未完成。请检查终端的安装信息、可用空间和网络，再点击“检查环境”。"
        elif isinstance(exc, (ValueError, OSError)) and str(exc):
            message = str(exc)[:220]
        else:
            message = "本次操作未完成。请检查环境和文件，原片未改动。"
        self.note.set(message)

    def work(self, label, call, done):
        if self.busy:
            return
        self.note.set(label)
        self.busy = True
        for field in self.edits:
            field.configure(state="disabled")
        def job():
            try:
                self.bus.put((True, call()))
            except Exception as exc:
                self.bus.put((False, exc))
        def tick():
            try:
                ok, value = self.bus.get_nowait()
            except queue.Empty:
                self.window.after(80, tick)
                return
            self.busy = False
            for field in self.edits:
                field.configure(state="normal")
            try:
                if ok:
                    done(value)
                else:
                    self.report(value)
            except Exception as exc:
                self.report(exc)
        threading.Thread(target=job, daemon=False).start()
        self.window.after(80, tick)

    def setup(self):
        self.label(self.body, "文字功能随工作室提供。视频和识别组件可分别配置。")
        ready = (self.state.site / "preview.json").is_file()
        c = self.card("文字选段已启用", "字幕导入、A / B 比较和本机 Agent 工具可直接使用。")
        r = self.row(c)
        self.button(r, "检查环境", self.check, True)
        self.button(r, "试用示例", self.example)
        help_text = ("使用独立的 Intel FFmpeg，试剪可免装 Homebrew。" if mac.intel() else
                     "需要 Homebrew 的 ffmpeg-full，包含硬字幕和 H.264 编码。")
        c = self.card("原声 MP4 试剪", "已有登记，使用前会重新核对工具。" if ready else help_text)
        r = self.row(c)
        self.button(r, "配置试剪", lambda: self.configure(False), True)
        if not mac.intel():
            self.button(r, "Homebrew 官网", self.brew)
        asr_help = ("使用 Intel 语音组件，无需编译或安装 Homebrew。" if mac.intel() else
                    "使用本机 whisper.cpp 和 small 模型。")
        c = self.card("从音视频识别对白", asr_help + "选择已有模型可避免重复下载。")
        r = self.row(c)
        self.button(r, "配置自动字幕", lambda: self.configure(True))
        self.button(r, "使用已有模型", lambda: self.configure(True, local=True))
        self.label(self.body, "媒体启动前核验隔离。系统不支持时仍可做文字选段。网站、原片和账号不会发给模型。")

    def brew(self):
        if self.msg.askyesno("打开网站", "打开 Homebrew 官方安装说明？请自行核对系统权限和条款。"):
            subprocess.run(["/usr/bin/open", "https://brew.sh/"], check=True)

    def offer_brew(self):
        if mac.intel():
            self.note.set("Intel 的试剪和自动字幕无需 Homebrew。请重新检查本机环境。")
            return
        note = ("需要 Homebrew 安装视频工具。下载官方 " + mac.BREW_RELEASE
                + " 安装包（约 157 MiB），校验文件和系统签名后打开？"
                "这会打开系统安装器，需要你本人确认权限与条款。工作室不会索要密码。")
        if not self.msg.askyesno("准备 Homebrew", note):
            self.note.set("未下载 Homebrew。你仍可导入文字稿、比较剪法。")
            return
        def launch(pkg):
            subprocess.run(["/usr/bin/open", str(pkg)], check=True, timeout=15)
            self.note.set("请在系统安装器完成 Homebrew 安装，再点一次需要的配置按钮。")
        self.work("正在下载并核验 Homebrew 官方安装包…",
                  lambda: mac.brew_installer(self.state.site, confirmed=True), launch)

    def check(self):
        self.work("正在核对本机工具、登记文件和隔离状态…",
                  lambda: environment(self.state.root, probe_media=True),
                  lambda result: self.note.set(environment_message(result)))

    def configure(self, speech, local=False):
        site = self.state.site
        model = self.dialog.askopenfilename(title="选择 ggml-small.bin") if local else None
        if local and not model:
            return
        plan = mac.inspect_setup(site, speech)
        if not plan["sandbox_present"]:
            raise ValueError("本机缺少系统隔离工具。请使用文字选段。")
        if plan["formulas"] and not plan["brew_found"]:
            self.offer_brew()
            return
        parts = ["将核对本机程序并测试断网隔离。"]
        if plan["intel_bytes"]:
            parts.append("从 evermeet.cx 下载 Intel 版 FFmpeg 和 ffprobe 9.1，约 53 MB。"
                         "核对压缩包与程序摘要后保存在工作室目录，不改系统设置。")
        if plan["formulas"]:
            parts.append("通过 Homebrew 安装 " + "、".join(plan["formulas"]) + " 和所需依赖。下载量取决于本机。")
        if plan["library_bytes"]:
            parts.append("从 GitHub 的 whisper.cpp 官方发布包下载约 51 MiB 的 Intel 语音组件，仅保存在工作室目录。")
        if speech and plan["model_bytes"]:
            parts.append("从本机复制所选模型。" if local else "从 Hugging Face 下载 Whisper small 模型，约 465 MiB。")
        if not speech and (site / "preview.json").is_file():
            parts.append("只登记视频工具会停用当前语音入口，模型和旧设置保留。要继续识别，请改用「配置自动字幕」。")
        if not self.msg.askyesno("确认本次环境配置", "\n\n".join(parts), default="no"):
            return
        self.work("正在安装或核验组件，终端显示下载进度…",
                  lambda: mac.install(site, plan, confirmed=True, model=model),
                  lambda _: (self.show(0), self.note.set("配置完成。请到「访谈选段」导入素材。")))

    def editor(self):
        self.label(self.body, "导入字幕或识别原片。留空主题，工作室会从多段原话中推荐方向。")
        s = self.state
        name = "河边记录 · 虚构练习" if s.sample else s.label or (s.source.name if s.source else "还未选择文字稿")
        c = self.card("访谈素材", name)
        r = self.row(c)
        self.button(r, "选择字幕", self.pick_text, True)
        self.button(r, "使用示例", self.example)
        r = self.row(c)
        self.button(r, "从音视频识别", self.transcribe)
        self.ttk.Combobox(r, state="readonly", textvariable=self.language, width=6,
                          values=("auto", "zh", "en", "ja", "ko", "fr", "es", "de")).pack(side="left")
        if s.speech:
            self.button(r, "核听原话", lambda: _open(listen_file(s.site, s.speech)))
        c = self.card("选段条件")
        self.entry(self.row(c), "剪辑主题", self.topic, 32)
        r = self.row(c)
        self.entry(r, "目标秒数", self.duration, 7)
        self.button(r, "生成 A / B 方案", self.plan, True)
        c = self.card("选段结果")
        self.summary = self.label(c, _task_summary(s.task) if s.task else "生成后可以逐段比较时长、原话和复听点。")
        if s.task and s.task["status"] == "PROPOSALS_READY":
            r = self.row(c)
            self.result_buttons.append(self.button(r, "比较两版", lambda: self.open_file(s.task, "compare_html"), True))
            if not s.sample:
                self.result_buttons.append(self.button(r, "选择试剪版本  →", lambda: self.show(2)))
                if s.source.suffix == ".srt":
                    self.result_buttons.append(self.button(r, "修订字幕", self.revise))

    def open_file(self, task, key):
        self.work("正在核对任务和文件…", lambda: open_output(self.state.root, task, key),
                  lambda path: (_open(path), self.note.set("已打开本机文件。")))

    def pick_text(self):
        if self.busy:
            return
        path = self.dialog.askopenfilename(title="选择 UTF-8 文字稿", filetypes=[("字幕和转录", "*.srt *.json *.txt")])
        if path:
            self.state.reset(source=True)
            self.state.source = Path(path)
            self.state.label = self.state.source.name
            self.note.set("可以按原稿中的用词填写主题，或留空自动选题。")
            self.show(1)

    def example(self):
        self.state.reset(source=True)
        self.topic.set("")
        self.duration.set("40")
        self.state.sample = True
        self.show(1)
        self.plan()

    def parameters(self):
        try:
            target = int(self.duration.get())
            if not 1 <= target <= 86400:
                raise ValueError()
        except ValueError:
            raise ValueError("请填写 1 到 86400 之间的目标秒数。") from None
        return dict(topic=self.topic.get().strip(), target=target, option=self.option.get())

    def plan(self):
        req = self.parameters()
        if self.state.sample:
            req.update(action="sample")
        elif self.state.source:
            req.update(action="plan", file=str(self.state.source))
        else:
            raise ValueError("请先选择字幕、识别原片或使用示例。")
        self.submit(req)

    def transcribe(self):
        req = self.parameters()
        path = self.dialog.askopenfilename(title="选择本机单音轨文件")
        if not path or not self.msg.askyesno("本机语音识别", "确认有权在本机识别所选文件？语音不上传。", default="no"):
            return
        req.update(action="transcribe", rights=True, media=path, language=self.language.get())
        self.state.reset(source=True)
        self.state.movie = Path(path)
        self.show(1)
        self.submit(req)

    def revise(self):
        old = self.ask.askstring("修订字幕", "原稿里只出现一次的文字")
        if not old:
            return
        new = self.ask.askstring("修订字幕", "替换成什么？原稿会保留。")
        if not new:
            return
        self.submit(dict(action="revise", **previous(self.state.task), **self.parameters(), old=old, new=new))

    def submit(self, request):
        self.state.reset()
        def done(task):
            self.state.accept(task, sample=request["action"] == "sample")
            self.note.set("文字选段已保存，可打开比较页。" if task["status"] == "PROPOSALS_READY"
                          else _task_summary(task))
            self.show(1)
        self.show(1)
        label = "正在本机识别，完成后会保留原文字幕…" if request["action"] == "transcribe" else "正在比较选段并回读任务记录…"
        self.work(label, lambda: _result(desk.project(self.state.root, request)), done)

    def review(self):
        s = self.state
        self.label(self.body, "选定剪法后，请使用从零起始、短边至少 720 像素的恒帧率原片。每次试剪都需要你确认。")
        if not s.task or s.task.get("status") != "PROPOSALS_READY" or s.sample:
            c = self.card("先准备原片对应的选段", "请使用与视频时间码相同的字幕。虚构示例只能练习选段。")
            self.button(self.row(c), "返回访谈选段", lambda: self.show(1), True)
        else:
            c = self.card("确定剪法", _task_summary(s.task))
            r = self.row(c)
            self.ttk.Combobox(r, values=("A", "B"), width=5, state="readonly",
                              textvariable=self.option).pack(side="left", padx=(0, 8))
            self.button(r, "对照原话", lambda: self.open_file(s.task, "compare_html"))
            c = self.card("原声试剪", s.movie.name if s.movie else "请选择与字幕匹配的本机视频。")
            r = self.row(c)
            self.button(r, "选择原片", self.pick_movie)
            self.button(r, "确认并试剪一次", self.render, True)
            if s.view:
                tech = s.view["technical_review"]
                c = self.card("本机试剪 " + s.view["selected_option"], f"共 {s.view['frames']} 帧，"
                              f"{tech['issue_count']} 条提醒，{tech['unknown_count']} 项未确认。请完整看听。")
                r = self.row(c)
                self.button(r, "打开审片页", lambda: self.open_file(s.view, "review_html"), True)
                self.button(r, "打开 MP4", lambda: self.open_file(s.view, "video"))
                self.button(r, "导出剪辑时间线", self.timeline)
        c = self.card("历史记录", "每次运行独立保存。文字方案、技术检查和本人看听分别记录。")
        self.button(self.row(c), "打开所有记录", lambda: _open(s.root / "runs"))

    def pick_movie(self):
        path = self.dialog.askopenfilename(title="选择原始视频", filetypes=[("视频", "*.mp4 *.mov *.mkv *.m4v *.webm")])
        if path:
            self.state.movie = Path(path)
            self.state.view = None
            self.show(2)

    def render(self):
        req = self.state.preview_request(self.option.get())
        if not (self.state.site / "preview.json").exists():
            raise ValueError("请先到「环境配置」启用原声 MP4 试剪。")
        if not self.msg.askyesno("仅本次本机试剪", f"已核实有权使用 {self.state.movie.name}，且字幕与原片起点和时间码一致？"
                                 f"\n\n使用 {req['option']} 版生成待核听的硬字幕预览。不会发布。", default="no"):
            return
        req.update(rights=True, timing=True)
        def done(value):
            self.state.view = value
            self.show(2)
            self.note.set("已生成带原声和硬字幕的预览，请先对照剪口，再完整观看。")
        self.work("正在本机断网隔离环境中试剪、核对画面和音频…",
                  lambda: _result(desk.project(self.state.root, req)), done)

    def timeline(self):
        from studio_mac_timeline import save
        if self.msg.askyesno("导出本机 FCPXML", "适用于从零起始且帧率固定的原片。输出含本机原片路径，"
                               "只包含主轨和原声剪口，字幕使用旁边的 SRT。请核对源时间码后再导入。", default="no"):
            self.work("正在核对原片和时间线…", lambda: save(self.state.root, self.state.view),
                      lambda folder: (_open(folder), self.note.set("已另存可编辑时间线和配套字幕。")))

    def agents(self):
        self.label(self.body, "先检查 5 个本机工具，再按需接入已有客户端。工作室不会替你登录或启动模型。")
        c = self.card("本机工具", "客户端通过 stdio MCP 访问固定命令。识别、安装和本人许可不会开放给模型。")
        r = self.row(c)
        self.button(r, "检查本机工具", self.check, True)
        self.button(r, "生成独立配置", self.templates)
        self.button(r, "打开收件箱", lambda: _open(self.state.root / "inbox"))
        c = self.card("核对回执", "填入客户端返回的 20 位任务编号。回执只能证明本机调用与输出一致。")
        r = self.row(c)
        self.entry(r, "任务编号", self.receipt, 23)
        self.button(r, "核对", self.verify, True)
        self.label(self.body, "在客户端里自行核对、信任配置。配置含本机路径，请保留在本机。")

    def templates(self):
        kept = []
        folder = clients.ensure_clients(self.state.site, preserved=kept)
        _open(folder)
        self.note.set(f"已生成本机客户端配置，保留 {len(kept)} 份自定义设置。")

    def verify(self):
        rid = self.receipt.get().strip()
        self.work("正在核验本机记录…", lambda: clients.verify_run(self.state.root, rid),
                  lambda v: self.note.set(f"核对通过   {v['run_id']} · {v['transport']} · 不代表模型或人工批准。"))


def window(site, *, check=False):
    import tkinter as tk
    root = tk.Tk()
    if check:
        root.withdraw()
    app = Window(root, site)
    if check:
        try:
            for i in (0, 1, 2, 3):
                app.show(i)
                root.update_idletasks()
            return {"status": "WINDOW_READY", "pages": len(FIELDS), "tk": str(tk.TkVersion)}
        finally:
            root.destroy()
    root.mainloop()


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    group = parser.add_mutually_exclusive_group()
    for flag in ("check", "doctor", "self-test", "demo", "window-check", "mac-smoke"):
        group.add_argument("--" + flag, action="store_true")
    args = parser.parse_args()
    if sys.version_info < (3, 12):
        raise SystemExit("Python 3.12+ required")
    os.umask(0o077)
    if args.mac_smoke:
        result = _smoke()
    elif args.self_test or args.window_check:
        with tempfile.TemporaryDirectory(prefix="Director trial ") as tmp:
            site = Path(tmp).resolve() / "sites" / "test"
            result = window(site, check=True) if args.window_check else demo(mac.workspace(site))
    else:
        mac._darwin()
        site = mac.site_path()
        workspace = mac.workspace(site)
        if args.check or args.doctor:
            result = environment(workspace, probe_media=args.doctor)
        elif args.demo:
            result = demo(workspace)
            print(workspace / result["task"]["outputs"]["compare_html"])
        else:
            return window(site)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
