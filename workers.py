"""后台下载 worker：把慢操作（zip、workspace notebook）从正文抓取流程里剥离开。

每个 worker 用独立 page + 队列，与主 page 的 chapter 翻页并行执行，
主流程只在队列里投递任务，不再阻塞等待。
"""
from __future__ import annotations

import asyncio
import re
import shutil
import tarfile
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

from playwright.async_api import Page
from playwright.async_api import TimeoutError as PWTimeout

from browser import BrowserSession, dismiss_modals, safe_click
from config import (
    DOWNLOAD_TIMEOUT,
    NAV_TIMEOUT,
    RENDER_TIMEOUT,
    SETTLE_MS,
    WORKSPACE_ATTEMPTS,
    WORKSPACE_HEARTBEAT_S,
    WORKSPACE_POLL_MS,
    WORKSPACE_TIMEOUT,
    Settings,
    sanitize,
)
from logs import log
from state import LocalIndex, StateStore

RESOURCE_SELECTORS = {
    "videos": 'button[aria-label^="Download Videos Zip File"]',
    "transcripts": 'button[aria-label^="Download Transcripts Zip File"]',
}
RESOURCE_LABELS = {"videos": "Videos", "transcripts": "Transcripts"}

# exercise 页面上的启动按钮（已启动的 workspace 不会再显示它）
_LAUNCH_RE = re.compile(r"(?:start|resume|open|launch|continue)\s+workspace", re.IGNORECASE)
# 只要正文里出现这些按钮之一，就说明该 chapter 内嵌了一个 workspace（与标题无关，
# Sensor Fusion 等课程的 workspace 章节并不叫 “Exercise”）。
# 包含 “View Active Workspaces”：workspace 已在服务端运行时，章节不再显示 Start，
# 但仍需能打开并下载（worker 会点击它或先关闭旧实例再启动）。
_WORKSPACE_HINT_RE = re.compile(
    r"(?:start|resume|open|launch|continue)\s+workspace|view active workspaces"
    r"|(?:^|\s)settings\s*$|download files",
    re.IGNORECASE)
_ACTIVE_WS_RE = re.compile(r"view active workspaces", re.IGNORECASE)
# Settings / Download Files / workspace iframe 都是“已就绪”的信号
# 注意：Playwright has_text 用的是 textContent（“1Settings”无空格），所以定位用宽松包含
_SETTINGS_RE = re.compile(r"settings", re.IGNORECASE)
_READY_JS = """() => {
    const scroll = document.querySelector('.lesson-content-scroll-container') || document.body;
    const btns = [...scroll.querySelectorAll('button')]
        .map(b => (b.innerText || '').trim().replace(/\\s+/g, ' ')).filter(Boolean);
    const modal = document.querySelector('.chakra-modal__content');
    const modalText = modal ? (modal.innerText || '') : '';
    const low = (scroll.innerText || '').toLowerCase();
    const iframe = scroll.querySelector('iframe[title="workspace"], iframe[src*="udacity-student-workspaces"]');
    return {
        launch: btns.some(t => /(start|resume|open|launch|continue)\\s+workspace/i.test(t)),
        settings: btns.some(t => /(^|\\s)settings\\s*$/i.test(t)),
        download: btns.some(t => /download files/i.test(t)),
        // iframe 真正加载出来 = workspace 已就绪（仅有 Settings 标签不算，加载动画里也有）
        booted: !!iframe,
        activeModal: /active workspace/i.test(modalText),
        error: /(could not|failed to|unable to|timed out|an error occurred|workspace unavailable)/i.test(low),
    };
}"""


def _is_ready(state) -> bool:
    """workspace 可用：Download Files 已出现（面板已展开），或 iframe 已加载且 Settings 就位。"""
    if not state:
        return False
    return bool(state.get("download")) or (bool(state.get("booted")) and bool(state.get("settings")))

_CONTENT_READY_JS = """() => {
    const scroll = document.querySelector('.lesson-content-scroll-container');
    if (!scroll) return false;
    if (scroll.querySelector('[data-woolf-resource]')) return true;
    return (scroll.innerText || '').trim().length > 0;
}"""


async def has_workspace_button(page: Page) -> bool:
    """当前 chapter 正文里是否存在 workspace 触发/面板按钮。

    workspace 卡片在正文底部懒加载，先滚到底部，再轮询几秒等按钮渲染出来
    （一次性固定等待在不同服务器上会飘）。
    """
    try:
        await page.evaluate("""() => {
            const s = document.querySelector('.lesson-content-scroll-container');
            if (s) s.scrollTop = s.scrollHeight;
        }""")
        buttons = page.locator('.lesson-content-scroll-container button')
        for _ in range(6):
            texts = await buttons.evaluate_all(
                "els => els.map(e => (e.innerText || '').trim())")
            if any(_WORKSPACE_HINT_RE.search(t or "") for t in texts):
                return True
            await page.wait_for_timeout(1200)
    except Exception:
        return False
    return False


def extract_notebooks(archive: Path, target_dir: Path) -> int:
    """从 workspace 压缩包（zip/tar）里提取全部文件，保留目录结构。

    workspace 里不只有 .ipynb：C++/Python 等源码、头文件、CMakeLists 都要保留，
    所以整个工程树原样落盘，只剔除 checkpoint / pycache 之类的噪声。
    """
    target_dir.mkdir(parents=True, exist_ok=True)
    junk_names = {".ipynb_checkpoints", "__pycache__", ".DS_Store"}
    moved = 0
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        if tarfile.is_tarfile(archive):
            with tarfile.open(archive) as handle:
                try:
                    handle.extractall(tmp_dir, filter="data")
                except TypeError:  # Python < 3.12
                    handle.extractall(tmp_dir)
        else:
            with zipfile.ZipFile(archive) as handle:
                handle.extractall(tmp_dir)
        for src in sorted(tmp_dir.rglob("*")):
            if not src.is_file():
                continue
            rel = src.relative_to(tmp_dir)
            if any(part in junk_names or part.endswith(".pyc") for part in rel.parts):
                continue
            dest = target_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dest))
            moved += 1
    return moved


async def _save_download(download, target_dir: Path) -> Path:
    # Udacity 的文件名用 + 代替空格，且可能带 %21 之类的转义
    name = sanitize(unquote(download.suggested_filename or "").replace("+", " "), "download.zip")
    dest = target_dir / name
    if dest.exists():
        dest = target_dir / f"{Path(name).stem}-{int(asyncio.get_running_loop().time())}{Path(name).suffix}"
    await download.save_as(dest)
    return dest


class _QueueWorker:
    """队列 + 独立 page 的通用 worker。"""

    name = "worker"

    def __init__(self, session: BrowserSession, settings: Settings) -> None:
        self.session = session
        self.settings = settings
        self.queue: asyncio.Queue = asyncio.Queue()
        self._task: asyncio.Task | None = None
        self._page: Page | None = None
        self.pending = 0
        self.failures = 0

    async def _get_page(self) -> Page:
        if self._page is None or self._page.is_closed():
            self._page = await self.session.new_page()
        return self._page

    async def _discard_page(self) -> None:
        if self._page and not self._page.is_closed():
            try:
                await self._page.close()
            except Exception:
                pass
        self._page = None

    async def start(self) -> None:
        await self._get_page()
        self._task = asyncio.create_task(self._loop(), name=f"udacity-{self.name}")

    async def submit(self, job) -> None:
        self.pending += 1
        self.queue.put_nowait(job)

    async def close(self) -> None:
        if not self._task:
            return
        self.queue.put_nowait(None)
        try:
            await self._task
        except Exception as exc:
            log.warning("%s 退出异常：%s", self.name, exc)
        await self._discard_page()

    async def drain(self) -> None:
        """等待队列内已投递的任务全部完成（串行模式下使用）。"""
        await self.queue.join()

    async def _loop(self) -> None:
        while True:
            job = await self.queue.get()
            if job is None:
                self.queue.task_done()
                return
            try:
                await self.process(job)
            except Exception as exc:
                self.failures += 1
                log.warning("[%s] 任务失败：%s", self.name, exc)
                await self._discard_page()
            finally:
                self.pending -= 1
                self.queue.task_done()

    async def process(self, job) -> None:  # pragma: no cover - 子类实现
        raise NotImplementedError


@dataclass
class ResourceJob:
    lesson_url: str
    lesson_dir: Path
    state_key: str
    kinds: list[str]


class ResourceWorker(_QueueWorker):
    """lesson 右侧资源面板：Videos / Transcripts zip，每个 lesson 各一次。"""

    name = "resources"

    def __init__(self, session: BrowserSession, settings: Settings,
                 index: LocalIndex, state: StateStore) -> None:
        super().__init__(session, settings)
        self.index = index
        self.state = state

    async def submit_lesson(self, lesson_url: str, lesson_dir: Path, state_key: str) -> bool:
        """缺什么排队下什么；已经在盘上就直接返回 False。"""
        existing = self.index.resources(lesson_dir)
        kinds = [kind for kind, files in existing.items() if not files]
        if not kinds:
            log.debug("  资源已齐全，跳过 %s", lesson_dir.name)
            return False
        log.info("  [资源] 排队下载 %s 的 %s", lesson_dir.name,
                 "/".join(RESOURCE_LABELS[k] for k in kinds))
        await self.submit(ResourceJob(lesson_url, lesson_dir, state_key, kinds))
        return True

    async def process(self, job: ResourceJob) -> None:
        page = await self._get_page()
        log.debug("  [资源] 打开 lesson 页面：%s", job.lesson_url)
        await page.goto(job.lesson_url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT)
        await dismiss_modals(page)
        try:
            await page.wait_for_selector('button[aria-label="Lesson Resources"]', timeout=RENDER_TIMEOUT)
        except PWTimeout:
            log.warning("  [资源] lesson 页面未就绪，跳过 %s", job.lesson_dir.name)
            return

        await self._open_panel(page, job)
        if await page.evaluate("() => /no resources available/i.test(document.body.innerText)"):
            log.info("  [资源] 本 lesson 没有可下载资源：%s", job.lesson_dir.name)
            await self._close_panel(page)
            return

        for kind in job.kinds:
            button = page.locator(RESOURCE_SELECTORS[kind]).first
            if not await button.count():
                log.warning("  [资源] 未找到 %s 下载按钮：%s", RESOURCE_LABELS[kind], job.lesson_dir.name)
                continue
            try:
                log.info("  [资源] 请求 %s，等待服务器打包…", RESOURCE_LABELS[kind])
                async with page.expect_download(timeout=DOWNLOAD_TIMEOUT) as info:
                    await safe_click(button, page)
                download = await info.value
                log.debug("  [资源] 下载已开始：%s", download.suggested_filename)
                dest = await _save_download(download, job.lesson_dir)
                self.state.mark(job.state_key, "resources", kind)
                log.info("  [资源] %s -> %s (%.1f MB)", RESOURCE_LABELS[kind], dest.name,
                         dest.stat().st_size / 1e6)
            except Exception as exc:
                log.warning("  [资源] %s 下载失败：%s", RESOURCE_LABELS[kind], exc)

        await self._close_panel(page)

    @staticmethod
    async def _open_panel(page: Page, job: ResourceJob) -> None:
        """打开右侧资源面板，等任一目标按钮或「无资源」提示出现。"""
        if await page.locator(RESOURCE_SELECTORS[job.kinds[0]]).count():
            return
        trigger = page.locator('button[aria-label="Lesson Resources"]').first
        if not await trigger.count():
            return
        try:
            await safe_click(trigger, page)
            await page.wait_for_function(
                """selectors => selectors.some(s => document.querySelector(s))
                   || /no resources available/i.test(document.body.innerText)""",
                arg=[RESOURCE_SELECTORS[k] for k in job.kinds], timeout=20_000)
        except Exception:
            pass

    @staticmethod
    async def _close_panel(page: Page) -> None:
        close = page.locator('button[aria-label="Close Side Panel"]:visible')
        if await close.count():
            try:
                await close.first.click(timeout=5_000)
            except Exception:
                pass


@dataclass
class NotebookJob:
    chapter_url: str
    lesson_dir: Path
    chapter_title: str
    state_key: str


class WorkspaceWorker(_QueueWorker):
    """exercise chapter：启动（或复用已开启的）workspace → Settings → 下载 notebook 压缩包 → 解压重命名。"""

    name = "notebooks"

    def __init__(self, session: BrowserSession, settings: Settings,
                 index: LocalIndex, state: StateStore) -> None:
        super().__init__(session, settings)
        self.index = index
        self.state = state
        # 同一 lesson 内已下载过的 workspace 主机（VM），避免同一工程重复拉 300MB
        self._seen_hosts: dict[str, set[str]] = {}

    async def submit_chapter(self, chapter_url: str, lesson_dir: Path,
                             chapter_title: str, state_key: str) -> bool:
        if self.index.notebook_ready(lesson_dir, chapter_title):
            log.debug("  [notebook] 已存在，跳过 %s", chapter_title)
            return False
        log.info("  [notebook] 排队下载 %s", chapter_title)
        await self.submit(NotebookJob(chapter_url, lesson_dir, chapter_title, state_key))
        return True

    async def process(self, job: NotebookJob) -> None:
        page = await self._get_page()
        await self._open_chapter(page, job.chapter_url)

        settings_button = await self._ensure_ready(page, job.chapter_url, job.chapter_title)
        if settings_button is None:
            await page.screenshot(path=str(self.settings.out / "_workspace_debug.png"))
            log.warning("  [notebook] %d 次启动均未就绪，截图见 _workspace_debug.png：%s",
                        WORKSPACE_ATTEMPTS, job.chapter_title)
            return

        download_button = await self._open_settings(page, settings_button)
        if download_button is None:
            await page.screenshot(path=str(self.settings.out / "_workspace_debug.png"))
            log.warning("  [notebook] 未找到下载按钮，截图见 _workspace_debug.png")
            return

        target = self.index.notebook_dir(job.lesson_dir, job.chapter_title)
        host = await self._workspace_host(page)
        seen = self._seen_hosts.setdefault(str(job.lesson_dir), set())
        if host and host in seen:
            # 同一 lesson 里另一个章节已下过同一个 workspace，不再重复拉包
            self._mark_duplicate(target, host, job.chapter_title)
            log.info("  [notebook] 同一 workspace(%s) 已下载，标记跳过：%s", host, job.chapter_title)
            return

        archive = None
        try:
            async with page.expect_download(timeout=DOWNLOAD_TIMEOUT) as info:
                await safe_click(download_button.last, page)
            download = await info.value
            archive = self.settings.assets_root / unquote(download.suggested_filename or "notebooks.zip")
            await download.save_as(archive)
            count = extract_notebooks(archive, target)
            if host:
                seen.add(host)
            self.state.mark(job.state_key, "notebooks", job.chapter_title)
            log.info("  [notebook] %s x%d -> %s", job.chapter_title, count,
                     target.relative_to(self.settings.out))
        finally:
            if archive and archive.exists():
                archive.unlink()

    @staticmethod
    async def _workspace_host(page: Page) -> str:
        """读当前 workspace iframe 的主机名（如 xxx.prod.udacity-student-workspaces.com）。"""
        try:
            return await page.evaluate("""() => {
                const root = document.querySelector('.lesson-content-scroll-container') || document;
                const f = [...root.querySelectorAll('iframe')]
                    .find(i => /udacity-student-workspaces/.test(i.src || ''));
                return f ? new URL(f.src).host : '';
            }""")
        except Exception:
            return ""

    def _mark_duplicate(self, target: Path, host: str, chapter_title: str) -> None:
        """给重复章节写一个占位说明，使其计入“已就绪”，下次不再重复探测。"""
        target.mkdir(parents=True, exist_ok=True)
        note = (f"该 chapter 的 workspace ({host}) 与同 lesson 其他章节相同，\n"
                f"文件已保存在那里，此处仅占位。\n章节：{chapter_title}\n")
        (target / "_workspace_duplicate.txt").write_text(note, encoding="utf-8")

    async def _open_settings(self, page: Page, settings_button):
        """点开 Settings 并等下载按钮出现。

        workspace 已开启时 Settings 面板可能本来就是展开的，此时首次点击反而会把它收起；
        再点一次即可重新展开，所以这里最多尝试两次，并用 wait_for 代替固定 sleep。
        """
        download_button = page.locator('.lesson-content-scroll-container button:visible').filter(
            has_text=re.compile(r"download", re.I))
        # 面板可能已展开（Download 已可见），直接返回，别再点 Settings（反而会把面板收起）
        try:
            await download_button.first.wait_for(state="visible", timeout=3_000)
            return download_button
        except PWTimeout:
            pass
        for _ in range(2):
            try:
                await settings_button.scroll_into_view_if_needed(timeout=8_000)
            except Exception:
                pass
            try:
                await settings_button.click(timeout=10_000)
            except Exception:
                # Settings 条在页面底部，常被固定的 Previous/Next 导航遮挡；用 JS 直接触发
                try:
                    await settings_button.evaluate("el => el.click()")
                except Exception as exc:
                    log.warning("  [notebook] Settings 点击失败：%s", exc)
                    continue
            try:
                await download_button.first.wait_for(state="visible", timeout=12_000)
                return download_button
            except PWTimeout:
                continue
        return None

    async def _open_chapter(self, page: Page, chapter_url: str) -> None:
        await page.goto(chapter_url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT)
        try:
            await page.wait_for_function(_CONTENT_READY_JS, timeout=RENDER_TIMEOUT)
        except PWTimeout:
            pass
        await dismiss_modals(page)
        await page.wait_for_timeout(SETTLE_MS)
        # 滚到底部触发 workspace 卡片渲染
        await page.evaluate("""() => {
            const scroll = document.querySelector('.lesson-content-scroll-container');
            if (scroll) scroll.scrollTop = scroll.scrollHeight;
        }""")
        await page.wait_for_timeout(1200)

    async def _ensure_ready(self, page: Page, chapter_url: str, chapter_title: str):
        """反复尝试直到 workspace 就绪（最多 WORKSPACE_ATTEMPTS 次）；成功返回 Settings 按钮。"""
        for attempt in range(1, max(1, WORKSPACE_ATTEMPTS) + 1):
            if attempt > 1:
                # 重新加载 chapter，清掉上一轮可能卡住的启动状态
                log.info("  [notebook] 第 %d/%d 次重试，重新打开 chapter：%s",
                         attempt, WORKSPACE_ATTEMPTS, chapter_title)
                await self._open_chapter(page, chapter_url)

            # workspace 可能已经开好了（iframe 已加载）：直接取 Settings，不要去拆掉它
            state = await self._safe_state(page)
            if state and _is_ready(state):
                return self._settings_locator(page)

            launch = page.locator('.lesson-content-scroll-container button').filter(has_text=_LAUNCH_RE)
            if await launch.count():
                try:
                    await launch.last.scroll_into_view_if_needed()
                    await safe_click(launch.last, page)
                    log.info("  [notebook] 点击 Start/Resume Workspace，等待就绪：%s", chapter_title)
                except Exception as exc:
                    log.warning("  [notebook] Start Workspace 点击失败：%s", exc)
            else:
                # 没有 Start，但有 “View Active Workspaces”：点开已运行的实例（不关闭）
                active = page.locator('.lesson-content-scroll-container button').filter(has_text=_ACTIVE_WS_RE)
                if await active.count():
                    try:
                        await active.last.scroll_into_view_if_needed()
                        await safe_click(active.last, page)
                        log.info("  [notebook] 打开已运行的 workspace：%s", chapter_title)
                    except Exception:
                        pass

            button = await self._wait_ready(page, chapter_title)
            if button is not None:
                return button
        return None

    async def _clear_active_workspace(self, page: Page) -> None:
        """（保留）若确实需要冷启动，点开 “View Active Workspaces” 并关掉旧实例。

        当前主流程不再调用它：已启动的 workspace 直接复用即可，拆掉反而适得其反。
        """
        active = page.locator('.lesson-content-scroll-container button').filter(has_text=_ACTIVE_WS_RE)
        if not await active.count():
            return
        try:
            await active.last.scroll_into_view_if_needed()
            await safe_click(active.last, page)
            await page.wait_for_timeout(1500)
        except Exception:
            return
        await self._handle_active_workspace(page)
        await page.wait_for_timeout(1500)

    async def _safe_state(self, page: Page):
        try:
            return await page.evaluate(_READY_JS)
        except Exception:
            return None

    def _settings_locator(self, page: Page):
        return page.locator('.lesson-content-scroll-container button').filter(
            has_text=_SETTINGS_RE).first

    async def _wait_ready(self, page: Page, chapter_title: str, timeout: int = WORKSPACE_TIMEOUT):
        """轮询 workspace 启动状态：处理 Active Workspace 弹窗、基于 iframe/Settings 判定就绪。

        以心跳日志保证“还在干活”可见；遇到明确错误文案提前退出交给上层重试。
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout / 1000
        last_beat = loop.time()
        booted_logged = False
        while loop.time() < deadline:
            state = await self._safe_state(page)
            if state:
                if state.get("activeModal"):
                    await self._handle_active_workspace(page)
                    last_beat = loop.time()
                    continue
                if _is_ready(state):
                    return self._settings_locator(page)
                if state.get("booted") and not booted_logged:
                    log.info("  [notebook] workspace 已加载，等待 Settings 面板：%s", chapter_title)
                    booted_logged = True
                if state.get("error") and not state.get("booted"):
                    log.warning("  [notebook] 检测到启动错误文案，提前结束本轮：%s", chapter_title)
                    return None
            if loop.time() - last_beat >= WORKSPACE_HEARTBEAT_S:
                waited = int(timeout / 1000 - (deadline - loop.time()))
                log.info("  [notebook] 启动中…已等待 %ds (booted=%s)：%s",
                         waited, bool(state and state.get("booted")), chapter_title)
                last_beat = loop.time()
            await page.wait_for_timeout(WORKSPACE_POLL_MS)
        return None

    @staticmethod
    async def _handle_active_workspace(page: Page) -> bool:
        """若弹出 Active Workspace：先关闭旧 workspace，再关掉弹窗。"""
        modal = page.locator('.chakra-modal__content').filter(
            has_text=re.compile(r"active\s*workspace", re.I))
        if not await modal.count():
            return False
        log.info("  [notebook] 检测到 Active Workspace 弹窗")
        shutdown = modal.locator('button').filter(has_text=re.compile(r"shut\s*down", re.I))
        if await shutdown.count():
            try:
                await shutdown.first.click(timeout=10_000)
                await page.wait_for_timeout(8_000)
                confirm = page.locator('.chakra-modal__content button').filter(
                    has_text=re.compile(r"^(yes|confirm|ok|shut\s*down)", re.I))
                if await confirm.count():
                    await confirm.first.click(timeout=10_000)
                    await page.wait_for_timeout(6_000)
            except Exception as exc:
                log.warning("  [notebook] shutdown 失败：%s", exc)
        close = modal.locator('button[aria-label*="Close" i]')
        try:
            if await close.count():
                await close.first.click(timeout=5_000)
            else:
                await page.keyboard.press("Escape")
        except Exception:
            await dismiss_modals(page)
        await page.wait_for_timeout(1500)
        return True