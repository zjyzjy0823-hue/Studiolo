"""Local operator commands; only the two explicit mutation routes import their executor."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys

from . import VERSION, host


def _parser():
    p = argparse.ArgumentParser(prog="studioloctl", allow_abbrev=False,
                                description="管理本机 macOS 的 Studiolo Core 和 Agent Node。")
    p.add_argument("--json", action="store_true", help="输出稳定的 JSON")
    p.add_argument("--version", action="store_true", help="仅显示本管理工具的版本")
    sub = p.add_subparsers(dest="command")

    def make(parent, name, help_text, *, leaf=True):
        s = parent.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
        if leaf:
            s.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                           help="输出稳定的 JSON")
        return s

    make(sub, "status", "一起查看 Core 和 Node 的实际状态")
    make(sub, "doctor", "只读检查两个服务、数据库版本与节点心跳")
    for component in ("core", "node"):
        s = make(sub, component, "查询 " + component, leaf=False)
        actions = s.add_subparsers(dest="action", required=True)
        make(actions, "status", "查看 launchd 与服务运行证据")
        make(actions, "version", "查看实际运行版本；与磁盘检出的提交分开")
    upgrade = make(sub, "upgrade", "本机升级；--dry-run 只检查，执行另需人工确认")
    upgrade.add_argument("--target", choices=("core", "node", "both"), required=True)
    upgrade.add_argument("--to", required=True, metavar="SHA_OR_TAG",
                         help="已暂存并核准的完整提交或明确映射的 vX.Y.Z 标签（不联网）")
    upgrade.add_argument("--dry-run", action="store_true", help="只读预演，不改文件、不重启")
    rollback = make(sub, "rollback", "回退单个服务代码；不回退数据库，执行需人工确认")
    rollback.add_argument("--target", choices=("core", "node"), required=True)
    return p


def _write(result, as_json):
    if as_json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True, allow_nan=False))
        return
    op = result["operation"]
    if op == "ctl_version":
        print("studioloctl " + VERSION)
        return
    if op == "upgrade_plan":
        print(f"升级预演（未执行）：目标={result['target']}  请求={result['requested_revision'] or '无效'}")
        if result["resolved_revision"]:
            print("目标提交：" + result["resolved_revision"])
            print("需切换：" + (", ".join(result["changes"]) or ("无" if result["ok"] else "尚未证实")))
        if result["remaining_checks"]:
            print("正式执行时仍需：" + ", ".join(result["remaining_checks"]))
    if op in ("apply_upgrade", "apply_rollback"):
        if result.get("result") == "already_current_on_disk" and result.get("runtime_verified") is False:
            print("磁盘已经是所选版本；未切换服务，也未验证运行版本。")
        elif result.get("result") == "verified" and result["ok"]:
            print("已切换并验证：" + ", ".join(result["changed"]) + " → " + result["revision"])
        elif not result["ok"]:
            print("操作未完成。")
        recovery = {"no_service_changed": "未更改服务。",
                    "previous_code_verified": "已恢复之前的代码并验证服务；未回退数据库。",
                    "manual_recovery_required": "需要人工恢复；不要再次尝试切换或解除维护。"
                                                "请检查 ~/.studiolo-core/ctl/state/transaction.json。"}
        if result.get("recovery") in recovery:
            print(recovery[result["recovery"]])
        # The executor's results are already projected; never print exceptions, job
        # environments or external command stderr. JSON retains all structured fields.
    rows = result.get("components", {})
    if "component" in result:
        rows = {result["component"]: result}
    for name, row in rows.items():
        print(f"{name.upper()}: {row.get('launch_state', '')}  布局={row.get('layout') or '未知'}  "
              f"运行版本={row.get('runtime_version') or '未知'}  运行提交={row.get('runtime_revision') or '未知'}")
        print(f"  磁盘提交（不等于运行提交）={row.get('checkout_revision') or '未知'}")
        if name == "core":
            print(f"  数据库修订={row.get('database_revision') or '未知'}")
        elif "heartbeat" in row:
            print("  心跳=" + row["heartbeat"] + "  本机 Core 连接=" + row.get("core_link", "unknown"))
    for key in ("blockers", "warnings"):
        if result.get(key):
            print(("未通过：" if key == "blockers" else "提示：") + ", ".join(result[key]))
    if result.get("error") and not result.get("blockers"):
        reason = result["error"]
        if reason == "external_gateway_drain_unsupported":
            print("原因：已启用的外部网关尚不能证明全部入口停止接单，未放行切换。")
        else:
            print("原因：" + str(reason))


def main(argv=None):
    parser = _parser()
    args = parser.parse_args(argv)
    if args.version and args.command:
        parser.error("--version 只显示管理工具版本，不与子命令混用")
    if not args.version and not args.command:
        parser.print_help()
        return 2
    try:
        if args.version:
            result = {"schema": 1, "operation": "ctl_version", "ok": True, "version": VERSION}
        elif args.command in ("core", "node"):
            query = host.component_status if args.action == "status" else host.component_version
            result = query(args.command)
        elif args.command == "doctor":
            result = host.doctor()
        elif args.command == "status":
            result = host.deployment_status()
        elif args.command == "upgrade" and args.dry_run:
            result = host.upgrade_plan(args.target, args.to)
        elif args.command == "upgrade" and not host.valid_revision(args.to):
            result = {"schema": 1, "operation": "apply_upgrade", "ok": False, "blockers": ["invalid_upgrade_request"]}
        else:
            from . import upgrade
            if args.command == "upgrade":
                operation = "apply_upgrade"
                result = upgrade.apply_upgrade(args.target, args.to)
            else:
                operation = "apply_rollback"
                result = upgrade.apply_rollback(args.target)
            if not isinstance(result, dict) or type(result.get("ok")) is not bool:
                raise ValueError("invalid_executor_result")
            result = {**result, "schema": 1, "operation": operation}
    except (OSError, RuntimeError, ValueError, ImportError, subprocess.SubprocessError):
        result = {"schema": 1, "operation": "operator_error", "ok": False,
                  "blockers": ["operator_command_unavailable"]}
    _write(result, args.json)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
