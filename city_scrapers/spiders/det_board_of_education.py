import json
import re
from collections import defaultdict
from datetime import datetime, time
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from city_scrapers_core.constants import BOARD, COMMITTEE, FORUM
from city_scrapers_core.items import Meeting
from city_scrapers_core.spiders import CityScrapersSpider
from dateutil.relativedelta import relativedelta
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright
from scrapy import Request, signals
from scrapy.http import HtmlResponse
from twisted.python.failure import Failure
from w3lib.html import remove_tags, replace_entities


class DetBoardOfEducationSourceError(Exception):
    """BoardDocs or the calendar couldn't be read, so meetings were missed"""


class DetBoardOfEducationSpider(CityScrapersSpider):
    """Meetings of this month from the DPSCD calendar page, and all others from
    BoardDocs.

    Cloudflare in front of detroitk12.org blocks GitHub's runners: every request
    for a calendar month or event gets 403 and its "Just a moment..." check page,
    even from a real Firefox (Dec 2026). Only the calendar page itself loads in
    Firefox, and it shows the current month. So the other months' meetings come
    from BoardDocs, where the board posts each meeting with its time, place and
    agenda.
    """

    name = "det_board_of_education"
    agency = "Detroit Public Schools Community District"
    timezone = "America/Detroit"

    calendar_url = "https://www.detroitk12.org/about-dpscd/calendar"
    calendar_timeout_ms = 30000
    # Seconds to wait for Cloudflare's check page to pass
    challenge_wait_seconds = 30
    challenge_title = "Just a moment"

    # BoardDocs sits behind a CloudFront firewall, so its public page is loaded in
    # a real headless Firefox, and its API is called with fetch() from inside that
    # page, the way the page's own scripts do. Firefox has to be installed with
    # "playwright install --with-deps firefox".
    boarddocs_url = "https://go.boarddocs.com/mi/detroit/Board.nsf"
    boarddocs_public_url = boarddocs_url + "/Public"
    # CloudFront in front of BoardDocs rate-limits GitHub's runners: in most runs
    # it answers 403 "Request blocked ... too much traffic" after 0 to 20 calls,
    # and keeps blocking for more than 5 minutes, so waiting and retrying doesn't
    # help (Dec 2026). Some runs aren't blocked at all. So meeting details are
    # loaded newest first, and meetings whose details weren't loaded are still
    # scraped from the meetings lists, without their time and place.
    boarddocs_delay_ms = 2000
    boarddocs_timeout_ms = 30000
    # Stop calling BoardDocs after this many failed calls in a row (blocked or
    # down), so a blocked run ends instead of failing every call
    boarddocs_max_failures = 3
    # Committees from BoardDocs' Board/Committee menu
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

    # Months before and after the current one to scrape from BoardDocs
    months_back = 24
    months_ahead = 12

    custom_settings = {
        "ROBOTSTXT_OBEY": False,
        # Playwright runs in the asyncio reactor
        "TWISTED_REACTOR": "twisted.internet.asyncioreactor.AsyncioSelectorReactor",
    }

    # The calendar also has school events (holidays, fairs, games), so only events
    # naming the board or a committee are kept
    meeting_re = re.compile(r"\b(board|committee)\b", re.I)
    # A meeting's time in its BoardDocs description, like "5:30 p.m." or "4:30 pm"
    time_re = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s*m\b", re.I)
    # A street address line, like "3011 W. Grand Blvd." but not "12th Floor"
    street_re = re.compile(r"^\d+\s+[A-Za-z]")
    # A ZIP code ending the city line, not a 5-digit street number like "17525"
    zip_re = re.compile(r"\b\d{5}(-\d{4})?$")
    # Parts of a street line naming a room, like "12th Floor Conference Room"
    room_re = re.compile(r"\b(floor|room|level|concourse|suite)\b", re.I)
    # Venues that are sometimes listed without their address
    known_addresses = {
        "fisher building": "3011 W. Grand Blvd., Detroit, MI 48202",
    }
    tbd_location = {"name": "TBD", "address": ""}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # BoardDocs meetings by date, as {"20261110": [(name, id), ...]}
        self.boarddocs_meetings = defaultdict(list)
        # Each BoardDocs meeting's committee, which its details call needs
        self.boarddocs_committees = {}
        # Each BoardDocs meeting's name in the meetings list
        self.boarddocs_names = {}
        # Each loaded BoardDocs meeting's details HTML, by meeting id
        self.boarddocs_details = {}
        # BoardDocs meetings already scraped from the calendar
        self._calendar_boarddocs_ids = set()
        # Calls that failed (blocked, timed out), and meetings parsed, reported
        # when the spider closes
        self._failed_requests = 0
        self._meetings_parsed = 0

    @classmethod
    def from_crawler(cls, crawler, *args, **kwargs):
        spider = super().from_crawler(crawler, *args, **kwargs)
        crawler.signals.connect(spider._on_spider_closed, signal=signals.spider_closed)
        return spider

    # Runs inside BoardDocs' public page: POSTs each call, one at a time, and
    # returns each call's status and text for the Python side to check. The
    # random number in each URL is the page's own cache-buster.
    fetch_boarddocs_js = """async ({calls, delayMs, timeoutMs, maxFailures}) => {
        const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
        const results = [];
        let failuresInRow = 0;
        for (const {key, path, body} of calls) {
            if (failuresInRow >= maxFailures) {
                const error = `skipped after ${failuresInRow} failed calls in a row`;
                results.push({key, status: 0, text: "", error});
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
                const r = await fetch(path + "?open&0." + cacheBuster, {
                    method: "POST",
                    body,
                    headers: {
                        "Content-Type": "application/x-www-form-urlencoded",
                        "X-Requested-With": "XMLHttpRequest",
                    },
                    signal: controller.signal,
                });
                result = {key, status: r.status, text: await r.text()};
            } catch (e) {
                result = {key, status: 0, text: "", error: String(e)};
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
        # Playwright isn't a Scrapy download handler here, so an empty data:
        # request just starts it
        yield Request("data:,", callback=self.load_with_browser, dont_filter=True)

    async def load_with_browser(self, response):
        """Load BoardDocs and the calendar page in Firefox, then parse the
        calendar's meetings, and the BoardDocs meetings the calendar doesn't show"""
        calendar_html = await self._run_browser()
        if calendar_html is not None:
            calendar = HtmlResponse(
                url=self.calendar_url, body=calendar_html, encoding="utf-8"
            )
            for meeting in self.parse(calendar):
                yield meeting
        for meeting in self.parse_boarddocs():
            yield meeting

    async def _run_browser(self):
        """Load BoardDocs, then return the calendar page's HTML, read in one
        Firefox session. None if Firefox or the calendar page failed."""
        try:
            async with async_playwright() as playwright:
                browser = await playwright.firefox.launch()
                try:
                    await self._fetch_boarddocs(browser)
                    return await self._fetch_calendar(browser)
                finally:
                    await browser.close()
        except PlaywrightError as e:
            self._failed_requests += 1
            self.logger.warning("Couldn't start Firefox: %s", e)
            return None

    async def _fetch_boarddocs(self, browser):
        """Load each committee's meetings list, then the details of each meeting in
        the scraped months, onto the spider"""
        try:
            page = await browser.new_page()
            # Only BoardDocs' origin is needed, for the fetch calls, so this
            # doesn't wait for the page's scripts and images, which can hang on
            # a runner and time out the whole load
            response = await page.goto(
                self.boarddocs_public_url,
                timeout=self.boarddocs_timeout_ms,
                wait_until="commit",
            )
            self.logger.info(
                "Firefox opened %s: status %s",
                self.boarddocs_public_url,
                response.status if response else None,
            )
            self._read_boarddocs_results(
                await self._call_boarddocs(
                    page,
                    [
                        (
                            committee_id,
                            "BD-GetMeetingsList",
                            {"current_committee_id": committee_id},
                        )
                        for committee_id in self.boarddocs_committee_ids
                    ],
                )
            )
            self._read_boarddocs_details(
                await self._call_boarddocs(
                    page,
                    [
                        (
                            meeting_id,
                            "BD-GetMeeting",
                            {
                                "id": meeting_id,
                                "current_committee_id": self.boarddocs_committees[
                                    meeting_id
                                ],
                            },
                        )
                        # Newest first: if CloudFront starts blocking partway,
                        # the oldest meetings are the ones left without details,
                        # not this month's and last month's
                        for meeting_id in reversed(self._boarddocs_ids_in_range())
                    ],
                )
            )
        except PlaywrightError as e:
            self._failed_requests += 1
            self.logger.warning("Couldn't load BoardDocs in Firefox: %s", e)

    async def _call_boarddocs(self, page, calls):
        """Each (key, path, params) call made from inside BoardDocs' page, as
        {key, status, text}"""
        if not calls:
            return []
        return await page.evaluate(
            self.fetch_boarddocs_js,
            {
                "calls": [
                    {"key": key, "path": path, "body": urlencode(params)}
                    for key, path, params in calls
                ],
                "delayMs": self.boarddocs_delay_ms,
                "timeoutMs": self.boarddocs_timeout_ms,
                "maxFailures": self.boarddocs_max_failures,
            },
        )

    async def _fetch_calendar(self, browser):
        """The calendar page's HTML, after Cloudflare's check. None if the page
        couldn't be opened or the check didn't pass."""
        try:
            page = await browser.new_page()
            response = await page.goto(
                self.calendar_url, timeout=self.calendar_timeout_ms
            )
            passed = await self._pass_challenge(page)
            await self._log_browser_state(page, self.calendar_url, response)
            if not passed:
                self._failed_requests += 1
                self.logger.warning(
                    "Cloudflare's check didn't pass in Firefox within %s seconds: %s",
                    self.challenge_wait_seconds,
                    self.calendar_url,
                )
                return None
            return await page.content()
        except PlaywrightError as e:
            self._failed_requests += 1
            self.logger.warning("Couldn't load the calendar in Firefox: %s", e)
            return None

    async def _pass_challenge(self, page):
        """Wait for Cloudflare's "Just a moment..." page to pass. It reloads into
        the calendar once the browser is cleared; True when that has happened."""
        for _ in range(self.challenge_wait_seconds):
            try:
                if self.challenge_title not in await page.title():
                    return True
            except PlaywrightError:
                # The page is reloading
                pass
            await page.wait_for_timeout(1000)
        return False

    async def _log_browser_state(self, page, url, response):
        """Log what Firefox got for a page it opened: the first response's status
        (403 if Cloudflare's check was shown), the title after waiting for the
        check, and whether Cloudflare set its cf_clearance cookie"""
        try:
            title = await page.title()
        except PlaywrightError as e:
            title = f"<unreadable: {e}>"
        cookies = [cookie["name"] for cookie in await page.context.cookies()]
        self.logger.info(
            "Firefox opened %s: first status %s, title %r, cf_clearance %s, "
            "cookies %s",
            url,
            response.status if response else None,
            title,
            "set" if "cf_clearance" in cookies else "not set",
            ", ".join(cookies) or "none",
        )

    def _read_boarddocs_results(self, results):
        """Store the meetings from each committee's meetings list call"""
        for result in results:
            committee_id = result.get("key")
            text = result.get("text") or ""
            if result.get("status") != 200 or not text.strip():
                self._failed_requests += 1
                self.logger.warning(
                    "BoardDocs meetings for committee %s returned %s with %d bytes%s",
                    committee_id,
                    result.get("status"),
                    len(text),
                    f": {result['error']}" if result.get("error") else "",
                )
                continue
            try:
                meetings = json.loads(text)
            except ValueError:
                self._failed_requests += 1
                self.logger.warning(
                    "Unreadable BoardDocs meetings for committee %s", committee_id
                )
                continue
            # The list ends with an empty object
            dates = []
            for meeting in meetings:
                if not (
                    isinstance(meeting, dict)
                    and meeting.get("numberdate")
                    and meeting.get("unique")
                ):
                    continue
                dates.append(meeting["numberdate"])
                if meeting["unique"] in self.boarddocs_committees:
                    continue
                self.boarddocs_committees[meeting["unique"]] = committee_id
                self.boarddocs_names[meeting["unique"]] = meeting.get("name", "")
                self.boarddocs_meetings[meeting["numberdate"]].append(
                    (meeting.get("name", ""), meeting["unique"])
                )
            # Nothing is logged otherwise when BoardDocs works, so a run's log
            # shows how many meetings it found
            self.logger.info(
                "BoardDocs meetings for committee %s: %d loaded, latest %s",
                committee_id,
                len(dates),
                max(dates) if dates else None,
            )

    def _boarddocs_ids_in_range(self):
        """BoardDocs meetings from months_back before this month to months_ahead
        after it, oldest first"""
        # The current month in Detroit, not on the machine running the crawl
        this_month = datetime.now(tz=ZoneInfo(self.timezone)).date().replace(day=1)
        first = (this_month - relativedelta(months=self.months_back)).strftime("%Y%m%d")
        after_last = (
            this_month + relativedelta(months=self.months_ahead + 1)
        ).strftime("%Y%m%d")
        return [
            meeting_id
            for date in sorted(self.boarddocs_meetings)
            if first <= date < after_last
            for _, meeting_id in self.boarddocs_meetings[date]
        ]

    def _read_boarddocs_details(self, results):
        """Store each meeting's details HTML"""
        for result in results:
            text = result.get("text") or ""
            if result.get("status") != 200 or "meeting-name" not in text:
                self._failed_requests += 1
                self.logger.warning(
                    "BoardDocs meeting %s returned %s with %d bytes%s",
                    result.get("key"),
                    result.get("status"),
                    len(text),
                    # The start of a block page says who blocked it (CloudFront,
                    # BoardDocs)
                    (
                        f": {result['error']}"
                        if result.get("error")
                        else (
                            f": {' '.join(self._html_lines(text))[:200]}"
                            if text
                            else ""
                        )
                    ),
                )
                continue
            self.boarddocs_details[result["key"]] = text

    def parse(self, response):
        """Board meetings on the calendar page's month grid. The grid has each
        event's title and times, but not its place, which comes from the
        meeting's details on BoardDocs."""
        if not response.css(".fsCalendar"):
            # A month without meetings still has the calendar grid, so this means
            # the page itself changed
            self._failed_requests += 1
            self.logger.warning("No calendar found at %s", response.url)
            return
        seen = set()
        # Days of the months before and after are shown, but without events.
        # All-day events (holidays, PD days) use a different class and are skipped.
        for event in response.css(
            ".fsCalendarDaybox:not(.fsCalendarOutOfRange) "
            "a.fsCalendarTitle[data-occur-id]"
        ):
            occur_id = event.attrib["data-occur-id"]
            title = self._clean(event.attrib.get("title", ""))
            # An event spanning days is shown on each of them
            if occur_id in seen or not self.meeting_re.search(title):
                continue
            seen.add(occur_id)
            start, end = self._parse_occurrence(occur_id)
            if not start:
                self.logger.warning("Unparseable calendar event %r", occur_id)
                continue
            boarddocs_id = self._match_boarddocs(title, start)
            details = self._boarddocs_details(boarddocs_id)
            if boarddocs_id:
                self._calendar_boarddocs_ids.add(boarddocs_id)
            yield self._meeting(
                # BoardDocs' title once the meeting is posted there, so the meeting
                # keeps its title (and id) when it's later scraped from BoardDocs
                title=details["title"] if details else re.sub(r"^DPSCD\s+", "", title),
                description=details["description"] if details else "",
                start=start,
                end=end,
                time_notes="",
                location=details["location"] if details else self.tbd_location,
                boarddocs_id=boarddocs_id,
                source=self.calendar_url,
            )

    def parse_boarddocs(self):
        """BoardDocs meetings in the scraped months that the calendar didn't show"""
        in_range = set(self._boarddocs_ids_in_range())
        for date in sorted(self.boarddocs_meetings):
            for _, meeting_id in self.boarddocs_meetings[date]:
                if (
                    meeting_id in self._calendar_boarddocs_ids
                    or meeting_id not in in_range
                ):
                    continue
                details = self._boarddocs_details(meeting_id)
                day = datetime.strptime(date, "%Y%m%d")
                start_time = details["time"]
                yield self._meeting(
                    title=details["title"],
                    description=details["description"],
                    start=datetime.combine(day, start_time or time()),
                    end=None,
                    time_notes="" if start_time else "See the agenda for the time",
                    location=details["location"],
                    boarddocs_id=meeting_id,
                    source=self._boarddocs_goto_url(meeting_id),
                )

    def _meeting(
        self, title, description, start, end, time_notes, location, boarddocs_id, source
    ):
        meeting = Meeting(
            title=title,
            description=description,
            classification=self._parse_classification(title),
            start=start,
            end=end,
            all_day=False,
            time_notes=time_notes,
            location=location,
            links=(
                [{"title": "Agenda", "href": self._boarddocs_goto_url(boarddocs_id)}]
                if boarddocs_id
                else []
            ),
            source=source,
        )
        meeting["status"] = self._get_status(meeting, text=description)
        meeting["id"] = self._get_id(meeting)
        self._meetings_parsed += 1
        return meeting

    def _parse_occurrence(self, occur_id):
        """Naive Detroit start and end from a calendar event's id, like
        "5199172_2026-11-10T22:30:00Z_2026-11-11T02:00:00Z" (UTC)"""
        parts = occur_id.split("_")
        times = []
        for value in parts[1:3]:
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None, None
            times.append(
                parsed.astimezone(ZoneInfo(self.timezone)).replace(tzinfo=None)
            )
        if len(times) != 2:
            return None, None
        return times[0], times[1]

    def _boarddocs_details(self, meeting_id):
        """Title, description, time and location from a meeting's BoardDocs
        details. If they weren't loaded (CloudFront blocked the call), only its
        title from the meetings list, so the meeting is still scraped. None for
        no BoardDocs meeting."""
        if meeting_id not in self.boarddocs_names:
            return None
        html = self.boarddocs_details.get(meeting_id)
        if not html:
            return {
                "title": self._clean(self.boarddocs_names[meeting_id]),
                "description": "",
                "time": None,
                "location": self.tbd_location,
            }
        response = HtmlResponse(
            url=self._boarddocs_goto_url(meeting_id), body=html, encoding="utf-8"
        )
        lines = self._html_lines(response.css(".meeting-description").get() or "")
        return {
            "title": self._clean(
                " ".join(response.css(".meeting-name ::text").getall())
            ),
            # The "-" lines only separate the description's sections
            "description": "\n\n".join(line for line in lines if line != "-"),
            "time": self._parse_boarddocs_time(lines),
            "location": self._parse_boarddocs_location(lines),
        }

    def _html_lines(self, html):
        """The text lines of an HTML fragment. Line breaks, paragraphs, divs and
        list items each start a new line; links keep their text."""
        html = re.sub(
            r"<br\s*/?>|</?(?:div|p|li|ul|ol|h\d)\b[^>]*>", "\n", html, flags=re.I
        )
        text = replace_entities(remove_tags(html))
        return [
            line for line in (self._clean(line) for line in text.split("\n")) if line
        ]

    def _parse_boarddocs_time(self, lines):
        """The start time, which the description opens with, like "5:30 p.m." """
        # Only the first section, since later ones have other times, like when
        # public comment registration closes
        for line in lines:
            if line == "-":
                break
            match = self.time_re.search(line)
            if match:
                hour = int(match.group(1)) % 12
                if match.group(3).lower() == "p":
                    hour += 12
                return time(hour, int(match.group(2) or 0))
        return None

    def _parse_boarddocs_location(self, lines):
        """The place from the description's "In-Person Meeting:" section, like
        "Fisher Building / 3011 W. Grand Boulevard, 12th Floor Conference Room /
        Detroit, MI 48202" """
        for index, line in enumerate(lines):
            match = re.match(r"In-Person Meeting:?\s*(.*)$", line, re.I)
            if match:
                section = [match.group(1)] if match.group(1) else []
                section += self._section(lines[index + 1 :])
                break
        else:
            # Some meetings list the place without the heading, in the section
            # after the time ("5:30 p.m. / - / Renaissance High School / 6565
            # Outer Drive West / ..."). The first section before the "How to ..."
            # ones that has a street address is taken as the place.
            section = next(
                (
                    candidate
                    for candidate in self._sections(lines)
                    if any(self.street_re.match(line) for line in candidate)
                ),
                None,
            )
            if section is None:
                return self.tbd_location
            section = [line for line in section if not self.time_re.search(line)]

        name_parts, address_parts = [], []
        for line in section:
            if address_parts:
                # The city line, until the ZIP code. Lines after it, like "Board
                # of Education", aren't part of the place.
                if address_parts[-1] and self.zip_re.search(address_parts[-1]):
                    break
                address_parts.append(line)
            elif self.street_re.match(line):
                # A room after the street, like ", 12th Floor Conference Room",
                # goes with the venue's name
                street, *rest = [part.strip() for part in line.split(",")]
                address_parts.append(
                    ", ".join(
                        [street]
                        + [part for part in rest if not self.room_re.search(part)]
                    )
                )
                name_parts += [part for part in rest if self.room_re.search(part)]
            else:
                name_parts.append(line)
        name = ", ".join(name_parts)
        address = ", ".join(address_parts)
        if not address:
            # A venue without its address, like "Fisher Building, 12th Floor"
            address = next(
                (
                    address
                    for venue, address in self.known_addresses.items()
                    if venue in name.lower()
                ),
                "",
            )
        if not name and not address:
            return self.tbd_location
        return {"name": name, "address": address}

    @staticmethod
    def _section(lines):
        """Lines up to the end of a description's section: a "-" line, or the next
        "How to ..." heading"""
        section = []
        for line in lines:
            if line == "-" or line.lower().startswith("how to"):
                break
            section.append(line)
        return section

    @staticmethod
    def _sections(lines):
        """The description's sections, split at its "-" lines, up to the first
        "How to ..." heading"""
        sections = [[]]
        for line in lines:
            if line.lower().startswith("how to"):
                break
            if line == "-":
                sections.append([])
            else:
                sections[-1].append(line)
        return [section for section in sections if section]

    def _on_spider_closed(self, spider, reason):
        """Report one error per run if calls failed or no meetings were found, so
        a blocked run doesn't finish as a quiet success with 0 meetings. With
        LOG_ENABLED=False in the deploy crawls, Sentry is the only place it
        shows."""
        problems = []
        if self._failed_requests:
            problems.append(f"{self._failed_requests} failed request(s)")
        if reason == "finished" and self._meetings_parsed == 0:
            problems.append("0 meetings parsed")
        if not problems:
            return
        self._report_error(
            DetBoardOfEducationSourceError(
                f"{self.name}: {'; '.join(problems)} "
                f"(finish_reason={reason}, meetings={self._meetings_parsed})"
            )
        )

    def _report_error(self, exc):
        """Report an error outside a callback the way Scrapy reports callback
        errors: ERROR log, spider_exceptions stat, and the spider_error signal
        that scrapy_sentry_errors sends to Sentry."""
        self.logger.error(str(exc))
        self.crawler.stats.inc_value(
            f"spider_exceptions/{exc.__class__.__name__}", spider=self
        )
        self.crawler.signals.send_catch_log(
            signal=signals.spider_error,
            failure=Failure(exc),
            response=None,
            spider=self,
        )

    @staticmethod
    def _clean(text):
        return re.sub(r"\s+", " ", text).strip()

    def _parse_classification(self, title):
        title = title.lower()
        if "committee" in title:
            return COMMITTEE
        if "hearing" in title or "community meeting" in title:
            return FORUM
        return BOARD

    def _boarddocs_goto_url(self, meeting_id):
        return f"{self.boarddocs_url}/goto?open&id={meeting_id}"

    def _match_boarddocs(self, title, start):
        """The BoardDocs meeting that a calendar event is, or None.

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
            return None
        scored.sort(reverse=True)
        if len(scored) > 1 and scored[0][0] == scored[1][0]:
            self.logger.warning(
                "Several BoardDocs meetings match %s on %s", title, start.date()
            )
            return None
        return scored[0][1]

    def _title_words(self, title):
        """Distinguishing words of a title, without plurals ("Academics")"""
        words = {
            re.sub(r"s$", "", word) for word in re.findall(r"[a-z]+", title.lower())
        }
        return words - self.title_stop_words
