import asyncio
import base64
import glob
import io
import json
import os
import re
import time
import uuid
import urllib.parse
from typing import Any, List, Optional

import aiohttp

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context, Star, register

try:
    from PIL import Image as PILImage, ImageDraw, ImageFilter, ImageFont

    _PIL_AVAILABLE = True
except Exception:
    PILImage = ImageDraw = ImageFilter = ImageFont = None
    _PIL_AVAILABLE = False


DEFAULT_API_URL = "https://avscan.cc/search"
DEFAULT_THUMB_BASE = "https://avscan.cc/thumb"
REQUEST_TIMEOUT = 30
MAX_CONCURRENT_DOWNLOADS = 5
CLEANUP_DELAY_SECONDS = 180
MAX_THUMBS_IN_RENDER = 4
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

FONT_CANDIDATES = [
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "C:/Windows/Fonts/simsun.ttc",
    "C:/Windows/Fonts/Deng.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]
FONT_BOLD_CANDIDATES = [
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc",
]


@register("astrbot_plugin_hsearch", "Codex", "通过 avscan 识图并返回匹配结果", "1.0.0")
class HSearchPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context, config)

        raw_api_url = str(config.get("api_url") or DEFAULT_API_URL).strip()
        self.api_url = raw_api_url or DEFAULT_API_URL
        self.merge_forward = self._config_bool(config.get("merge_forward"), True)
        self.render_image = self._config_bool(config.get("render_image"), False)
        self.blur_match_image = self._config_bool(
            config.get("blur_match_image"), False
        )
        try:
            self.blur_radius = max(0.0, float(config.get("blur_radius", 15.0)))
        except Exception:
            self.blur_radius = 15.0

        self.work_dir = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "hsearch_data"
        )
        os.makedirs(self.work_dir, exist_ok=True)

        self._download_semaphore = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)
        self._cleanup_tasks: set = set()
        self._font_path = self._find_font(FONT_CANDIDATES)
        self._font_bold_path = self._find_font(FONT_BOLD_CANDIDATES)

        if self.blur_match_image and not _PIL_AVAILABLE:
            logger.warning("hsearch: 已开启匹配图片模糊，但 Pillow 不可用，模糊将不生效")
        if self.render_image and not _PIL_AVAILABLE:
            logger.warning("hsearch: 已开启结果转图片，但 Pillow 不可用，将回退为文字模式")

    # ---------------- 工具 ----------------

    @staticmethod
    def _config_bool(value: Any, default: bool) -> bool:
        if value is None:
            return default
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on", "开启", "是")
        return bool(value)

    @staticmethod
    def _find_font(candidates: List[str]) -> str:
        for path in candidates:
            if os.path.isfile(path):
                return path
        patterns = [
            "/usr/share/fonts/**/NotoSansCJK-*.ttc",
            "/usr/share/fonts/**/wqy-*.ttc",
            "/usr/share/fonts/**/*CJK*.ttc",
            "/usr/share/fonts/**/*CJK*.otf",
        ]
        for pattern in patterns:
            matches = sorted(glob.glob(pattern, recursive=True))
            if matches:
                return matches[0]
        return ""

    def _get_font(self, size: int, bold: bool = False):
        if not _PIL_AVAILABLE:
            return None
        paths: List[str] = []
        if bold and self._font_bold_path:
            paths.append(self._font_bold_path)
        paths.append(self._font_path)
        for path in paths:
            if not path:
                continue
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
        try:
            return ImageFont.load_default(size=size)
        except Exception:
            return ImageFont.load_default()

    @staticmethod
    def _resample():
        return getattr(PILImage, "Resampling", PILImage).LANCZOS

    def _get_message_chain(self, event: AstrMessageEvent) -> List[Any]:
        message_obj = getattr(event, "message_obj", None)
        if message_obj is not None:
            chain = getattr(message_obj, "message", None)
            if isinstance(chain, list):
                return chain
        chain = getattr(event, "message", None)
        if isinstance(chain, list):
            return chain
        return []

    @staticmethod
    def _is_image_component(comp: Any) -> bool:
        if isinstance(comp, Comp.Image):
            return True
        return getattr(comp, "type", None) == "Image"

    @staticmethod
    def _file_uri_to_path(uri: str) -> str:
        parsed = urllib.parse.urlparse(uri)
        if parsed.netloc and len(parsed.netloc) == 2 and parsed.netloc[1] == ":":
            path = parsed.netloc + urllib.parse.unquote(parsed.path)
        else:
            path = urllib.parse.unquote(parsed.path)
        if os.name == "nt" and re.match(r"^/[A-Za-z]:", path):
            path = path[1:]
        return path

    @staticmethod
    def _detect_image_type(data: bytes) -> tuple:
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return "png", "image/png"
        if data[:3] == b"\xff\xd8\xff":
            return "jpg", "image/jpeg"
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "webp", "image/webp"
        return "jpg", "image/jpeg"

    def _thumb_base(self) -> str:
        try:
            parsed = urllib.parse.urlparse(self.api_url)
            if parsed.scheme and parsed.netloc:
                return f"{parsed.scheme}://{parsed.netloc}/thumb"
        except Exception:
            pass
        return DEFAULT_THUMB_BASE

    def _build_thumb_url(self, code: str, image_name: str) -> str:
        stem = os.path.splitext(image_name)[0]
        safe_code = urllib.parse.quote(code, safe="")
        safe_stem = urllib.parse.quote(stem, safe="")
        return f"{self._thumb_base()}/{safe_code}/{safe_stem}.webp"

    @staticmethod
    def _build_link(code: str) -> str:
        return f"https://missav.ai/cn/{str(code).strip().lower()}"

    @staticmethod
    def _format_sim(value: Any) -> str:
        try:
            return f"{float(value):.2f}"
        except Exception:
            return str(value)

    # ---------------- 网络请求 ----------------

    async def _download_to_bytes(self, url: str, session=None) -> Optional[bytes]:
        headers = {"User-Agent": USER_AGENT}
        if session is None:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)
            ) as new_session:
                return await self._download_to_bytes(url, new_session)
        async with self._download_semaphore:
            async with session.get(url, headers=headers) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"HTTP {resp.status}")
                return await resp.read()

    async def _upload_image(self, image_bytes: bytes) -> dict:
        ext, ctype = self._detect_image_type(image_bytes)
        form = aiohttp.FormData()
        form.add_field("file", image_bytes, filename=f"search.{ext}", content_type=ctype)
        headers = {"User-Agent": USER_AGENT}
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)
        ) as session:
            async with session.post(self.api_url, data=form, headers=headers) as resp:
                text = await resp.text()
                if resp.status != 200:
                    logger.error(
                        "hsearch: 识图 API 返回异常状态 %s，响应头：%s，响应内容：%s",
                        resp.status,
                        dict(resp.headers),
                        text[:800],
                    )
                    content_type = resp.headers.get("content-type", "")
                    if resp.status >= 500 and "html" in content_type:
                        raise RuntimeError(
                            "识图服务当前不可用（上游返回 5xx），请稍后重试或更换 API 地址"
                        )
                    raise RuntimeError(f"API HTTP {resp.status}")
                try:
                    return json.loads(text)
                except Exception:
                    logger.error(
                        "hsearch: 识图 API 返回非 JSON，响应内容：%s",
                        text[:800],
                    )
                    raise RuntimeError("API 返回非 JSON")

    # ---------------- 用户图片提取 ----------------

    async def _read_image_source(self, source: str) -> Optional[bytes]:
        source = source.strip()
        if source.startswith(("http://", "https://")):
            return await self._download_to_bytes(source)
        if source.startswith("base64://"):
            return base64.b64decode(source[len("base64://") :])
        if source.startswith("data:image/"):
            _, _, b64_part = source.partition(",")
            return base64.b64decode(b64_part)
        if source.startswith("file://"):
            path = self._file_uri_to_path(source)
        else:
            path = source
        if os.path.isfile(path):
            with open(path, "rb") as f:
                return f.read()
        return None

    async def _extract_image_bytes(self, event: AstrMessageEvent) -> Optional[bytes]:
        for comp in self._get_message_chain(event):
            if not self._is_image_component(comp):
                continue
            for source in (
                getattr(comp, "url", None),
                getattr(comp, "file", None),
                getattr(comp, "path", None),
            ):
                if not source:
                    continue
                try:
                    data = await self._read_image_source(str(source))
                except Exception as e:
                    logger.debug(f"hsearch: 读取用户图片失败: {e}")
                    data = None
                if data:
                    return data
        return None

    # ---------------- 匹配图下载 ----------------

    async def _download_thumbnails(self, code: str, frames: List[dict]) -> List[dict]:
        tasks = [self._download_one_thumb(code, frame) for frame in frames]
        done = await asyncio.gather(*tasks, return_exceptions=True)
        thumbs: List[dict] = []
        for item in done:
            if isinstance(item, Exception):
                logger.debug(f"hsearch: 匹配图下载失败: {item}")
                continue
            if item:
                thumbs.append(item)
        return thumbs

    async def _download_one_thumb(self, code: str, frame: dict) -> Optional[dict]:
        image_name = str(frame.get("image_name", "")).strip()
        if not image_name:
            return None
        url = self._build_thumb_url(code, image_name)
        data = await self._download_to_bytes(url)
        if not data:
            return None
        path = await self._save_thumb(code, image_name, data)
        return {
            "image_name": image_name,
            "similarity": frame.get("similarity"),
            "path": path,
            "url": url,
        }

    async def _save_thumb(self, code: str, image_name: str, data: bytes) -> str:
        stem = os.path.splitext(image_name)[0]
        safe = re.sub(r"[^A-Za-z0-9_-]+", "_", f"{code}_{stem}")[:80]
        token = f"{int(time.time())}_{uuid.uuid4().hex[:8]}"
        if self.blur_match_image and _PIL_AVAILABLE:
            filename = f"{token}_{safe}.png"
            path = os.path.join(self.work_dir, filename)
            await asyncio.to_thread(self._blur_image, data, path)
            return path
        filename = f"{token}_{safe}.webp"
        path = os.path.join(self.work_dir, filename)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def _blur_image(self, data: bytes, path: str) -> None:
        img = PILImage.open(io.BytesIO(data)).convert("RGB")
        img = img.filter(ImageFilter.GaussianBlur(radius=self.blur_radius))
        img.save(path, "PNG")

    # ---------------- 结果整理 ----------------

    def _normalize_results(self, data: Any) -> List[dict]:
        if not isinstance(data, dict):
            return []
        raw = data.get("results")
        if not isinstance(raw, list):
            return []
        results: List[dict] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            code = str(item.get("video_code", "")).strip()
            if not code:
                continue
            frames = []
            for frame in item.get("frames", []):
                if isinstance(frame, dict) and frame.get("image_name"):
                    frames.append(frame)
            results.append(
                {
                    "video_code": code,
                    "best_similarity": item.get("best_similarity", 0),
                    "frames": frames,
                }
            )

        def sim_key(res: dict) -> float:
            try:
                return float(res["best_similarity"])
            except Exception:
                return 0.0

        results.sort(key=sim_key, reverse=True)
        return results

    def _format_result_text(self, res: dict) -> str:
        code = str(res["video_code"]).upper()
        sim = self._format_sim(res.get("best_similarity"))
        link = self._build_link(res["video_code"])
        lines = [
            f"车牌号：{code}",
            f"相似度：{sim}%",
            f"链接：{link}",
        ]
        frame_count = len(res.get("frames", []))
        if frame_count:
            lines.append(f"匹配帧数：{frame_count}")
        return "\n".join(lines)

    def _build_plain_chain(self, results: List[dict]) -> List[Any]:
        lines = [f"识图结果（{len(results)}）", ""]
        for idx, res in enumerate(results, 1):
            code = str(res["video_code"]).upper()
            sim = self._format_sim(res.get("best_similarity"))
            link = self._build_link(res["video_code"])
            lines.append(f"{idx}. {code} | 相似度 {sim}%")
            lines.append(f"   链接：{link}")
            frames = res.get("frames", [])
            if frames:
                parts = []
                for frame in frames[:6]:
                    parts.append(
                        f"{frame.get('image_name', '')} "
                        f"{self._format_sim(frame.get('similarity'))}%"
                    )
                if len(frames) > 6:
                    parts.append(f"等 {len(frames)} 张")
                lines.append("   " + "；".join(parts))
            lines.append("")

        chain: List[Any] = [Comp.Plain("\n".join(lines).strip())]
        for res in results:
            for thumb in res.get("thumbnails", []):
                chain.append(Comp.Image.fromFileSystem(thumb["path"]))
        return chain

    def _get_node_uin(self, event: AstrMessageEvent) -> str:
        try:
            return str(event.get_self_id())
        except Exception:
            return "10001"

    def _build_forward_nodes(
        self, event: AstrMessageEvent, results: List[dict]
    ) -> List[Any]:
        uin = self._get_node_uin(event)
        nodes = []
        for res in results:
            content: List[Any] = [Comp.Plain(self._format_result_text(res))]
            for thumb in res.get("thumbnails", []):
                content.append(Comp.Image.fromFileSystem(thumb["path"]))
            nodes.append(Comp.Node(content=content, uin=uin, name="识图结果"))
        return nodes

    # ---------------- 结果渲染 ----------------

    async def _render_result_image(self, results: List[dict]) -> Optional[str]:
        if not _PIL_AVAILABLE:
            return None
        try:
            return await asyncio.to_thread(self._render_result_image_sync, results)
        except Exception as e:
            logger.error(f"hsearch: 渲染结果图片失败: {e}")
            return None

    def _render_result_image_sync(self, results: List[dict]) -> str:
        width = 920
        pad = 28
        bg = (18, 20, 27)
        card = (31, 36, 47)
        pill_bg = (46, 52, 68)
        text = (235, 238, 245)
        muted = (156, 163, 178)
        accent = (255, 177, 78)
        accent2 = (255, 116, 96)
        link_color = (94, 176, 255)

        title_font = self._get_font(34, bold=True)
        subtitle_font = self._get_font(17)
        code_font = self._get_font(25, bold=True)
        body_font = self._get_font(17)
        small_font = self._get_font(15)

        plans = []
        for idx, res in enumerate(results):
            thumbs = []
            for thumb in res.get("thumbnails", [])[:MAX_THUMBS_IN_RENDER]:
                path = thumb.get("path")
                if not path or not os.path.exists(path):
                    continue
                try:
                    img = PILImage.open(path).convert("RGB")
                    img.thumbnail((180, 120), self._resample())
                    thumbs.append(img)
                except Exception:
                    continue
            remaining = max(0, len(res.get("thumbnails", [])) - len(thumbs))
            thumb_row_h = max([img.height for img in thumbs], default=0)
            text_h = 38 + 26 + 24
            if thumbs:
                card_h = 18 + text_h + 14 + thumb_row_h + 18
            else:
                card_h = 18 + text_h + 18
            plans.append(
                {
                    "res": res,
                    "thumbs": thumbs,
                    "remaining": remaining,
                    "card_h": card_h,
                    "thumb_row_h": thumb_row_h,
                }
            )

        y = pad
        y += 128
        for plan in plans:
            y += plan["card_h"] + 16
        y += pad

        canvas = PILImage.new("RGB", (width, y), bg)
        draw = ImageDraw.Draw(canvas)

        draw.text((pad, pad + 10), "识图结果", font=title_font, fill=text)
        draw.text(
            (pad, pad + 64),
            f"共 {len(results)} 个匹配结果",
            font=subtitle_font,
            fill=muted,
        )
        draw.line(
            [(pad, pad + 108), (width - pad, pad + 108)],
            fill=(52, 58, 72),
            width=2,
        )

        y = pad + 108 + 24
        for idx, plan in enumerate(plans):
            res = plan["res"]
            code = str(res["video_code"]).upper()
            sim = self._format_sim(res.get("best_similarity"))
            link = self._build_link(res["video_code"])
            frame_count = len(res.get("frames", []))

            card_x = pad
            card_w = width - pad * 2
            card_y = y
            card_h = plan["card_h"]
            draw.rounded_rectangle(
                [card_x, card_y, card_x + card_w, card_y + card_h],
                radius=14,
                fill=card,
            )
            bar_color = accent if idx % 2 == 0 else accent2
            draw.rounded_rectangle(
                [card_x + 6, card_y + 12, card_x + 12, card_y + card_h - 12],
                radius=3,
                fill=bar_color,
            )

            x = card_x + 28
            y_in = card_y + 16
            draw.text((x, y_in), f"#{idx + 1}  {code}", font=code_font, fill=accent)

            sim_text = f"{sim}%"
            sim_w = draw.textlength(sim_text, font=body_font) + 24
            pill_x = card_x + card_w - 26 - sim_w
            pill_y = y_in + 4
            draw.rounded_rectangle(
                [pill_x, pill_y, pill_x + sim_w, pill_y + 32],
                radius=16,
                fill=pill_bg,
            )
            draw.text(
                (pill_x + 12, pill_y + 7),
                sim_text,
                font=body_font,
                fill=accent2,
            )

            y_in += 44
            draw.text(
                (x, y_in),
                f"匹配帧：{frame_count}",
                font=body_font,
                fill=muted,
            )
            y_in += 28
            prefix = "链接："
            draw.text((x, y_in), prefix, font=small_font, fill=muted)
            draw.text(
                (x + draw.textlength(prefix, font=small_font), y_in),
                link,
                font=small_font,
                fill=link_color,
            )
            y_in += 24

            if plan["thumbs"]:
                ty = y_in + 6
                tx = x
                for img in plan["thumbs"]:
                    self._paste_rounded(canvas, img, tx, ty, radius=10)
                    tx += img.width + 8
                if plan["remaining"]:
                    draw.text(
                        (tx + 4, ty + int(plan["thumb_row_h"] / 2) - 10),
                        f"+{plan['remaining']}",
                        font=small_font,
                        fill=muted,
                    )

            y += card_h + 16

        filename = f"hsearch_render_{int(time.time())}_{uuid.uuid4().hex[:8]}.png"
        path = os.path.join(self.work_dir, filename)
        canvas.save(path, "PNG")
        return path

    @staticmethod
    def _paste_rounded(canvas, img, x, y, radius=10):
        mask = PILImage.new("L", img.size, 0)
        md = ImageDraw.Draw(mask)
        md.rounded_rectangle(
            [0, 0, img.width - 1, img.height - 1],
            radius=radius,
            fill=255,
        )
        canvas.paste(img, (int(x), int(y)), mask)

    # ---------------- 发送 ----------------

    async def _deliver_results(self, event: AstrMessageEvent, results: List[dict]):
        for res in results:
            res["thumbnails"] = await self._download_thumbnails(
                res["video_code"], res.get("frames", [])
            )

        all_paths = [
            thumb["path"]
            for res in results
            for thumb in res.get("thumbnails", [])
        ]

        render_path = None
        if self.render_image:
            render_path = await self._render_result_image(results)
            if not render_path:
                logger.warning("hsearch: 结果转图片失败，回退为消息模式")

        if render_path:
            all_paths.append(render_path)
            try:
                if self.merge_forward:
                    node = Comp.Node(
                        content=[Comp.Image.fromFileSystem(render_path)],
                        uin=self._get_node_uin(event),
                        name="识图结果",
                    )
                    yield event.chain_result([Comp.Nodes(nodes=[node])])
                else:
                    yield event.image_result(render_path)
                return
            finally:
                self._schedule_cleanup(all_paths)

        try:
            if self.merge_forward:
                nodes = self._build_forward_nodes(event, results)
                yield event.chain_result([Comp.Nodes(nodes=nodes)])
            else:
                yield event.chain_result(self._build_plain_chain(results))
        finally:
            self._schedule_cleanup(all_paths)

    # ---------------- 生命周期与清理 ----------------

    def _schedule_cleanup(self, paths: List[str]):
        unique = set()
        work_abs = os.path.abspath(self.work_dir)
        for path in paths:
            if not path:
                continue
            abs_path = os.path.abspath(path)
            if os.path.dirname(abs_path) == work_abs and os.path.isfile(abs_path):
                unique.add(abs_path)
        if not unique:
            return
        task = asyncio.create_task(self._cleanup_later(list(unique)))
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._cleanup_tasks.discard)

    async def _cleanup_later(self, paths: List[str]):
        try:
            await asyncio.sleep(CLEANUP_DELAY_SECONDS)
        except asyncio.CancelledError:
            return
        work_abs = os.path.abspath(self.work_dir)
        for path in paths:
            try:
                if (
                    os.path.isfile(path)
                    and os.path.dirname(os.path.abspath(path)) == work_abs
                ):
                    os.remove(path)
            except Exception as e:
                logger.debug(f"hsearch: 清理文件失败 {path}: {e}")

    def _cleanup_old_files(self):
        now = time.time()
        work_abs = os.path.abspath(self.work_dir)
        for name in os.listdir(self.work_dir):
            path = os.path.join(self.work_dir, name)
            try:
                if (
                    os.path.isfile(path)
                    and os.path.dirname(os.path.abspath(path)) == work_abs
                    and now - os.path.getmtime(path) > 3600
                ):
                    os.remove(path)
            except Exception:
                continue

    # ---------------- 指令 ----------------

    @filter.command("hs识别", alias={"hs识图", "hssearch"})
    async def hs_search(self, event: AstrMessageEvent):
        image_bytes = await self._extract_image_bytes(event)
        if not image_bytes:
            yield event.plain_result("请附带一张图片，例如：/hs识别 [图片]")
            return

        yield event.plain_result("图片比对中...")

        try:
            data = await self._upload_image(image_bytes)
        except Exception as e:
            logger.error("hsearch: 识图 API 请求失败: %s", e, exc_info=True)
            yield event.plain_result(f"识图失败（{e}），请查看控制台日志。")
            return

        results = self._normalize_results(data)
        if not results:
            yield event.plain_result("没有找到匹配结果。")
            return

        try:
            async for result in self._deliver_results(event, results):
                yield result
        except Exception as e:
            logger.error("hsearch: 发送结果失败: %s", e, exc_info=True)
            yield event.plain_result("结果发送失败，请查看控制台日志。")

    async def initialize(self):
        await asyncio.to_thread(self._cleanup_old_files)
        logger.info("hsearch 插件初始化完成，发送 /hs识别 + 图片开始识图")

    async def terminate(self):
        tasks = list(self._cleanup_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._cleanup_tasks.clear()
        logger.info("hsearch 插件已卸载")
