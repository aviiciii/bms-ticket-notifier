import unittest
from unittest.mock import patch

from curl_cffi.requests.exceptions import Timeout

from main import (
    Category,
    Show,
    build_alert_text,
    fetch_bms,
    find_bookable_target_shows,
    parse_bms_url,
    parse_shows,
)


class FindBookableTargetShowsTests(unittest.TestCase):
    def setUp(self):
        self.target = Show(
            venue_code="RAKK",
            venue_name="Rakki Cinemas",
            date_code="20261217",
            time="07:20 PM",
            categories=[Category("Premium", "190", "3")],
        )

    def test_matches_target_cinema_and_date_case_insensitively(self):
        matches = find_bookable_target_shows(
            [self.target], "rakk", "20261217"
        )

        self.assertEqual(matches, [self.target])

    def test_excludes_other_cinema_and_date(self):
        other_cinema = Show(
            "OTHER", "Other Cinema", "20261217", "07:20 PM",
            [Category("Premium", "190", "3")],
        )
        other_date = Show(
            "RAKK", "Rakki Cinemas", "20261218", "07:20 PM",
            [Category("Premium", "190", "3")],
        )

        matches = find_bookable_target_shows(
            [other_cinema, other_date], "RAKK", "20261217"
        )

        self.assertEqual(matches, [])

    def test_excludes_shows_with_only_sold_out_categories(self):
        sold_out = Show(
            "RAKK", "Rakki Cinemas", "20261217", "07:20 PM",
            [Category("Premium", "190", "0")],
        )

        matches = find_bookable_target_shows(
            [sold_out], "RAKK", "20261217"
        )

        self.assertEqual(matches, [])

    def test_parses_rakki_show_and_uses_requested_date_when_omitted(self):
        payload = {
            "data": {
                "showtimeWidgets": [{
                    "type": "groupList",
                    "data": [{
                        "type": "venueGroup",
                        "data": [{
                            "type": "venue-card",
                            "additionalData": {
                                "venueCode": "RAKK",
                                "venueName": "Rakki Cinemas",
                            },
                            "showtimes": [{
                                "title": "07:20 PM",
                                "additionalData": {
                                    "categories": [{
                                        "priceDesc": "Premium",
                                        "curPrice": "190",
                                        "availStatus": "3",
                                    }],
                                },
                            }],
                        }],
                    }],
                }],
            },
        }

        shows = parse_shows(payload, "20261217")
        matches = find_bookable_target_shows(shows, "RAKK", "20261217")

        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].time, "07:20 PM")
        self.assertEqual(matches[0].categories[0].status, "3")

    def test_parses_movie_event_and_chennai_from_booking_url(self):
        url = (
            "https://in.bookmyshow.com/movies/chennai/avengers-doomsday/"
            "buytickets/ET00526287/20261217?etCodes=*&language=english"
        )

        self.assertEqual(parse_bms_url(url), ("ET00526287", "chennai"))

    def test_v5_section_show_status_is_bookable_without_fake_price(self):
        payload = {
            "data": {"showtimeWidgets": [{
                "type": "groupList",
                "data": [{
                    "type": "venueGroup",
                    "data": [{
                        "type": "venue-card",
                        "additionalData": {
                            "venueCode": "RAKK",
                            "venueName": "Rakki Cinemas",
                        },
                        "showtimesSections": [{
                            "showtimes": [
                                {"title": "07:20 PM", "additionalData": {
                                    "availStatus": "3",
                                    "showDateCode": "20261217",
                                }},
                                {"title": "10:00 PM", "additionalData": {
                                    "availStatus": "0",
                                    "showDateCode": "20261217",
                                }},
                            ],
                        }],
                    }],
                }],
            }]},
        }

        shows = parse_shows(payload, "20261217")
        matches = find_bookable_target_shows(shows, "RAKK", "20261217")

        self.assertEqual([show.time for show in matches], ["07:20 PM"])
        self.assertIsNone(matches[0].categories[0].price)
        alert = build_alert_text(matches)
        self.assertIn("Tickets (AVAILABLE)", alert)
        self.assertNotIn("₹0", alert)

    @patch("main.cffi_requests.get")
    def test_request_uses_v5_parameters_and_browser_tls(self, get):
        get.return_value.status_code = 200
        get.return_value.json.return_value = {"data": {}}

        fetch_bms("ET00526287", "20261217", "CHEN", "chennai",
                  "13.056", "80.206", "tf3")

        args, kwargs = get.call_args
        self.assertIn("/v5/", args[0])
        self.assertEqual(kwargs["impersonate"], "chrome")
        self.assertEqual(kwargs["params"]["etCodes"], "ET00526287")
        self.assertEqual(kwargs["params"]["refEventCode"], "ET00526287")
        self.assertEqual(kwargs["params"]["language"], "english")
        self.assertEqual(kwargs["params"]["dateCode"], "20261217")

    @patch("main.cffi_requests.get", side_effect=Timeout("timed out"))
    def test_request_surfaces_curl_timeout(self, get):
        with self.assertRaisesRegex(RuntimeError, "BookMyShow request failed"):
            fetch_bms("ET00526287", "20261217", "CHEN", "chennai",
                      "13.056", "80.206", "tf3")


if __name__ == "__main__":
    unittest.main()
