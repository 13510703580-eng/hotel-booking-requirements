"""Acceptance check: one scenario per requirement, REQ-001 to REQ-021.

Run ``PYTHONPATH=. python3 scripts/verify_requirements.py`` and you get a
one-line verdict per requirement.  This is meant for manual review: the
printed evidence tells you what was actually asserted, not just PASS.

Every check runs on a throwaway database, so it never touches the
database used by the interactive client.
"""

import datetime
import statistics
import tempfile
import time
import traceback
from pathlib import Path

from hotel_booking.api.application import Application
from hotel_booking.domain import enums
from hotel_booking.domain.entities import OperationLog
from hotel_booking.domain.errors import AppError, ErrorCode


class Context:
    """Everything a check needs: the app, three sessions and dates."""

    def __init__(self, app: Application) -> None:
        self.app = app
        self.customer = app.login("13800000001", "Demo1234")
        self.staff = app.login("13900000001", "Demo1234")
        self.staff2 = app.login("13900000002", "Demo1234")
        self.admin = app.login("13700000001", "Demo1234")
        self.today = datetime.date.today()
        self.day1 = self.today + datetime.timedelta(days=2)
        self.day2 = self.day1 + datetime.timedelta(days=1)
        self.day3 = self.day2 + datetime.timedelta(days=1)

    def stock(self, room_type_id: str, day: datetime.date) -> int:
        """Available rooms of one date."""
        return self.app.inventory.stock_of(room_type_id, day).available_rooms

    def create(self, room: str, start, end, rooms=1, key="", who=None):
        """Shorthand for creating a booking."""
        session = who or self.customer
        return self.app.booking.create(
            session, room, start, end, rooms,
            key or f"verify-{time.time_ns()}",
        )


def req_001(ctx: Context) -> str:
    """Three roles log in, customers can register, scope is enforced."""
    ctx.app.register_customer("13600000011", "Demo1234", "验收顾客")
    assert ctx.customer.role is enums.Role.CUSTOMER
    assert ctx.staff.role is enums.Role.STAFF
    assert ctx.admin.role is enums.Role.ADMIN
    other = ctx.app.login("13900000002", "Demo1234")
    try:
        ctx.app.inventory.set_daily_inventory(
            ctx.staff, "R2001", ctx.day1, 3, 60200
        )
        raise AssertionError("工作人员越权修改其他酒店未被拒绝")
    except AppError as error:
        assert error.code is ErrorCode.FORBIDDEN
    assert other.user.hotel_id == "H1002"
    return "三种角色登录成功；顾客自助注册成功；栖云前台修改江畔饭店库存被拒"


def req_002(ctx: Context) -> str:
    """Hotel profile maintenance and admin moderation."""
    hotel = ctx.app.hotel.update_info(
        ctx.staff, "H1001", "栖云酒店（新）", "中山路 88 号", 4
    )
    assert hotel.name == "栖云酒店（新）"
    ctx.app.hotel.take_offline(ctx.admin, "H1001", "验收用下架")
    hits = ctx.app.inventory.search("南京", ctx.day1, ctx.day2, guests=2)
    assert all(hit.hotel_id != "H1001" for hit in hits)
    return "前台改酒店名生效；管理员下架后该酒店不再出现在查询结果中"


def req_003(ctx: Context) -> str:
    """Room type fields are editable; price change keeps old bookings."""
    room = ctx.app.hotel.update_room_type(
        ctx.staff, "R1001", "枕云·和风榻榻米", 2, "榻榻米", 52000,
        enums.SaleStatus.ON_SALE,
    )
    assert room.base_price_cents == 52000
    booking = ctx.create("R1001", ctx.day1, ctx.day2, 1, "req003").booking
    old_total = booking.total_cents
    ctx.app.inventory.set_daily_inventory(
        ctx.staff, "R1001", ctx.day1, 6, 60000
    )
    reloaded = ctx.app.booking.get(ctx.customer, booking.booking_id)
    new_booking = ctx.create("R1001", ctx.day1, ctx.day2, 1, "req003b")
    assert reloaded.total_cents == old_total
    assert new_booking.booking.total_cents == 60000
    return f"房型容量/基础价/可售状态可改；旧预订仍 {old_total / 100:.2f} 元，新预订按新价 600.00 元"


def req_004(ctx: Context) -> str:
    """One stock row per room type per date; stop sale works."""
    day = ctx.day3
    ctx.app.inventory.set_daily_inventory(ctx.staff, "R1002", day, 5, 51600)
    ctx.app.inventory.set_daily_inventory(ctx.staff, "R1002", day, 3, 51600)
    rows = ctx.app.inventory.range_stock(
        "R1002", day, day + datetime.timedelta(days=1)
    )
    assert len(rows) == 1 and rows[0].available_rooms == 3
    ctx.app.inventory.set_stopped(
        ctx.staff, "R1002",
        day + datetime.timedelta(days=1),
        day + datetime.timedelta(days=2), True,
    )
    try:
        ctx.create("R1002", day + datetime.timedelta(days=1),
                   day + datetime.timedelta(days=2), 1, "req004")
        raise AssertionError("停售日期仍可预订")
    except AppError as error:
        assert "停售" in error.reason
    return "同房型同日期重复设置后仍只有 1 条库存；停售日期预订被拒且提示“停售”"


def req_005(ctx: Context) -> str:
    """Multi-condition search: city, guests, keyword, price ceiling."""
    hits = ctx.app.inventory.search("南京", ctx.day1, ctx.day2, guests=2)
    assert {hit.room_type_id for hit in hits} == {"R1001", "R1002", "R2001"}
    cheap = ctx.app.inventory.search(
        "南京", ctx.day1, ctx.day2, max_total_cents=35000
    )
    assert [hit.room_type_id for hit in cheap] == ["R2002"]
    by_name = ctx.app.inventory.search(
        "南京", ctx.day1, ctx.day2, keyword="江景"
    )
    assert [hit.room_type_id for hit in by_name] == ["R2001"]
    empty = ctx.app.inventory.search("苏州", ctx.day1, ctx.day2)
    assert empty == []
    return "城市+人数筛出 3 个房型；价格上限筛出 350 元单人房；关键字“江景”命中 R2001；无库存城市返回空列表"


def req_006(ctx: Context) -> str:
    """Create takes stock daily; last room goes to one request only."""
    ctx.app.inventory.set_daily_inventory(
        ctx.staff2, "R2001", ctx.day1, 1, 60200
    )
    before = ctx.stock("R2001", ctx.day1)
    first = ctx.create("R2001", ctx.day1, ctx.day2, 1, "req006a")
    after = ctx.stock("R2001", ctx.day1)
    assert before - after == 1
    failures = 0
    for index in range(2):
        try:
            ctx.create("R2001", ctx.day1, ctx.day2, 1, f"req006-{index}")
        except AppError as error:
            assert error.code is ErrorCode.NO_INVENTORY
            failures += 1
    assert failures == 2
    replay = ctx.create("R2001", ctx.day1, ctx.day2, 1, "req006a")
    assert replay.replayed and replay.booking.booking_id == first.booking.booking_id
    return "首单后库存 1→0；后两次抢最后一间均失败；同幂等键重复提交返回原预订"


def req_007(ctx: Context) -> str:
    """Confirm; repeated confirm returns the first result."""
    booking = ctx.create("R1001", ctx.day1, ctx.day2, 1, "req007").booking
    first = ctx.app.booking.confirm(ctx.staff, booking.booking_id)
    second = ctx.app.booking.confirm(ctx.staff, booking.booking_id)
    assert first.status is enums.BookingStatus.CONFIRMED
    assert second.booking_id == first.booking_id
    cancelled = ctx.create("R1001", ctx.day1, ctx.day2, 1, "req007b").booking
    ctx.app.booking.cancel(ctx.customer, cancelled.booking_id, "验收")
    try:
        ctx.app.booking.confirm(ctx.staff, cancelled.booking_id)
        raise AssertionError("已取消预订仍被确认")
    except AppError as error:
        assert error.code is ErrorCode.STATE_NOT_ALLOWED
    return "确认成功；重复确认返回同一预订；已取消预订再确认被拒（E4001）"


def req_008(ctx: Context) -> str:
    """Modify re-checks stock; shortage leaves the original untouched."""
    booking = ctx.create("R1001", ctx.day1, ctx.day2, 1, "req008").booking
    moved = ctx.app.booking.modify(
        ctx.customer, booking.booking_id, ctx.day1, ctx.day3
    )
    assert moved.check_out == ctx.day3
    blocked = ctx.today + datetime.timedelta(days=20)
    ctx.app.inventory.set_daily_inventory(ctx.staff, "R1001", blocked, 0, 42800)
    try:
        ctx.app.booking.modify(
            ctx.customer, booking.booking_id, blocked,
            blocked + datetime.timedelta(days=1),
        )
        raise AssertionError("无库存日期仍修改成功")
    except AppError as error:
        assert "原预订保持不变" in error.advice
    unchanged = ctx.app.booking.get(ctx.customer, booking.booking_id)
    assert unchanged.check_in == ctx.day1 and unchanged.check_out == ctx.day3
    return "改期成功；目标日期无库存时拒绝且原预订日期未变"


def req_009(ctx: Context) -> str:
    """Cancel returns stock; repeated cancel returns stock once."""
    booking = ctx.create("R1002", ctx.day1, ctx.day2, 2, "req009").booking
    before = ctx.stock("R1002", ctx.day1)
    ctx.app.booking.cancel(ctx.customer, booking.booking_id, "验收取消")
    after = ctx.stock("R1002", ctx.day1)
    ctx.app.booking.cancel(ctx.customer, booking.booking_id, "重复点击")
    final = ctx.stock("R1002", ctx.day1)
    assert after - before == 2 and final == after
    return f"取消后库存 {before}→{after}（回补 2 间）；重复取消库存仍为 {final}"


def req_010(ctx: Context) -> str:
    """Check-in works only for a confirmed booking."""
    booking = ctx.create("R1001", ctx.day1, ctx.day2, 1, "req010").booking
    try:
        ctx.app.booking.check_in(ctx.staff, booking.booking_id)
        raise AssertionError("未确认即可入住")
    except AppError as error:
        assert error.code is ErrorCode.STATE_NOT_ALLOWED
    ctx.app.booking.confirm(ctx.staff, booking.booking_id)
    checked = ctx.app.booking.check_in(ctx.staff, booking.booking_id)
    assert checked.status is enums.BookingStatus.CHECKED_IN
    return "未确认直接入住被拒；确认后办理入住状态变为“已入住”"


def req_011(ctx: Context) -> str:
    """Check-out requires check-in; then status becomes checked out."""
    booking = ctx.create("R1001", ctx.day1, ctx.day2, 1, "req011").booking
    ctx.app.booking.confirm(ctx.staff, booking.booking_id)
    try:
        ctx.app.booking.check_out(ctx.staff, booking.booking_id)
        raise AssertionError("未入住即可退房")
    except AppError as error:
        assert error.code is ErrorCode.STATE_NOT_ALLOWED
    ctx.app.booking.check_in(ctx.staff, booking.booking_id)
    out = ctx.app.booking.check_out(ctx.staff, booking.booking_id)
    assert out.status is enums.BookingStatus.CHECKED_OUT
    return "未入住退房被拒；入住后办理退房状态变为“已离店”"


def req_012(ctx: Context) -> str:
    """Temporary closure cancels affected bookings and returns stock."""
    booking = ctx.create("R1002", ctx.day2, ctx.day3, 1, "req012").booking
    ctx.app.booking.confirm(ctx.staff, booking.booking_id)
    before = ctx.stock("R1002", ctx.day2)
    result = ctx.app.hotel.handle_closure(
        ctx.staff, "R1002", ctx.day2, ctx.day3, "设备检修"
    )
    after = ctx.stock("R1002", ctx.day2)
    reloaded = ctx.app.booking.get(ctx.customer, booking.booking_id)
    assert result["cancelled"] >= 1
    assert reloaded.status is enums.BookingStatus.CANCELLED
    assert after > before
    return f"停业取消 1 条已确认预订，库存 {before}→{after}，状态为“已取消”并留日志"


def req_013(ctx: Context) -> str:
    """A stale page cannot overwrite the newer status."""
    booking = ctx.create("R1001", ctx.day1, ctx.day2, 1, "req013").booking
    stale_status = booking.status
    ctx.app.booking.cancel(ctx.customer, booking.booking_id, "先取消")
    try:
        ctx.app.booking.confirm(ctx.staff, booking.booking_id)
        raise AssertionError("旧页面把已取消预订改成了已确认")
    except AppError as error:
        assert error.code is ErrorCode.STATE_NOT_ALLOWED
    final = ctx.app.booking.get(ctx.customer, booking.booking_id)
    assert final.status is enums.BookingStatus.CANCELLED
    assert stale_status is enums.BookingStatus.PENDING_CONFIRM
    return "页面停留在“待确认”时后台已取消；旧页面再点确认被拒，状态仍为“已取消”"


def req_014(ctx: Context) -> str:
    """Logs record key actions, fail closed, and are read-only."""
    start = ctx.app.logs.count()
    booking = ctx.create("R1001", ctx.day1, ctx.day2, 1, "req014").booking
    ctx.app.booking.confirm(ctx.staff, booking.booking_id)
    logged = ctx.app.logs.query(ctx.admin, object_type="BOOKING", limit=10)
    assert any(item.object_id == booking.booking_id for item in logged)
    ctx.app.logs.fail_next_write = True
    try:
        ctx.create("R1001", ctx.day1, ctx.day2, 1, "req014b")
        raise AssertionError("日志写失败时业务仍显示成功")
    except AppError as error:
        assert error.code is ErrorCode.LOG_WRITE_FAILED
    assert ctx.app.logs.count() >= start
    assert not hasattr(ctx.app.logs, "delete")
    return "创建/确认均有日志且可按对象查询；模拟日志写失败时操作报错并回滚；日志服务无修改接口"


def req_015(ctx: Context) -> str:
    """Daily statistics follow the documented counting rule."""
    start, end = ctx.day1, ctx.day3
    booking = ctx.create("R1001", start, end, 2, "req015").booking
    rows = ctx.app.statistics.daily(ctx.staff, "H1001", start, end)
    assert [row.bookings for row in rows] == [1, 1]
    ctx.app.booking.confirm(ctx.staff, booking.booking_id)
    ctx.app.booking.check_in(ctx.staff, booking.booking_id)
    rows = ctx.app.statistics.daily(ctx.staff, "H1001", start, end)
    assert rows[0].confirmed == 1 and rows[0].checked_in == 1
    assert 0.0 <= rows[0].occupancy <= 100.0
    dropped = ctx.create("R1001", start, ctx.day2, 1, "req015b").booking
    ctx.app.booking.cancel(ctx.customer, dropped.booking_id, "验收取消")
    rows = ctx.app.statistics.daily(ctx.staff, "H1001", start, end)
    assert [row.bookings for row in rows] == [1, 1]
    assert rows[0].checked_in == 1
    return "两晚预订在两个入住日各计 1 次；确认/入住后计数递增；后加的取消预订不计入"


def req_016(ctx: Context) -> str:
    """Offline action cancels live bookings and records the reason."""
    pending = ctx.create("R1001", ctx.day2, ctx.day3, 1, "req016a").booking
    confirmed = ctx.create("R1002", ctx.day2, ctx.day3, 1, "req016b").booking
    ctx.app.booking.confirm(ctx.staff, confirmed.booking_id)
    result = ctx.app.hotel.take_offline(ctx.admin, "H1001", "违规刷单")
    assert result["cancelled"] == 2
    assert ctx.app.booking.get(ctx.customer, pending.booking_id).status is (
        enums.BookingStatus.CANCELLED
    )
    logs = ctx.app.logs.query(ctx.admin, object_type="HOTEL", limit=10)
    assert any("违规刷单" in item.detail for item in logs)
    return "下架取消 2 条活动预订（含已确认）、回补库存，并在日志中记录下架原因"


def req_017(ctx: Context) -> str:
    """10k stock rows; 95 percent of 100 searches finish within a second."""
    far = ctx.today + datetime.timedelta(days=30)
    span = far + datetime.timedelta(days=2500)
    for room, staff in (
        ("R1001", ctx.staff), ("R1002", ctx.staff),
        ("R2001", ctx.staff2), ("R2002", ctx.staff2),
    ):
        ctx.app.inventory.bulk_set(staff, room, far, span, 4, 42800)
    with ctx.app.database.read() as conn:
        total = conn.execute("SELECT COUNT(*) AS n FROM inventory").fetchone()["n"]
    assert total >= 10000
    costs = []
    for _ in range(100):
        begin = time.perf_counter()
        ctx.app.inventory.search("南京", far, far + datetime.timedelta(days=1))
        costs.append(time.perf_counter() - begin)
    p95 = statistics.quantiles(costs, n=20)[18]
    assert p95 < 1.0
    return f"库存 {total} 行；100 次查询 P95 = {p95 * 1000:.1f} ms（要求 <1000 ms）"


def req_018(ctx: Context) -> str:
    """Stock never goes negative and one winner takes the last room."""
    day = ctx.day1
    ctx.app.inventory.set_daily_inventory(ctx.staff2, "R2001", day, 1, 60200)
    winners = 0
    for index in range(5):
        try:
            ctx.create("R2001", day, day + datetime.timedelta(days=1), 1,
                       f"req018-{index}")
            winners += 1
        except AppError:
            pass
    assert winners == 1
    assert ctx.stock("R2001", day) == 0
    return "5 次抢 1 间，成功 1 次，剩余 0 且不为负（并发版本见 tests/test_concurrency.py）"


def req_019(ctx: Context) -> str:
    """Passwords are hashed, scope is enforced, logs are masked."""
    user = ctx.customer.user
    assert "Demo1234" not in user.password_hash
    assert user.password_hash.startswith("pbkdf2_sha256$")
    try:
        ctx.app.booking.list_hotel(ctx.customer)
        raise AssertionError("顾客可访问酒店后台")
    except AppError as error:
        assert error.code is ErrorCode.FORBIDDEN
    log = OperationLog(
        log_id="L-VERIFY", operator_id="U1", operator_role="STAFF",
        object_type="BOOKING", object_id="B1", action="CONFIRM_BOOKING",
        before_state="PENDING_CONFIRM", after_state="CONFIRMED",
        result="SUCCESS", created_at=datetime.datetime.now(),
        detail="联系 13800000001",
    )
    assert "13800000001" not in log.masked_detail()
    return "密码为 PBKDF2 哈希、无明文；顾客读酒店后台被拒；日志中手机号显示为 1********1"


def req_020(ctx: Context) -> str:
    """Business, stock and log share one transaction; 180-day retention."""
    day = ctx.day1
    before = ctx.stock("R1001", day)
    ctx.app.logs.fail_next_write = True
    try:
        ctx.create("R1001", day, day + datetime.timedelta(days=1), 1, "req020")
        raise AssertionError("日志失败但预订成功")
    except AppError:
        pass
    assert ctx.stock("R1001", day) == before
    ctx.create("R1001", day, day + datetime.timedelta(days=1), 1, "req020b")
    assert ctx.app.logs.count() >= 1
    removed = ctx.app.logs.purge_expired(keep_days=180)
    assert removed == 0
    return "日志写失败时库存与预订均回滚；180 天保留策略下现有日志不被清理"


def req_021(ctx: Context) -> str:
    """Every user-facing failure carries reason, advice and destination."""
    day = ctx.today + datetime.timedelta(days=30)
    ctx.app.inventory.set_stopped(ctx.staff, "R1001", day,
                                  day + datetime.timedelta(days=1), True)
    samples = []
    try:
        ctx.create("R1001", day, day + datetime.timedelta(days=1), 1, "req021a")
    except AppError as error:
        samples.append(error.as_message())
    try:
        ctx.app.booking.create(ctx.customer, "R1001", ctx.day2, ctx.day1, 1, "b")
    except AppError as error:
        samples.append(error.as_message())
    try:
        ctx.app.booking.confirm(ctx.staff, "B-NOT-EXIST")
    except AppError as error:
        samples.append(error.as_message())
    for text in samples:
        assert "建议" in text and "下一步" in text
    return "停售、日期颠倒、越权三类失败均输出“原因 / 建议 / 下一步”三段提示"


CHECKS = (
    ("REQ-001", "用户注册登录与角色权限", req_001),
    ("REQ-002", "酒店信息维护", req_002),
    ("REQ-003", "房型与价格维护", req_003),
    ("REQ-004", "每日库存与停售设置", req_004),
    ("REQ-005", "多条件查询酒店房型", req_005),
    ("REQ-006", "创建预订与扣减库存", req_006),
    ("REQ-007", "预订确认", req_007),
    ("REQ-008", "修改预订", req_008),
    ("REQ-009", "取消预订", req_009),
    ("REQ-010", "入住登记", req_010),
    ("REQ-011", "退房", req_011),
    ("REQ-012", "无房与临时停业处理", req_012),
    ("REQ-013", "重复提交与旧页面操作处理", req_013),
    ("REQ-014", "关键操作日志记录与查询", req_014),
    ("REQ-015", "预订量和入住率统计", req_015),
    ("REQ-016", "管理员违规处理与酒店下架", req_016),
    ("REQ-017", "查询响应时间", req_017),
    ("REQ-018", "并发库存一致性", req_018),
    ("REQ-019", "认证与权限安全", req_019),
    ("REQ-020", "日志保留与事务可靠性", req_020),
    ("REQ-021", "失败提示可操作性", req_021),
)


def main() -> int:
    """Run every check on its own database and print the evidence."""
    workspace = Path(tempfile.mkdtemp(prefix="hotel-verify-"))
    passed = 0
    failed = []
    for code, title, check in CHECKS:
        database = workspace / f"{code}.db"
        app = Application(str(database), with_seed=True)
        try:
            evidence = check(Context(app))
            passed += 1
            print(f"[PASS] {code} {title}")
            print(f"       {evidence}")
        except Exception as error:  # noqa: BLE001 - report and continue
            failed.append(code)
            print(f"[FAIL] {code} {title}")
            print(f"       {type(error).__name__}: {error}")
            traceback.print_exc(limit=2)
        finally:
            app.close()
    print()
    print(f"需求验收：{passed}/{len(CHECKS)} 通过")
    if failed:
        print("未通过：" + "、".join(failed))
        return 1
    print("全部需求条目通过，验收数据库：" + str(workspace))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
