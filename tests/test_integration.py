"""Integration test group: one business journey through the whole stack.

Method: top-down.  Every case starts at the public facade
(``Application``) and is checked at the other end, in the database
rows, so each one exercises at least these modules:

* ``api.application``   – the assembly point the client talks to
* ``service.auth``      – login, roles, hotel scope
* ``service.booking``   – the life cycle and its transaction boundary
* ``service.inventory`` – stock, search and stop-sale
* ``service.hotel``     – master data, warning and offline
* ``service.log``       – audit trail written inside the same transaction
* ``service.statistics``– the counting rule over the resulting rows
* ``data.database`` / ``data.repositories`` – SQLite access
* ``domain.rules`` / ``domain.entities``    – pure rules and data carriers

The four cases together form one group: a customer books, the hotel
serves the booking, the platform moderates the hotel, and a failing
log writer proves that the transaction boundary holds across modules.
"""

import datetime

from hotel_booking.domain import enums
from hotel_booking.domain.errors import AppError, ErrorCode


def _day(today, offset):
    """A stay date ``offset`` days after today."""
    return today + datetime.timedelta(days=offset + 1)


def _stock(app, room_type_id, day):
    """Available rooms of one date."""
    return app.inventory.stock_of(room_type_id, day).available_rooms


class TestBookingJourney:
    """One group of end-to-end cases over the assembled application."""

    def test_customer_books_and_cancels(self, app, today):
        """Register, search, book, replay, move, cancel: stock and log."""
        app.register_customer("13600000031", "Demo1234", "集成顾客")
        customer = app.login("13600000031", "Demo1234")
        start, end = _day(today, 1), _day(today, 3)

        hits = app.inventory.search("南京", start, end, guests=2)
        assert {hit.room_type_id for hit in hits} == {
            "R1001", "R1002", "R2001",
        }

        created = app.booking.create(
            customer, "R1001", start, end, 2, "journey-1"
        )
        assert created.replayed is False
        assert _stock(app, "R1001", start) == 4
        replay = app.booking.create(
            customer, "R1001", start, end, 2, "journey-1"
        )
        assert replay.replayed and replay.booking.booking_id == (
            created.booking.booking_id
        )
        assert len(app.booking.list_mine(customer)) == 1

        moved = app.booking.modify(
            customer, created.booking.booking_id, start, _day(today, 4)
        )
        assert moved.check_out == _day(today, 4)
        assert _stock(app, "R1001", _day(today, 3)) == 4

        cancelled = app.booking.cancel(
            customer, created.booking.booking_id, "行程改变"
        )
        assert cancelled.status is enums.BookingStatus.CANCELLED
        assert _stock(app, "R1001", start) == 6
        assert _stock(app, "R1001", _day(today, 3)) == 6

        admin = app.login("13700000001", "Demo1234")
        logs = app.logs.query(admin, object_type="BOOKING", limit=50)
        actions = {item.action for item in logs}
        assert enums.ActionType.CREATE_BOOKING.value in actions
        assert enums.ActionType.MODIFY_BOOKING.value in actions
        assert enums.ActionType.CANCEL_BOOKING.value in actions

    def test_hotel_serves_the_booking_and_statistics_follow(
        self, app, today,
    ):
        """Confirm, check in, check out; occupancy and logs agree."""
        customer = app.login("13800000001", "Demo1234")
        staff = app.login("13900000001", "Demo1234")
        start, end = _day(today, 2), _day(today, 3)
        booking = app.booking.create(
            customer, "R1001", start, end, 2, "journey-2"
        ).booking

        pending = app.booking.list_hotel(
            staff, (enums.BookingStatus.PENDING_CONFIRM,)
        )
        assert booking.booking_id in {item.booking_id for item in pending}

        app.booking.confirm(staff, booking.booking_id)
        app.booking.check_in(staff, booking.booking_id)
        app.booking.check_out(staff, booking.booking_id)
        served = app.booking.get(customer, booking.booking_id)
        assert served.status is enums.BookingStatus.CHECKED_OUT

        rows = app.statistics.daily(staff, "H1001", start, end)
        assert len(rows) == 1
        assert rows[0].bookings == 1
        assert rows[0].confirmed == 1
        assert rows[0].checked_in == 1
        assert rows[0].rooms_sold == 2
        assert rows[0].rooms_total == 12
        assert rows[0].occupancy == 16.7

        summary = app.statistics.summary(staff, "H1001", start, end)
        assert summary["bookings"] == 1.0
        assert summary["check_in_rate"] == 100.0

    def test_platform_moderation_cancels_and_hides(self, app, today):
        """Warning keeps the hotel bookable, offline cancels and hides it."""
        customer = app.login("13800000001", "Demo1234")
        admin = app.login("13700000001", "Demo1234")
        start, end = _day(today, 5), _day(today, 6)
        pending = app.booking.create(
            customer, "R1002", start, end, 1, "journey-3a"
        ).booking
        confirmed = app.booking.create(
            customer, "R1001", start, end, 1, "journey-3b"
        ).booking
        staff = app.login("13900000001", "Demo1234")
        app.booking.confirm(staff, confirmed.booking_id)

        warned = app.hotel.warn(admin, "H1001", "差评较多")
        assert warned.status is enums.HotelStatus.WARNING
        assert warned.is_bookable() is True
        extra = app.booking.create(
            customer, "R1001", start, end, 1, "journey-3c"
        )
        assert extra.booking.status is enums.BookingStatus.PENDING_CONFIRM

        result = app.hotel.take_offline(admin, "H1001", "整改")
        assert result["cancelled"] == 3
        for booking in (pending, confirmed, extra.booking):
            reloaded = app.booking.get(customer, booking.booking_id)
            assert reloaded.status is enums.BookingStatus.CANCELLED
        assert _stock(app, "R1001", start) == 6
        assert _stock(app, "R1002", start) == 6

        hits = app.inventory.search("南京", start, end, guests=1)
        assert "H1001" not in {hit.hotel_id for hit in hits}

        rows = app.statistics.daily(admin, "H1001", start, end)
        assert rows[0].bookings == 0
        logs = app.logs.query(admin, object_type="HOTEL", limit=20)
        assert any("整改" in item.detail for item in logs)

    def test_failing_log_writer_rolls_every_module_back(self, app, today):
        """A broken audit writer must undo booking and stock changes."""
        customer = app.login("13800000001", "Demo1234")
        start, end = _day(today, 7), _day(today, 8)
        before = _stock(app, "R2001", start)
        app.logs.fail_next_write = True
        try:
            app.booking.create(customer, "R2001", start, end, 1, "journey-4")
        except AppError as error:
            assert error.code is ErrorCode.LOG_WRITE_FAILED
        else:  # pragma: no cover - the call must fail
            raise AssertionError("booking survived a failing log writer")
        assert _stock(app, "R2001", start) == before
        assert app.booking.list_mine(customer) == []
        admin = app.login("13700000001", "Demo1234")
        logs = app.logs.query(admin, object_type="BOOKING", limit=20)
        assert all(item.object_id != "journey-4" for item in logs)
