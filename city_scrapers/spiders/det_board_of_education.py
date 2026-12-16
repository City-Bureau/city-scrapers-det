import random
import re
from collections import defaultdict
from datetime import datetime
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from city_scrapers_core.constants import BOARD, COMMITTEE, FORUM
from city_scrapers_core.items import Meeting
from city_scrapers_core.spiders import CityScrapersSpider
from dateutil.relativedelta import relativedelta
from scrapy import Request, signals
from scrapy.spidermiddlewares.httperror import HttpError
from w3lib.html import remove_tags, replace_entities


class DetBoardOfEducationSpider(CityScrapersSpider):
    name = "det_board_of_education"
    agency = "Detroit Public Schools Community District"
    timezone = "America/Detroit"

    base_url = "https://www.detroitk12.org"
    calendar_url = base_url + "/about-dpscd/calendar"
    # The calendar on the page above loads each month and each event's details
    # from this element
    element_url = base_url + "/fs/elements/87542"
    element_params = {
        "is_draft": "false",
        "is_load_more": "true",
        "page_id": "648",
        "parent_id": "87542",
    }

    # Months before and after the current one to scrape
    months_back = 12
    months_ahead = 2

    # Agendas are posted on BoardDocs, which has one meetings list per committee.
    # Its lists are loaded first, one request at a time, so each calendar meeting
    # can be matched to its agenda as it's parsed.
    boarddocs_host = "go.boarddocs.com"
    boarddocs_url = "https://go.boarddocs.com/mi/detroit/Board.nsf"
    boarddocs_public_url = boarddocs_url + "/Public"
    # Committees from BoardDocs' Board/Committee menu that the calendar has
    # meetings for
    boarddocs_committee_ids = [
        "A4EP6J588C05",  # Board of Education
        "AV3P665B8A5C",  # Academic
        "DQ9NPE60E27A",  # Committee of the Whole
        "ASYP7H633D29",  # Finance
        "BSKM5F5990B6",  # Oversight
        "ASYP7U6348D3",  # Policy
    ]
    # Same headers as colum_boe: CloudFront answers Scrapy's User-Agent with a
    # 403, and a Chrome one with a blank 200
    boarddocs_headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64; rv:159.0) Gecko/20100101 Firefox/159.0"
        ),
        "X-Requested-With": "XMLHttpRequest",
    }
    # Title words that don't tell meetings on the same day apart
    title_stop_words = {"dpscd", "board", "committee", "meeting", "the", "of", "and"}

    # As in colum_boe: CloudFront limits requests per IP over about 5 minutes. On
    # a 403 from BoardDocs the crawl pauses for a cooldown, then retries the
    # request. The cooldown doubles each time the retry is blocked again, up to
    # max_cooldown_seconds. After max_cooldowns blocks in a row BoardDocs is
    # skipped and the calendar is scraped without agenda links. All three can be
    # set with -a, e.g. -a cooldown_seconds=120.
    cooldown_seconds = 330
    max_cooldown_seconds = 600
    max_cooldowns = 3

    custom_settings = {
        "ROBOTSTXT_OBEY": False,
        "COOKIES_ENABLED": True,
        # Plain Scrapy with a Firefox User-Agent for the calendar. BoardDocs
        # requests send their own headers.
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:140.0) "
            "Gecko/20100101 Firefox/140.0"
        ),
        "DOWNLOAD_DELAY": 5,
    }

    request_headers = {"X-Requested-With": "XMLHttpRequest"}

    # The calendar also has school events (holidays, fairs, games), so only events
    # naming the board or a committee are kept
    meeting_re = re.compile(r"\b(board|committee)\b", re.I)
    # Start of a street address, like "3011 W. Grand Blvd." but not "12th Floor"
    street_number_re = re.compile(r"\b(\d+)\s+[A-Za-z]")
    # Venues that are sometimes listed without their address
    known_addresses = {
        "fisher building": "3011 W. Grand Blvd. Detroit, MI 48202",
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # -a arguments arrive as strings
        self.cooldown_seconds = float(self.cooldown_seconds)
        self.max_cooldown_seconds = float(self.max_cooldown_seconds)
        self.max_cooldowns = int(self.max_cooldowns)
        # BoardDocs meetings by date, as {"20261110": [(name, id), ...]}
        self.boarddocs_meetings = defaultdict(list)
        self._blocks_in_a_row = 0
        self._ok_since_block = 0
        self._cooldown_call = None

    @classmethod
    def from_crawler(cls, crawler, *args, **kwargs):
        spider = super().from_crawler(crawler, *args, **kwargs)
        crawler.signals.connect(
            spider._on_response_received, signal=signals.response_received
        )
        crawler.signals.connect(spider._on_spider_closed, signal=signals.spider_closed)
        return spider

    def start_requests(self):
        # The public page first, as in colum_boe, in case CloudFront wants its
        # cookies. Its response isn't used.
        yield Request(
            self.boarddocs_public_url,
            headers={
                **self.boarddocs_headers,
                "Accept": (
                    "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
                ),
            },
            callback=self._next_boarddocs_request,
            errback=self._boarddocs_failed,
            meta={"next_index": 0},
            dont_filter=True,
        )

    # BoardDocs

    def _next_boarddocs_request(self, response=None, next_index=None):
        """The meetings list of the next committee, or the calendar once all the
        lists are done"""
        if next_index is None:
            next_index = response.meta["next_index"]
        if next_index >= len(self.boarddocs_committee_ids):
            self.logger.info(
                "BoardDocs lists done: meetings on %d dates",
                len(self.boarddocs_meetings),
            )
            yield from self._calendar_requests()
            return
        committee_id = self.boarddocs_committee_ids[next_index]
        yield Request(
            f"{self.boarddocs_url}/BD-GetMeetingsList?open&0."
            f"{random.randint(10**14, 10**15 - 1)}",
            method="POST",
            body=f"current_committee_id={committee_id}",
            headers={
                **self.boarddocs_headers,
                "Origin": "https://go.boarddocs.com",
                "Referer": self.boarddocs_public_url,
            },
            callback=self._parse_meetings_list,
            errback=self._boarddocs_failed,
            meta={"next_index": next_index + 1, "committee_id": committee_id},
            dont_filter=True,
        )

    def _parse_meetings_list(self, response):
        committee_id = response.meta["committee_id"]
        try:
            meetings = response.json()
        except ValueError:
            self.logger.warning(
                "BoardDocs meetings for committee %s are not JSON (%d bytes)",
                committee_id,
                len(response.body),
            )
            meetings = []
        count = 0
        # The list ends with an empty object
        for meeting in meetings:
            if (
                isinstance(meeting, dict)
                and meeting.get("numberdate")
                and meeting.get("unique")
            ):
                self.boarddocs_meetings[meeting["numberdate"]].append(
                    (meeting.get("name", ""), meeting["unique"])
                )
                count += 1
        self.logger.info("BoardDocs committee %s: %d meetings", committee_id, count)
        yield from self._next_boarddocs_request(response)

    def _on_response_received(self, response, request, spider):
        """Debug: log every BoardDocs response. A 403 pauses the crawl right
        away, since the errback that starts the cooldown runs after Scrapy has
        sent the next request. A successful response ends a block."""
        if self.boarddocs_host not in response.url:
            return
        self.logger.info(
            "BoardDocs %s %s: status=%s bytes=%d x-cache=%s",
            request.method,
            response.url.split("?")[0].rsplit("/", 1)[-1],
            response.status,
            len(response.body),
            response.headers.get("X-Cache", b"").decode(),
        )
        if response.status == 403:
            self.crawler.engine.pause()
        elif response.status == 200:
            self._blocks_in_a_row = 0
            self._ok_since_block += 1

    def _boarddocs_failed(self, failure):
        """A 403 is retried after a cooldown. Other failures, and a block that
        outlasts the cooldowns, are logged and the crawl moves on: to the next
        list, or straight to the calendar when BoardDocs stays blocked."""
        if failure.check(HttpError) and failure.value.response.status == 403:
            request = failure.request
            if self._cooldown_call is not None and self._cooldown_call.active():
                # Already paused: a request sent just before the pause
                yield request.copy()
                return
            if self._blocks_in_a_row < self.max_cooldowns:
                yield self._start_cooldown(request)
                return
            self.logger.error(
                "BoardDocs still returns 403 after %d cooldowns, skipping it",
                self._blocks_in_a_row,
            )
            self.crawler.engine.unpause()
            yield from self._calendar_requests()
            return
        self.logger.warning(
            "BoardDocs request failed, continuing: %s %r",
            failure.request.url,
            failure.value,
        )
        yield from self._next_boarddocs_request(
            next_index=failure.request.meta["next_index"]
        )

    def _start_cooldown(self, request):
        """Pause the crawl and return a copy of the blocked request to retry
        after the cooldown"""
        self._blocks_in_a_row += 1
        delay = min(
            self.cooldown_seconds * 2 ** (self._blocks_in_a_row - 1),
            self.max_cooldown_seconds,
        )
        self.logger.warning(
            "BoardDocs returned 403 after %d successful responses; pausing %ds "
            "(cooldown %d of %d) before retrying %s",
            self._ok_since_block,
            delay,
            self._blocks_in_a_row,
            self.max_cooldowns,
            request.url,
        )
        self._ok_since_block = 0
        self.crawler.stats.inc_value(f"{self.name}/cooldowns", spider=self)
        self.crawler.stats.inc_value(
            f"{self.name}/cooldown_seconds", delay, spider=self
        )
        # Imported here so that importing the spider doesn't install a reactor
        from twisted.internet import reactor

        self.crawler.engine.pause()
        self._cooldown_call = reactor.callLater(delay, self._end_cooldown, delay)
        return request.copy()

    def _end_cooldown(self, delay):
        self.logger.info("Cooldown of %ds over, resuming", delay)
        self.crawler.engine.unpause()

    def _on_spider_closed(self, spider, reason):
        if self._cooldown_call is not None and self._cooldown_call.active():
            self._cooldown_call.cancel()

    # Calendar

    def _calendar_requests(self):
        # The current month in Detroit, not on the machine running the crawl
        this_month = datetime.now(tz=ZoneInfo(self.timezone)).replace(day=1)
        for offset in range(-self.months_back, self.months_ahead + 1):
            cal_date = (this_month + relativedelta(months=offset)).strftime("%Y-%m-%d")
            yield Request(
                self._element_url(cal_date=cal_date),
                headers=self.request_headers,
                callback=self.parse,
                errback=self.log_failure,
                cb_kwargs={"source": f"{self.calendar_url}?cal_date={cal_date}"},
            )

    def log_failure(self, failure):
        """Debug: log each failed calendar request, and whether Cloudflare
        blocked it"""
        if failure.check(HttpError):
            response = failure.value.response
            title = response.css("title::text").get(default="").strip()
            self.logger.warning(
                "Blocked %s: status=%s cf-mitigated=%s server=%s title=%r",
                response.url,
                response.status,
                response.headers.get("cf-mitigated", b"").decode(),
                response.headers.get("server", b"").decode(),
                title,
            )
        else:
            self.logger.warning("Failed %s: %r", failure.request.url, failure.value)

    def parse(self, response, source=None):
        """Request the details of each board meeting in a month of the calendar"""
        if not response.css(".fsCalendar"):
            # A month without meetings still has the calendar grid, so this means
            # the page itself changed, or a challenge page came back as a 200
            title = response.css("title::text").get(default="").strip()
            self.logger.warning(
                "No calendar found at %s (status=%s title=%r)",
                response.url,
                response.status,
                title,
            )
            return
        events = response.css("a.fsCalendarTitle[data-occur-id]")
        meetings = [
            event
            for event in events
            if self.meeting_re.search(self._clean(event.attrib.get("title", "")))
        ]
        self.logger.info(
            "Calendar %s: %d events, %d board meetings",
            source,
            len(events),
            len(meetings),
        )
        # All-day events (holidays, PD days) use a different class and are skipped
        for event in meetings:
            yield Request(
                self._element_url(
                    occur_id=event.attrib["data-occur-id"], show_event="true"
                ),
                headers=self.request_headers,
                callback=self.parse_detail,
                errback=self.log_failure,
                cb_kwargs={"source": source or self.calendar_url},
            )

    def parse_detail(self, response, source=None):
        """Parse a meeting from an event's details"""
        title = self._clean(" ".join(response.css(".fsTitle ::text").getall()))
        start = self._parse_time(response, "fsStartTime")
        if not title or not start:
            self.logger.warning("No meeting title or start found at %s", response.url)
            return
        description = self._parse_description(response)
        meeting = Meeting(
            title=title,
            description=description,
            classification=self._parse_classification(title),
            start=start,
            end=self._parse_time(response, "fsEndTime"),
            all_day=False,
            time_notes="",
            location=self._parse_location(response, description),
            links=self._boarddocs_links(title, start),
            source=source or self.calendar_url,
        )
        meeting["status"] = self._get_status(meeting, text=description)
        meeting["id"] = self._get_id(meeting)
        yield meeting

    def _element_url(self, **params):
        return f"{self.element_url}?{urlencode({**params, **self.element_params})}"

    @staticmethod
    def _clean(text):
        return re.sub(r"\s+", " ", text).strip()

    def _parse_description(self, response):
        """All text of the event's description, keeping its line breaks.
        Links keep their text, so "Join by Computer: <a>https://...</a>" stays on
        one line."""
        html = response.css(".fsDescription").get() or ""
        # Line breaks, paragraphs, divs and list items each start a new line
        html = re.sub(
            r"<br\s*/?>|</?(?:div|p|li|ul|ol|h\d)\b[^>]*>", "\n", html, flags=re.I
        )
        text = replace_entities(remove_tags(html))
        lines = [self._clean(line) for line in text.split("\n")]
        return "\n".join(line for line in lines if line)

    def _parse_classification(self, title):
        title = title.lower()
        if "committee" in title:
            return COMMITTEE
        if "hearing" in title or "community meeting" in title:
            return FORUM
        return BOARD

    def _parse_time(self, response, css_class):
        """Naive Detroit datetime from a time element like
        <time datetime="2026-11-10T17:00:00-05:00">. A time in another offset,
        like UTC, is converted to Detroit time first."""
        value = response.css(f".fsEventDetails time.{css_class}::attr(datetime)").get()
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            self.logger.warning(
                "Unparseable %s %r at %s", css_class, value, response.url
            )
            return None
        if parsed.tzinfo:
            parsed = parsed.astimezone(ZoneInfo(self.timezone))
        return parsed.replace(tzinfo=None)

    def _parse_location(self, response, description):
        text = self._clean(" ".join(response.css(".fsLocation ::text").getall()))
        if not text:
            # Some events only list the location in the description, as
            # "Location: ..." and "Address: ..." lines
            name = re.search(r"^Location:\s*(.+)$", description, re.M)
            address = re.search(r"^Address:\s*(.+)$", description, re.M)
            return {
                "name": name.group(1) if name else "TBD",
                "address": address.group(1) if address else "",
            }
        # Add missing spaces, like in "Grand Blvd.Detroit"
        text = re.sub(r"\.(?=[A-Z])", ". ", text)

        street_number = self.street_number_re.search(text)
        if not street_number:
            # A venue without its address, like "Fisher Building, 12th Floor"
            address = next(
                (
                    address
                    for venue, address in self.known_addresses.items()
                    if venue in text.lower()
                ),
                "",
            )
            return {"name": text, "address": address}

        name = text[: street_number.start()].strip(" ,")
        address = text[street_number.start() :]
        if not name:
            # The venue name is often only in the description, as
            # "In-Person Meeting: Mumford High School 17525 Wyoming St ..."
            name_match = re.search(
                r"In-Person Meeting:\s*(.+?),?\s+" + street_number.group(1) + r"\b",
                description,
            )
            if name_match:
                name = name_match.group(1)
        return {"name": name, "address": address}

    def _boarddocs_links(self, title, start):
        """Link to the meeting's BoardDocs agenda, which has its attachments.

        BoardDocs titles differ from the calendar's ("Regular Board Meeting" vs
        "DPSCD Regular Board Meeting"), so meetings are matched by date, and by the
        title words they share when there's more than one meeting that day.
        """
        words = self._title_words(title)
        same_day = self.boarddocs_meetings.get(start.strftime("%Y%m%d"), [])
        scored = []
        for name, boarddocs_id in same_day:
            name_words = self._title_words(name)
            shared = len(words & name_words)
            if shared:
                scored.append((shared / len(words | name_words), boarddocs_id))
        scored.sort(reverse=True)
        if len(scored) > 1 and scored[0][0] == scored[1][0]:
            self.logger.warning(
                "Several BoardDocs agendas match %s on %s", title, start.date()
            )
            scored = []
        if not scored:
            # Debug: how often the calendar and BoardDocs disagree
            self.logger.info(
                "No BoardDocs agenda for %r on %s (BoardDocs that day: %s)",
                title,
                start.date(),
                [name for name, _ in same_day] or "nothing",
            )
            self._inc_stat("no_agenda")
            return []
        self._inc_stat("agenda_matched")
        return [
            {
                "title": "Meeting’s Detail",
                "href": f"{self.boarddocs_url}/goto?open&id={scored[0][1]}",
            }
        ]

    def _inc_stat(self, name):
        """Count in the crawl's stats. Skipped when the spider isn't attached to
        a crawler, as when a test calls parse_detail directly."""
        crawler = getattr(self, "crawler", None)
        if crawler is not None:
            crawler.stats.inc_value(f"{self.name}/{name}", spider=self)

    def _title_words(self, title):
        """Distinguishing words of a title, without plurals ("Academics")"""
        words = {
            re.sub(r"s$", "", word) for word in re.findall(r"[a-z]+", title.lower())
        }
        return words - self.title_stop_words
