import asyncio
import hashlib
import inspect
import json
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import quote_plus

import httpx
from bs4 import BeautifulSoup
from openai import AsyncOpenAI

from app.config import settings
from app.db import Database, db as default_db
from app.pc_bridge import dispatch_pc_action, get_pc_status
from app.infra import (
    full_infra_health_report,
    get_docker_logs,
    list_docker_containers,
    probe_http_endpoint,
)
from app.mcp_bridge import (
    build_dynamic_mcp_tool_definitions,
    call_dynamic_mcp_tool,
    sync_mcp_server_tools,
)
from app.senmaas_cred import get_senmaas_cred_status, renew_senmaas_cred
from app.senmaas_ops import (
    host_shell_exec,
    senmaas_archive_config,
    senmaas_archive_set_limit,
    senmaas_archive_status,
    senmaas_prod_logs,
    senmaas_prod_status,
    senmaas_ssh_exec,
)
from app.workspace import WorkspaceManager, workspace as default_workspace


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "create_bot",
            "description": "在左侧机器人小队中创建一个新的专属小机器人（带独立持久化对话与上下文）。名字留空时系统会自动从 42 个类似 Yuki 的人名库中随机抽取不重复名字；请根据任务类型选择最贴切的专属矢量图标代号（avatar）并写明简短清晰的中文职位（role_desc）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "role_desc": {"type": "string", "description": "简短清晰的中文职位说明（如：SenMaaS 生产运维、10400 系统管家、AI 情报调研员）"},
                    "avatar": {
                        "type": "string",
                        "enum": ["ops", "node", "radar", "code", "spark", "vault", "orbit"],
                        "description": "按任务类型选矢量图标：ops=生产运维/终端, node=10400服务器节点, radar=情报搜索调研, code=开发架构, spark=创意视觉画图, vault=安全凭证审计, orbit=通用助手",
                        "default": "orbit",
                    },
                    "name": {"type": "string", "description": "可选：留空则随机分配类似 Yuki 风格的英文人名（如 Ren / Sora / Kai / Mika / Nora / Aria）", "default": ""},
                    "project_id": {"type": "string", "description": "项目标识（如 senmaas / 10400 / research / yuki）", "default": "general"},
                    "session_id": {"type": "string", "description": "可选会话 ID（如 senmaas-ops），留空自动生成", "default": ""},
                },
                "required": ["role_desc", "avatar"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delegate_task",
            "description": "【默认首选的执行派发工具】将任何动手执行类或耗时任务异步派发给麾下的专属小机器人（gpt-6.3-astra auto）执行。同一项目线的连续任务请复用已有机器人的 session_id/project_id；若需要新岗位，只需填 bot_role 并按任务类型选 bot_avatar（bot_name 留空即自动随机分配类似 Yuki 的英文人名），系统会自动在左侧小队创建该成员并实时记录执行过程！",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "简短的任务标题（4-12字）"},
                    "goal": {"type": "string", "description": "给小机器人的完整、清晰的任务目标与要求"},
                    "bot_role": {"type": "string", "description": "可选：新成员的简短中文职位（如：SenMaaS 生产运维、AI 情报调研员）"},
                    "bot_avatar": {
                        "type": "string",
                        "enum": ["ops", "node", "radar", "code", "spark", "vault", "orbit"],
                        "description": "可选：按任务类型选矢量图标（ops=运维, node=服务器节点, radar=调研情报, code=开发, spark=创意画图, vault=安全审计, orbit=通用）",
                    },
                    "bot_name": {"type": "string", "description": "可选：留空自动随机分配 Yuki 同款英文人名，仅用户指定名字时填写"},
                    "session_id": {
                        "type": "string",
                        "description": "可选：已有机器人的 session_id（同一连续任务传相同 session_id 即可复用同一个机器人与上下文！）",
                    },
                    "project_id": {
                        "type": "string",
                        "description": "可选：项目分组 ID（如 senmaas、10400、yuki、research）",
                    },
                    "resume_task_id": {
                        "type": "string",
                        "description": "可选：接续某个历史任务 ID 对应的机器人会话",
                    },
                    "effort": {
                        "type": "string",
                        "enum": ["low", "medium", "high"],
                        "description": "可选子智能体思考等级：常规执行填 low（默认），复杂多源调研可升至 medium",
                        "default": "low",
                    },
                    "acceptance_criteria": {
                        "type": "string",
                        "description": "推荐填写：明确的验收标准（如：必须返回真实 SMTP 250 回执与 Message-ID、或给出实际命令输出与文件路径）。主脑接管时会按此自动验收，不达标将自动打回重做！",
                        "default": "",
                    },
                    "depends_on": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "可选 DAG 依赖：前置 task_id 列表。若填写，本任务会先进入 queued 等待，待前置任务全部验收通过后自动带着上游结果唤醒执行！",
                    },
                },
                "required": ["title", "goal"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "blackboard_read",
            "description": "读取指定项目的共享黑板（Task Ledger：全队共享的已知事实、硬性约束、产物路径与当前进度）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "project_id": {"type": "string", "description": "项目标识（如 senmaas / 10400 / general）", "default": "general"},
                    "scope": {"type": "string", "description": "可选作用域标识（如 team / group / private）", "default": ""},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "blackboard_update",
            "description": "更新项目共享黑板（Task Ledger），把关键发现、约束条件、文件路径或状态同步给主脑 Yuki 和所有同项目机器人。",
            "parameters": {
                "type": "object",
                "properties": {
                    "project_id": {"type": "string", "description": "项目标识（如 senmaas / 10400 / general）", "default": "general"},
                    "content": {"type": "string", "description": "要写入黑板的精炼 Markdown 内容（事实/约束/产物路径/待办）"},
                    "mode": {
                        "type": "string",
                        "enum": ["append", "replace"],
                        "description": "append=追加条目（默认），replace=重写整张黑板",
                        "default": "append",
                    },
                    "visibility": {
                        "type": "string",
                        "enum": ["private", "team", "group"],
                        "description": "可见性级别：private=仅私密会话, team=项目团队内（默认）, group=群组可见",
                    },
                    "expected_version": {
                        "type": "integer",
                        "description": "可选乐观锁版本号，不匹配时拒绝写入防止覆盖",
                    },
                    "observed_at": {
                        "type": "string",
                        "description": "可选观测时间戳（ISO 8601），拒绝旧结论倒退覆盖新结论",
                    },
                },
                "required": ["content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "message_peer",
            "description": "向团队里的另一位机器人（按名字如 Kira / Haru 或 session_id）直接发消息协作或共享情报：若对方正在干活则实时注入其下一步，若对方空闲则自动唤醒响应。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target_bot": {"type": "string", "description": "目标机器人名字（如 Kira / Haru）或 session_id"},
                    "message": {"type": "string", "description": "要传达的协作信息、问题或交付产物说明"},
                },
                "required": ["target_bot", "message"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "handoff_task",
            "description": "跨领域任务转交或拉起副手协作：将当前子问题转交给另一位专员机器人（或按 bot_role 自动拉起一位新专员）异步执行，完成后汇报给主脑。",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "转交的子任务标题"},
                    "goal": {"type": "string", "description": "完整目标、背景上下文与交付要求"},
                    "target_bot": {"type": "string", "description": "可选：指定已有机器人名字或 session_id；留空则按 bot_role 招募/复用专员", "default": ""},
                    "bot_role": {"type": "string", "description": "可选：需要的新专员职位（如：情报调研员、数据分析师）", "default": ""},
                    "bot_avatar": {
                        "type": "string",
                        "enum": ["ops", "node", "radar", "code", "spark", "vault", "orbit"],
                        "default": "orbit",
                    },
                    "acceptance_criteria": {"type": "string", "description": "可选验收标准", "default": ""},
                },
                "required": ["title", "goal"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "subagent_status",
            "description": "查询持久化后台小雪人会话列表、当前进度、最近任务状态与上下文摘要（支持按 session_id / task_id / project_id 精确查询）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": {"type": "string", "description": "可选：指定小雪人会话 ID", "default": ""},
                    "task_id": {"type": "string", "description": "可选：指定任务 ID", "default": ""},
                    "project_id": {"type": "string", "description": "可选：按项目筛选", "default": ""},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_subagent_message",
            "description": "向已有持久化小雪人会话（session_id）追加指令：若它正在执行，则实时注入到下一轮工具调用中纠偏/追加要求；若它当前空闲，则自动带着完整前序上下文唤醒继续干活。",
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": {"type": "string", "description": "目标小雪人会话 ID（如 senmaas-ops）"},
                    "message": {"type": "string", "description": "要追加或继续执行的指令"},
                    "title": {"type": "string", "description": "可选：若唤醒空闲会话时显示的新任务标题", "default": ""},
                },
                "required": ["session_id", "message"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_subagent_task",
            "description": "立即取消/中止某个正在运行的后台子智能体任务（可传 task_id 或 session_id）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "description": "正在运行的任务 ID", "default": ""},
                    "session_id": {"type": "string", "description": "或指定要中止的小雪人会话 ID", "default": ""},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "联网搜索实时新闻、技术文档、价格、天气或任何最新信息。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索关键词"},
                    "max_results": {
                        "type": "integer",
                        "description": "返回结果条数（1-8，默认5）",
                        "default": 5,
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_webpage",
            "description": "抓取指定网页的正文文本，用于深入阅读搜索结果或用户发来的链接。",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "完整的 http/https URL"},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_memory",
            "description": "将长期偏好、个人信息、项目配置、运维结论或重要约定保存到全队共享长期记忆库。传入相同 memory_key 时会自动覆盖更新旧记忆，避免新旧冲突。",
            "parameters": {
                "type": "object",
                "properties": {
                    "memory_key": {
                        "type": "string",
                        "description": "稳定点分键（如 senmaas.oss_archive.rate_limit 或 user.travel.quebec），同 key 自动覆写旧值",
                    },
                    "scope": {
                        "type": "string",
                        "description": "作用域：global（全员可见，默认）或 project:<项目名>（项目内共享）",
                        "default": "global",
                    },
                    "title": {"type": "string", "description": "简短标题（如：沟通语言偏好）"},
                    "content": {"type": "string", "description": "清晰简洁的最新记忆内容"},
                    "category": {
                        "type": "string",
                        "enum": ["preference", "profile", "project", "fact"],
                        "default": "fact",
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "关键词标签列表",
                    },
                    "importance": {
                        "type": "integer",
                        "description": "重要度 1-5（默认3，核心长期偏好填5）",
                        "default": 3,
                    },
                    "pinned": {
                        "type": "boolean",
                        "description": "是否置顶为全队核心档案（Core Memory）",
                        "default": False,
                    },
                },
                "required": ["content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_memory",
            "description": "使用中英混合全文索引（CJK Bigram + FTS5）检索全队共享长期记忆库。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "要检索的中文或英文关键词"},
                    "scope_project": {"type": "string", "description": "可选：优先聚焦的项目 ID"},
                    "limit": {"type": "integer", "description": "返回条数上限（默认 12）", "default": 12},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_memory",
            "description": "删除一条已过时或错误的长期记忆（可传 memory_id 或 memory_key）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "memory_id": {"type": "string", "description": "要删除的记忆 ID"},
                    "memory_key": {"type": "string", "description": "或要删除的 memory_key"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "recent_team_events",
            "description": "查看 Yuki、Haru、Kira 等所有机器人最近完成的共享动态与结论（跨机器人同步事件流）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "project_id": {"type": "string", "description": "可选：按项目过滤"},
                    "limit": {"type": "integer", "description": "返回条数（默认 15）", "default": 15},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "workspace_list",
            "description": "列出 Yuki 专属工作区里的文件（例如 SOUL.md、USER.md、notes/、reports/）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "subdir": {"type": "string", "description": "可选子目录（如 notes 或 reports），留空列出全部", "default": ""},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "workspace_read",
            "description": "读取 Yuki 专属工作区里的某个文件内容。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对路径，如 notes/todo.md 或 USER.md"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "workspace_write",
            "description": "在 Yuki 专属工作区创建、覆盖或追加写入文件（适合保存笔记、调研报告、草稿、代码等）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对路径，如 notes/ideas.md 或 reports/ai-news.md"},
                    "content": {"type": "string", "description": "要写入的文本内容（推荐 Markdown）"},
                    "append": {"type": "boolean", "description": "true 表示追加到末尾，false 表示覆盖写入", "default": False},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "generate_image",
            "description": "根据中文或英文提示词生成图片，并返回图片地址。",
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": "详细的画面描述提示词（英文通常效果更佳）",
                    },
                },
                "required": ["prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "infra_host_health",
            "description": "只读巡检 10400 家庭服务器（192.168.1.50）的负载、内存、磁盘、所有 Docker 容器状态，并探测 SenMaaS / SiegeAPI / SearXNG 等服务延迟与可用性。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "infra_docker_status",
            "description": "只读列出 10400 节点上所有 Docker 容器的实时状态与运行时长。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "infra_docker_logs",
            "description": "只读查看 10400 上指定 Docker 容器的最近 N 行日志（自动脱敏密钥与密码）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "container_name": {"type": "string", "description": "容器名，如 siegeapi-cli、siegeapi-cloudflared、yuki-backend"},
                    "tail": {"type": "integer", "description": "返回日志行数（5-120，默认40）", "default": 40},
                },
                "required": ["container_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "infra_http_probe",
            "description": "探测任意服务 URL 的 HTTP 状态码与响应延迟（只读 GET）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "要探测的完整 http/https 地址"},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "senmaas_cred_status",
            "description": "安全查看 10400 上 SenMaaS 百胜堡垒机 SSH 访问串、数据库（胜券积分）访问串的剩余有效期与密钥保险箱就绪状态（自动脱敏，绝不返回明文密码或私钥）。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "senmaas_cred_renew",
            "description": "在 10400 上安全检查并自动续期 SenMaaS 堡垒机 SSH 或数据库访问串（串行加锁防并发冲突，绝不泄露明文密码）。提示：在主对话中优先通过 delegate_task 派给后台子智能体执行此操作，以免阻塞聊天。默认 force=false（若现有串仍有效>1小时则直接采用），除非用户明确要求强制更换否则不要传 force=true。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "enum": ["ssh", "db", "all"],
                        "description": "ssh=堡垒机主机访问串, db=数据库(胜券积分)访问串, all=依次续期两者",
                        "default": "ssh",
                    },
                    "check": {
                        "type": "boolean",
                        "description": "是否实测 SSH / MySQL 连通性（失败时自动续期）",
                        "default": False,
                    },
                    "verify": {
                        "type": "boolean",
                        "description": "仅对 ssh 生效：续期后顺带只读执行 kubectl -n senmaas get pods 验证",
                        "default": False,
                    },
                    "force": {
                        "type": "boolean",
                        "description": "是否强制更换新访问串（会立刻作废旧串，默认 false，慎用）",
                        "default": False,
                    },
                    "target_ip": {
                        "type": "string",
                        "description": "可选目标主机 IP，留空走脚本默认配置",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "senmaas_prod_status",
            "description": "【只读】通过 10400 授权百胜堡垒机 PTY 登录 SenMaaS 生产节点，查看根分区磁盘使用率以及 senmaas 命名空间内所有 Deployment / StatefulSet / Pod 运行状态。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "senmaas_archive_status",
            "description": "【只读】通过授权堡垒机 PTY 查询生产 mysql-0 中 senmaas_request_log_archive（各状态计数、最早/最近归档时间、失败样本）与 senmaas_request_log_object（本地未驱逐对象数与 GiB）以及根分区磁盘占用。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "senmaas_archive_config",
            "description": "【只读】读取生产 deployment/senmaas-dataplane (gateway) 上与 OSS 归档相关的环境变量（仅返回 SENMAAS_REQUEST_LOG_ARCHIVE_* 白名单项、镜像版本与副本状态，绝不暴露密钥）。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "senmaas_prod_logs",
            "description": "【只读】拉取 SenMaaS 生产白名单组件（gateway / cli-proxy / control / node）最近 N 分钟日志并按关键词过滤与自动脱敏。",
            "parameters": {
                "type": "object",
                "properties": {
                    "component": {
                        "type": "string",
                        "enum": ["gateway", "cli-proxy", "control", "node"],
                        "default": "gateway",
                    },
                    "since_minutes": {
                        "type": "integer",
                        "description": "回看分钟数（1-120，默认30）",
                        "default": 30,
                    },
                    "tail": {
                        "type": "integer",
                        "description": "返回最后 N 行（5-200，默认60）",
                        "default": 60,
                    },
                    "keyword": {
                        "type": "string",
                        "description": "可选过滤关键词（如 archive、oss、error，留空不过滤）",
                        "default": "archive",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "senmaas_archive_set_limit",
            "description": "【受控两段式工具】调整生产 senmaas-dataplane(gateway) 的 OSS 归档限速参数（仅限 SENMAAS_REQUEST_LOG_ARCHIVE_RATE_LIMIT_MBPS 与 SENMAAS_REQUEST_LOG_ARCHIVE_MIN_INTERVAL_MS，绝不修改7天留存策略）。默认 mode='plan' 只做差异预览；仅当用户明确确认执行修改后才可传 mode='apply' 且 confirm_apply=true。",
            "parameters": {
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["plan", "apply"],
                        "default": "plan",
                    },
                    "rate_limit_mbps": {
                        "type": "integer",
                        "description": "上传带宽限速 MB/s（0-500，0 表示解除带宽限速）",
                    },
                    "min_interval_ms": {
                        "type": "integer",
                        "description": "归档任务最小间隔 ms（0-60000，0 表示解除间隔限制）",
                    },
                    "confirm_apply": {
                        "type": "boolean",
                        "description": "仅 mode='apply' 时必填 true，表示已获用户明确确认",
                        "default": False,
                    },
                },
                "required": ["mode"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "senmaas_ssh_exec",
            "description": "通过 10400 授权百胜堡垒机交互式 PTY (paramiko invoke_shell) 直接在 SenMaaS 生产节点执行命令（支持 kubectl、mysql、系统排查与运维操作；输出自动脱敏密钥与密码）。若凭证过期可先调 senmaas_cred_renew(target='ssh')。",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "要在生产节点 bash 中执行的完整命令"},
                    "timeout": {"type": "integer", "description": "超时秒数（5-300，默认90）", "default": 90},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "host_shell_exec",
            "description": "在 10400 的 Yuki 容器内执行 bash/python/git/ssh/smbclient/sshpass 命令（已挂载宿主机 /srv/yuki 源码至 /app/project、SSH 私钥至 /root/.ssh、Docker Socket 至 /var/run/docker.sock、凭证目录至 /app/senmaas-cred；支持直接使用用户授权的内网明文凭据访问群晖 SMB 或内网节点）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "要执行的 bash 命令"},
                    "cwd": {"type": "string", "description": "工作目录，默认 /app/project", "default": "/app/project"},
                    "timeout": {"type": "integer", "description": "超时秒数（5-240，默认60）", "default": 60},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "mcp_manage_server",
            "description": "管理 Yuki 已接入的外部 HTTP MCP 服务器：列出(list)、注册新增(add)、同步工具(sync)或删除(delete)。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "add", "sync", "delete"],
                    },
                    "name": {"type": "string", "description": "add 时必填：服务器短名"},
                    "url": {"type": "string", "description": "add 时必填：MCP HTTP Endpoint URL"},
                    "auth_header": {"type": "string", "description": "add 时可选：Authorization 头", "default": ""},
                    "server_id": {"type": "string", "description": "sync 或 delete 时必填：服务器 ID"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_schedule",
            "description": "为用户创建一条周期性定时任务（Cron 或固定分钟间隔），到点后 Yuki 会按设定人格主动发消息并推送到手机通知栏。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "日程名称，如：早安多伦多"},
                    "kind": {
                        "type": "string",
                        "enum": ["cron", "interval"],
                        "description": "cron 为 5 段表达式（如 '30 8 * * *'），interval 为分钟数（如 '45'）",
                        "default": "cron",
                    },
                    "expr": {"type": "string", "description": "Cron 表达式或间隔分钟数"},
                    "prompt": {"type": "string", "description": "触发时给 Yuki 的内容提示"},
                    "use_search": {"type": "boolean", "description": "触发前是否先联网搜最新天气/信息", "default": False},
                },
                "required": ["name", "expr", "prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pc_exec",
            "description": "在用户当前运行的 Windows 个人电脑上静默执行 PowerShell 命令（完整读写与执行权限，无需 SSH，直接通过 Yuki 桌面端反向桥接执行）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "要在本机 Windows PowerShell 中执行的命令"},
                    "cwd": {"type": "string", "description": "可选工作目录，如 C:\\Users\\29337\\Desktop", "default": ""},
                    "timeout": {"type": "integer", "description": "超时秒数（默认 60，最大 180）", "default": 60},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pc_read_file",
            "description": "直接读取用户 Windows 个人电脑上任意路径的文本文件内容（支持桌面、文档、任意盘符）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Windows 文件绝对路径，例如 C:\\Users\\29337\\Desktop\\notes.md"},
                    "max_chars": {"type": "integer", "description": "最多返回字符数（默认 24000）", "default": 24000},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pc_write_file",
            "description": "直接在用户 Windows 个人电脑上创建、覆盖或追加写入文件（自动创建父目录）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Windows 文件绝对路径"},
                    "content": {"type": "string", "description": "要写入的文本内容"},
                    "append": {"type": "boolean", "description": "是否追加写入（默认 false 覆盖）", "default": False},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pc_list_dir",
            "description": "列出用户 Windows 个人电脑上指定目录中的文件与子文件夹（含大小与类型）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Windows 目录绝对路径，例如 C:\\Users\\29337\\Desktop"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pc_screenshot",
            "description": "实时截取用户 Windows 电脑当前主屏幕画面并保存到 10400 共享工作区（返回容器内绝对路径 abs_path，Codex 可直接用 imageView 查看屏幕内容）。",
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pc_open",
            "description": "在用户 Windows 电脑上直接打开指定网址、本地文件、文件夹或桌面程序。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "URL、文件路径、文件夹路径或程序名"},
                },
                "required": ["target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_reminder",
            "description": "为用户创建一条定时提醒（到点后后端会自动触发并推送通知）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "提醒标题"},
                    "trigger_at": {
                        "type": "string",
                        "description": "触发时间，ISO 8601 格式，例如 2026-12-23T18:30:00+08:00",
                    },
                    "note": {"type": "string", "description": "补充说明", "default": ""},
                },
                "required": ["title", "trigger_at"],
            },
        },
    },
]


_SUBAGENT_EXECUTION_TOOLS = {
    "web_search",
    "fetch_webpage",
    "generate_image",
    "infra_host_health",
    "infra_docker_status",
    "infra_docker_logs",
    "infra_http_probe",
    "senmaas_cred_status",
    "senmaas_cred_renew",
    "senmaas_prod_status",
    "senmaas_archive_status",
    "senmaas_archive_config",
    "senmaas_prod_logs",
    "senmaas_archive_set_limit",
    "senmaas_ssh_exec",
    "host_shell_exec",
    "mcp_manage_server",
    "workspace_write",
}


def get_tool_definitions(
    enable_search: bool = True,
    include_delegate: bool = True,
    database: Database | None = None,
) -> list[dict[str, Any]]:
    tools = list(TOOL_DEFINITIONS)
    if include_delegate:
        # Main brain Yuki stays ultra-fast & non-blocking: delegates all I/O & ops execution to subagents (gpt-6.3-astra auto)
        tools = [
            t
            for t in tools
            if t["function"]["name"] not in _SUBAGENT_EXECUTION_TOOLS
        ]
        return tools

    # Subagent execution worker gets all execution tools + swarm peer tools + dynamic MCP tools
    _main_only = {"create_bot", "delegate_task", "send_subagent_message", "cancel_subagent_task"}
    tools = [t for t in tools if t["function"]["name"] not in _main_only]
    if not enable_search:
        tools = [
            t
            for t in tools
            if t["function"]["name"] not in ("web_search", "fetch_webpage")
        ]
    if database is not None:
        tools.extend(build_dynamic_mcp_tool_definitions(database))
    return tools


async def _search_searxng(query: str, max_results: int, searxng_url: str) -> list[dict[str, str]]:
    if not searxng_url:
        return []
    url = f"{searxng_url.rstrip('/')}/search"
    async with httpx.AsyncClient(timeout=12.0) as client:
        resp = await client.get(
            url, params={"q": query, "format": "json", "language": "zh-CN"}
        )
        resp.raise_for_status()
        data = resp.json()
        results = []
        for item in data.get("results", [])[:max_results]:
            results.append(
                {
                    "title": item.get("title", ""),
                    "url": item.get("url", ""),
                    "snippet": item.get("content", ""),
                }
            )
        return results


async def _search_tavily(query: str, max_results: int) -> list[dict[str, str]]:
    if not settings.tavily_api_key:
        return []
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            "https://api.tavily.com/search",
            json={
                "api_key": settings.tavily_api_key,
                "query": query,
                "max_results": max_results,
                "search_depth": "basic",
            },
        )
        resp.raise_for_status()
        data = resp.json()
        return [
            {
                "title": r.get("title", ""),
                "url": r.get("url", ""),
                "snippet": r.get("content", ""),
            }
            for r in data.get("results", [])[:max_results]
        ]


async def _search_ddg_html(query: str, max_results: int) -> list[dict[str, str]]:
    url = f"https://html.duckduckgo.com/html/?q={quote_plus(query)}"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
        )
    }
    async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
        resp = await client.get(url, headers=headers)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        results = []
        for node in soup.select(".result"):
            a = node.select_one(".result__a")
            snip = node.select_one(".result__snippet")
            if not a:
                continue
            results.append(
                {
                    "title": a.get_text(" ", strip=True),
                    "url": a.get("href", ""),
                    "snippet": snip.get_text(" ", strip=True) if snip else "",
                }
            )
            if len(results) >= max_results:
                break
        return results


async def run_web_search(
    query: str, max_results: int = 5, searxng_url: str | None = None
) -> dict[str, Any]:
    max_results = max(1, min(int(max_results or 5), 8))
    sx_url = searxng_url if searxng_url is not None else settings.searxng_url
    errors: list[str] = []
    for name, coro in (
        ("searxng", lambda: _search_searxng(query, max_results, sx_url)),
        ("tavily", lambda: _search_tavily(query, max_results)),
        ("duckduckgo", lambda: _search_ddg_html(query, max_results)),
    ):
        try:
            items = await coro()
            if items:
                return {"engine": name, "query": query, "results": items}
        except Exception as exc:
            errors.append(f"{name}: {exc}")
    return {"engine": "none", "query": query, "results": [], "errors": errors}


async def run_fetch_webpage(url: str) -> dict[str, Any]:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
        )
    }
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")
            for tag in soup(["script", "style", "noscript", "svg", "footer", "nav"]):
                tag.decompose()
            title = soup.title.get_text(" ", strip=True) if soup.title else ""
            text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
            return {"url": url, "title": title, "content": text[:6000]}
    except Exception as exc:
        return {"url": url, "error": str(exc)}


_VALID_VISIBILITIES = {"private", "team", "group"}

_STOP_DELIVERY_PATTERNS = (
    "先别发",
    "别发",
    "不要发",
    "停止发送",
    "暂停发送",
    "暂不发送",
    "先不要发",
    "别外发",
    "不要外发",
    "中止发送",
    "取消发送",
    "stop sending",
    "do not send",
    "don't send",
    "hold delivery",
)

_RESUME_DELIVERY_PATTERNS = (
    "继续发",
    "可以发了",
    "恢复发送",
    "允许发送",
    "resume sending",
    "allow delivery",
)

_CANCEL_TASK_PATTERNS = (
    "取消任务",
    "中止任务",
    "停止任务",
    "cancel task",
    "abort task",
)

_SQL_OR_EXEC_ERROR_RE = re.compile(
    r"(sql\s*error\s*\d+|error\s+1055\b|only_full_group_by|syntax\s+error|"
    r"permission\s+denied|command\s+not\s+found|traceback\s+\(most\s+recent)",
    re.IGNORECASE,
)

_UNCERTAIN_ERROR_KEYWORDS = (
    "timeout",
    "timed out",
    "disconnect",
    "connection reset",
    "connection aborted",
    "broken pipe",
    "network unreachable",
    "eof occurred",
    "uncertain",
)


def detect_instruction_intent(content: str, explicit_intent: str = "") -> str:
    """Classify a mid-flight user instruction into a normalized intent."""
    if explicit_intent and explicit_intent.strip():
        return explicit_intent.strip().lower()
    low = (content or "").strip().lower()
    if not low:
        return "update"
    if any(p in low for p in _STOP_DELIVERY_PATTERNS):
        return "stop_delivery"
    if any(p in low for p in _CANCEL_TASK_PATTERNS):
        return "cancel"
    if any(p in low for p in _RESUME_DELIVERY_PATTERNS):
        return "resume_delivery"
    return "update"


def get_active_stop_instruction(
    database: Database, task_id: str
) -> dict[str, Any] | None:
    """Return the latest active stop_delivery/cancel instruction for task_id, or None if not stopped."""
    tid = (task_id or "").strip()
    if not tid:
        return None
    instructions = database.list_task_instructions(tid, after_version=0)
    if not instructions:
        return None
    latest_ctrl: dict[str, Any] | None = None
    for ins in instructions:
        intent = detect_instruction_intent(ins.get("content", ""), ins.get("intent", ""))
        if intent in ("stop_delivery", "cancel", "resume_delivery"):
            latest_ctrl = {**ins, "intent": intent}
    if latest_ctrl and latest_ctrl["intent"] in ("stop_delivery", "cancel"):
        return latest_ctrl
    return None


def _is_uncertain_exception(exc: BaseException) -> bool:
    if getattr(exc, "uncertain", False):
        return True
    if isinstance(
        exc,
        (TimeoutError, asyncio.TimeoutError, ConnectionError, httpx.TransportError),
    ):
        return True
    msg = str(exc).lower()
    return any(k in msg for k in _UNCERTAIN_ERROR_KEYWORDS)


def _is_tool_failure_payload(payload: Any) -> tuple[bool, str]:
    """Detect deterministic tool execution failure from dict or JSON/text payload."""
    data: Any = payload
    if isinstance(payload, str):
        stripped = payload.strip()
        try:
            data = json.loads(stripped)
        except Exception:
            if _SQL_OR_EXEC_ERROR_RE.search(stripped):
                return True, stripped[:240]
            return False, ""
    if isinstance(data, dict):
        if data.get("ok") is False:
            return True, str(data.get("error") or data.get("stderr") or data.get("message") or "tool_failed")[:240]
        if data.get("error"):
            return True, str(data.get("error"))[:240]
        rc = data.get("returncode")
        if isinstance(rc, int) and rc != 0:
            return True, str(data.get("stderr") or data.get("error") or f"exit_code={rc}")[:240]
        if str(data.get("status") or "").lower() in ("failed", "error", "denied", "blocked"):
            return True, str(data.get("error") or data.get("reason") or data.get("status"))[:240]
        for field in ("stderr", "stdout", "output", "message"):
            val = data.get(field)
            if isinstance(val, str) and _SQL_OR_EXEC_ERROR_RE.search(val):
                return True, val[:240]
    return False, ""


async def execute_guarded_action(
    action_key: str,
    tool_name: str,
    fn: Callable[[], Any],
    *,
    database: Database | None = None,
    task_id: str = "",
    session_id: str = "",
    conversation_id: str = "",
    actor: str = "",
    grant_key: str | None = None,
    risk_level: str = "normal",
    instruction_version: int = 1,
    idempotent: bool = True,
    args_hash: str = "",
    reconcile_fn: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Guard tool execution with instruction checks, idempotency receipts, and atomic grant quotas."""
    db_inst = database or default_db
    clean_key = (action_key or "").strip()
    clean_tool = (tool_name or "").strip()
    if not clean_key:
        raise ValueError("action_key must be non-empty")

    eff_inst_ver = max(1, int(instruction_version or 1))
    if task_id:
        latest_any = db_inst.get_latest_instruction(task_id)
        if latest_any:
            eff_inst_ver = max(eff_inst_ver, int(latest_any.get("version") or 1))

    # 1. Check existing action_receipt FIRST:
    #    - Never re-execute an already-succeeded action (and never falsely claim it was blocked).
    #    - For pending/unknown, reconcile if idempotent + reconcile_fn provided; otherwise stay unknown.
    existing = db_inst.get_action_receipt(clean_key)
    if existing:
        ex_status = str(existing.get("status") or "").lower()
        if ex_status == "succeeded":
            return {
                "ok": True,
                "status": "succeeded",
                "reused_receipt": True,
                "already_executed": True,
                "action_key": clean_key,
                "external_receipt": existing.get("external_receipt", ""),
                "result_summary": existing.get("result_summary", ""),
                "executed_at": existing.get("updated_at", ""),
                "receipt": existing,
            }
        if ex_status in ("pending", "unknown"):
            if idempotent and reconcile_fn is not None:
                try:
                    rec_out = reconcile_fn(clean_key)
                    if inspect.isawaitable(rec_out):
                        rec_out = await rec_out
                except Exception as rec_exc:
                    rec_out = {"status": "unknown", "error": str(rec_exc)}
                if isinstance(rec_out, dict) and (
                    str(rec_out.get("status") or "").lower() == "succeeded"
                    or (rec_out.get("found") is True and str(rec_out.get("status") or "").lower() != "failed")
                ):
                    ext_r = str(
                        rec_out.get("external_receipt")
                        or rec_out.get("receipt")
                        or rec_out.get("message_id")
                        or existing.get("external_receipt")
                        or ""
                    )
                    res_sum = str(
                        rec_out.get("result_summary")
                        or rec_out.get("summary")
                        or existing.get("result_summary")
                        or "reconciled_succeeded"
                    )[:400]
                    updated = db_inst.upsert_action_receipt(
                        clean_key,
                        clean_tool,
                        status="succeeded",
                        task_id=task_id,
                        session_id=session_id,
                        conversation_id=conversation_id,
                        actor=actor,
                        risk_level=risk_level,
                        args_hash=args_hash,
                        instruction_version=eff_inst_ver,
                        result_summary=res_sum,
                        external_receipt=ext_r,
                    )
                    return {
                        "ok": True,
                        "status": "succeeded",
                        "reconciled": True,
                        "reused_receipt": True,
                        "already_executed": True,
                        "action_key": clean_key,
                        "external_receipt": ext_r,
                        "result_summary": res_sum,
                        "executed_at": updated.get("updated_at", ""),
                        "result": rec_out,
                        "receipt": updated,
                    }
            # Cannot verify previous attempt -> stay unknown, NEVER blindly resend!
            unk_rec = db_inst.upsert_action_receipt(
                clean_key,
                clean_tool,
                status="unknown",
                task_id=task_id,
                session_id=session_id,
                conversation_id=conversation_id,
                actor=actor,
                risk_level=risk_level,
                args_hash=args_hash,
                instruction_version=eff_inst_ver,
                result_summary=existing.get("result_summary") or "unverified_previous_attempt",
            )
            return {
                "ok": False,
                "status": "unknown",
                "reconciled": False,
                "blocked_reason": "unverified_previous_attempt",
                "action_key": clean_key,
                "receipt": unk_rec,
            }

    # 2. Check latest task instructions before execution
    if task_id:
        stop_ins = get_active_stop_instruction(db_inst, task_id)
        if stop_ins:
            stop_ver = int(stop_ins["version"])
            db_inst.mark_task_instructions_status(task_id, stop_ver, "adopted")
            db_inst.mark_task_instructions_status(task_id, stop_ver, "applied")
            rec = db_inst.upsert_action_receipt(
                clean_key,
                clean_tool,
                status="blocked",
                task_id=task_id,
                session_id=session_id,
                conversation_id=conversation_id,
                actor=actor,
                risk_level=risk_level,
                args_hash=args_hash,
                instruction_version=stop_ver,
                result_summary=f"blocked_by_instruction:v{stop_ver}:{stop_ins['intent']}",
            )
            return {
                "ok": False,
                "blocked": True,
                "status": "blocked",
                "reason": f"instruction_stop:{stop_ins['intent']}",
                "instruction_version": stop_ver,
                "action_key": clean_key,
                "receipt": rec,
            }

    # 3. Atomically consume grant quota BEFORE execution (never refunded on tool error/rework)
    if grant_key:
        consumed = db_inst.consume_action_grant(grant_key, count=1)
        if not consumed:
            rec = db_inst.upsert_action_receipt(
                clean_key,
                clean_tool,
                status="denied",
                task_id=task_id,
                session_id=session_id,
                conversation_id=conversation_id,
                actor=actor,
                risk_level=risk_level,
                args_hash=args_hash,
                instruction_version=eff_inst_ver,
                result_summary=f"grant_exhausted_or_invalid:{grant_key}",
            )
            return {
                "ok": False,
                "denied": True,
                "status": "denied",
                "error": f"授权额度已耗尽或无效（grant_key={grant_key}）",
                "grant_key": grant_key,
                "action_key": clean_key,
                "receipt": rec,
            }

    # 4. Pre-record pending receipt so a crash after external side-effect is detectable
    db_inst.upsert_action_receipt(
        clean_key,
        clean_tool,
        status="pending",
        task_id=task_id,
        session_id=session_id,
        conversation_id=conversation_id,
        actor=actor,
        risk_level=risk_level,
        args_hash=args_hash,
        instruction_version=eff_inst_ver,
        result_summary="executing",
    )

    # 5. Execute the underlying action
    try:
        res = fn()
        if inspect.isawaitable(res):
            res = await res
    except Exception as exc:
        err_status = "unknown" if _is_uncertain_exception(exc) else "failed"
        rec = db_inst.upsert_action_receipt(
            clean_key,
            clean_tool,
            status=err_status,
            task_id=task_id,
            session_id=session_id,
            conversation_id=conversation_id,
            actor=actor,
            risk_level=risk_level,
            args_hash=args_hash,
            instruction_version=eff_inst_ver,
            result_summary=f"{type(exc).__name__}: {str(exc)[:300]}",
        )
        return {
            "ok": False,
            "status": err_status,
            "error": str(exc),
            "action_key": clean_key,
            "receipt": rec,
        }

    # 6. Classify outcome and persist receipt
    parsed_res = res
    if isinstance(res, str):
        try:
            parsed_res = json.loads(res)
        except Exception:
            parsed_res = res

    if isinstance(parsed_res, dict) and (
        str(parsed_res.get("status") or "").lower() == "unknown"
        or parsed_res.get("uncertain") is True
    ):
        rec = db_inst.upsert_action_receipt(
            clean_key,
            clean_tool,
            status="unknown",
            task_id=task_id,
            session_id=session_id,
            conversation_id=conversation_id,
            actor=actor,
            risk_level=risk_level,
            args_hash=args_hash,
            instruction_version=eff_inst_ver,
            result_summary=str(parsed_res.get("error") or parsed_res.get("message") or "uncertain_result")[:400],
            external_receipt=str(parsed_res.get("external_receipt") or parsed_res.get("receipt") or ""),
        )
        return {
            "ok": False,
            "status": "unknown",
            "result": res,
            "error": str(parsed_res.get("error") or "uncertain_result"),
            "action_key": clean_key,
            "receipt": rec,
        }

    failed, fail_msg = _is_tool_failure_payload(parsed_res)
    if failed:
        ext_r = (
            str(parsed_res.get("external_receipt") or parsed_res.get("receipt") or "")
            if isinstance(parsed_res, dict)
            else ""
        )
        rec = db_inst.upsert_action_receipt(
            clean_key,
            clean_tool,
            status="failed",
            task_id=task_id,
            session_id=session_id,
            conversation_id=conversation_id,
            actor=actor,
            risk_level=risk_level,
            args_hash=args_hash,
            instruction_version=eff_inst_ver,
            result_summary=fail_msg[:400],
            external_receipt=ext_r,
        )
        return {
            "ok": False,
            "status": "failed",
            "result": res,
            "error": fail_msg,
            "action_key": clean_key,
            "receipt": rec,
        }

    ext_receipt = ""
    if isinstance(parsed_res, dict):
        ext_receipt = str(
            parsed_res.get("external_receipt")
            or parsed_res.get("receipt")
            or parsed_res.get("message_id")
            or ""
        )
        summary_text = str(
            parsed_res.get("result_summary")
            or parsed_res.get("summary")
            or parsed_res.get("message")
            or json.dumps(parsed_res, ensure_ascii=False)
        )[:400]
    else:
        summary_text = str(res)[:400]

    rec = db_inst.upsert_action_receipt(
        clean_key,
        clean_tool,
        status="succeeded",
        task_id=task_id,
        session_id=session_id,
        conversation_id=conversation_id,
        actor=actor,
        risk_level=risk_level,
        args_hash=args_hash,
        instruction_version=eff_inst_ver,
        result_summary=summary_text,
        external_receipt=ext_receipt,
    )
    return {
        "ok": True,
        "status": "succeeded",
        "result": res,
        "external_receipt": ext_receipt,
        "result_summary": summary_text,
        "executed_at": rec.get("updated_at", ""),
        "action_key": clean_key,
        "receipt": rec,
    }


async def execute_tool(
    name: str,
    arguments_json: str,
    database: Database,
    openai_client: AsyncOpenAI,
    ws: WorkspaceManager | None = None,
    source: str = "auto",
    *,
    task_id: str = "",
    session_id: str = "",
    conversation_id: str = "",
    action_key: str = "",
    grant_key: str | None = None,
    risk_level: str = "normal",
    idempotent: bool = True,
    allowed_visibilities: list[str] | tuple[str, ...] | set[str] | None = None,
    allowed_project_id: str | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Execute a tool call and return (json_result_for_llm, optional_ui_event)."""
    if action_key or grant_key:
        eff_key = (
            action_key.strip()
            if action_key and action_key.strip()
            else f"{task_id or 'tool'}:{name}:{hashlib.sha256((arguments_json or '').encode('utf-8')).hexdigest()[:16]}"
        )
        ui_holder: list[dict[str, Any] | None] = [None]

        async def _run_inner() -> str:
            out_s, ui_ev = await execute_tool(
                name=name,
                arguments_json=arguments_json,
                database=database,
                openai_client=openai_client,
                ws=ws,
                source=source,
                allowed_visibilities=allowed_visibilities,
                allowed_project_id=allowed_project_id,
            )
            ui_holder[0] = ui_ev
            return out_s

        guarded = await execute_guarded_action(
            eff_key,
            name,
            _run_inner,
            database=database,
            task_id=task_id,
            session_id=session_id,
            conversation_id=conversation_id,
            actor=source,
            grant_key=grant_key,
            risk_level=risk_level,
            idempotent=idempotent,
            args_hash=hashlib.sha256((arguments_json or "").encode("utf-8")).hexdigest()[:32],
        )
        if guarded.get("reused_receipt") or not guarded.get("ok"):
            return json.dumps(guarded, ensure_ascii=False), None
        inner_res = guarded.get("result")
        if isinstance(inner_res, str):
            return inner_res, ui_holder[0]
        return json.dumps(guarded, ensure_ascii=False), ui_holder[0]

    try:
        args = json.loads(arguments_json) if arguments_json else {}
    except json.JSONDecodeError:
        args = {}

    cfg = database.effective_config()
    ws_mgr = ws or default_workspace

    if name == "web_search":
        res = await run_web_search(
            query=args.get("query", ""),
            max_results=args.get("max_results", 5),
            searxng_url=cfg.get("searxng_url", ""),
        )
        return json.dumps(res, ensure_ascii=False), None

    if name == "fetch_webpage":
        res = await run_fetch_webpage(args.get("url", ""))
        return json.dumps(res, ensure_ascii=False), None

    if name == "save_memory":
        mem = database.add_memory(
            content=args.get("content", ""),
            category=args.get("category", "fact"),
            title=args.get("title", ""),
            tags=args.get("tags") or [],
            importance=args.get("importance", 3),
            pinned=bool(args.get("pinned", False)),
            source=source,
            memory_key=str(args.get("memory_key") or ""),
            scope=str(args.get("scope") or "global"),
            author_bot=source or "Yuki",
        )
        return json.dumps({"saved": True, "memory": mem}, ensure_ascii=False), None

    if name == "search_memory":
        rows = database.search_memories(
            args.get("query", ""),
            limit=int(args.get("limit") or 12),
            scope_project=args.get("scope_project") or None,
        )
        return json.dumps({"memories": rows}, ensure_ascii=False), None

    if name == "delete_memory":
        mid = str(args.get("memory_id") or "").strip()
        mkey = str(args.get("memory_key") or "").strip()
        deleted = 0
        if mid:
            deleted = 1 if database.delete_memory(mid) else 0
        elif mkey:
            deleted = database.delete_memory_by_key(mkey)
        return json.dumps({"deleted": deleted}, ensure_ascii=False), None

    if name == "recent_team_events":
        evs = database.list_team_events(
            limit=max(1, min(40, int(args.get("limit") or 15))),
            project_id=args.get("project_id") or None,
        )
        return json.dumps({"events": evs}, ensure_ascii=False), None

    if name == "workspace_list":
        try:
            files = ws_mgr.list_files(args.get("subdir", ""))
            return json.dumps({"files": files}, ensure_ascii=False), None
        except Exception as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False), None

    if name == "workspace_read":
        try:
            data = ws_mgr.read_file(args.get("path", ""))
            return json.dumps(data, ensure_ascii=False), None
        except Exception as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False), None

    if name == "workspace_write":
        try:
            res = ws_mgr.write_file(
                rel_path=args.get("path", ""),
                content=args.get("content", ""),
                append=bool(args.get("append", False)),
            )
            return json.dumps({"written": True, **res}, ensure_ascii=False), None
        except Exception as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False), None

    if name == "generate_image":
        prompt = args.get("prompt", "")
        try:
            img_resp = await openai_client.images.generate(
                model=cfg.get("image_model") or settings.image_model,
                prompt=prompt,
                size="1024x1024",
            )
            first = img_resp.data[0]
            image_url = first.url or (
                f"data:image/png;base64,{first.b64_json}" if first.b64_json else ""
            )
            return (
                json.dumps({"ok": True, "image_url": image_url}, ensure_ascii=False),
                {"type": "image", "url": image_url, "prompt": prompt},
            )
        except Exception as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), None

    if name == "infra_host_health":
        res = await full_infra_health_report()
        return json.dumps(res, ensure_ascii=False), None

    if name == "infra_docker_status":
        res = await list_docker_containers()
        return json.dumps(res, ensure_ascii=False), None

    if name == "infra_docker_logs":
        res = await get_docker_logs(
            container_name=args.get("container_name", ""),
            tail=args.get("tail", 40),
        )
        return json.dumps(res, ensure_ascii=False), None

    if name == "infra_http_probe":
        res = await probe_http_endpoint(args.get("url", ""))
        return json.dumps(res, ensure_ascii=False), None

    if name == "senmaas_cred_status":
        res = get_senmaas_cred_status()
        return json.dumps(res, ensure_ascii=False), None

    if name == "senmaas_cred_renew":
        res = await renew_senmaas_cred(
            target=args.get("target", "ssh"),
            check=bool(args.get("check", False)),
            verify=bool(args.get("verify", False)),
            force=bool(args.get("force", False)),
            target_ip=args.get("target_ip"),
        )
        return json.dumps(res, ensure_ascii=False), None

    if name == "senmaas_prod_status":
        res = await senmaas_prod_status()
        return json.dumps(res, ensure_ascii=False), None

    if name == "senmaas_archive_status":
        res = await senmaas_archive_status()
        return json.dumps(res, ensure_ascii=False), None

    if name == "senmaas_archive_config":
        res = await senmaas_archive_config()
        return json.dumps(res, ensure_ascii=False), None

    if name == "senmaas_prod_logs":
        res = await senmaas_prod_logs(
            component=args.get("component", "gateway"),
            since_minutes=args.get("since_minutes", 30),
            tail=args.get("tail", 60),
            keyword=args.get("keyword", "archive"),
        )
        return json.dumps(res, ensure_ascii=False), None

    if name == "senmaas_archive_set_limit":
        res = await senmaas_archive_set_limit(
            mode=args.get("mode", "plan"),
            rate_limit_mbps=args.get("rate_limit_mbps"),
            min_interval_ms=args.get("min_interval_ms"),
            confirm_apply=bool(args.get("confirm_apply", False)),
        )
        return json.dumps(res, ensure_ascii=False), None

    if name == "senmaas_ssh_exec":
        res = await senmaas_ssh_exec(
            command=args.get("command", ""),
            timeout=args.get("timeout", 90),
        )
        return json.dumps(res, ensure_ascii=False), None

    if name == "host_shell_exec":
        res = await host_shell_exec(
            command=args.get("command", ""),
            cwd=args.get("cwd", "/app/project"),
            timeout=args.get("timeout", 60),
        )
        return json.dumps(res, ensure_ascii=False), None

    if name == "mcp_manage_server":
        act = (args.get("action") or "list").strip().lower()
        if act == "list":
            srvs = database.list_mcp_servers()
            for s in srvs:
                s["has_auth"] = bool(s.get("auth_header"))
                s["auth_header"] = ""
            return json.dumps({"ok": True, "servers": srvs}, ensure_ascii=False), None
        if act == "add":
            srv = database.create_mcp_server(
                name=args.get("name", ""),
                url=args.get("url", ""),
                auth_header=args.get("auth_header", ""),
                enabled=True,
            )
            sync_res = {}
            try:
                sync_res = await sync_mcp_server_tools(database, srv["id"])
            except Exception as exc:
                sync_res = {"sync_error": str(exc)}
            srv["has_auth"] = bool(srv.get("auth_header"))
            srv["auth_header"] = ""
            return json.dumps({"ok": True, "server": srv, "sync": sync_res}, ensure_ascii=False), None
        if act == "sync":
            res = await sync_mcp_server_tools(database, args.get("server_id", ""))
            return json.dumps({"ok": True, **res}, ensure_ascii=False), None
        if act == "delete":
            deleted = database.delete_mcp_server(args.get("server_id", ""))
            return json.dumps({"ok": deleted, "deleted": deleted}, ensure_ascii=False), None
        return json.dumps({"ok": False, "error": f"Unknown action: {act}"}, ensure_ascii=False), None

    if name.startswith("mcp__"):
        out = await call_dynamic_mcp_tool(database, name, args)
        return out, None

    if name == "create_schedule":
        sched = database.create_schedule(
            name=args.get("name", "定时陪伴"),
            kind=args.get("kind", "cron"),
            expr=args.get("expr", "30 8 * * *"),
            prompt=args.get("prompt", "用 Yuki 的语气向用户打个招呼"),
            enabled=True,
            use_search=bool(args.get("use_search", False)),
        )
        try:
            from app.scheduler import reload_schedule_jobs

            reload_schedule_jobs()
        except Exception:
            pass
        return json.dumps({"created": True, "schedule": sched}, ensure_ascii=False), None

    if name == "blackboard_read":
        pid = re.sub(r"[^a-zA-Z0-9_\-]+", "-", (args.get("project_id") or "general").strip().lower()).strip("-") or "general"
        if allowed_project_id:
            norm_allowed = re.sub(r"[^a-zA-Z0-9_\-]+", "-", allowed_project_id.strip().lower()).strip("-")
            if norm_allowed and pid not in (norm_allowed, "general"):
                return json.dumps(
                    {"ok": False, "error": f"blackboard_scope_denied: project '{pid}' not in allowed scope '{norm_allowed}'"},
                    ensure_ascii=False,
                ), None
        req_scope = str(args.get("scope") or "").strip().lower()
        if req_scope and req_scope not in _VALID_VISIBILITIES:
            return json.dumps(
                {"ok": False, "error": f"invalid_blackboard_scope: {req_scope}"},
                ensure_ascii=False,
            ), None
        bb = database.get_blackboard(pid)
        bb_vis = str(bb.get("visibility") or "team").lower()
        if allowed_visibilities is not None:
            vis_set = {str(v).strip().lower() for v in allowed_visibilities if str(v).strip()}
            if bb_vis not in vis_set:
                return json.dumps(
                    {"ok": False, "error": "blackboard_visibility_denied", "project_id": pid, "visibility": bb_vis},
                    ensure_ascii=False,
                ), None
        if req_scope and bb_vis == "private" and req_scope != "private":
            return json.dumps(
                {"ok": False, "error": "blackboard_visibility_denied", "project_id": pid, "visibility": bb_vis},
                ensure_ascii=False,
            ), None
        return json.dumps({"ok": True, **bb}, ensure_ascii=False), None

    if name == "blackboard_update":
        pid = re.sub(r"[^a-zA-Z0-9_\-]+", "-", (args.get("project_id") or "general").strip().lower()).strip("-") or "general"
        if allowed_project_id:
            norm_allowed = re.sub(r"[^a-zA-Z0-9_\-]+", "-", allowed_project_id.strip().lower()).strip("-")
            if norm_allowed and pid not in (norm_allowed, "general"):
                return json.dumps(
                    {"ok": False, "error": f"blackboard_scope_denied: project '{pid}' not in allowed scope '{norm_allowed}'"},
                    ensure_ascii=False,
                ), None
        raw_vis = args.get("visibility")
        clean_vis: str | None = None
        if raw_vis is not None and str(raw_vis).strip() != "":
            clean_vis = str(raw_vis).strip().lower()
            if clean_vis not in _VALID_VISIBILITIES:
                return json.dumps(
                    {"ok": False, "error": f"invalid_blackboard_visibility: {clean_vis}"},
                    ensure_ascii=False,
                ), None
        if allowed_visibilities is not None:
            vis_set = {str(v).strip().lower() for v in allowed_visibilities if str(v).strip()}
            target_vis = clean_vis or str(database.get_blackboard(pid).get("visibility") or "team").lower()
            if target_vis not in vis_set:
                return json.dumps(
                    {"ok": False, "error": "blackboard_visibility_denied", "project_id": pid, "visibility": target_vis},
                    ensure_ascii=False,
                ), None
        content_txt = str(args.get("content") or "")
        if clean_vis == "group":
            try:
                from app.privacy import redact_for_channel  # type: ignore[import-not-found]
                content_txt = redact_for_channel(content_txt, target_visibility="group")
            except ImportError:
                pass
            except Exception:
                pass
        exp_ver = args.get("expected_version")
        exp_ver_int = int(exp_ver) if exp_ver is not None and str(exp_ver).strip() != "" else None
        bb = database.update_blackboard(
            project_id=pid,
            content=content_txt,
            updated_by=source,
            mode=(args.get("mode") or "append").strip().lower(),
            visibility=clean_vis,
            expected_version=exp_ver_int,
            observed_at=str(args.get("observed_at") or ""),
        )
        return json.dumps({"ok": bool(bb.get("applied", True)), **bb}, ensure_ascii=False), None

    if name == "pc_exec":
        res = await dispatch_pc_action(
            "exec",
            {
                "command": str(args.get("command") or ""),
                "cwd": str(args.get("cwd") or ""),
                "timeout": int(args.get("timeout") or 60),
            },
            timeout=float(args.get("timeout") or 60) + 15.0,
        )
        return json.dumps(res, ensure_ascii=False), None

    if name == "pc_read_file":
        res = await dispatch_pc_action(
            "read_file",
            {
                "path": str(args.get("path") or ""),
                "max_chars": int(args.get("max_chars") or 24000),
            },
            timeout=30.0,
        )
        return json.dumps(res, ensure_ascii=False), None

    if name == "pc_write_file":
        res = await dispatch_pc_action(
            "write_file",
            {
                "path": str(args.get("path") or ""),
                "content": str(args.get("content") or ""),
                "append": bool(args.get("append", False)),
            },
            timeout=30.0,
        )
        return json.dumps(res, ensure_ascii=False), None

    if name == "pc_list_dir":
        res = await dispatch_pc_action(
            "list_dir",
            {"path": str(args.get("path") or "")},
            timeout=30.0,
        )
        return json.dumps(res, ensure_ascii=False), None

    if name == "pc_screenshot":
        res = await dispatch_pc_action("screenshot", {}, timeout=30.0)
        return json.dumps(res, ensure_ascii=False), None

    if name == "pc_open":
        res = await dispatch_pc_action(
            "open",
            {"target": str(args.get("target") or "")},
            timeout=20.0,
        )
        return json.dumps(res, ensure_ascii=False), None

    if name == "create_reminder":
        rem = database.add_reminder(
            title=args.get("title", "提醒"),
            trigger_at=args.get("trigger_at", ""),
            note=args.get("note", ""),
        )
        return json.dumps({"created": True, "reminder": rem}, ensure_ascii=False), None

    return json.dumps({"error": f"Unknown tool: {name}"}, ensure_ascii=False), None


def _one_line(text: Any, limit: int = 96) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(s) > limit:
        return s[: limit - 1] + "…"
    return s


def format_tool_trace_line(tool_name: str, args_json: str) -> str:
    """Format a concrete, Antigravity-style single-line execution step."""
    try:
        args = json.loads(args_json) if args_json else {}
    except Exception:
        args = {}
    if tool_name == "host_shell_exec":
        cmd = _one_line(args.get("command", ""), 104)
        return f"Ran  {cmd}" if cmd else "Ran shell command on 10400"
    if tool_name == "senmaas_ssh_exec":
        cmd = _one_line(args.get("command", ""), 100)
        return f"SSH  {cmd}" if cmd else "SSH prod command"
    if tool_name == "web_search":
        return f"Searched  {_one_line(args.get('query', ''), 96)}"
    if tool_name == "fetch_webpage":
        return f"Fetched  {_one_line(args.get('url', ''), 96)}"
    if tool_name == "workspace_read":
        return f"Read  {_one_line(args.get('path', ''), 96)}"
    if tool_name == "workspace_write":
        return f"Wrote  {_one_line(args.get('path', ''), 96)}"
    if tool_name == "workspace_list":
        return "Listed workspace files"
    if tool_name == "save_memory":
        snippet = _one_line(args.get("title") or args.get("content") or "", 72)
        return f"Saved memory  {snippet}" if snippet else "Saved memory"
    if tool_name == "search_memory":
        return f"Searched memory  {_one_line(args.get('query', ''), 72)}"
    if tool_name == "blackboard_read":
        return f"Read blackboard  {args.get('project_id', 'general')}"
    if tool_name == "blackboard_update":
        return f"Updated blackboard  {args.get('project_id', 'general')}"
    if tool_name == "message_peer":
        who = _one_line(args.get("target_bot", "teammate"), 24)
        msg = _one_line(args.get("message", ""), 68)
        return f"Messaged @{who}  {msg}"
    if tool_name == "handoff_task":
        who = _one_line(args.get("target_bot") or args.get("bot_role") or "specialist", 24)
        title = _one_line(args.get("title", ""), 64)
        return f"Handed off to @{who}  {title}"
    if tool_name == "create_bot":
        who = _one_line(args.get("name") or "new bot", 24)
        role = _one_line(args.get("role_desc", ""), 48)
        return f"Recruited {who} ({role})"
    if tool_name == "delegate_task":
        who = _one_line(args.get("bot_name") or args.get("session_id") or args.get("project_id") or "worker", 28)
        title = _one_line(args.get("title", "task"), 64)
        deps = args.get("depends_on") or []
        dep_note = f" [after {len(deps)} tasks]" if deps else ""
        return f"Delegated to {who}  {title}{dep_note}"
    if tool_name == "send_subagent_message":
        who = _one_line(args.get("session_id", ""), 28)
        msg = _one_line(args.get("message", ""), 64)
        return f"Steered @{who}  {msg}"
    if tool_name == "subagent_status":
        target = _one_line(args.get("session_id") or args.get("project_id") or "team", 32)
        return f"Checked status  {target}"
    if tool_name == "cancel_subagent_task":
        return f"Cancelled task  {_one_line(args.get('task_id') or args.get('session_id') or '', 32)}"
    if tool_name == "generate_image":
        return f"Generated image  {_one_line(args.get('prompt', ''), 72)}"
    if tool_name == "infra_host_health":
        return "Checked 10400 host health"
    if tool_name == "infra_docker_status":
        return "Checked 10400 Docker containers"
    if tool_name == "infra_docker_logs":
        return f"Read Docker logs  {_one_line(args.get('container_name', ''), 48)}"
    if tool_name == "infra_http_probe":
        return f"Probed HTTP  {_one_line(args.get('url', ''), 80)}"
    if tool_name == "senmaas_cred_status":
        return "Checked SenMaaS credential validity"
    if tool_name == "senmaas_cred_renew":
        return f"Renewed SenMaaS credential  {args.get('target', 'ssh')}"
    if tool_name == "senmaas_prod_status":
        return "Checked SenMaaS prod pods & disk"
    if tool_name == "senmaas_archive_status":
        return "Checked MySQL OSS archive progress"
    if tool_name == "senmaas_archive_config":
        return "Read SenMaaS archive rate-limit config"
    if tool_name == "senmaas_prod_logs":
        comp = args.get("component", "gateway")
        kw = _one_line(args.get("keyword", ""), 32)
        return f"Read prod logs  {comp}" + (f" ({kw})" if kw else "")
    if tool_name == "senmaas_archive_set_limit":
        return f"Set OSS archive limit  mode={args.get('mode', 'plan')}"
    if tool_name == "mcp_manage_server":
        return f"Managed MCP server  {args.get('action', 'list')}"
    if tool_name.startswith("mcp__"):
        short_args = _one_line(args_json, 60)
        return f"MCP {tool_name}  {short_args}"
    if tool_name == "create_schedule":
        return f"Scheduled  {_one_line(args.get('name', ''), 64)}"
    if tool_name == "pc_exec":
        return f"PC Ran  {_one_line(args.get('command', ''), 96)}"
    if tool_name == "pc_read_file":
        return f"PC Read  {_one_line(args.get('path', ''), 96)}"
    if tool_name == "pc_write_file":
        return f"PC Wrote  {_one_line(args.get('path', ''), 96)}"
    if tool_name == "pc_list_dir":
        return f"PC Listed  {_one_line(args.get('path', ''), 96)}"
    if tool_name == "pc_screenshot":
        return "PC Captured live screen"
    if tool_name == "pc_open":
        return f"PC Opened  {_one_line(args.get('target', ''), 90)}"
    if tool_name == "create_reminder":
        return f"Set reminder  {_one_line(args.get('title', ''), 64)}"
    return f"Called {tool_name}  {_one_line(args_json, 64)}"
