import asyncio
from datetime import datetime
from os.path import dirname, join
from unittest.mock import AsyncMock, patch

import pytest  # noqa
from city_scrapers_core.constants import BOARD, FORUM, PASSED, TENTATIVE
from freezegun import freeze_time
from scrapy.http import HtmlResponse

from city_scrapers.spiders.det_board_of_education import DetBoardOfEducationSpider

spider = DetBoardOfEducationSpider()
element_url = "https://www.detroitk12.org/fs/elements/87542"
source = "https://www.detroitk12.org/about-dpscd/calendar?cal_date=2026-11-01"
boarddocs_url = "https://go.boarddocs.com/mi/detroit/Board.nsf"


def file_response(name, url):
    with open(join(dirname(__file__), "files", name), "rb") as f:
        return HtmlResponse(url=url, body=f.read(), encoding="utf-8")


# What fetch_meetings_js returns from the browser: the Board of Education list
# from the fixture, and a committee whose call CloudFront blocked
with open(
    join(dirname(__file__), "files", "det_board_of_education_boarddocs.json")
) as f:
    boarddocs_results = [
        {"committeeId": "A4EP6J588C05", "status": 200, "text": f.read()},
        {"committeeId": "AV3P665B8A5C", "status": 403, "text": "<html>blocked</html>"},
    ]


def load_boarddocs(spider, results):
    """Run the load_boarddocs callback with these browser results"""

    async def collect():
        with patch.object(spider, "_fetch_boarddocs", AsyncMock(return_value=results)):
            return [request async for request in spider.load_boarddocs(None)]

    return asyncio.run(collect())


calendar_response = file_response(
    "det_board_of_education_calendar.html", f"{element_url}?cal_date=2026-11-01"
)
detail_response = file_response(
    "det_board_of_education.html",
    f"{element_url}?occur_id=5199172_2026-11-10T22:30:00Z_2026-11-11T02:00:00Z",
)
location_detail_response = file_response(
    "det_board_of_education_detail_location.html",
    f"{element_url}?occur_id=6886610_2026-03-18T21:00:00Z_2026-03-18T23:00:00Z",
)

with freeze_time("2026-12-02"):
    start_requests = list(spider.start_requests())
    # Loading BoardDocs in the browser is followed by the calendar requests
    calendar_requests = load_boarddocs(spider, boarddocs_results)
    detail_requests = list(spider.parse(calendar_response, source=source))
    item = next(spider.parse_detail(detail_response, source=source))
    location_item = next(spider.parse_detail(location_detail_response, source=source))


def test_start_requests():
    # BoardDocs is loaded first, by the load_boarddocs callback
    assert len(start_requests) == 1
    assert start_requests[0].url == "data:,"
    assert start_requests[0].callback == spider.load_boarddocs


def test_boarddocs_meetings():
    # The empty object at the end of the list is skipped
    assert sum(len(m) for m in spider.boarddocs_meetings.values()) == 4
    assert spider.boarddocs_meetings["20261110"] == [
        ("Regular Board Meeting", "DV6JZY4F3A1B"),
        ("Special Board Meeting - Summer Levy Hearing", "DZNLDL5611B1"),
    ]


def test_blocked_boarddocs_call_is_reported(caplog):
    blocked_spider = DetBoardOfEducationSpider()
    blocked_spider._read_boarddocs_results(boarddocs_results[1:])
    assert blocked_spider.boarddocs_meetings == {}
    assert "committee AV3P665B8A5C returned 403" in caplog.text


def test_unreadable_boarddocs_is_reported(caplog):
    error_spider = DetBoardOfEducationSpider()
    error_spider._read_boarddocs_results(
        [{"committeeId": "A4EP6J588C05", "status": 200, "text": "<html>"}]
    )
    assert error_spider.boarddocs_meetings == {}
    assert "Unreadable BoardDocs meetings" in caplog.text


def test_calendar_loads_without_boarddocs():
    # Firefox or the public page failing returns no results
    no_boarddocs_spider = DetBoardOfEducationSpider()
    with freeze_time("2026-12-02"):
        requests = load_boarddocs(no_boarddocs_spider, [])
    assert len(requests) == len(calendar_requests)
    assert no_boarddocs_spider.boarddocs_meetings == {}


def test_boarddocs_browser_failure_is_reported(caplog):
    from playwright.async_api import Error as PlaywrightError

    failing_spider = DetBoardOfEducationSpider()
    with patch(
        "city_scrapers.spiders.det_board_of_education.async_playwright",
        side_effect=PlaywrightError("Executable doesn't exist"),
    ):
        results = asyncio.run(failing_spider._fetch_boarddocs())
    assert results == []
    assert "Couldn't load BoardDocs in Firefox" in caplog.text


def test_calendar_requests():
    # One request per month, from months_back before December 2026 to months_ahead
    # after it
    months = [r.cb_kwargs["source"][-10:] for r in calendar_requests]
    assert len(months) == spider.months_back + spider.months_ahead + 1
    assert months[0] == "2024-12-01"
    assert months[-1] == "2027-12-01"
    assert "cal_date=2024-12-01" in calendar_requests[0].url


def test_calendar_months_use_detroit_time():
    # 01:00 UTC on December 1 is still November 30 in Detroit
    with freeze_time("2026-12-01 01:00:00"):
        months = [r.cb_kwargs["source"][-10:] for r in spider._calendar_requests()]
    assert months[0] == "2024-11-01"
    assert months[-1] == "2027-11-01"


def test_detail_requests():
    # Board and committee meetings only, without all-day school events
    assert [r.url.split("occur_id=")[1][:7] for r in detail_requests] == [
        "6889366",  # DPSCD Special Board Meeting
        "5199172",  # DPSCD Regular Board Meeting
        "6889786",  # Special Board Meeting Retreat
        "6885534",  # Committee of the Whole Meeting
    ]
    assert all(r.cb_kwargs["source"] == source for r in detail_requests)


def test_requests_are_impersonated():
    # Without this, scrapy-impersonate falls back to Scrapy's own client, which
    # Cloudflare blocks
    for request in calendar_requests + detail_requests:
        assert request.meta["impersonate"] == "chrome"
    assert spider.custom_settings["DOWNLOAD_HANDLERS"]["https"] == (
        "scrapy_impersonate.ImpersonateDownloadHandler"
    )


def test_title():
    assert item["title"] == "DPSCD Regular Board Meeting"


def test_description():
    # All the text, a blank line between lines, with links kept as their text
    lines = item["description"].split("\n\n")
    assert lines[0] == (
        "In-Person Meeting: Mumford High School 17525 Wyoming St Detroit, MI 48221"
    )
    assert lines[2] == "https://www.detroitk12.org/boardmeeting"
    assert (
        "Join by Computer: https://bit.ly/DPSCDBoardMeetings "
        "(please copy and paste link)"
    ) in lines
    assert lines[-1].endswith(
        "please forward an email to the Board at board@detroitk12.org."
    )
    assert "<" not in item["description"]


def test_description_lines():
    # Divs and <br> tags each start a new line
    response = HtmlResponse(
        url=element_url,
        body=(
            '<div class="fsDescription"><div>In-Person Meeting: <br>King High '
            "School Auditorium<br>3200 E. Lafayette <br>Detroit, MI 48207 <br> "
            "</div><div>Join by Telephone: 1 (301) 715-8592</div></div>"
        ),
        encoding="utf-8",
    )
    assert spider._parse_description(response) == (
        "In-Person Meeting:\n\nKing High School Auditorium\n\n3200 E. Lafayette\n\n"
        "Detroit, MI 48207\n\nJoin by Telephone: 1 (301) 715-8592"
    )


def test_start():
    assert item["start"] == datetime(2026, 11, 10, 17, 30)


def test_end():
    assert item["end"] == datetime(2026, 11, 10, 21, 0)


@pytest.mark.parametrize(
    "value,expected",
    [
        # Detroit offsets in standard and daylight time are kept as they are
        ("2026-11-10T17:30:00-05:00", datetime(2026, 11, 10, 17, 30)),
        ("2026-03-18T17:00:00-04:00", datetime(2026, 3, 18, 17, 0)),
        # UTC is converted to Detroit time
        ("2026-11-10T22:30:00Z", datetime(2026, 11, 10, 17, 30)),
        ("2026-03-18T21:00:00+00:00", datetime(2026, 3, 18, 17, 0)),
    ],
)
def test_times_are_detroit_time(value, expected):
    response = HtmlResponse(
        url=element_url,
        body=(
            '<div class="fsEventDetails">'
            f'<time class="fsStartTime" datetime="{value}"></time></div>'
        ),
        encoding="utf-8",
    )
    assert spider._parse_time(response, "fsStartTime") == expected


def test_time_notes():
    assert item["time_notes"] == ""


def test_id():
    assert (
        item["id"]
        == "det_board_of_education/202611101730/x/dpscd_regular_board_meeting"
    )


def test_status():
    assert item["status"] == PASSED


def test_location():
    assert item["location"] == {
        "name": "Mumford High School",
        "address": "17525 Wyoming St Detroit, MI 48221",
    }


def test_location_from_description():
    assert location_item["location"] == {
        "name": "Golightly Career and Technical Center",
        "address": "900 Dickerson Ave, Detroit, MI 48215",
    }


def test_source():
    assert item["source"] == source


def test_links():
    # Only the BoardDocs agenda, not the Zoom and livestream links in the
    # description
    assert item["links"] == [
        {
            "title": "Agenda",
            "href": f"{boarddocs_url}/goto?open&id=DV6JZY4F3A1B",
        },
    ]


def test_no_agenda_without_boarddocs_meeting():
    # The community meeting isn't on BoardDocs
    assert [link["title"] for link in location_item["links"]] == []


@pytest.mark.parametrize(
    "title,start,boarddocs_id",
    [
        # Two BoardDocs meetings that day, told apart by title
        ("DPSCD Regular Board Meeting", datetime(2026, 11, 10, 17, 30), "DV6JZY4F3A1B"),
        ("DPSCD Special Board Meeting", datetime(2026, 11, 10, 17), "DZNLDL5611B1"),
        ("Special Board Meeting Retreat", datetime(2026, 11, 13, 9), "DZFMPF5BBE7A"),
        # Only the generic words "board" and "meeting" in common
        ("DPSCD Board Community Meeting", datetime(2026, 11, 10, 17), None),
        # No BoardDocs meeting that day
        ("DPSCD Regular Board Meeting", datetime(2026, 12, 8, 17, 30), None),
    ],
)
def test_boarddocs_matching(title, start, boarddocs_id):
    links = spider._boarddocs_links(title, start)
    if boarddocs_id is None:
        assert links == []
    else:
        assert links == [
            {"title": "Agenda", "href": f"{boarddocs_url}/goto?open&id={boarddocs_id}"}
        ]


def test_classification():
    assert item["classification"] == BOARD
    assert location_item["classification"] == FORUM


def test_all_day():
    assert item["all_day"] is False


@pytest.mark.parametrize(
    "text,expected",
    [
        (
            "Fisher Building, 12th Floor",
            {
                "name": "Fisher Building, 12th Floor",
                "address": "3011 W. Grand Blvd. Detroit, MI 48202",
            },
        ),
        (
            "Fisher Building, Lower Concourse Conference Room, 3011 W. Grand Blvd.Detroit, MI 48202",  # noqa
            {
                "name": "Fisher Building, Lower Concourse Conference Room",
                "address": "3011 W. Grand Blvd. Detroit, MI 48202",
            },
        ),
        (
            "King High School Auditorium\n3200 E. Lafayette\nDetroit, MI 48207",
            {
                "name": "King High School Auditorium",
                "address": "3200 E. Lafayette Detroit, MI 48207",
            },
        ),
    ],
)
def test_location_formats(text, expected):
    response = HtmlResponse(
        url=element_url,
        body=f'<div class="fsLocation">{text}</div>',
        encoding="utf-8",
    )
    assert spider._parse_location(response, "") == expected


def test_tentative_status():
    with freeze_time("2026-11-01"):
        meeting = next(spider.parse_detail(detail_response, source=source))
    assert meeting["status"] == TENTATIVE


def test_changed_calendar_page_is_reported(caplog):
    response = HtmlResponse(url=element_url, body=b"<html></html>", encoding="utf-8")
    assert list(spider.parse(response)) == []
    assert "No calendar found" in caplog.text


def test_changed_detail_page_is_reported(caplog):
    response = HtmlResponse(url=element_url, body=b"<html></html>", encoding="utf-8")
    assert list(spider.parse_detail(response)) == []
    assert "No meeting title or start found" in caplog.text
