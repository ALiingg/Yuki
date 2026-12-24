import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import settings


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
