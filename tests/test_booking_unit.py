"""Unit tests of the booking sub-function (experiment 4, part 2.2).

The booking life cycle is the sub-function chosen for the coverage
requirement: every branch of ``BookingService`` that the existing
suite does not reach gets one case here, so the module stays above
80 % statement coverage and every error path has an explicit
expectation.

The cases are grouped by the method they exercise, and each one
states the branch it pins down in its docstring.
"""

import datetime

import pytest

from hotel_booking.data.repositories import BookingRepository
from hotel_booking.domain import enums
from hotel_booking.domain.errors import AppError, ErrorCode


def _day(today, offset: int) -> datetime.date:
    """A stay date ``offset`` days after today."""
    return today + datetime.timedelta(days=offset + 1)


def _stock(app, room_type_id, day) -> int:
    """Available rooms of one date."""
    return app.inventory.stock_of(room_type_id, day).available_rooms


def _pending(app, customer, today, key="unit", room="R1001", rooms=1):
    """Create one pending booking and return it."""
    return app.booking.create(
        customer, room, _day(today, 0), _day(today, 1), rooms, key
    ).booking


# ----------------------------------------------------------------------
# create
# ----------------------------------------------------------------------
def test_create_requires_an_idempotency_key(app, customer, today):
    """An empty key is refused before anything is written."""
    with pytest.raises(AppError) as info:
        app.booking.create(
            customer, "R1001", _day(today, 0), _day(today, 1), 1, ""
        )
    assert info.value.code is ErrorCode.VALIDATION_FAILED
    assert _stock(app, "R1001", _day(today, 0)) == 6


def test_create_rejects_a_key_used_by_another_account(app, customer, today):
    """A key belongs to the account that first used it."""
    other = app.register_customer("13600000021", "Demo1234", "李四")
    other_session = app.login("13600000021", "Demo1234")
    _pending(app, other_session, today, key="shared")
    with pytest.raises(AppError) as info:
        _pending(app, customer, today, key="shared")
    assert info.value.code is ErrorCode.FORBIDDEN
    assert other.role is enums.Role.CUSTOMER


def test_create_rejects_an_unknown_room_type(app, customer, today):
    """An unknown room type never reaches the stock check."""
    with pytest.raises(AppError) as info:
        app.booking.create(
            customer, "R9999", _day(today, 0), _day(today, 1), 1, "ghost"
        )
    assert info.value.code is ErrorCode.ROOM_TYPE_NOT_FOUND


def test_create_rejects_an_off_sale_room_type(app, staff, customer, today):
    """A room type taken off sale cannot be booked (REQ-003)."""
    app.hotel.update_room_type(
        staff, "R1001", "枕云·和风榻榻米", 2, "榻榻米", 42800,
        enums.SaleStatus.OFF,
    )
    with pytest.raises(AppError) as info:
        _pending(app, customer, today, key="off-sale")
    assert info.value.code is ErrorCode.ROOM_TYPE_OFF_SALE


def test_create_rejects_an_offline_hotel(app, admin, customer, today):
    """A hotel taken offline accepts no new booking (REQ-016)."""
    app.hotel.take_offline(admin, "H1001", "验收下架")
    with pytest.raises(AppError) as info:
        _pending(app, customer, today, key="offline")
    assert info.value.code is ErrorCode.HOTEL_OFFLINE


def test_create_rejects_a_date_without_stock(app, staff, customer, today):
    """A date the hotel never configured is reported as not open."""
    far = _day(today, 120)
    with pytest.raises(AppError) as info:
        app.booking.create(
            customer, "R1001", far, far + datetime.timedelta(days=1), 1, "far"
        )
    assert info.value.code is ErrorCode.NO_INVENTORY
    assert "尚未开放" in info.value.reason


def test_create_rejects_too_many_rooms(app, customer, today):
    """More than five rooms is a validation error, not a stock error."""
    with pytest.raises(AppError) as info:
        app.booking.create(
            customer, "R1001", _day(today, 0), _day(today, 1), 6, "six"
        )
    assert info.value.code is ErrorCode.VALIDATION_FAILED


def test_create_rejects_a_reversed_date_range(app, customer, today):
    """Check-out before check-in is refused by the rule layer."""
    with pytest.raises(AppError) as info:
        app.booking.create(
            customer, "R1001", _day(today, 2), _day(today, 0), 1, "reverse"
        )
    assert info.value.code is ErrorCode.INVALID_DATE_RANGE


def test_create_stores_the_price_snapshot_of_every_night(
    app, staff, customer, today,
):
    """The total is the sum of the nightly prices actually charged."""
    first = _day(today, 0)
    second = _day(today, 1)
    app.inventory.set_daily_inventory(staff, "R1001", first, 6, 40000)
    app.inventory.set_daily_inventory(staff, "R1001", second, 6, 50000)
    booking = app.booking.create(
        customer, "R1001", first, second + datetime.timedelta(days=1), 2,
        "snapshot",
    ).booking
    assert booking.total_cents == (40000 + 50000) * 2
    assert booking.unit_price_cents == (40000 + 50000) // 2


# ----------------------------------------------------------------------
# modify
# ----------------------------------------------------------------------
def test_modify_is_refused_after_check_in(app, staff, customer, today):
    """A checked-in booking can no longer be moved (REQ-008)."""
    booking = _pending(app, customer, today, key="moved")
    app.booking.confirm(staff, booking.booking_id)
    app.booking.check_in(staff, booking.booking_id)
    with pytest.raises(AppError) as info:
        app.booking.modify(
            customer, booking.booking_id, _day(today, 2), _day(today, 3)
        )
    assert info.value.code is ErrorCode.STATE_NOT_ALLOWED


def test_modify_rolls_back_when_the_status_changed_meanwhile(
    app, customer, today, monkeypatch,
):
    """A stale page loses the race and nothing is written (REQ-013)."""
    booking = _pending(app, customer, today, key="stale")
    monkeypatch.setattr(
        BookingRepository, "update_stay", staticmethod(lambda *a, **k: False)
    )
    with pytest.raises(AppError) as info:
        app.booking.modify(
            customer, booking.booking_id, _day(today, 2), _day(today, 3)
        )
    assert info.value.code is ErrorCode.STATE_NOT_ALLOWED
    # The original booking still holds its room: the release was rolled back.
    assert _stock(app, "R1001", _day(today, 0)) == 5
    reloaded = app.booking.get(customer, booking.booking_id)
    assert reloaded.check_in == _day(today, 0)


def test_modify_can_switch_the_room_type(app, customer, today):
    """Changing the room type releases the old stock and takes new."""
    booking = _pending(app, customer, today, key="switch", room="R1001")
    changed = app.booking.modify(
        customer, booking.booking_id, _day(today, 0), _day(today, 1),
        room_type_id="R1002",
    )
    assert changed.room_type_id == "R1002"
    assert _stock(app, "R1001", _day(today, 0)) == 6
    assert _stock(app, "R1002", _day(today, 0)) == 5


# ----------------------------------------------------------------------
# cancel
# ----------------------------------------------------------------------
def test_cancel_rolls_back_when_the_status_changed_meanwhile(
    app, customer, today, monkeypatch,
):
    """A lost race on cancel neither cancels nor returns stock."""
    booking = _pending(app, customer, today, key="cancel-race")
    monkeypatch.setattr(
        BookingRepository, "update_status",
        staticmethod(lambda *a, **k: False),
    )
    with pytest.raises(AppError) as info:
        app.booking.cancel(customer, booking.booking_id, "重复提交")
    assert info.value.code is ErrorCode.STATE_NOT_ALLOWED
    assert _stock(app, "R1001", _day(today, 0)) == 5


def test_cancel_keeps_the_stock_of_other_nights(app, customer, today):
    """Only the nights of the cancelled booking get their rooms back."""
    start, end = _day(today, 0), _day(today, 2)
    booking = app.booking.create(
        customer, "R1001", start, end, 1, "two-nights"
    ).booking
    app.booking.cancel(customer, booking.booking_id, "行程取消")
    assert _stock(app, "R1001", start) == 6
    assert _stock(app, "R1001", end - datetime.timedelta(days=1)) == 6


# ----------------------------------------------------------------------
# reject (staff)
# ----------------------------------------------------------------------
def test_reject_returns_the_stock_and_is_idempotent(
    app, staff, customer, today,
):
    """A rejected booking frees its rooms exactly once."""
    booking = _pending(app, customer, today, key="reject")
    first = app.booking.reject(staff, booking.booking_id, "房型装修")
    second = app.booking.reject(staff, booking.booking_id, "重复点击")
    assert first.status is enums.BookingStatus.REJECTED
    assert second.booking_id == first.booking_id
    assert _stock(app, "R1001", _day(today, 0)) == 6


def test_reject_is_refused_for_a_confirmed_booking(
    app, staff, customer, today,
):
    """Only pending bookings may be rejected."""
    booking = _pending(app, customer, today, key="reject-late")
    app.booking.confirm(staff, booking.booking_id)
    with pytest.raises(AppError) as info:
        app.booking.reject(staff, booking.booking_id, "太晚了")
    assert info.value.code is ErrorCode.STATE_NOT_ALLOWED


def test_reject_needs_the_staff_of_the_own_hotel(app, customer, today):
    """Another hotel's staff cannot reject this booking (REQ-001)."""
    other_staff = app.login("13900000002", "Demo1234")
    booking = _pending(app, customer, today, key="reject-scope")
    with pytest.raises(AppError) as info:
        app.booking.reject(other_staff, booking.booking_id, "越权")
    assert info.value.code is ErrorCode.FORBIDDEN


# ----------------------------------------------------------------------
# staff transitions
# ----------------------------------------------------------------------
def test_transition_rolls_back_when_the_status_changed_meanwhile(
    app, staff, customer, today, monkeypatch,
):
    """A confirm that loses the race leaves the booking untouched."""
    booking = _pending(app, customer, today, key="confirm-race")
    monkeypatch.setattr(
        BookingRepository, "update_status",
        staticmethod(lambda *a, **k: False),
    )
    with pytest.raises(AppError) as info:
        app.booking.confirm(staff, booking.booking_id)
    assert info.value.code is ErrorCode.STATE_NOT_ALLOWED
    reloaded = app.booking.get(customer, booking.booking_id)
    assert reloaded.status is enums.BookingStatus.PENDING_CONFIRM


def test_repeated_check_in_returns_the_original_result(
    app, staff, customer, today,
):
    """Double click on check-in is not an error (REQ-013)."""
    booking = _pending(app, customer, today, key="check-in-twice")
    app.booking.confirm(staff, booking.booking_id)
    first = app.booking.check_in(staff, booking.booking_id)
    second = app.booking.check_in(staff, booking.booking_id)
    assert second.booking_id == first.booking_id
    assert second.status is enums.BookingStatus.CHECKED_IN


def test_list_hotel_refuses_a_staff_account_without_hotel(app, admin):
    """A staff account with no hotel bound cannot list anything."""
    app.auth.create_staff_account(
        admin, "13900000099", "Demo1234", "无归属前台", ""
    )
    session = app.login("13900000099", "Demo1234")
    with pytest.raises(AppError) as info:
        app.booking.list_hotel(session)
    assert info.value.code is ErrorCode.FORBIDDEN


def test_get_reports_an_unknown_booking(app, customer):
    """An unknown booking id gives an actionable message."""
    with pytest.raises(AppError) as info:
        app.booking.get(customer, "B-not-here")
    assert info.value.code is ErrorCode.BOOKING_NOT_FOUND


def test_admin_may_read_any_booking(app, admin, customer, today):
    """The data scope lets the administrator read every booking."""
    booking = _pending(app, customer, today, key="admin-read")
    assert app.booking.get(admin, booking.booking_id).booking_id == (
        booking.booking_id
    )


def test_staff_cannot_read_another_hotels_booking(app, customer, today):
    """Reading is scoped the same way as writing (REQ-019)."""
    other_staff = app.login("13900000002", "Demo1234")
    booking = _pending(app, customer, today, key="staff-read")
    with pytest.raises(AppError) as info:
        app.booking.get(other_staff, booking.booking_id)
    assert info.value.code is ErrorCode.FORBIDDEN


# ----------------------------------------------------------------------
# timeout sweep
# ----------------------------------------------------------------------
def test_sweep_ignores_a_booking_that_disappeared(
    app, customer, today, monkeypatch,
):
    """A row deleted between the scan and the update is skipped."""
    _pending(app, customer, today, key="vanish")
    later = datetime.datetime.now() + datetime.timedelta(hours=30)
    monkeypatch.setattr(
        BookingRepository, "get", staticmethod(lambda *a, **k: None)
    )
    assert app.booking.sweep_timeout(later) == 0


def test_sweep_ignores_a_booking_that_is_no_longer_pending(
    app, staff, customer, today, monkeypatch,
):
    """A booking confirmed in the meantime is left alone."""
    booking = _pending(app, customer, today, key="raced")
    app.booking.confirm(staff, booking.booking_id)
    later = datetime.datetime.now() + datetime.timedelta(hours=30)
    confirmed = app.booking.get(customer, booking.booking_id)
    monkeypatch.setattr(
        BookingRepository, "get", staticmethod(lambda *a, **k: confirmed)
    )
    assert app.booking.sweep_timeout(later) == 0
    assert _stock(app, "R1001", _day(today, 0)) == 5


def test_sweep_keeps_a_fresh_booking(app, customer, today):
    """A booking inside the confirm window is not touched."""
    booking = _pending(app, customer, today, key="fresh")
    assert app.booking.sweep_timeout() == 0
    reloaded = app.booking.get(customer, booking.booking_id)
    assert reloaded.status is enums.BookingStatus.PENDING_CONFIRM
