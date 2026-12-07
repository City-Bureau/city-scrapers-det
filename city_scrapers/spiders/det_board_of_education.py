import json
import re
from collections import defaultdict
from datetime import datetime
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from city_scrapers_core.constants import BOARD, COMMITTEE, FORUM
from city_scrapers_core.items import Meeting
from city_scrapers_core.spiders import CityScrapersSpider
from dateutil.relativedelta import relativedelta
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright
from scrapy import Request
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

    # Agendas and their attachments are posted on BoardDocs. It sits behind a
    # CloudFront firewall, so its public page is loaded in a real
    # headless Firefox, and its API is called with fetch() from inside that page,
    # the way the page's own scripts do. Firefox has to be installed with
    # "playwright install --with-deps firefox".
    boarddocs_url = "https://go.boarddocs.com/mi/detroit/Board.nsf"
    boarddocs_public_url = boarddocs_url + "/Public"
    # Milliseconds between BoardDocs calls. DOWNLOAD_DELAY doesn't apply, since
    # the calls are made by the browser, not by Scrapy.
    boarddocs_delay_ms = 1000
    # fetch() has no deadline of its own, so a stalled call would hang the run
    boarddocs_timeout_ms = 30000
    # Stop calling BoardDocs after this many failed calls in a row (blocked or
    # down), so a bad run moves on to the calendar instead of failing every call
    boarddocs_max_failures = 3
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
    # Title words that don't tell meetings on the same day apart
    title_stop_words = {"dpscd", "board", "committee", "meeting", "the", "of", "and"}

    # Months before and after the current one to scrape
    months_back = 24
    months_ahead = 12

    custom_settings = {
        "ROBOTSTXT_OBEY": False,
        # The calendar is behind Cloudflare bot protection, which rejects Scrapy's
        # own client, so requests with meta["impersonate"] go through curl_cffi with
        # a browser's TLS fingerprint instead. The handler, and Playwright for
        # BoardDocs, need the asyncio reactor.
        "DOWNLOAD_HANDLERS": {
            "http": "scrapy_impersonate.ImpersonateDownloadHandler",
            "https": "scrapy_impersonate.ImpersonateDownloadHandler",
        },
        "TWISTED_REACTOR": "twisted.internet.asyncioreactor.AsyncioSelectorReactor",
        "DOWNLOAD_DELAY": 5,
    }

    request_meta = {"impersonate": "chrome"}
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
        # BoardDocs meetings by date, as {"20261110": [(name, id), ...]}
        self.boarddocs_meetings = defaultdict(list)

    # Runs inside BoardDocs' public page: reads each committee's meetings list, one
    # call at a time, and returns each call's status and text for the Python side
    # to check. The random number in each URL is the page's own cache-buster.
    fetch_meetings_js = """async ({committeeIds, delayMs, timeoutMs, maxFailures}) => {
        const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
        const results = [];
        let failuresInRow = 0;
        for (const committeeId of committeeIds) {
            if (failuresInRow >= maxFailures) {
                const error = `skipped after ${failuresInRow} failed calls in a row`;
                results.push({committeeId, status: 0, text: "", error});
                continue;
            }
            if (results.length) {
                await sleep(delayMs);
            }
            const cacheBuster = String(Math.floor(1e14 + Math.random() * 9e14));
            const controller = new AbortController();
            const timer = setTimeout(() => controller.abort(), timeoutMs);
            let result;
            try {
                const r = await fetch("BD-GetMeetingsList?open&0." + cacheBuster, {
                    method: "POST",
                    body: "current_committee_id=" + committeeId,
                    headers: {
                        "Content-Type": "application/x-www-form-urlencoded",
                        "X-Requested-With": "XMLHttpRequest",
                    },
                    signal: controller.signal,
                });
                result = {committeeId, status: r.status, text: await r.text()};
            } catch (e) {
                result = {committeeId, status: 0, text: "", error: String(e)};
            } finally {
                clearTimeout(timer);
            }
            const failed = result.status !== 200 || !result.text.trim();
            failuresInRow = failed ? failuresInRow + 1 : 0;
            results.push(result);
        }
        return results;
    }"""

    def start_requests(self):
        # BoardDocs meetings are loaded before the calendar, so each calendar meeting
        # can be matched to its agenda as it's parsed. Playwright isn't a Scrapy
        # download handler here, so an empty data: request just starts it.
        yield Request("data:,", callback=self.load_boarddocs, dont_filter=True)

    async def load_boarddocs(self, response):
        """Load the BoardDocs meetings in Firefox, then request the calendar"""
        self._read_boarddocs_results(await self._fetch_boarddocs())
        for request in self._calendar_requests():
            yield request

    async def _fetch_boarddocs(self):
        """Each committee's meetings list call, as {committeeId, status, text}.
        Nothing if Firefox or the public page couldn't be loaded, in which case
        meetings are still scraped, without agenda links."""
        try:
            async with async_playwright() as playwright:
                browser = await playwright.firefox.launch()
                try:
                    page = await browser.new_page()
                    await page.goto(
                        self.boarddocs_public_url, timeout=self.boarddocs_timeout_ms
                    )
                    return await page.evaluate(
                        self.fetch_meetings_js,
                        {
                            "committeeIds": self.boarddocs_committee_ids,
                            "delayMs": self.boarddocs_delay_ms,
                            "timeoutMs": self.boarddocs_timeout_ms,
                            "maxFailures": self.boarddocs_max_failures,
                        },
                    )
                finally:
                    await browser.close()
        except PlaywrightError as e:
            self.logger.warning("Couldn't load BoardDocs in Firefox: %s", e)
            return []

    def _read_boarddocs_results(self, results):
        """Store the meetings from each committee's meetings list call"""
        for result in results:
            text = result.get("text") or ""
            if result.get("status") != 200 or not text.strip():
                self.logger.warning(
                    "BoardDocs meetings for committee %s returned %s with %d bytes%s",
                    result.get("committeeId"),
                    result.get("status"),
                    len(text),
                    f": {result['error']}" if result.get("error") else "",
                )
                continue
            try:
                meetings = json.loads(text)
            except ValueError:
                self.logger.warning(
                    "Unreadable BoardDocs meetings for committee %s",
                    result.get("committeeId"),
                )
                continue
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

    def _calendar_requests(self):
        # The current month in Detroit, not on the machine running the crawl
        this_month = datetime.now(tz=ZoneInfo(self.timezone)).replace(day=1)
        for offset in range(-self.months_back, self.months_ahead + 1):
            cal_date = (this_month + relativedelta(months=offset)).strftime("%Y-%m-%d")
            yield Request(
                self._element_url(cal_date=cal_date),
                headers=self.request_headers,
                meta=self.request_meta,
                callback=self.parse,
                cb_kwargs={"source": f"{self.calendar_url}?cal_date={cal_date}"},
            )

    def parse(self, response, source=None):
        """Request the details of each board meeting in a month of the calendar"""
        if not response.css(".fsCalendar"):
            # A month without meetings still has the calendar grid, so this means
            # the page itself changed
            self.logger.warning("No calendar found at %s", response.url)
            return
        # All-day events (holidays, PD days) use a different class and are skipped
        for event in response.css("a.fsCalendarTitle[data-occur-id]"):
            title = self._clean(event.attrib.get("title", ""))
            if not self.meeting_re.search(title):
                continue
            yield Request(
                self._element_url(
                    occur_id=event.attrib["data-occur-id"], show_event="true"
                ),
                headers=self.request_headers,
                meta=self.request_meta,
                callback=self.parse_detail,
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
        return "\n\n".join(line for line in lines if line)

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
        scored = []
        for name, boarddocs_id in self.boarddocs_meetings.get(
            start.strftime("%Y%m%d"), []
        ):
            name_words = self._title_words(name)
            shared = len(words & name_words)
            if shared:
                scored.append((shared / len(words | name_words), boarddocs_id))
        if not scored:
            return []
        scored.sort(reverse=True)
        if len(scored) > 1 and scored[0][0] == scored[1][0]:
            self.logger.warning(
                "Several BoardDocs agendas match %s on %s", title, start.date()
            )
            return []
        return [
            {
                "title": "Agenda",
                "href": f"{self.boarddocs_url}/goto?open&id={scored[0][1]}",
            }
        ]

    def _title_words(self, title):
        """Distinguishing words of a title, without plurals ("Academics")"""
        words = {
            re.sub(r"s$", "", word) for word in re.findall(r"[a-z]+", title.lower())
        }
        return words - self.title_stop_words
