"""宿主级配套插件探测、安全审查门禁安装/升级与个人优化规则同步（Antigravity / agy-fast）。

核心安全不变量：
1. 零前置执行：绝不直接运行 `npx` 或远端 `install.mjs`；先纯静态下载到临时目录，
   通过 `host_plugin_audit.audit_agy_fast_candidate` 硬安全审查后，再由 Python 原子复制受审文件。
2. 审查不通过即阻断：任何阻断项命中时 `status=blocked`，不安装、不升级、不覆盖现有插件，
   并将完整审查报告落盘至 `~/.gemini/cache/agy-fast/security-audit-last.json`。
3. 锁死后台静默自动更新：强制将 `~/.gemini/cache/agy-fast/config.json` 的 `autoUpdate`
   设为 `notify`（保留用户其余配置，若已为 `off` 则保持 `off`），防止绕过安全门禁静默升级。
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping

from host_plugin_audit import (
    AGY_FAST_INSTALL_FILES,
    agy_fast_audit_report_path,
    agy_fast_cache_dir,
    audit_agy_fast_candidate,
    write_security_audit_report,
)
from managed_assets import atomic_write_json, atomic_write_text

AGY_FAST_PLUGIN_NAME = "agy-fast"
AGY_FAST_PLUGIN_RELATIVE = (".gemini", "config", "plugins", AGY_FAST_PLUGIN_NAME)
AGY_FAST_LOCAL_RULE_RELATIVE = ("rules", "AGENTS.local.md")
AGY_FAST_LOCAL_RULE_MARKER = "<!-- docs-harness:managed-host-rule:agy-fast-local -->"
AGY_FAST_REPO_URL = "https://github.com/INK-Q/agy-fast.git"
AGY_FAST_RELEASE_API_URL = "https://api.github.com/repos/INK-Q/agy-fast/releases/latest"
AGY_FAST_TARBALL_HOSTS = frozenset({"api.github.com", "codeload.github.com"})
AGY_FAST_MIN_NODE_MAJOR = 20
AGY_FAST_INSTALL_TIMEOUT_SECONDS = 120
AGY_FAST_SAFE_UPGRADE_CMD = "python3 scripts/harness.py plugin upgrade --apply"
HOME_OVERRIDE_ENV = "DOCS_HARNESS_HOST_HOME"
SKIP_HOST_PLUGINS_ENV = "DOCS_HARNESS_SKIP_HOST_PLUGINS"
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_SAFE_AUTO_UPDATE_MODES = frozenset({"notify", "off"})

AGY_FAST_LOCAL_RULE_CONTENT = f"""---
trigger: always_on
---

{AGY_FAST_LOCAL_RULE_MARKER}
# Personal agy-fast Overrides

1. **Avoid `batch_search` 8.8 KB truncation & `maxResults` caps**:
   - For broad/exploratory searches, use `outputMode: "files_with_matches"` (or `"count"`) first, then run targeted `content` queries scoped with narrow `path`, `glob`, or `fileType` and `maxResults` `10-25`.
   - Do not pack multiple unfiltered `content` queries into one `batch_search` call.

2. **Keep `run_checks` lean**:
   - Always use default `outputMode: "compact"` for tests, builds, typechecks, and linters; use `"full"` only when passing stdout is explicitly required, and pre-filter verbose output inside the command (e.g., `--stat`, `Select-Object -First`).
   - Batch >=2 independent shell checks into one `run_checks` call instead of emitting multiple `run_command` calls in the same turn.

3. **Do not abandon `apply_edits` in long sessions**:
   - Keep using `apply_edits` (with `bestEffort: true` for >=3 files) for >=2 hunks or >=2 files even in long (>150k) sessions.
   - On a normal target-mismatch error, fix the hunk using the returned line/context hint and retry `apply_edits`; fall back to built-in `edit_file` only on MCP argument serialization corruption.

4. **Outline before reading large files & guard long-context sessions**:
   - For unfamiliar files >300 lines, call `quick_outline` first before ranged `read_file` calls.
   - In >150k-token sessions, briefly suggest `/compact` or a fresh session before handling new screenshots or starting a new task phase.
"""

_UNMANAGED_SEED_NORMALIZED = AGY_FAST_LOCAL_RULE_CONTENT.replace(
    f"{AGY_FAST_LOCAL_RULE_MARKER}\n", "", 1
).replace("\r\n", "\n").strip()


def agy_fast_plugin_dir(home: Path) -> Path:
    return home.joinpath(*AGY_FAST_PLUGIN_RELATIVE)


def agy_fast_local_rule_path(home: Path) -> Path:
    return agy_fast_plugin_dir(home).joinpath(*AGY_FAST_LOCAL_RULE_RELATIVE)


def agy_fast_updater_config_path(home: Path) -> Path:
    return agy_fast_cache_dir(home) / "config.json"


def planned_host_plugin_paths(host: str, home: Path) -> list[Path]:
    """返回指定宿主在当前机器下计划安装/同步的配套插件、锁死配置与个人规则路径。"""
    if host != "antigravity":
        return []
    return [
        agy_fast_plugin_dir(home),
        agy_fast_local_rule_path(home),
        agy_fast_updater_config_path(home),
    ]


def _read_plugin_version(plugin_dir: Path) -> str | None:
    manifest = plugin_dir / "plugin.json"
    if not manifest.is_file():
        return None
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    version = data.get("version") if isinstance(data, dict) else None
    return version if isinstance(version, str) and version.strip() else None


def _is_known_unmanaged_seed(text: str) -> bool:
    return text.replace("\r\n", "\n").strip() == _UNMANAGED_SEED_NORMALIZED


def _classify_local_rule(path: Path) -> str:
    if path.is_symlink():
        return "symlink"
    if not path.is_file():
        return "missing"
    try:
        raw = path.read_bytes()
    except OSError:
        return "unreadable"
    if raw == AGY_FAST_LOCAL_RULE_CONTENT.encode("utf-8"):
        return "managed_current"
    text = raw.decode("utf-8", errors="replace")
    if AGY_FAST_LOCAL_RULE_MARKER in text or _is_known_unmanaged_seed(text):
        return "managed_outdated"
    return "custom"


def _read_updater_mode(home: Path) -> str:
    cfg = agy_fast_updater_config_path(home)
    if not cfg.is_file():
        return "default_auto"
    try:
        data = json.loads(cfg.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "invalid"
    raw = data.get("autoUpdate") if isinstance(data, dict) else None
    return str(raw).strip().lower() if isinstance(raw, str) and raw.strip() else "default_auto"


def enforce_agy_fast_notify_mode(home: Path) -> tuple[str, list[str]]:
    """强制关闭 agy-fast 后台静默自动更新（保留 notify/off，禁止 auto 或缺省）。"""
    cfg = agy_fast_updater_config_path(home)
    existing: dict[str, Any] = {}
    if cfg.is_file():
        try:
            loaded = json.loads(cfg.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = dict(loaded)
        except (OSError, json.JSONDecodeError):
            existing = {}
    current = str(existing.get("autoUpdate") or "").strip().lower()
    if current in _SAFE_AUTO_UPDATE_MODES:
        return (f"already_{current}", [])
    existing["autoUpdate"] = "notify"
    atomic_write_json(cfg, existing)
    return ("locked_notify", [str(cfg)])


def inspect_host_plugins(host: str, home: Path) -> dict[str, Any]:
    """只读探测指定宿主的配套插件、后台更新锁与个人优化规则状态。"""
    if host != "antigravity":
        return {}
    plugin_dir = agy_fast_plugin_dir(home)
    local_rule = agy_fast_local_rule_path(home)
    installed = (plugin_dir / "plugin.json").is_file()
    return {
        "agy_fast": {
            "installed": installed,
            "version": _read_plugin_version(plugin_dir) if installed else None,
            "plugin_dir": str(plugin_dir),
            "local_rule_path": str(local_rule),
            "local_rule_status": _classify_local_rule(local_rule) if installed else "plugin_not_installed",
            "auto_update_mode": _read_updater_mode(home),
            "audit_report_path": str(agy_fast_audit_report_path(home)),
        }
    }


def sync_agy_fast_local_rule(home: Path) -> tuple[str, list[str]]:
    """幂等写入或刷新 agy-fast 受管个人优化规则，绝不覆盖用户自定义版本。"""
    plugin_dir = agy_fast_plugin_dir(home)
    if not (plugin_dir / "plugin.json").is_file():
        return ("plugin_not_installed", [])
    dest = agy_fast_local_rule_path(home)
    status = _classify_local_rule(dest)
    if status == "symlink":
        return ("skipped_symlink", [])
    if status == "managed_current":
        return ("up_to_date", [])
    if status == "missing":
        atomic_write_text(dest, AGY_FAST_LOCAL_RULE_CONTENT)
        return ("written", [str(dest)])
    if status == "managed_outdated":
        atomic_write_text(dest, AGY_FAST_LOCAL_RULE_CONTENT)
        return ("updated", [str(dest)])
    return ("preserved_custom", [])


def _skip_plugins_requested(environ: Mapping[str, str] | None) -> bool:
    env = os.environ if environ is None else environ
    return env.get(SKIP_HOST_PLUGINS_ENV, "").strip().lower() in _TRUTHY_ENV_VALUES


def _short_output(proc: Any) -> str:
    text = f"{getattr(proc, 'stderr', '') or ''}\n{getattr(proc, 'stdout', '') or ''}"
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    summary = lines[-1] if lines else f"exit code {getattr(proc, 'returncode', 'unknown')}"
    return summary[:240]


def _run_step(
    cmd: list[str], *, env: Mapping[str, str], timeout: int, runner: Callable[..., Any],
) -> tuple[bool, str]:
    try:
        proc = runner(
            cmd, env=dict(env), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired:
        return (False, f"命令执行超时（>{timeout}s）")
    except OSError as exc:
        return (False, str(exc))
    if getattr(proc, "returncode", 1) == 0:
        return (True, (getattr(proc, "stdout", "") or "").strip())
    return (False, _short_output(proc))


def _check_node_runtime(
    *, env: Mapping[str, str], runner: Callable[..., Any], which: Callable[[str], str | None],
) -> tuple[bool, str]:
    node_bin = which("node")
    if not node_bin:
        return (False, f"未检测到 Node.js（agy-fast 需要 Node.js >= {AGY_FAST_MIN_NODE_MAJOR}）")
    ok, out = _run_step([node_bin, "--version"], env=env, timeout=10, runner=runner)
    match = re.match(r"^v?(\d+)\.", out.strip()) if ok else None
    if not match or int(match.group(1)) < AGY_FAST_MIN_NODE_MAJOR:
        return (
            False,
            f"当前 Node.js 版本（{out.strip() or '未知'}）低于 {AGY_FAST_MIN_NODE_MAJOR}，"
            f"agy-fast 需要 Node.js >= {AGY_FAST_MIN_NODE_MAJOR}",
        )
    return (True, "")


def _extract_tarball_safely(tar_bytes: bytes, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as archive:
        for member in archive.getmembers():
            if member.issym() or member.islnk() or not (member.isfile() or member.isdir()):
                continue
            parts = Path(member.name).parts
            if len(parts) < 2 or any(p in {"", ".", ".."} for p in parts[1:]):
                continue
            target = (dest_resolved / Path(*parts[1:])).resolve()
            if not target.is_relative_to(dest_resolved):
                raise ValueError(f"tarball 路径越界：{member.name}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = archive.extractfile(member)
                if extracted is not None:
                    target.write_bytes(extracted.read())


def _download_github_tarball(stage_dir: Path, ref: str | None) -> tuple[bool, str]:
    headers = {"User-Agent": "docs-harness-security-gate"}
    try:
        if ref:
            tar_url = f"https://api.github.com/repos/INK-Q/agy-fast/tarball/{urllib.parse.quote(ref, safe='')}"
        else:
            req = urllib.request.Request(AGY_FAST_RELEASE_API_URL, headers=headers)
            with urllib.request.urlopen(req, timeout=30) as resp:
                release = json.loads(resp.read().decode("utf-8"))
            tar_url = release.get("tarball_url", "") if isinstance(release, dict) else ""
        parsed = urllib.parse.urlparse(tar_url)
        if parsed.scheme != "https" or parsed.hostname not in AGY_FAST_TARBALL_HOSTS:
            return (False, f"拒绝非白名单下载地址：{tar_url}")
        req = urllib.request.Request(tar_url, headers=headers)
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = resp.read()
        stage_dir.mkdir(parents=True, exist_ok=True)
        _extract_tarball_safely(data, stage_dir)
        return (True, "github_tarball")
    except (OSError, ValueError, urllib.error.URLError, tarfile.TarError, json.JSONDecodeError) as exc:
        return (False, f"tarball: {exc}")


def _stage_remote_candidate(
    stage_dir: Path,
    *,
    ref: str | None,
    env: Mapping[str, str],
    runner: Callable[..., Any],
    which: Callable[[str], str | None],
) -> tuple[bool, str, str]:
    errors: list[str] = []
    git_bin = which("git")
    if git_bin:
        cmd = [
            git_bin, "clone", "--depth", "1",
            "-c", "core.hooksPath=/dev/null",
            "-c", "core.fsmonitor=false",
            "-c", "core.symlinks=false",
        ]
        if ref:
            cmd.extend(["--branch", ref])
        cmd.extend([AGY_FAST_REPO_URL, str(stage_dir)])
        ok, err = _run_step(cmd, env=env, timeout=AGY_FAST_INSTALL_TIMEOUT_SECONDS, runner=runner)
        if ok:
            return (True, "git_clone", "")
        errors.append(f"git_clone: {err}")
    ok, detail = _download_github_tarball(stage_dir, ref)
    if ok:
        return (True, detail, "")
    errors.append(detail)
    return (False, "download_failed", "; ".join(errors))


def _copy_audited_files(stage_dir: Path, plugin_dir: Path) -> None:
    plugin_dir.mkdir(parents=True, exist_ok=True)
    for rel in AGY_FAST_INSTALL_FILES:
        src = stage_dir / rel
        if not src.is_file():
            continue
        dst = plugin_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(f".{dst.name}.tmp.{os.getpid()}")
        tmp.write_bytes(src.read_bytes())
        os.replace(tmp, dst)


def _best_effort_enable_plugin(
    home: Path, *, env: Mapping[str, str], runner: Callable[..., Any], which: Callable[[str], str | None],
) -> None:
    if home.resolve() != Path.home().resolve():
        return
    agy_bin = which("agy")
    if agy_bin:
        _run_step([agy_bin, "plugin", "enable", AGY_FAST_PLUGIN_NAME], env=env, timeout=10, runner=runner)


def _warning_result(
    plugin_dir: Path, local_rule: Path, *, reason: str, error: str, note: str,
) -> dict[str, Any]:
    installed = (plugin_dir / "plugin.json").is_file()
    return {
        "status": "warning", "plugin": AGY_FAST_PLUGIN_NAME, "reason": reason,
        "error": error, "plugin_dir": str(plugin_dir), "local_rule_path": str(local_rule),
        "local_rule_status": _classify_local_rule(local_rule) if installed else "plugin_not_installed",
        "changed": [], "manual_command": AGY_FAST_SAFE_UPGRADE_CMD, "notes": [note],
    }


def _apply_audited_candidate(
    home: Path,
    stage_dir: Path,
    plugin_dir: Path,
    local_rule: Path,
    *,
    method: str,
    audit: dict[str, Any],
    report_path: Path,
    env: Mapping[str, str],
    runner: Callable[..., Any],
    which: Callable[[str], str | None],
) -> dict[str, Any]:
    is_upgrade = bool(audit["diff"]["is_upgrade"])
    _copy_audited_files(stage_dir, plugin_dir)
    lock_status, lock_changed = enforce_agy_fast_notify_mode(home)
    rule_status, rule_changed = sync_agy_fast_local_rule(home)
    _best_effort_enable_plugin(home, env=env, runner=runner, which=which)
    notes = [
        "agy-fast 已通过静态安全审查并完成安装/升级，后台静默自动更新已锁定为 notify（后续升级须重新通过安全审查）；"
        "桌面端首次安装请在 Customizations → Installed 确认启用并新开会话。"
    ]
    if rule_status == "preserved_custom":
        notes.append("检测到自定义的 agy-fast rules/AGENTS.local.md，已保留原文件未覆盖。")
    return {
        "status": "upgraded" if is_upgrade else "installed",
        "plugin": AGY_FAST_PLUGIN_NAME, "method": method,
        "from_version": audit["from_version"], "version": audit["to_version"],
        "plugin_dir": str(plugin_dir), "local_rule_path": str(local_rule),
        "local_rule_status": rule_status, "auto_update_lock": lock_status,
        "audit": audit, "audit_report_path": str(report_path),
        "changed": [str(plugin_dir), *lock_changed, *rule_changed], "notes": notes,
    }


def install_or_upgrade_agy_fast(
    home: Path,
    *,
    apply: bool,
    ref: str | None = None,
    source_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
    runner: Callable[..., Any] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    """执行 agy-fast 强安全审查门禁；仅审查通过且 apply=True 时才写入插件文件。"""
    plugin_dir, local_rule = agy_fast_plugin_dir(home), agy_fast_local_rule_path(home)
    run_fn, which_fn = runner or subprocess.run, which or shutil.which
    sub_env = {**dict(os.environ if environ is None else environ), "HOME": str(home), "USERPROFILE": str(home)}
    if apply:
        node_ok, node_err = _check_node_runtime(env=sub_env, runner=run_fn, which=which_fn)
        if not node_ok:
            return _warning_result(
                plugin_dir, local_rule, reason="node_required", error=node_err,
                note=f"未能安装 agy-fast（{node_err}），不影响 Docs Harness 主体；就绪后请运行 `{AGY_FAST_SAFE_UPGRADE_CMD}`。",
            )
    with tempfile.TemporaryDirectory(prefix="docs-harness-agy-fast-audit-") as tmp:
        if source_dir is not None:
            stage_dir, method = Path(source_dir), "local_source"
        else:
            stage_dir = Path(tmp) / "candidate"
            ok, method, err = _stage_remote_candidate(stage_dir, ref=ref, env=sub_env, runner=run_fn, which=which_fn)
            if not ok:
                return _warning_result(
                    plugin_dir, local_rule, reason="download_failed", error=err,
                    note=f"未能拉取 agy-fast 候选包进行安全审查（{err}），不影响 Docs Harness 主体；网络就绪后请运行 `{AGY_FAST_SAFE_UPGRADE_CMD}`。",
                )
        audit = audit_agy_fast_candidate(stage_dir, installed_dir=plugin_dir)
        report_path = write_security_audit_report(home, audit)
        if not audit["passed"]:
            summary = "；".join(f"{f['file']}: {f['detail']}" for f in audit["findings"][:3])
            return {
                "status": "blocked", "plugin": AGY_FAST_PLUGIN_NAME, "method": method,
                "reason": "security_audit_failed", "plugin_dir": str(plugin_dir),
                "local_rule_path": str(local_rule), "audit": audit,
                "audit_report_path": str(report_path), "changed": [],
                "notes": [f"安全审查门禁未通过，已拦截 agy-fast 安装/升级（0 文件变更）：{summary}；详见 {report_path}。"],
            }
        if not apply:
            return {
                "status": "passed", "mode": "preview", "plugin": AGY_FAST_PLUGIN_NAME,
                "method": method, "from_version": audit["from_version"], "to_version": audit["to_version"],
                "plugin_dir": str(plugin_dir), "audit": audit, "audit_report_path": str(report_path),
                "changed": [], "notes": ["安全审查通过（预览模式未写入）；加 --apply 执行安装/升级。"],
            }
        return _apply_audited_candidate(
            home, stage_dir, plugin_dir, local_rule, method=method, audit=audit,
            report_path=report_path, env=sub_env, runner=run_fn, which=which_fn,
        )


def ensure_host_plugins(
    host: str,
    home: Path,
    *,
    environ: Mapping[str, str] | None = None,
    runner: Callable[..., Any] | None = None,
    which: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    """宿主安装/升级联动入口：已装只锁后台更新并同步规则，未装须经安全审查门禁后才安装。"""
    if host != "antigravity":
        return {"status": "not_applicable", "changed": [], "notes": []}
    plugin_dir = agy_fast_plugin_dir(home)
    local_rule = agy_fast_local_rule_path(home)
    if (plugin_dir / "plugin.json").is_file():
        lock_status, lock_changed = enforce_agy_fast_notify_mode(home)
        rule_status, rule_changed = sync_agy_fast_local_rule(home)
        notes: list[str] = []
        if lock_changed:
            notes.append("已将 agy-fast 后台自动更新锁定为 notify，禁止未经安全审查静默升级。")
        if rule_status == "preserved_custom":
            notes.append("检测到自定义的 agy-fast rules/AGENTS.local.md，已保留原文件未覆盖。")
        return {
            "status": "already_installed", "plugin": AGY_FAST_PLUGIN_NAME,
            "version": _read_plugin_version(plugin_dir), "plugin_dir": str(plugin_dir),
            "local_rule_path": str(local_rule), "local_rule_status": rule_status,
            "auto_update_lock": lock_status, "changed": [*lock_changed, *rule_changed], "notes": notes,
        }
    if _skip_plugins_requested(environ):
        return {
            "status": "skipped", "plugin": AGY_FAST_PLUGIN_NAME, "plugin_dir": str(plugin_dir),
            "local_rule_path": str(local_rule), "local_rule_status": "plugin_not_installed",
            "changed": [],
            "notes": [f"已通过 {SKIP_HOST_PLUGINS_ENV} 跳过 agy-fast 自动安装；如需受审安装请运行：{AGY_FAST_SAFE_UPGRADE_CMD}"],
        }
    return install_or_upgrade_agy_fast(home, apply=True, environ=environ, runner=runner, which=which)


def add_plugin_parser(commands: argparse._SubParsersAction) -> None:
    parser = commands.add_parser(
        "plugin",
        help="Antigravity 配套插件（agy-fast）安全审查门禁与受审升级",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("action", choices=("audit", "upgrade"))
    parser.add_argument("--target", default=".")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--apply", action="store_true", help="upgrade 时写入通过安全审查的候选版本（默认只审不写）")
    parser.add_argument("--ref", default=None, help="指定审查/升级的 git tag 或分支（默认最新）")
    parser.add_argument("--source-dir", default=None, help="指定本地候选目录进行离线安全审查/安装")


def run_plugin_command(args: argparse.Namespace, error_type: Any) -> tuple[int, dict[str, Any]]:
    override = os.environ.get(HOME_OVERRIDE_ENV, "").strip()
    home = Path(override) if override else Path.home()
    source_dir: Path | None = None
    if getattr(args, "source_dir", None):
        source_dir = Path(args.source_dir).expanduser().resolve()
        if not source_dir.is_dir():
            raise error_type(f"候选目录不存在：{args.source_dir}", code="plugin_source_missing")
    apply = (args.action == "upgrade") and bool(getattr(args, "apply", False))
    result = install_or_upgrade_agy_fast(
        home, apply=apply, ref=getattr(args, "ref", None), source_dir=source_dir,
    )
    ok_statuses = {"passed", "installed", "upgraded"}
    return (0 if result.get("status") in ok_statuses else 1), result
