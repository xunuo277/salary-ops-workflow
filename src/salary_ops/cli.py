"""命令行入口。

    salary-ops gen      生成合成三表（固定 seed，可复现）
    salary-ops clean    只跑清洗，看每条规则拦了多少行
    salary-ops run      全流程：清洗 → SQL 汇总 → 9 指标分级 → 归因 → 报告/Excel
    salary-ops web      起本地 Web 版（打开链接就能上传表跑）
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .config import DATA_DIR, OUT_DIR
from .pipeline import CLEAN_ORDER, run
from .synthetic import SyntheticSpec, write_tables


def _cmd_gen(args: argparse.Namespace) -> int:
    spec = SyntheticSpec(employees=args.employees, months=args.months, seed=args.seed)
    out_dir = Path(args.data_dir)
    payload = write_tables(out_dir, spec)
    injected = payload["injected"]
    events = payload["planted_events"]
    total = sum(injected.values())
    print(f"已生成合成数据 -> {out_dir}")
    print(f"  员工 {spec.employees} 人 × {spec.months} 个月，共 {payload['rows']:,} 行明细")
    print(f"  注入脏数据 {total} 条：")
    for key, value in injected.items():
        print(f"    {key:32s} {value:>6}")
    print(f"  植入业务事件 {len(events)} 个（用于验证指标灵敏度）：")
    for event in events:
        print(f"    {event['event']} -> 期望命中 {event['expect'][0]} @ {event['expect'][2]} {event['expect'][3]}")
    return 0


def _cmd_clean(args: argparse.Namespace) -> int:
    result = run(data_dir=Path(args.data_dir), out_dir=Path(args.out_dir))
    log = result.clean_log
    print(f"{'表':<14}{'规则':<28}{'动作':<6}{'影响':>6}{'占比%':>8}")
    for _, row in log.iterrows():
        if row["affected_rows"] == 0 and not args.all:
            continue
        print(
            f"{row['table']:<14}{row['rule_id']:<28}{row['action']:<6}"
            f"{row['affected_rows']:>6}{row['affected_pct']:>8.2f}"
        )
    print(f"\n清洗日志 -> {result.out_dir / 'clean_log.csv'}")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    result = run(
        data_dir=Path(args.data_dir),
        out_dir=Path(args.out_dir),
        top_n=args.top,
        attrib=not args.no_attrib,
        excel=not args.no_excel,
    )
    anomalies = result.anomalies
    alerts = int((anomalies["level"] == "告警").sum())
    warns = int((anomalies["level"] == "预警").sum())

    print(f"数据规模：{result.table_stats}")
    print(f"异常命中：告警 {alerts} 条 / 预警 {warns} 条")
    if len(anomalies):
        print("\nTop 5：")
        for _, row in anomalies.head(5).iterrows():
            print(
                f"  [{row['level']}] {row['dim_type']}={row['dim_value']} {row['month']} "
                f"{row['metric_name']} 变动 {row['delta']:.2f}{row['unit']}"
            )

    print(f"\n归因层：{result.attrib_status}")
    attribution = result.attribution
    if attribution is not None and len(attribution):
        refined = int((attribution["source"] == "llm").sum())
        print(f"  共 {len(attribution)} 条，其中模型精修 {refined} 条（其余为规则候选）")
        for _, row in attribution.head(3).iterrows():
            headline = row["hypothesis"] or row["candidates"]
            print(f"  · {row['dim_value']} {row['month']} {row['metric_name']}：{headline[:80]}")

    print(f"\n报告 -> {result.summary_path}")
    print(f"明细 -> {result.out_dir / 'anomalies.csv'}")
    if attribution is not None and len(attribution):
        print(f"归因 -> {result.out_dir / 'attribution.csv'}")
    if result.excel_path:
        print(f"台账 -> {result.excel_path}")
    return 0


def _cmd_web(args: argparse.Namespace) -> int:
    """起本地 Web 版。业务逻辑一行都不在这里 —— 它只是 uvicorn 的包装。"""
    try:
        import uvicorn
    except ImportError:
        print('缺少 Web 依赖，先装：python -m pip install -e ".[web]"')
        return 1

    repo_root = Path(__file__).resolve().parents[2]
    if not (repo_root / "web" / "app.py").exists():
        print(f"找不到 web/app.py（仓库根目录应在 {repo_root}）")
        return 1

    sys.path.insert(0, str(repo_root))
    print(f"Web 版启动：http://{args.host}:{args.port}")
    uvicorn.run("web.app:app", host=args.host, port=args.port, reload=args.reload)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="salary-ops", description="薪酬成本异常监控")
    sub = parser.add_subparsers(dest="command", required=True)

    gen = sub.add_parser("gen", help="生成合成三表数据")
    gen.add_argument("--data-dir", default=str(DATA_DIR))
    gen.add_argument("--employees", type=int, default=900)
    gen.add_argument("--months", type=int, default=12)
    gen.add_argument("--seed", type=int, default=42)
    gen.set_defaults(func=_cmd_gen)

    clean = sub.add_parser("clean", help="只跑清洗并打印日志")
    clean.add_argument("--data-dir", default=str(DATA_DIR))
    clean.add_argument("--out-dir", default=str(OUT_DIR))
    clean.add_argument("--all", action="store_true", help="连影响 0 行的规则一起打印")
    clean.set_defaults(func=_cmd_clean)

    run_cmd = sub.add_parser("run", help="跑全流程并出报告")
    run_cmd.add_argument("--data-dir", default=str(DATA_DIR))
    run_cmd.add_argument("--out-dir", default=str(OUT_DIR))
    run_cmd.add_argument("--top", type=int, default=None, help="异常清单保留条数")
    run_cmd.add_argument(
        "--no-attrib", action="store_true", help="跳过归因层（只出数字，不出假设）"
    )
    run_cmd.add_argument(
        "--no-excel", action="store_true", help="不生成 Excel 台账"
    )
    run_cmd.set_defaults(func=_cmd_run)

    web = sub.add_parser("web", help="起本地 Web 版（上传表即跑）")
    web.add_argument("--host", default="127.0.0.1")
    web.add_argument("--port", type=int, default=8000)
    web.add_argument("--reload", action="store_true", help="改代码自动重载（开发用）")
    web.set_defaults(func=_cmd_web)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
