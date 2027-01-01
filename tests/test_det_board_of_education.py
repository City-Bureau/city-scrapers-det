from datetime import datetime
from os.path import dirname, join
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import pytest
from city_scrapers_core.constants import (
    BOARD,
    CANCELLED,
    COMMITTEE,
    FORUM,
    PASSED,
    TENTATIVE,
)
from city_scrapers_core.items import Meeting
from freezegun import freeze_time
from scrapy import Request
from scrapy.http import HtmlResponse, TextResponse
from scrapy.spidermiddlewares.httperror import HttpError
from scrapy.utils.test import get_crawler
from twisted.python.failure import Failure

from city_scrapers.spiders.det_board_of_education import DetBoardOfEducationSpider

calendar_url = "https://www.detroitk12.org/about-dpscd/calendar"
element_url = "https://www.detroitk12.org/fs/elements/87542"
boarddocs_url = "https://go.boarddocs.com/mi/detroit/Board.nsf"


def read_file(name):
    with open(join(dirname(__file__), "files", name), encoding="utf-8") as f:
        return f.read()


def query(url):
    """A URL's query string as a dict of single values"""
    return {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}


def html_response(body):
    return HtmlResponse(url=element_url, body=body, encoding="utf-8")


def boarddocs_list_response(body):
    request = Request(
        f"{boarddocs_url}/BD-GetMeetingsList?open",
        meta={"committee_id": "A4EP6J588C05", "next_index": 1},
    )
    return TextResponse(url=request.url, body=body, encoding="utf-8", request=request)


# Parts of the saved Nov 10 details that tests change
saved_title = "DPSCD Regular Board Meeting"
saved_start = 'datetime="2026-11-10T17:30:00-05:00" class="fsStartTime"'
saved_end = (
    '<time datetime="2026-11-10T21:00:00-05:00" class="fsEndTime">'
    '<span class="fsHour"> 9</span>:<span class="fsMinute">00</span> '
    '<span class="fsMeridian">PM</span></time>'
)
saved_location = '<div class="fsLocation">17525 Wyoming St Detroit, MI 48221</div>'
saved_description = "<div><p>In-Person Meeting:"


def saved_detail(*replacements):
    """The saved Nov 10 details, with each (old, new) text replaced. Fails if a
    text isn't in the page, so a re-saved page can't quietly change a test."""
    html = read_file("det_board_of_education.html")
    for old, new in replacements:
        assert html.count(old) == 1, f"{old!r} isn't in the saved page once"
        html = html.replace(old, new)
    return html


def new_spider():
    """A spider attached to a test crawler, for the stats and engine it uses"""
    return DetBoardOfEducationSpider.from_crawler(
        get_crawler(DetBoardOfEducationSpider)
    )


@pytest.fixture
def spider():
    """A spider with the Board of Education's BoardDocs list read: Nov 13, two on
    Nov 10 and Oct 13"""
    spider = new_spider()
    list(
        spider._parse_meetings_list(
            boarddocs_list_response(read_file("det_board_of_education_boarddocs.json"))
        )
    )
    return spider


def parse_detail(spider, html):
    with freeze_time("2026-12-02"):
        return list(spider.parse_detail(html_response(html), source=calendar_url))


@pytest.fixture
def regular(spider):
    """Nov 10 2026, with its address in the location and the school's name only
    in the description"""
    (meeting,) = parse_detail(spider, read_file("det_board_of_education.html"))
    return meeting


@pytest.fixture
def community(spider):
    """Mar 18 2026, with its place only in the description, and no BoardDocs
    agenda"""
    (meeting,) = parse_detail(
        spider, read_file("det_board_of_education_detail_location.html")
    )
    return meeting


# Arguments


def test_cooldown_arguments():
    # -a arguments arrive as strings
    spider = DetBoardOfEducationSpider(
        cooldown_seconds="120", max_cooldown_seconds="240", max_cooldowns="2"
    )
    assert spider.cooldown_seconds == 120.0
    assert spider.max_cooldown_seconds == 240.0
    assert spider.max_cooldowns == 2


# BoardDocs meetings lists


def test_start_requests():
    # BoardDocs' public page first, for its cookies
    (request,) = list(DetBoardOfEducationSpider().start_requests())
    assert request.url == f"{boarddocs_url}/Public"
    assert request.callback.__name__ == "_next_boarddocs_request"
    assert request.errback.__name__ == "_boarddocs_failed"
    assert request.meta["next_index"] == 0
    assert request.headers["User-Agent"].startswith(b"Mozilla/5.0")
    assert request.dont_filter


def test_first_meetings_list_request():
    spider = DetBoardOfEducationSpider()
    (start,) = list(spider.start_requests())
    response = HtmlResponse(url=start.url, body=b"", request=start)
    (request,) = list(spider._next_boarddocs_request(response))
    assert request.method == "POST"
    assert request.url.startswith(f"{boarddocs_url}/BD-GetMeetingsList?open&0.")
    assert request.body == b"current_committee_id=A4EP6J588C05"
    assert request.headers["Referer"] == f"{boarddocs_url}/Public".encode()
    assert request.headers["X-Requested-With"] == b"XMLHttpRequest"
    assert request.callback.__name__ == "_parse_meetings_list"
    assert request.meta == {"next_index": 1, "committee_id": "A4EP6J588C05"}


def test_calendar_after_last_meetings_list():
    spider = DetBoardOfEducationSpider()
    with freeze_time("2026-12-02"):
        requests = list(
            spider._next_boarddocs_request(
                next_index=len(spider.boarddocs_committee_ids)
            )
        )
    assert all(r.callback.__name__ == "parse" for r in requests)
    assert len(requests) == 15


def test_boarddocs_meetings(spider):
    # The empty object at the end of the list is skipped
    assert sum(len(m) for m in spider.boarddocs_meetings.values()) == 4
    assert spider.boarddocs_meetings["20261110"] == [
        ("Regular Board Meeting", "DV6JZY4F3A1B"),
        ("Special Board Meeting - Summer Levy Hearing", "DZNLDL5611B1"),
    ]
    assert spider.boarddocs_meetings["20261013"] == [
        ("Regular Board Meeting", "DV6JXD4F2E83")
    ]


def test_unreadable_meetings_list(caplog):
    # A list that isn't JSON is logged and the crawl goes on to the next one
    spider = new_spider()
    (request,) = list(spider._parse_meetings_list(boarddocs_list_response("<html>")))
    assert spider.boarddocs_meetings == {}
    assert "BoardDocs meetings for committee A4EP6J588C05 are not JSON" in caplog.text
    assert request.meta["committee_id"] == "AV3P665B8A5C"


# BoardDocs blocks and cooldowns


def http_error(status, next_index=1):
    url = f"{boarddocs_url}/BD-GetMeetingsList?open"
    request = Request(url, meta={"next_index": next_index})
    response = TextResponse(url=url, status=status, body=b"", request=request)
    failure = Failure(HttpError(response))
    failure.request = request
    return failure


@pytest.fixture
def blocked_spider():
    """A spider whose engine and reactor calls are recorded"""
    spider = new_spider()
    spider.crawler.engine = MagicMock()
    with patch("twisted.internet.reactor.callLater") as call_later:
        call_later.return_value.active.return_value = True
        yield spider, call_later


def test_403_starts_a_cooldown(blocked_spider, caplog):
    spider, call_later = blocked_spider
    failure = http_error(403)
    (retry,) = list(spider._boarddocs_failed(failure))
    assert retry.url == failure.request.url
    assert retry is not failure.request
    spider.crawler.engine.pause.assert_called_once()
    call_later.assert_called_once_with(330.0, spider._end_cooldown, 330.0)
    assert spider._blocks_in_a_row == 1
    assert spider.crawler.stats.get_value("det_board_of_education/cooldowns") == 1
    assert "pausing 330s (cooldown 1 of 3)" in caplog.text


def test_403_during_a_cooldown_is_retried_without_another(blocked_spider):
    # A request sent just before the pause
    spider, call_later = blocked_spider
    list(spider._boarddocs_failed(http_error(403)))
    (retry,) = list(spider._boarddocs_failed(http_error(403)))
    assert retry.url.startswith(f"{boarddocs_url}/BD-GetMeetingsList")
    assert call_later.call_count == 1
    assert spider._blocks_in_a_row == 1


def test_cooldown_doubles_up_to_the_maximum(blocked_spider):
    spider, call_later = blocked_spider
    call_later.return_value.active.return_value = False
    for _ in range(3):
        list(spider._boarddocs_failed(http_error(403)))
    assert [c.args[0] for c in call_later.call_args_list] == [330.0, 600.0, 600.0]


def test_boarddocs_skipped_after_max_cooldowns(blocked_spider, caplog):
    # BoardDocs stays blocked: the calendar is scraped without agendas
    spider, call_later = blocked_spider
    call_later.return_value.active.return_value = False
    spider._blocks_in_a_row = spider.max_cooldowns
    with freeze_time("2026-12-02"):
        requests = list(spider._boarddocs_failed(http_error(403)))
    assert len(requests) == 15
    assert all(r.callback.__name__ == "parse" for r in requests)
    spider.crawler.engine.unpause.assert_called_once()
    assert "BoardDocs still returns 403 after 3 cooldowns" in caplog.text


@pytest.mark.parametrize("status", [404, 500])
def test_other_boarddocs_failures_move_on(status, blocked_spider, caplog):
    spider, call_later = blocked_spider
    (request,) = list(spider._boarddocs_failed(http_error(status, next_index=3)))
    # The committee after the failed one
    assert request.meta == {"next_index": 4, "committee_id": "ASYP7H633D29"}
    call_later.assert_not_called()
    assert "BoardDocs request failed, continuing" in caplog.text


def test_end_cooldown_unpauses(blocked_spider):
    spider, _ = blocked_spider
    spider._end_cooldown(330)
    spider.crawler.engine.unpause.assert_called_once()


def received(spider, url, status):
    request = Request(url, method="POST")
    response = TextResponse(url=url, status=status, request=request)
    spider._on_response_received(response, request, spider)


def test_403_response_pauses_right_away(blocked_spider):
    spider, _ = blocked_spider
    received(spider, f"{boarddocs_url}/BD-GetMeetingsList", 403)
    spider.crawler.engine.pause.assert_called_once()


def test_successful_response_ends_a_block(blocked_spider):
    spider, _ = blocked_spider
    spider._blocks_in_a_row = 2
    received(spider, f"{boarddocs_url}/BD-GetMeetingsList", 200)
    assert spider._blocks_in_a_row == 0
    assert spider._ok_since_block == 1


def test_calendar_responses_are_ignored(blocked_spider):
    spider, _ = blocked_spider
    spider._blocks_in_a_row = 2
    received(spider, element_url, 403)
    spider.crawler.engine.pause.assert_not_called()
    assert spider._blocks_in_a_row == 2


def test_cooldown_cancelled_when_spider_closes(blocked_spider):
    spider, call_later = blocked_spider
    list(spider._boarddocs_failed(http_error(403)))
    spider._on_spider_closed(spider, "finished")
    call_later.return_value.cancel.assert_called_once()


# Calendar months


def test_calendar_requests():
    spider = DetBoardOfEducationSpider()
    with freeze_time("2026-12-02"):
        requests = list(spider._calendar_requests())
    # A year back and two months ahead
    dates = [query(r.url)["cal_date"] for r in requests]
    assert dates[0] == "2025-12-01"
    assert dates[12] == "2026-12-01"
    assert dates[-1] == "2027-02-01"
    assert query(requests[0].url) == {
        "cal_date": "2025-12-01",
        "is_draft": "false",
        "is_load_more": "true",
        "page_id": "648",
        "parent_id": "87542",
    }
    assert requests[0].url.startswith(element_url + "?")
    assert requests[0].headers["X-Requested-With"] == b"XMLHttpRequest"
    assert requests[0].cb_kwargs == {"source": f"{calendar_url}?cal_date=2025-12-01"}


def test_calendar_month_in_detroit_time():
    # 01:00 UTC on December 1 is still November 30 in Detroit
    spider = DetBoardOfEducationSpider()
    with freeze_time("2026-12-01 01:00:00"):
        requests = list(spider._calendar_requests())
    assert query(requests[12].url)["cal_date"] == "2026-11-01"


def test_parse_calendar(spider):
    # The November 2026 grid: a Special and a Regular Board Meeting on Nov 10, a
    # retreat on Nov 13 and the Committee of the Whole on Nov 23
    source = f"{calendar_url}?cal_date=2026-11-01"
    requests = list(
        spider.parse(
            html_response(read_file("det_board_of_education_calendar.html")),
            source=source,
        )
    )
    assert [query(r.url)["occur_id"] for r in requests] == [
        "6889366_2026-11-10T22:00:00Z_2026-11-10T22:30:00Z",
        "5199172_2026-11-10T22:30:00Z_2026-11-11T02:00:00Z",
        "6889786_2026-11-13T14:00:00Z_2026-11-13T20:00:00Z",
        "6885534_2026-11-23T21:30:00Z_2026-11-23T23:30:00Z",
    ]
    assert query(requests[0].url)["show_event"] == "true"
    assert all(r.callback.__name__ == "parse_detail" for r in requests)
    assert all(r.cb_kwargs == {"source": source} for r in requests)


def test_school_events_are_skipped(spider):
    html = """
    <div class="fsCalendar">
      <a class="fsCalendarTitle" title="Winter Break" data-occur-id="1_a">x</a>
      <a class="fsCalendarTitle" title="Policy  Committee" data-occur-id="2_b">x</a>
      <a class="fsCalendarTitle" title="Basketball Game" data-occur-id="3_c">x</a>
      <a class="fsCalendarTitle" title="Boardwalk Fair" data-occur-id="4_d">x</a>
    </div>
    """
    requests = list(spider.parse(html_response(html)))
    assert [query(r.url)["occur_id"] for r in requests] == ["2_b"]
    # Without a source, the calendar page
    assert requests[0].cb_kwargs == {"source": calendar_url}


def test_changed_calendar_page_is_logged(spider, caplog):
    html = "<html><title>Just a moment...</title></html>"
    assert list(spider.parse(html_response(html))) == []
    assert "No calendar found" in caplog.text
    assert "Just a moment..." in caplog.text


# Meeting details


def test_meeting(regular):
    assert isinstance(regular, Meeting)
    assert regular["title"] == "DPSCD Regular Board Meeting"
    assert regular["start"] == datetime(2026, 11, 10, 17, 30)
    assert regular["end"] == datetime(2026, 11, 10, 21, 0)
    assert regular["all_day"] is False
    assert regular["time_notes"] == ""
    assert regular["classification"] == BOARD
    assert regular["status"] == PASSED
    assert regular["source"] == calendar_url
    assert regular["id"] == (
        "det_board_of_education/202611101730/x/dpscd_regular_board_meeting"
    )


def test_location_name_from_description(regular):
    # The location has only the address; the school is in the description
    assert regular["location"] == {
        "name": "Mumford High School",
        "address": "17525 Wyoming St Detroit, MI 48221",
    }


def test_description(regular):
    lines = regular["description"].split("\n")
    assert lines[:3] == [
        "In-Person Meeting: Mumford High School 17525 Wyoming St Detroit, MI 48221",
        "How to View the Meeting Online:",
        "https://www.detroitk12.org/boardmeeting",
    ]
    # Links keep their text, on the same line
    assert (
        "Join by Computer: https://bit.ly/DPSCDBoardMeetings "
        "(please copy and paste link)"
    ) in lines
    assert "" not in lines
    assert "<" not in regular["description"]


def test_agenda_link(regular):
    assert regular["links"] == [
        {
            "title": "Meeting’s Detail",
            "href": f"{boarddocs_url}/goto?open&id=DV6JZY4F3A1B",
        }
    ]


def test_location_from_description_lines(community):
    assert community["location"] == {
        "name": "Golightly Career and Technical Center",
        "address": "900 Dickerson Ave, Detroit, MI 48215",
    }


def test_meeting_without_agenda(spider, community):
    assert community["title"] == "DPSCD Board Community Meeting"
    assert community["start"] == datetime(2026, 3, 18, 17)
    assert community["end"] == datetime(2026, 3, 18, 19)
    assert community["classification"] == FORUM
    assert community["links"] == []
    assert spider.crawler.stats.get_value("det_board_of_education/no_agenda") == 1


@pytest.mark.parametrize(
    "location,expected",
    [
        # Venue and address, with the missing space after "Blvd."
        (
            "Fisher Building, 3011 W. Grand Blvd.Detroit, MI 48202",
            {
                "name": "Fisher Building",
                "address": "3011 W. Grand Blvd. Detroit, MI 48202",
            },
        ),
        # A known venue without its address; "12th Floor" isn't a street number
        (
            "Fisher Building, 12th Floor",
            {
                "name": "Fisher Building, 12th Floor",
                "address": "3011 W. Grand Blvd. Detroit, MI 48202",
            },
        ),
        # An unknown venue without its address
        ("Virtual", {"name": "Virtual", "address": ""}),
    ],
)
def test_location(location, expected, spider):
    (meeting,) = parse_detail(
        spider,
        saved_detail((saved_location, f'<div class="fsLocation">{location}</div>')),
    )
    assert meeting["location"] == expected


def test_no_location(spider):
    (meeting,) = parse_detail(spider, saved_detail((saved_location, "")))
    assert meeting["location"] == {"name": "TBD", "address": ""}


def test_utc_times_in_detroit_time(spider):
    (meeting,) = parse_detail(
        spider,
        saved_detail(
            (saved_start, 'datetime="2026-11-23T21:30:00Z" class="fsStartTime"'),
            (
                saved_end,
                '<time datetime="2026-11-23T23:30:00+00:00" class="fsEndTime">'
                "</time>",
            ),
        ),
    )
    assert meeting["start"] == datetime(2026, 11, 23, 16, 30)
    assert meeting["end"] == datetime(2026, 11, 23, 18, 30)


def test_no_end(spider):
    (meeting,) = parse_detail(spider, saved_detail((saved_end, "")))
    assert meeting["end"] is None


def test_unparseable_start_is_skipped(spider, caplog):
    assert (
        parse_detail(
            spider, saved_detail((saved_start, 'datetime="Nov 10" class="fsStartTime"'))
        )
        == []
    )
    assert "Unparseable fsStartTime 'Nov 10'" in caplog.text
    assert "No meeting title or start found" in caplog.text


def test_no_title_is_skipped(spider, caplog):
    assert parse_detail(spider, saved_detail((saved_title, ""))) == []
    assert "No meeting title or start found" in caplog.text


@pytest.mark.parametrize(
    "title,expected",
    [
        ("DPSCD Regular Board Meeting", BOARD),
        ("Special Board Meeting Retreat", BOARD),
        ("Committee of the Whole Meeting", COMMITTEE),
        ("Finance Committee Meeting", COMMITTEE),
        ("Special Board Meeting - Summer Levy Hearing", FORUM),
        ("DPSCD Board Community Meeting", FORUM),
    ],
)
def test_classification(title, expected, spider):
    assert spider._parse_classification(title) == expected


def test_tentative_status(spider):
    with freeze_time("2026-11-01"):
        (meeting,) = spider.parse_detail(
            html_response(read_file("det_board_of_education.html"))
        )
    assert meeting["status"] == TENTATIVE


def test_cancelled_status(spider):
    (meeting,) = parse_detail(
        spider,
        saved_detail(
            (
                saved_description,
                "<div><p>This meeting has been cancelled.<br>In-Person Meeting:",
            )
        ),
    )
    assert meeting["status"] == CANCELLED


# Matching BoardDocs agendas


@pytest.mark.parametrize(
    "title,start,boarddocs_id",
    [
        # Two BoardDocs meetings that day, told apart by title
        ("DPSCD Regular Board Meeting", datetime(2026, 11, 10, 17, 30), "DV6JZY4F3A1B"),
        ("DPSCD Special Board Meeting", datetime(2026, 11, 10, 17), "DZNLDL5611B1"),
        # Plurals match: "Retreats"
        ("Special Board Meeting Retreats", datetime(2026, 11, 13, 9), "DZFMPF5BBE7A"),
        # Only the generic words "board" and "meeting" in common
        ("DPSCD Board Community Meeting", datetime(2026, 11, 10, 17), None),
        # No BoardDocs meeting that day
        ("DPSCD Regular Board Meeting", datetime(2026, 12, 8, 17, 30), None),
    ],
)
def test_boarddocs_matching(title, start, boarddocs_id, spider):
    links = spider._boarddocs_links(title, start)
    if boarddocs_id is None:
        assert links == []
    else:
        assert links == [
            {
                "title": "Meeting’s Detail",
                "href": f"{boarddocs_url}/goto?open&id={boarddocs_id}",
            }
        ]


def test_tied_boarddocs_matches_are_skipped(spider, caplog):
    spider.boarddocs_meetings["20261208"] = [
        ("Regular Board Meeting", "FIRST"),
        ("Regular Board Meeting", "SECOND"),
    ]
    links = spider._boarddocs_links(
        "DPSCD Regular Board Meeting", datetime(2026, 12, 8, 17, 30)
    )
    assert links == []
    assert "Several BoardDocs agendas match" in caplog.text


def test_agenda_stats(spider):
    spider._boarddocs_links("DPSCD Regular Board Meeting", datetime(2026, 11, 10))
    spider._boarddocs_links("DPSCD Regular Board Meeting", datetime(2026, 12, 8))
    stats = spider.crawler.stats
    assert stats.get_value("det_board_of_education/agenda_matched") == 1
    assert stats.get_value("det_board_of_education/no_agenda") == 1
