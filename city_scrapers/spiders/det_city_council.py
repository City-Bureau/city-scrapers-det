import re

from city_scrapers_core.constants import CITY_COUNCIL, COMMITTEE, FORUM
from city_scrapers_core.spiders import CityScrapersSpider

from city_scrapers.mixins import DetCityMixin


class DetCityCouncilSpider(DetCityMixin, CityScrapersSpider):
    name = "det_city_council"
    agency = "Detroit City Council"
    agency_cal_id = "296"

    skip_titles = r"(?i)(?:Coffee|Recess|District \d{1,2}|MOVIE DAY|Breast Cancer Awareness|BINGO|Shades of PINK)\b"  # noqa

    def parse_event_page(self, response):
        # Ignore districts, president if title not sufficient
        meeting = super().parse_event_page(response)
        if meeting is None:
            return
        tags = self._parse_tags(response)
        # Include Budget Priorities meetings
        if "budget" in meeting["title"].lower():
            return meeting
        if any(["District" in tag for tag in tags]) or re.search(
            self.skip_titles, meeting["title"], flags=re.IGNORECASE
        ):
            return
        return meeting

    def _parse_description(self, response):
        return ""

    def _parse_classification(self, response):
        title = self._parse_title(response)
        if "Committee" in title:
            return COMMITTEE
        if "forum" in title.lower():
            return FORUM
        return CITY_COUNCIL

    def _parse_tags(self, response):
        return response.css("article.tags a::text").extract()
