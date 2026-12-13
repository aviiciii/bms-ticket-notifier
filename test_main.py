import unittest

from main import (
    Category,
    Show,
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


if __name__ == "__main__":
    unittest.main()
