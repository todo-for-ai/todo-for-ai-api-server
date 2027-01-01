#!/usr/bin/env python3
"""过期租约回收的独立进程薄壳（pm2/cron 可常驻或定时跑）。

    .venv/bin/python scripts/run_agent_lease_reclaimer.py --once
    .venv/bin/python scripts/run_agent_lease_reclaimer.py --loop --interval 60

逻辑全在 services/lease_reclaim.py:reclaim_expired_leases()，这里只负责进程与日志。
"""
import argparse
import logging
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
logger = logging.getLogger('lease_reclaimer')


def _run_once(app):
    with app.app_context():
        from services.lease_reclaim import (reclaim_expired_leases,
                                            reclaim_orphan_tasks)
        summary = reclaim_expired_leases()
        orphan_summary = reclaim_orphan_tasks()
        logger.info(
            "reclaim done expired_leases=%s aborted_attempts=%s released_tasks=%s "
            "orphan_released=%s",
            summary['expired_leases'], summary['aborted_attempts'],
            len(summary['released_tasks']), len(orphan_summary['orphan_released']),
        )
        summary['orphan_released'] = orphan_summary['orphan_released']
        return summary


def main():
    parser = argparse.ArgumentParser(description='回收过期 AgentTaskLease 并把任务放回 TODO')
    parser.add_argument('--once', action='store_true', help='只跑一次（默认）')
    parser.add_argument('--loop', action='store_true', help='常驻循环')
    parser.add_argument('--interval', type=int, default=60, help='循环间隔秒数（默认 60）')
    args = parser.parse_args()

    from app import create_app

    app = create_app()

    if args.loop:
        logger.info('lease reclaimer loop started interval=%ss', args.interval)
        while True:
            try:
                _run_once(app)
            except Exception:  # noqa: BLE001 — 单轮失败不退出循环
                logger.exception('reclaim round failed')
            time.sleep(max(10, args.interval))

    summary = _run_once(app)
    print(
        "LEASE_RECLAIM_OK expired_leases=%(expired_leases)s "
        "aborted_attempts=%(aborted_attempts)s released_tasks=%(n)s "
        "orphan_released=%(orphan)s" % {
            'expired_leases': summary['expired_leases'],
            'aborted_attempts': summary['aborted_attempts'],
            'n': len(summary['released_tasks']),
            'orphan': len(summary['orphan_released']),
        }
    )
    return 0


if __name__ == '__main__':
    sys.exit(main())
