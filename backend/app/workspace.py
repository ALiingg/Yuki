import hashlib
import json
import os
import re
import time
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

_REPORT_INDEX_REL = "reports/.report_index.jsonl"


def _safe_report_slug(title: str) -> str:
    raw = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", (title or "report").strip().lower())
    slug = re.sub(r"-{2,}", "-", raw).strip("-_")
    return (slug or "report")[:48]


def _normalize_date_str(date_str: str | None) -> str:
    if date_str and date_str.strip():
        cleaned = re.sub(r"[^0-9A-Za-z_-]+", "", date_str.strip())[:16]
        if cleaned:
            return cleaned
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _normalize_visibility(value: str | None, default: str = "private") -> str:
    v = (value or "").strip().lower()
    return v or default


def build_report_path(
    title: str,
    task_id: str = "",
    date_str: str | None = None,
) -> str:
    """Build a collision-resistant versioned report path under `reports/`.

    Format: `reports/{date_str}-{slug}-{task_id[:8]}.md`.
    When `task_id` is absent/empty, appends a short millisecond + random suffix
    so same-day reports with identical titles never overwrite one another.
    """
    clean_date = _normalize_date_str(date_str)
    slug = _safe_report_slug(title)
    clean_tid = re.sub(r"[^0-9A-Za-z_-]+", "", (task_id or "").strip())
    if clean_tid:
        suffix = clean_tid[:8]
    else:
        ms_part = int(time.time() * 1000) % 1_000_000
        suffix = f"{ms_part:06d}-{uuid.uuid4().hex[:6]}"
    return f"reports/{clean_date}-{slug}-{suffix}.md"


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

    # --- P1-C: Versioned non-overwriting reports ---

    @staticmethod
    def build_report_path(
        title: str,
        task_id: str = "",
        date_str: str | None = None,
    ) -> str:
        return build_report_path(title, task_id=task_id, date_str=date_str)

    def _read_report_index(self) -> list[dict[str, Any]]:
        index_path = self._safe_resolve(_REPORT_INDEX_REL)
        if not index_path.exists() or not index_path.is_file():
            return []
        entries: list[dict[str, Any]] = []
        for raw_line in index_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict) and parsed.get("path"):
                    entries.append(parsed)
            except Exception:
                continue
        return entries

    def _append_report_index(self, entry: dict[str, Any]) -> None:
        index_path = self._safe_resolve(_REPORT_INDEX_REL)
        index_path.parent.mkdir(parents=True, exist_ok=True)
        with index_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def save_versioned_report(
        self,
        title: str,
        content: str,
        *,
        task_id: str,
        date_str: str | None = None,
        visibility: str = "private",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Save a report without ever overwriting an existing report file.

        Preserves every historical version and appends metadata into the
        hidden report index so `list_reports_by_title` can return both the
        latest version and full version history with visibility enforcement.
        """
        clean_title = (title or "report").strip() or "report"
        clean_date = _normalize_date_str(date_str)
        slug = _safe_report_slug(clean_title)
        clean_task_id = (task_id or "").strip()
        norm_vis = _normalize_visibility(visibility, default="private")
        meta_copy = dict(metadata) if isinstance(metadata, dict) else {}

        base_rel = build_report_path(clean_title, task_id=clean_task_id, date_str=clean_date)
        rel_path = base_rel
        target = self._safe_resolve(rel_path)

        # Collision protection: even if the exact same task_id/date/title is saved again,
        # never overwrite an existing file on disk.
        if target.exists():
            stem = base_rel[:-3] if base_rel.endswith(".md") else base_rel
            counter = 2
            while True:
                candidate = f"{stem}-v{counter}.md"
                cand_target = self._safe_resolve(candidate)
                if not cand_target.exists():
                    rel_path = candidate
                    target = cand_target
                    break
                counter += 1

        # Determine monotonic version number for this title/slug
        existing_entries = self._read_report_index()
        same_title_versions = [
            int(e.get("version") or 0)
            for e in existing_entries
            if e.get("slug") == slug
            or str(e.get("title") or "").strip().lower() == clean_title.lower()
        ]
        version_num = (max(same_title_versions) if same_title_versions else 0) + 1

        write_info = self.write_file(rel_path, content, append=False)
        now_iso = datetime.now(timezone.utc).isoformat()
        sha = hashlib.sha256(content.encode("utf-8")).hexdigest()

        record = {
            "path": write_info["path"],
            "title": clean_title,
            "slug": slug,
            "task_id": clean_task_id,
            "date": clean_date,
            "version": version_num,
            "visibility": norm_vis,
            "metadata": meta_copy,
            "size": write_info["size"],
            "sha256": sha,
            "created_at": now_iso,
            "updated_at": write_info["updated_at"],
        }
        self._append_report_index(record)
        return dict(record)

    def list_reports_by_title(
        self,
        title: str,
        *,
        allowed_visibilities: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """List all preserved versions of a report by title, newest first.

        Enforces `allowed_visibilities` fail-closed when supplied:
        - `allowed_visibilities=[]` returns `[]`.
        - Unindexed legacy files default to `visibility="private"`.
        """
        clean_title = (title or "").strip()
        if not clean_title:
            return []

        if allowed_visibilities is not None:
            allowed_set = {
                str(v).strip().lower()
                for v in allowed_visibilities
                if str(v or "").strip()
            }
            if not allowed_set:
                return []
        else:
            allowed_set = None

        target_slug = _safe_report_slug(clean_title)
        target_low = clean_title.lower()

        indexed = self._read_report_index()
        indexed_paths: set[str] = set()
        matches: list[dict[str, Any]] = []

        for entry in indexed:
            rel = str(entry.get("path") or "").strip()
            if not rel:
                continue
            try:
                p = self._safe_resolve(rel)
            except ValueError:
                continue
            if not p.exists() or not p.is_file():
                continue
            indexed_paths.add(rel)

            e_slug = str(entry.get("slug") or "")
            e_title = str(entry.get("title") or "").strip().lower()
            if e_slug != target_slug and e_title != target_low:
                continue

            vis = _normalize_visibility(entry.get("visibility"), default="private")
            if allowed_set is not None and vis not in allowed_set:
                continue

            item = dict(entry)
            item["visibility"] = vis
            item["version"] = int(entry.get("version") or 1)
            matches.append(item)

        # Also surface any unindexed legacy files under reports/ matching the slug (fail-closed: private)
        reports_dir = self.root / "reports"
        if reports_dir.exists() and reports_dir.is_dir():
            for f in sorted(reports_dir.glob("*.md")):
                if f.name.startswith("."):
                    continue
                rel = f.relative_to(self.root).as_posix()
                if rel in indexed_paths:
                    continue
                stem_low = f.stem.lower()
                if f"-{target_slug}" not in stem_low and stem_low != target_slug:
                    continue
                vis = "private"
                if allowed_set is not None and vis not in allowed_set:
                    continue
                stat = f.stat()
                ts = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat()
                matches.append(
                    {
                        "path": rel,
                        "title": clean_title,
                        "slug": target_slug,
                        "task_id": "",
                        "date": f.stem[:10] if len(f.stem) >= 10 else "",
                        "version": 0,
                        "visibility": vis,
                        "metadata": {},
                        "size": stat.st_size,
                        "sha256": "",
                        "created_at": ts,
                        "updated_at": ts,
                    }
                )

        matches.sort(
            key=lambda x: (
                int(x.get("version") or 0),
                str(x.get("created_at") or ""),
                str(x.get("path") or ""),
            ),
            reverse=True,
        )
        for idx, item in enumerate(matches):
            item["is_latest"] = idx == 0
        return matches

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


def save_versioned_report(
    title: str,
    content: str,
    *,
    task_id: str,
    date_str: str | None = None,
    visibility: str = "private",
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Module-level helper delegating to the default `workspace` instance."""
    return workspace.save_versioned_report(
        title,
        content,
        task_id=task_id,
        date_str=date_str,
        visibility=visibility,
        metadata=metadata,
    )


def list_reports_by_title(
    title: str,
    *,
    allowed_visibilities: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Module-level helper delegating to the default `workspace` instance."""
    return workspace.list_reports_by_title(
        title,
        allowed_visibilities=allowed_visibilities,
    )
