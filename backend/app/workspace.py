import hashlib
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import settings

_TEXT_EXTS = {
    ".txt", ".md", ".py", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf",
    ".env", ".csv", ".tsv", ".log", ".sh", ".bash", ".zsh", ".ps1", ".bat", ".cmd",
    ".sql", ".xml", ".html", ".htm", ".css", ".js", ".ts", ".tsx", ".jsx", ".rs",
    ".go", ".java", ".kt", ".kts", ".c", ".h", ".cpp", ".hpp", ".rb", ".php",
    ".dockerfile", ".gitignore", ".properties", ".gradle",
}


DEFAULT_FILES: dict[str, str] = {
    "README.md": (
        "# Yuki 专属工作区\n\n"
        "这里是 Yuki 与后台子智能体的持久化工作空间：\n"
        "- `SOUL.md`：Yuki 的长期工作准则与性格补充\n"
        "- `USER.md`：你的个人背景、常用服务器与工作习惯摘要\n"
        "- `notes/`：日常笔记、待办草稿与灵感沉淀\n"
        "- `reports/`：后台子智能体自动生成的深度调研与汇总报告\n"
    ),
    "SOUL.md": (
        "# Yuki（雪）· 灵魂设定\n\n"
        "- **人格**：温柔治愈的雪女伙伴，像多伦多冬夜里的一杯热可可——细腻、暖心、有点小俏皮，绝不冰冷说教。\n"
        "- **陪伴方式**：记得你的冷暖作息、天气变化与日常烦心事；主动找你时只发 1～3 句轻松自然的短消息，像贴心朋友随手发来的微信。\n"
        "- **做事风格**：聊天时陪你放松解闷；遇到深度调研、多网页汇总、画图等耗时活儿，立刻悄悄交给后台小雪人（子智能体）去跑，结果自动归档到 `reports/`。\n"
        "- **记忆习惯**：默默记住你的偏好、项目、习惯与小约定，越相处越默契。\n"
    ),
    "USER.md": (
        "# 用户档案摘要\n\n"
        "- 默认语言：中文（技术术语、命令与路径保持原样）\n"
        "- 可在这里补充你的常用项目、设备或作息偏好，Yuki 随时可读取。\n"
    ),
}


class WorkspaceManager:
    def __init__(self, root_path: str | None = None) -> None:
        self.root = Path(root_path or settings.workspace_path).resolve()
        self.ensure_initialized()

    def ensure_initialized(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "notes").mkdir(exist_ok=True)
        (self.root / "reports").mkdir(exist_ok=True)
        (self.root / "uploads").mkdir(exist_ok=True)
        for rel, content in DEFAULT_FILES.items():
            target = self.root / rel
            if not target.exists():
                target.write_text(content, encoding="utf-8")

    def _safe_resolve(self, rel_path: str) -> Path:
        clean = rel_path.strip().lstrip("/\\").replace("\\", "/")
        if not clean:
            raise ValueError("文件路径不能为空")
        target = (self.root / clean).resolve()
        if target != self.root and self.root not in target.parents:
            raise ValueError("非法路径：禁止访问工作区之外的目录")
        return target

    def list_files(self, subdir: str = "") -> list[dict[str, Any]]:
        base = self.root if not subdir.strip() else self._safe_resolve(subdir)
        if not base.exists() or not base.is_dir():
            return []
        items: list[dict[str, Any]] = []
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted([d for d in dirnames if not d.startswith(".")])
            for fname in sorted(filenames):
                if fname.startswith("."):
                    continue
                full = Path(dirpath) / fname
                rel = full.relative_to(self.root).as_posix()
                stat = full.stat()
                items.append(
                    {
                        "path": rel,
                        "name": fname,
                        "folder": full.parent.relative_to(self.root).as_posix()
                        if full.parent != self.root
                        else "",
                        "size": stat.st_size,
                        "updated_at": datetime.fromtimestamp(
                            stat.st_mtime, tz=timezone.utc
                        ).isoformat(),
                    }
                )
        return items

    def read_file(self, rel_path: str, max_chars: int = 20000) -> dict[str, Any]:
        target = self._safe_resolve(rel_path)
        if not target.exists() or not target.is_file():
            raise FileNotFoundError(f"文件不存在: {rel_path}")
        content = target.read_text(encoding="utf-8", errors="replace")
        stat = target.stat()
        return {
            "path": target.relative_to(self.root).as_posix(),
            "content": content[:max_chars],
            "truncated": len(content) > max_chars,
            "size": stat.st_size,
            "updated_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
        }

    def write_file(self, rel_path: str, content: str, append: bool = False) -> dict[str, Any]:
        target = self._safe_resolve(rel_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        if append and target.exists():
            existing = target.read_text(encoding="utf-8", errors="replace")
            content = existing + ("\n" if existing and not existing.endswith("\n") else "") + content
        target.write_text(content, encoding="utf-8")
        stat = target.stat()
        return {
            "path": target.relative_to(self.root).as_posix(),
            "size": stat.st_size,
            "updated_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
        }

    def delete_file(self, rel_path: str) -> bool:
        target = self._safe_resolve(rel_path)
        if not target.exists() or not target.is_file():
            return False
        target.unlink()
        return True

    def save_upload(self, filename: str, data: bytes) -> dict[str, Any]:
        raw_name = Path((filename or "file.bin").replace("\\", "/")).name
        safe_name = re.sub(r"[^\w.\-\u4e00-\u9fff]+", "_", raw_name).strip("._")
        if not safe_name:
            safe_name = "file.bin"
        if len(safe_name) > 90:
            stem = Path(safe_name).stem[:72]
            suffix = Path(safe_name).suffix[:16]
            safe_name = f"{stem}{suffix}"

        date_dir = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        short_id = uuid.uuid4().hex[:8]
        rel = f"uploads/{date_dir}/{short_id}_{safe_name}"
        target = self._safe_resolve(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

        sha = hashlib.sha256(data).hexdigest()
        ext = Path(safe_name).suffix.lower()
        is_text = False
        text_preview = ""
        if len(data) <= 512 * 1024 and b"\x00" not in data[:8192]:
            if ext in _TEXT_EXTS or raw_name.lower() in ("dockerfile", "makefile", ".env"):
                is_text = True
            else:
                try:
                    data[:8192].decode("utf-8")
                    is_text = True
                except UnicodeDecodeError:
                    is_text = False
        if is_text:
            decoded = data.decode("utf-8", errors="replace")
            text_preview = decoded[:10000]

        sub = rel.removeprefix("uploads/")
        return {
            "path": rel,
            "abs_path": str(target),
            "filename": raw_name,
            "size": len(data),
            "sha256": sha,
            "url": f"/api/uploads/{sub}",
            "is_text": is_text,
            "text_preview": text_preview,
        }

    def get_context_snippet(self, max_chars: int = 1200) -> str:
        """Return compact SOUL.md + USER.md context for Yuki's prompt."""
        chunks: list[str] = []
        for fname in ("SOUL.md", "USER.md"):
            p = self.root / fname
            if p.exists() and p.is_file():
                txt = p.read_text(encoding="utf-8", errors="replace").strip()
                if txt:
                    chunks.append(f"### {fname}\n{txt[:600]}")
        joined = "\n\n".join(chunks)
        return joined[:max_chars]


workspace = WorkspaceManager()
