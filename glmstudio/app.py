"""FastAPI 应用组装。"""

from __future__ import annotations

import logging
import os
import secrets
import threading
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .admin_api import router as admin_router
from .db import open_database
from .pool import AccountPool
from .public_api import router as public_router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
logger = logging.getLogger("glmstudio")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


def _resolve_admin_key(db) -> str:
    env_key = os.environ.get("ADMIN_KEY", "").strip()
    if env_key:
        return env_key
    stored = db.get_meta("admin_key")
    if stored:
        return stored
    generated = f"glm-{secrets.token_hex(8)}"
    db.set_meta("admin_key", generated)
    return generated


def _start_maintenance(db, pool) -> None:
    def worker() -> None:
        import time
        while True:
            time.sleep(3600)
            try:
                removed = db.prune_events()
                if removed:
                    logger.info("清理过期用量事件 %s 条", removed)
            except Exception as exc:  # noqa: BLE001
                logger.warning("清理用量事件失败: %s", exc)

    def quota_worker() -> None:
        """官方账号状态探测：固定 5 分钟一轮（settings.quota_probe_interval 可调）。

        每轮拉取全部官方账号（含手动禁用的，便于面板展示其额度状态）的
        CodingPlan 额度并写探测结论：
          拉取成功  → quota_state = ok / exhausted（哪个窗口耗尽、何时重置）
          业务失败  → quota_state = no_plan（无套餐/欠费/Key 无效 → 置灰退出调度）
          接口故障  → quota_state = error（网络/超时，不置灰，保留最后有效数据）
        结论由 _eligible() 消费：充值/套餐生效后下一轮探测自动恢复，无需人工干预。
        """
        import time
        from collections import Counter
        from . import quota as quota_mod
        while True:
            interval = max(60, int(db.get_settings().get("quota_probe_interval", 300)))
            time.sleep(interval)
            stats: Counter = Counter()
            try:
                for row in db.list_accounts():
                    if row["type"] != "official":
                        continue  # 网页账号无额度接口：保持失败驱动 + 手动测试
                    account_id = int(row["id"])
                    try:
                        data = quota_mod.fetch_plan_quota(row["secret"], row["base_url"])
                        db.save_quota(account_id, data)
                        pool.update_quota_cache(account_id, data)
                    except Exception as exc:  # noqa: BLE001
                        state, note = quota_mod.classify_quota_error(exc)
                        db.save_quota_state(account_id, state, note)
                        pool.update_quota_state_cache(account_id, state, note)
                        if row["status"] == "active":
                            stats[state] += 1
                            logger.info("账号探测异常 id=%s name=%s state=%s note=%s",
                                        row["id"], row["name"], state, note)
                        continue
                    if row["status"] == "active":
                        from .quota import classify_quota
                        stats[classify_quota(data)[0]] += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning("额度探测循环异常: %s", exc)
            if stats:
                logger.info("账号探测完成（%ss 一轮）: 正常=%s 窗口耗尽=%s 无套餐/欠费=%s 接口异常=%s",
                            interval, stats.get("ok", 0), stats.get("exhausted", 0),
                            stats.get("no_plan", 0), stats.get("error", 0))

    threading.Thread(target=worker, daemon=True, name="maintenance").start()
    threading.Thread(target=quota_worker, daemon=True, name="quota-refresh").start()


async def _tune_threadpool() -> None:
    # 同步端点与同步流式转发共享 anyio 默认线程池(默认仅 40 令牌),
    # 高并发长流式请求会把令牌占满,后续请求排队直至客户端超时
    # 2026-10-04 淤塞事故：批量跑题叠加规则命中缓冲流，347 条连接挤爆 200 令牌，
    # 连 /health 都排不上队导致 unhealthy。令牌提到 600，并把 health 改为 async
    # （走事件循环不占令牌，淤塞时也能立刻应答，探活不再误判）
    import anyio.to_thread
    limiter = anyio.to_thread.current_default_thread_limiter()
    limiter.total_tokens = 600
    logger.info("anyio 线程池令牌调整为 %s", limiter.total_tokens)

    # 2026-10-07 冻结事故（事件循环整体卡死、CPU 0%）：注册 USR1 栈转储——
    # 再冻结时 `docker kill -s USR1 <容器>` 即可在日志里拿到全线程栈
    import faulthandler
    import signal
    faulthandler.register(signal.SIGUSR1)
    logger.info("faulthandler 已注册 SIGUSR1（冻结诊断探针）")


def create_app() -> FastAPI:
    app = FastAPI(title="GLM Studio", version=__version__, docs_url=None, redoc_url=None,
                  on_startup=[_tune_threadpool])
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    db = open_database()
    pool = AccountPool(db)
    app.state.db = db
    app.state.pool = pool
    app.state.admin_key = _resolve_admin_key(db)

    app.include_router(public_router)
    app.include_router(admin_router)

    if STATIC_DIR.exists():
        app.mount("/admin/assets", StaticFiles(directory=str(STATIC_DIR)), name="assets")

        @app.get("/admin", include_in_schema=False)
        @app.get("/admin/{rest:path}", include_in_schema=False)
        def admin_index(rest: str = ""):
            target = STATIC_DIR / rest
            if rest and target.is_file() and target.parent == STATIC_DIR:
                return FileResponse(str(target))
            return FileResponse(str(STATIC_DIR / "index.html"))

    @app.get("/", include_in_schema=False)
    def root():
        return RedirectResponse("/admin")

    @app.get("/health", include_in_schema=False)
    async def health():
        # async：走事件循环、不占 anyio 线程池令牌——线程池淤塞时探活也能应答
        accounts = pool.all_runtimes()
        return {
            "status": "ok",
            "version": __version__,
            "accounts": len(accounts),
            "active_accounts": sum(1 for rt in accounts if rt.row["status"] == "active"),
            "open_mode": db.count_active_keys() == 0,
        }

    _start_maintenance(db, pool)
    logger.info("GLM Studio 就绪 版本=%s 账号数=%s", __version__, len(pool.all_runtimes()))
    return app
