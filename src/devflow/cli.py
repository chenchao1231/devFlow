from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from devflow.config import DevFlowConfig
from devflow.controller import DevFlowController
from devflow.demo import run_demo
from devflow.models import DispatchKind, RunRole


def _build_controller(args: argparse.Namespace) -> DevFlowController:
    if args.config:
        cfg = DevFlowConfig.load(args.config)
    else:
        db_path = Path(args.db)
        ev_dir = db_path.parent / "evidence"
        cfg = DevFlowConfig(db_path=db_path, evidence_dir=ev_dir, max_concurrency=args.max_concurrency or 1)
    return DevFlowController(cfg)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="devflow", description="AI DevFlow V1.0 P1 scheduler CLI")
    parser.add_argument("--config", help="Path to JSON config file")
    parser.add_argument("--db", default=".devflow/devflow.db", help="Path to SQLite database")
    parser.add_argument("--max-concurrency", type=int, default=None, help="Global concurrency cap (positive int)")

    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize database and settings")
    p_init.add_argument("--max-concurrency", type=int, default=1)

    sub.add_parser("status", help="Show global scheduler status summary")
    sub.add_parser("recover", help="Run idempotent crash recovery checks")

    p_proj = sub.add_parser("register-project", help="Register a project and canonical workspace")
    p_proj.add_argument("--project-id", required=True)
    p_proj.add_argument("--name", required=True)
    p_proj.add_argument("--workspace", required=True)
    p_proj.add_argument("--quota-policy", choices=["auto", "manual"], default="auto")

    p_stage = sub.add_parser("add-stage", help="Add a stage to a project")
    p_stage.add_argument("--project-id", required=True)
    p_stage.add_argument("--stage-id", required=True)
    p_stage.add_argument("--title", required=True)
    p_stage.add_argument("--base-commit", default="0" * 40)
    p_stage.add_argument("--depends-on", nargs="*", default=[])
    p_stage.add_argument("--acceptance", nargs="*", default=[])
    p_stage.add_argument("--required-test", nargs="*", default=[])

    p_enq = sub.add_parser("enqueue", help="Enqueue a stage task")
    p_enq.add_argument("--project-id", required=True)
    p_enq.add_argument("--stage-id", required=True)
    p_enq.add_argument("--role", default=RunRole.DEVELOPER.value)
    p_enq.add_argument("--kind", choices=[k.value for k in DispatchKind], default=DispatchKind.START.value)

    p_pause = sub.add_parser("pause", help="User pause a stage")
    p_pause.add_argument("--project-id", required=True)
    p_pause.add_argument("--stage-id", required=True)
    p_pause.add_argument("--reason", default="user requested pause")

    p_stop = sub.add_parser("stop", help="User stop a stage")
    p_stop.add_argument("--project-id", required=True)
    p_stop.add_argument("--stage-id", required=True)
    p_stop.add_argument("--reason", default="user requested stop")

    p_cont = sub.add_parser("continue", help="User continue a paused stage")
    p_cont.add_argument("--project-id", required=True)
    p_cont.add_argument("--stage-id", required=True)

    p_quota = sub.add_parser("quota-recovered", help="Deliver quota recovery notification")
    p_quota.add_argument("--provider", required=True)
    p_quota.add_argument("--key", required=True)

    p_demo = sub.add_parser("demo", help="Run headless P1 verification demos")
    p_demo.add_argument("--scenario", choices=["all", "s0", "concurrency", "recovery", "quota"], default="all")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "demo":
        out = run_demo(args.scenario)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    ctrl = _build_controller(args)
    try:
        if args.command == "init":
            if args.max_concurrency is not None:
                ctrl.set_max_concurrency(args.max_concurrency)
            print(json.dumps({"initialized": str(ctrl.config.db_path), "max_concurrency": ctrl.get_max_concurrency()}, ensure_ascii=False, indent=2))
        elif args.command == "status":
            print(json.dumps(ctrl.get_status_summary(), ensure_ascii=False, indent=2))
        elif args.command == "recover":
            print(json.dumps(ctrl.recover(), ensure_ascii=False, indent=2))
        elif args.command == "register-project":
            res = ctrl.register_project(
                project_id=args.project_id,
                name=args.name,
                workspace_path=args.workspace,
                quota_recovery_policy=args.quota_policy,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif args.command == "add-stage":
            ctrl.add_stage(
                project_id=args.project_id,
                stage_id=args.stage_id,
                title=args.title,
                base_commit=args.base_commit,
                depends_on=args.depends_on,
                acceptance_ids=args.acceptance,
                required_tests=args.required_test,
            )
            print(json.dumps({"added": f"{args.project_id}/{args.stage_id}"}, ensure_ascii=False, indent=2))
        elif args.command == "enqueue":
            qid = ctrl.enqueue_stage(
                project_id=args.project_id,
                stage_id=args.stage_id,
                role=args.role,
                dispatch_kind=DispatchKind(args.kind),
            )
            print(json.dumps({"queue_id": qid}, ensure_ascii=False, indent=2))
        elif args.command == "pause":
            ctrl.pause_stage(args.project_id, args.stage_id, reason=args.reason)
            print(json.dumps(ctrl.get_stage(args.project_id, args.stage_id), ensure_ascii=False, indent=2))
        elif args.command == "stop":
            print(json.dumps(ctrl.stop_stage(args.project_id, args.stage_id, reason=args.reason), ensure_ascii=False, indent=2))
        elif args.command == "continue":
            qid = ctrl.continue_stage(args.project_id, args.stage_id)
            print(json.dumps({"queue_id": qid}, ensure_ascii=False, indent=2))
        elif args.command == "quota-recovered":
            print(json.dumps(ctrl.notify_quota_recovered(args.provider, args.key), ensure_ascii=False, indent=2))
        else:
            parser.error(f"Unknown command: {args.command}")
            return 2
        return 0
    finally:
        ctrl.close()


if __name__ == "__main__":
    sys.exit(main())
